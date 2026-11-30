"""Authoritative event-sourced economic state for a real user trade."""
from __future__ import annotations
import hashlib, json, math, sqlite3, threading, time
from contextlib import contextmanager
from typing import Any

POLICY_FRACTIONS = {"HOLD": 0.0, "CLOSE_10": .10, "CLOSE_25": .25,
                    "CLOSE_50": .50, "EXIT": 1.0}
POLICY_EVENTS = {"CLOSE_10": "AI_CLOSE_10", "CLOSE_25": "AI_CLOSE_25",
                 "CLOSE_50": "AI_CLOSE_50", "EXIT": "AI_EXIT"}
EXTENDED_STOP_POLICIES = {"MOVE_TO_BE", "TRAIL_GAMMA_FLIP", "TIGHTEN_STOP"}
EXTENDED_TAKE_POLICIES = {"EXTEND_TAKE", "REDUCE_TAKE"}
EXTENDED_CONDITIONAL_POLICIES = {"SCALE_OUT_ON_SPIKE", "TIME_STOP"}
EXTENDED_POLICIES = (
    EXTENDED_STOP_POLICIES | EXTENDED_TAKE_POLICIES
    | EXTENDED_CONDITIONAL_POLICIES
)
EVENT_TYPES = {
    "TRADE_OPEN", "AI_CLOSE_10", "AI_CLOSE_25", "AI_CLOSE_50", "AI_EXIT",
    "MANUAL_REDUCTION", "LADDER_REDUCTION", "BE_ARM", "STOP_EXIT", "BE_EXIT",
    "TAKE_EXIT", "MANUAL_EXIT", "POSITION_CORRECTION", "AI_MOVE_TO_BE",
    "AI_TIGHTEN_STOP", "AI_ADJUST_TAKE", "AI_SCALE_OUT_ARM", "AI_TIME_STOP_ARM",
    "AI_SCALE_OUT_FILL", "AI_TIME_STOP_FILL", "AI_CONDITIONAL_CANCEL",
}


class StaleDecisionError(ValueError):
    """The reviewed economic state no longer matches the live trade."""


class BrokerReconciliationRequired(StaleDecisionError):
    def __init__(self, context):
        super().__init__('broker_reconciliation_required')
        self.context = context


def _finite(value: Any) -> float | None:
    try:
        out = float(value)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _direction(trade: dict) -> str | None:
    value = str(trade.get("direction") or "").lower()
    if value in {"long", "buy", "лонг"}:
        return "long"
    if value in {"short", "sell", "шорт"}:
        return "short"
    entry, stop = _finite(trade.get("entry")), _finite(trade.get("stop"))
    if entry is not None and stop is not None:
        if stop < entry:
            return "long"
        if stop > entry:
            return "short"
    return None


def _is_tighter_stop(trade: dict, current_price: float, active_stop: float,
                     candidate: float) -> bool:
    direction = _direction(trade)
    if direction == "long":
        return active_stop < candidate < current_price
    if direction == "short":
        return current_price < candidate < active_stop
    return False


class PositionLedger:
    version = "position-ledger-f2-v1"

    def __init__(self, path: str):
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS position_management_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_id INTEGER NOT NULL, timestamp REAL NOT NULL,
                    event_type TEXT NOT NULL, source TEXT NOT NULL,
                    review_id TEXT, decision_id TEXT,
                    fraction_before REAL NOT NULL, fraction_closed REAL NOT NULL,
                    fraction_after REAL NOT NULL, execution_price REAL,
                    execution_r REAL, original_stop REAL NOT NULL,
                    active_stop REAL NOT NULL, take REAL NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}')""")
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_position_decision_event "
                "ON position_management_events(decision_id) "
                "WHERE decision_id IS NOT NULL")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_position_trade_event "
                "ON position_management_events(trade_id,id)")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS management_decisions (
                    decision_id TEXT PRIMARY KEY, review_id TEXT NOT NULL,
                    trade_id INTEGER NOT NULL, created_ts REAL NOT NULL,
                    policy TEXT NOT NULL, status TEXT NOT NULL,
                    close_fraction_current REAL NOT NULL,
                    remaining_before REAL NOT NULL, remaining_after REAL NOT NULL,
                    geometry_version TEXT NOT NULL, entry REAL NOT NULL,
                    original_stop REAL NOT NULL, take_price REAL NOT NULL,
                    executed_ts REAL, execution_price REAL, execution_r REAL,
                    payload_json TEXT NOT NULL)""")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_management_decision_trade_ts "
                "ON management_decisions(trade_id,created_ts)")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS llm_shadow_manual_actions (
                    action_id TEXT PRIMARY KEY, review_id TEXT NOT NULL,
                    trade_id INTEGER NOT NULL, created_ts REAL NOT NULL,
                    policy TEXT NOT NULL, status TEXT NOT NULL,
                    geometry_version TEXT NOT NULL, confidence REAL NOT NULL,
                    parameters_json TEXT NOT NULL, payload_json TEXT NOT NULL,
                    acknowledged_ts REAL, execution_price REAL, execution_r REAL
                )""")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_shadow_action_trade_ts "
                "ON llm_shadow_manual_actions(trade_id,created_ts)")
            from .execution_ack_telemetry import ensure_execution_ack_schema
            ensure_execution_ack_schema(self._conn)

    def _observe_ack(self, decision: dict, status: str, *,
                     execution_price_source: str = 'unspecified',
                     execution_price: float | None = None,
                     execution_r: float | None = None) -> dict:
        """Observational journal only; the caller already accepted the action."""
        from .execution_ack_telemetry import record_execution_ack
        shadow = 'action_id' in decision
        table = 'llm_shadow_manual_actions' if shadow else 'management_decisions'
        key = 'action_id' if shadow else 'decision_id'
        clock = 'acknowledged_ts' if shadow else 'executed_ts'
        row = self._conn.execute(
            f'SELECT {clock} FROM {table} WHERE {key}=?', (decision[key],)).fetchone()
        received = row[0] if row and row[0] is not None and status != 'recommended_not_executed' else time.time()
        return record_execution_ack(self._conn, decision=decision, status=status,
            acknowledged_ts=received, execution_price_source=execution_price_source,
            execution_price=execution_price, execution_r=execution_r)

    def _event(self, *, trade: dict, event_type: str, source: str,
               before: float, closed: float, after: float,
               timestamp: float | None = None, review_id: str | None = None,
               decision_id: str | None = None, execution_price: float | None = None,
               execution_r: float | None = None, active_stop: float | None = None,
               take_price: float | None = None,
               metadata: dict | None = None) -> int:
        if event_type not in EVENT_TYPES:
            raise ValueError(f"unknown position event: {event_type}")
        if not all(math.isfinite(float(x)) for x in (before, closed, after)):
            raise ValueError("position fractions must be finite")
        if not (-1e-12 <= after <= before + 1e-12 <= 1.0 + 1e-12):
            raise ValueError("invalid position fraction transition")
        cur = self._conn.execute(
            "INSERT INTO position_management_events("
            "trade_id,timestamp,event_type,source,review_id,decision_id,"
            "fraction_before,fraction_closed,fraction_after,execution_price,"
            "execution_r,original_stop,active_stop,take,metadata_json)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(trade["id"]), float(timestamp or time.time()), event_type, source,
             review_id, decision_id, round(before, 12), round(closed, 12),
             round(after, 12), _finite(execution_price), _finite(execution_r),
             float(trade["stop"]),
             float(active_stop if active_stop is not None else trade["stop"]),
             float(take_price if take_price is not None else trade["take"]),
             _json(metadata or {})))
        event_id = int(cur.lastrowid)
        if closed > 0 and after <= 1e-12:
            from .trade_settlement import settle_from_ledger
            settle_from_ledger(self._conn, int(trade['id']))
        return event_id

    def ensure_trade(self, trade: dict) -> None:
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT id FROM position_management_events WHERE trade_id=? LIMIT 1",
                (int(trade["id"]),)).fetchone()
            if row is None:
                self._event(
                    trade=trade, event_type="TRADE_OPEN", source="real_user_trade",
                    before=1.0, closed=0.0, after=1.0,
                    timestamp=float(trade.get("opened_at") or time.time()),
                    execution_price=float(trade["entry"]), execution_r=0.0,
                    metadata={"position_origin": "real_user_trade",
                              "ledger_version": self.version})

    open_trade = ensure_trade

    def events(self, trade_id: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM position_management_events WHERE trade_id=? "
                "ORDER BY id", (int(trade_id),)).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
            out.append(item)
        return out

    def state(self, trade: dict) -> dict:
        self.ensure_trade(trade)
        return self.read_state(trade)

    def read_state(self, trade: dict) -> dict:
        """Read existing position facts without initializing the ledger."""
        rows = self.events(int(trade["id"]))
        if not rows:
            return {}
        latest = rows[-1]
        remaining = float(latest["fraction_after"])
        realised = sum(
            float(row["fraction_closed"]) * float(row["execution_r"])
            for row in rows if row.get("execution_r") is not None
            and float(row.get("fraction_closed") or 0) > 0)
        unpriced_fills = sum(
            1 for row in rows if float(row.get("fraction_closed") or 0) > 0
            and row.get("execution_r") is None)
        # BE_ARM is a strategy trigger, not a broker-confirmed stop amendment.
        stop_event = next((row for row in reversed(rows) if row["event_type"] in {
            "AI_MOVE_TO_BE", "AI_TIGHTEN_STOP",
        }), None)
        strategy_be_armed = bool(
            trade.get("max_r") is not None and float(trade["max_r"]) >= 1.5 - 1e-12
            or any(row["event_type"] == "BE_ARM" for row in rows))
        active_stop = float(stop_event["active_stop"] if stop_event else trade["stop"])
        entry = float(trade["entry"])
        direction = _direction(trade)
        be_armed = bool((direction == "long" and active_stop >= entry)
                        or (direction == "short" and active_stop <= entry))
        strategy_stop = (max(active_stop, entry) if direction == "long"
                         else min(active_stop, entry)) if strategy_be_armed else active_stop
        active_stop_type = (
            "BREAK_EVEN" if be_armed and abs(active_stop-float(trade["entry"])) <= 1e-12
            else "TIGHTENED" if abs(active_stop-float(trade["stop"])) > 1e-12
            else "ORIGINAL_STOP"
        )
        take_event = next((row for row in reversed(rows)
                           if row["event_type"] == "AI_ADJUST_TAKE"), None)
        active_take = float(take_event["take"] if take_event else trade["take"])
        conditional = [
            {
                "event_id": int(row["id"]),
                "event_type": row["event_type"],
                "policy": row["metadata"].get("policy"),
                "parameters": row["metadata"].get("parameters") or {},
                "armed_ts": float(row["timestamp"]),
            }
            for row in rows if row["event_type"] in {
                "AI_SCALE_OUT_ARM", "AI_TIME_STOP_ARM",
            } and not any(
                later["decision_id"] in {
                    f"{row['decision_id']}:fill", f"{row['decision_id']}:cancel"
                } and later["id"] > row["id"]
                for later in rows
            )
        ]
        return {
            "version": self.version, "position_origin": "real_user_trade",
            "trade_id": int(trade["id"]), "initial_position_fraction": 1.0,
            "remaining_position_fraction": round(remaining, 12),
            "realized_position_fraction": round(1.0 - remaining, 12),
            "realized_r_weighted": None if unpriced_fills else round(realised, 8),
            "realized_result_status": "UNAVAILABLE" if unpriced_fills else "AVAILABLE",
            "unpriced_fill_count": unpriced_fills,
            "realized_costs_status": "UNAVAILABLE" if remaining < 1.0 else "NOT_APPLICABLE",
            "realized_price_basis": (
                "user_supplied_broker_fill" if all(
                    row["metadata"].get("execution_price_source") == "user_supplied_broker_fill"
                    for row in rows if float(row.get("fraction_closed") or 0) > 0)
                and remaining < 1.0 else "estimate_or_unspecified" if remaining < 1.0 else "NOT_APPLICABLE"),
            "future_r_semantics": "per_unit_of_current_remaining_position",
            "total_r_semantics":
                "realized_r_weighted + remaining_fraction * future_r",
            "original_stop": float(trade["stop"]),
            "active_stop_type": active_stop_type,
            "active_stop_price": active_stop,
            "original_take": float(trade["take"]), "take": active_take,
            "be_armed": be_armed,
            "be_execution_confirmed": be_armed,
            "strategy_be_armed": strategy_be_armed,
            "strategy_stop_price": strategy_stop,
            "be_confirmation_required": strategy_be_armed and not be_armed,
            "active_stop_confirmation": "manual_confirmed" if stop_event else "user_recorded_initial",
            "event_count": len(rows),
            "armed_conditional_actions": conditional,
            "state_version": int(latest["id"]),
        }

    def sync_be(self, trade: dict) -> dict:
        self.ensure_trade(trade)
        if trade.get("max_r") is None or float(trade["max_r"]) < 1.5 - 1e-12:
            return self.state(trade)
        with self._lock, self._conn:
            entry = float(trade["entry"])
            direction = _direction(trade)
            stop_event = self._conn.execute(
                "SELECT active_stop FROM position_management_events "
                "WHERE trade_id=? AND event_type IN "
                "('BE_ARM','AI_MOVE_TO_BE','AI_TIGHTEN_STOP') "
                "ORDER BY id DESC LIMIT 1", (int(trade["id"]),),
            ).fetchone()
            active = float(stop_event[0] if stop_event is not None else trade["stop"])
            should_tighten = (
                (direction == "long" and active < entry - 1e-12)
                or (direction == "short" and active > entry + 1e-12)
            )
            if should_tighten:
                current = self.state(trade)
                remaining = float(current["remaining_position_fraction"])
                self._event(
                    trade=trade, event_type="BE_ARM", source="strategy_rule",
                    before=remaining, closed=0.0, after=remaining,
                    active_stop=entry,
                    take_price=float(current["take"]),
                    metadata={"trigger_r": 1.5,
                              "original_stop": trade["stop"]})
        return self.state(trade)

    @staticmethod
    def _geometry_version(trade: dict, state: dict) -> str:
        payload = {
            "trade_id": int(trade["id"]), "entry": float(trade["entry"]),
            "stop": float(trade["stop"]),
            "original_take": float(trade["take"]),
            "remaining": float(state["remaining_position_fraction"]),
            "active_stop_type": state["active_stop_type"],
            "active_stop_price": float(state["active_stop_price"]),
            "take": float(state.get("take", trade["take"])),
            "state_version": int(state.get("state_version") or 0)}
        return hashlib.sha256(_json(payload).encode()).hexdigest()[:24]

    def preview_decision(self, snapshot: dict, trade: dict) -> dict:
        recommendation = ((snapshot.get("policy_manager") or {})
                          .get("recommendation") or {})
        policy = str(recommendation.get("policy") or "HOLD")
        if policy not in POLICY_FRACTIONS:
            raise ValueError(f"unsupported management policy: {policy}")
        state = snapshot.get("position_state") or self.state(trade)
        before = float(state["remaining_position_fraction"])
        if before <= 1e-12:
            policy = "HOLD"
        incremental = POLICY_FRACTIONS[policy]
        after = before * (1.0 - incremental)
        captured = float(snapshot["captured_ts"])
        geometry_version = self._geometry_version(trade, state)
        raw = f"{trade['id']}|{captured:.6f}|{policy}|{geometry_version}"
        decision_id = "decision-" + hashlib.sha256(raw.encode()).hexdigest()[:28]
        manual = incremental > 0.0
        with self._lock:
            # Read the actual latest lifecycle status, including extended ACKs.
            # An extended action shares its review timestamp with the inactive
            # baseline HOLD row and therefore wins a same-review tie.
            prior = []
            for table, key, clock in (
                ("management_decisions", "decision_id", "executed_ts"),
                ("llm_shadow_manual_actions", "action_id", "acknowledged_ts"),
            ):
                item = self._conn.execute(
                    f"SELECT {key} AS decision_id,review_id,policy,status,created_ts,"
                    f"{clock} AS acknowledged_ts,payload_json FROM {table} "
                    "WHERE trade_id=? AND created_ts>=? AND created_ts<? "
                    "AND status<>'publication_failed' "
                    "ORDER BY created_ts DESC,rowid DESC LIMIT 1",
                    (int(trade["id"]), _finite(trade.get("opened_at")) or 0., captured)).fetchone()
                if item:
                    prior.append(item)
            previous = max(reversed(prior), key=lambda item: item["created_ts"], default=None)
            last_executed = self._conn.execute(
                "SELECT decision_id,policy,remaining_before,remaining_after,execution_r,payload_json "
                "FROM management_decisions WHERE trade_id=? AND status='executed' "
                "ORDER BY executed_ts DESC,rowid DESC LIMIT 1",
                (int(trade["id"]),)).fetchone()
        previous_reduction = dict(last_executed) if last_executed else None
        previous_summary = None
        if previous:
            payload = json.loads(previous["payload_json"] or "{}")
            previous_summary = {
                "decision_id": previous["decision_id"],
                "review_id": previous["review_id"],
                "policy": previous["policy"],
                "authority": payload.get("authority"),
                "execution_status": previous["status"],
                "issued_at": previous["created_ts"],
                "acknowledged_at": previous["acknowledged_ts"],
                "executed_at": (previous["acknowledged_ts"]
                                if previous["status"] == "executed" else None),
            }
        if previous_reduction:
            payload = json.loads(previous_reduction.pop("payload_json") or "{}")
            previous_reduction["economic_review_basis"] = payload.get("economic_review_basis")
        from .management_economics import intervention_basis
        instruction = (f"Закрыть {incremental * 100:.0f}% текущего остатка позиции."
                       if manual else "Не сокращать текущий остаток позиции.")
        return {
            "contract_version": "ai-management-decision-f2-v1",
            "trade_id": int(trade["id"]), "decision_id": decision_id,
            "policy": policy,
            "execution_status": "pending_execution" if manual else "not_required",
            "manual_execution_required": manual,
            "incremental_close_fraction": incremental,
            "fraction_semantics": "fraction_of_current_remaining_position",
            "remaining_fraction_before_action": round(before, 12),
            "remaining_fraction_after_action": round(after, 12),
            "closed_fraction_of_initial_position": round(before * incremental, 12),
            "position_state_version": state.get("state_version"),
            "previous_executed_reduction": previous_reduction,
            "previous": previous_summary,
            "economic_review_basis": intervention_basis(snapshot, policy),
            "repeat_reduction": bool(manual and last_executed
                                     and last_executed["policy"] == policy),
            "geometry_version": geometry_version, "instruction_ru": instruction}

    def register_decision(self, snapshot: dict, review_id: str, trade: dict) -> dict:
        decision = ((snapshot.get("policy_manager") or {})
                    .get("management_decision") or {})
        if not decision:
            raise ValueError("snapshot lacks management_decision")
        current = self.state(trade)
        if decision.get("geometry_version") != self._geometry_version(trade, current):
            raise StaleDecisionError("decision state changed before registration")
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE management_decisions SET status='superseded' "
                "WHERE trade_id=? AND status='pending_execution' "
                "AND decision_id<>?", (int(trade["id"]), decision["decision_id"]))
            self._conn.execute(
                "INSERT OR IGNORE INTO management_decisions("
                "decision_id,review_id,trade_id,created_ts,policy,status,"
                "close_fraction_current,remaining_before,remaining_after,"
                "geometry_version,entry,original_stop,take_price,payload_json)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (decision["decision_id"], review_id, int(trade["id"]),
                 float(snapshot["captured_ts"]), decision["policy"],
                 decision["execution_status"],
                 float(decision["incremental_close_fraction"]),
                 float(decision["remaining_fraction_before_action"]),
                 float(decision["remaining_fraction_after_action"]),
                 decision["geometry_version"], float(trade["entry"]),
                 float(trade["stop"]), float(current.get("take", trade["take"])),
                 _json(decision)))
        return decision

    def register_shadow_action(self, snapshot: dict, review_id: str,
                               trade: dict, shadow: dict) -> dict | None:
        """Freeze an exact, independently risk-checked manual management action."""
        action = dict(shadow.get("working_action") or {})
        policy = str(action.get("policy") or "")
        if policy not in EXTENDED_POLICIES:
            return None
        if (shadow.get("status") != "ok" or shadow.get("blocked_by_hard_guard")
                or shadow.get("policy") != policy):
            return None
        if action.get("status") != "READY_FOR_MANUAL_CONFIRMATION":
            return None
        assessment = shadow.get("quant_evaluation") or {}
        if assessment.get("status") != "eligible" or assessment.get(
            "production_authority") is not True:
            return None
        confidence = _finite(action.get("confidence"))
        parameters = action.get("parameters")
        if (confidence is None or confidence < 0.65
                or action.get("manual_confirmation_required") is not True
                or action.get("automatic_execution_allowed") is not False
                or not isinstance(parameters, dict)):
            raise ValueError("invalid extended shadow action")
        if policy in EXTENDED_STOP_POLICIES:
            reference = self.pending_stop_reference(trade)
            target = _finite(parameters.get('stop_price'))
            if reference is not None and (target is None or
                    (target < reference['stop_price'] if _direction(trade) == 'long'
                     else target > reference['stop_price'])):
                raise StaleDecisionError('cannot weaken an unconfirmed stop recommendation')
        state = self.state(trade)
        if float(state["remaining_position_fraction"]) <= 1e-12:
            return None
        if policy in EXTENDED_CONDITIONAL_POLICIES and any(
            armed["policy"] == policy for armed in state["armed_conditional_actions"]
        ):
            return None
        geometry_version = self._geometry_version(trade, state)
        snapshot_state = snapshot.get("position_state") or {}
        if snapshot_state and int(snapshot_state.get("state_version") or 0) != int(
            state["state_version"]
        ):
            raise StaleDecisionError("position state changed before shadow action registration")
        captured = float(snapshot["captured_ts"])
        action_payload = {
            **action,
            "review_id": str(review_id),
            "trade_id": int(trade["id"]),
            "geometry_version": geometry_version,
            "execution_status": "pending_execution",
            "manual_execution_required": True,
            "production_authority": True,
            "quant_evaluation": assessment,
            "automatic_execution_allowed": False,
        }
        raw = _json({
            "trade_id": int(trade["id"]), "captured_ts": captured,
            "policy": policy, "parameters": parameters,
            "geometry_version": geometry_version,
        })
        action_id = "management-action-" + hashlib.sha256(raw.encode()).hexdigest()[:28]
        action_payload["action_id"] = action_id
        action_payload['first_issued_at'] = captured
        action_payload['last_validated_review_id'] = str(review_id)
        with self._lock, self._conn:
            if policy in EXTENDED_STOP_POLICIES:
                previous = self._conn.execute(
                    "SELECT * FROM llm_shadow_manual_actions WHERE trade_id=? "
                    "AND created_ts>=? AND status<>'publication_failed' "
                    "ORDER BY created_ts DESC,rowid DESC LIMIT 1",
                    (int(trade['id']), _finite(trade.get('opened_at')) or 0.),
                ).fetchone()
                if (previous is not None and previous['status'] == 'pending_execution'
                        and previous['policy'] == policy
                        and previous['geometry_version'] == geometry_version
                        and _finite(json.loads(previous['parameters_json']).get('stop_price'))
                            == _finite(parameters.get('stop_price'))):
                    # A fresh economic review of the same protection is not a
                    # second broker instruction. Keep the original receipt intact.
                    return {**action_payload, 'action_id': previous['action_id'],
                            'review_id': previous['review_id'],
                            'first_issued_at': previous['created_ts'],
                            'continued_pending_action': True}
            self._conn.execute(
                "UPDATE llm_shadow_manual_actions SET status='superseded' "
                "WHERE trade_id=? AND status='pending_execution' AND action_id<>?",
                (int(trade["id"]), action_id),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO llm_shadow_manual_actions("
                "action_id,review_id,trade_id,created_ts,policy,status,"
                "geometry_version,confidence,parameters_json,payload_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (action_id, str(review_id), int(trade["id"]), captured, policy,
                 "pending_execution", geometry_version, confidence,
                 _json(parameters), _json(action_payload)),
            )
        return action_payload

    def cancel_unpublished_shadow_action(self, action_id: str) -> None:
        """Drop a pending proposal if the corresponding AI journal write failed."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE llm_shadow_manual_actions SET status='publication_failed' "
                "WHERE action_id=? AND status='pending_execution'",
                (str(action_id),),
            )

    @contextmanager
    def decision_publication(self, trade_id: int, review_id: str):
        """Restore pending proposals when their corresponding journal write fails.

        Registration and the journal use separate SQLite connections. Hold the
        ledger lock throughout publication so acknowledgement cannot interleave
        with compensation. Previously published pending actions are restored;
        new unpublished rows remain auditable but cannot be acknowledged.
        """
        tables = (("management_decisions", "decision_id"),
                  ("llm_shadow_manual_actions", "action_id"))
        with self._lock:
            pending, existing = {}, {}
            for table, key in tables:
                pending[table] = [row[0] for row in self._conn.execute(
                    f"SELECT {key} FROM {table} WHERE trade_id=? AND status='pending_execution'",
                    (int(trade_id),))]
                existing[table] = {row[0] for row in self._conn.execute(
                    f"SELECT {key} FROM {table} WHERE review_id=?", (str(review_id),))}
            try:
                yield
            except BaseException:
                with self._conn:
                    for table, key in tables:
                        rows = self._conn.execute(
                            f"SELECT {key} FROM {table} WHERE review_id=?", (str(review_id),)).fetchall()
                        for row in rows:
                            if row[0] not in existing[table]:
                                self._conn.execute(
                                    f"UPDATE {table} SET status='publication_failed' WHERE {key}=? "
                                    "AND status IN ('pending_execution','not_required','superseded')", (row[0],))
                        for identity in pending[table]:
                            self._conn.execute(
                                f"UPDATE {table} SET status='pending_execution' WHERE {key}=? "
                                "AND status='superseded'", (identity,))
                raise

    def supersede_other_pending_actions(self, trade_id: int, selected_id: str) -> None:
        """One published review exposes at most one pending manual command."""
        with self._lock, self._conn:
            for table, key in (("management_decisions", "decision_id"),
                               ("llm_shadow_manual_actions", "action_id")):
                self._conn.execute(
                    f"UPDATE {table} SET status='superseded' WHERE trade_id=? "
                    f"AND status='pending_execution' AND {key}<>?",
                    (int(trade_id), str(selected_id)))

    def pending_stop_reference(self, trade: dict) -> dict | None:
        """Strongest unresolved published stop; never a broker execution fact.

        Superseding a command is not evidence that the user never installed it.
        Explicit not-executed/executed/cancelled/publication-failed rows are excluded.
        """
        order = 'DESC' if _direction(trade) == 'long' else 'ASC'
        with self._lock:
            row = self._conn.execute(
                "SELECT action_id,parameters_json,created_ts,status FROM llm_shadow_manual_actions "
                "WHERE trade_id=? AND status IN ('pending_execution','superseded') "
                "AND created_ts>=? "
                "AND policy IN ('MOVE_TO_BE','TIGHTEN_STOP','TRAIL_GAMMA_FLIP') "
                "AND json_valid(parameters_json) "
                "AND json_type(parameters_json,'$.stop_price') IN ('integer','real') "
                "AND json_extract(parameters_json,'$.stop_price')>0 "
                "ORDER BY json_extract(parameters_json,'$.stop_price') " + order +
                ",created_ts ASC LIMIT 1", (int(trade['id']), _finite(trade.get('opened_at')) or 0.)).fetchone()
        if row is None:
            return None
        return {'stop_price': json.loads(row['parameters_json'])['stop_price'],
                'action_id': row['action_id'], 'broker_execution_confirmed': False,
                'first_issued_at': row['created_ts'], 'execution_status': row['status'],
                'role': 'UNRESOLVED_RECOMMENDATION_NON_WIDENING_BOUND'}

    def execution_reconciliation(self, trade: dict, *, ignore_review_id=None) -> dict | None:
        """Read unresolved published work; absence of an ACK is never a fill."""
        if trade.get('status') != 'open':
            return None
        commands = []
        with self._lock:
            for table, key in (('management_decisions', 'decision_id'),
                               ('llm_shadow_manual_actions', 'action_id')):
                unresolved = ("status IN ('pending_execution','superseded') AND policy<>'HOLD'"
                              if table == 'management_decisions' else "status='pending_execution'")
                rows = self._conn.execute(
                    f'SELECT {key} AS decision_id,review_id,policy,status,created_ts,payload_json '
                    f'FROM {table} WHERE trade_id=? AND {unresolved} '
                    'AND created_ts>=? ORDER BY created_ts DESC LIMIT 32',
                    (int(trade['id']), _finite(trade.get('opened_at')) or 0.)).fetchall()
                for row in rows:
                    if ignore_review_id is not None and row['review_id'] == ignore_review_id:
                        continue
                    payload = json.loads(row['payload_json'] or '{}')
                    commands.append({'decision_id': row['decision_id'], 'policy': row['policy'],
                        'execution_status': row['status'], 'issued_at': row['created_ts'],
                        'parameters': payload.get('parameters') or {}})
            protection = self.stop_execution_context(trade)
            if protection and not any(c['decision_id'] == protection['action_id'] for c in commands):
                row = self._conn.execute(
                    'SELECT review_id FROM llm_shadow_manual_actions WHERE action_id=?',
                    (protection['action_id'],)).fetchone()
                if row and (ignore_review_id is None or row['review_id'] != ignore_review_id):
                    commands.append({'decision_id': protection['action_id'],
                        'policy': 'UNRESOLVED_STOP', 'execution_status': protection['execution_status'],
                        'issued_at': protection['first_issued_at'],
                        'parameters': {'stop_price': protection['proposed_stop_price']}})
        return {'required': True, 'trade_id': int(trade['id']),
                'broker_state_verified': False, 'commands': commands,
                'required_action': 'VERIFY_BROKER_POSITION_AND_RECONCILE_RECEIPTS'} if commands else None

    def stop_execution_context(self, trade: dict, *, current_price=None,
                               captured_ts=None) -> dict | None:
        """Recorded protection versus an unresolved proposal, without inferring fills."""
        reference = self.pending_stop_reference(trade)
        if reference is None:
            return None
        state = self.state(trade)
        recorded = float(state['active_stop_price'])
        proposed = float(reference['stop_price'])
        price, captured = _finite(current_price), _finite(captured_ts)
        sign = 1. if _direction(trade) == 'long' else -1.
        if sign * (recorded - proposed) >= 0:
            # A real receipt already records equal or stronger protection.
            # Older unresolved recommendations must not resurrect a false gap.
            return None
        risk = abs(float(trade['entry']) - float(trade['stop']))
        distance = sign * (price - proposed) if price is not None and price > 0 else None
        age = captured - reference['first_issued_at'] if captured is not None else None
        return {
            'action_id': reference['action_id'],
            'execution_status': reference['execution_status'],
            'recorded_stop_price': recorded, 'proposed_stop_price': proposed,
            'recorded_stop_source': 'POSITION_LEDGER_NOT_LIVE_BROKER_STATE',
            'broker_execution_confirmed': False,
            'first_issued_at': reference['first_issued_at'],
            'pending_age_sec': age if age is not None and age >= 0 else None,
            'current_price': price, 'quote_snapshot_ts': captured,
            'distance_price': distance,
            'distance_r': distance / risk if distance is not None and risk > 0 else None,
            'proposed_stop_crossed': distance <= 0 if distance is not None else None,
            'recorded_stop_at_least_as_protective': sign * (recorded - proposed) >= 0,
            'required_action': 'VERIFY_BROKER_STOP_AND_RECONCILE_RECEIPT',
        }

    def shadow_actions(self, trade_id: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM llm_shadow_manual_actions WHERE trade_id=? "
                "ORDER BY created_ts,action_id", (int(trade_id),),
            ).fetchall()
        output = []
        for row in rows:
            item = dict(row)
            item["parameters"] = json.loads(item.pop("parameters_json") or "{}")
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
            output.append(item)
        return output

    def acknowledge_shadow_action(
        self, *, action_id: str, trade: dict, executed: bool,
        execution_price: float | None, execution_r: float | None,
        execution_price_source: str = 'unspecified',
    ) -> dict:
        """Record a broker-confirmed manual extended action, never place an order."""
        self.ensure_trade(trade)
        with self._lock, self._conn:
            raw = self._conn.execute(
                "SELECT * FROM llm_shadow_manual_actions WHERE action_id=?",
                (str(action_id),),
            ).fetchone()
            if raw is None:
                raise ValueError("shadow action not found")
            row = dict(raw)
            if int(row["trade_id"]) != int(trade["id"]):
                raise StaleDecisionError("shadow action belongs to another trade")
            if row["status"] == "executed":
                return {
                    "ok": True, "idempotent": True, "action_id": action_id,
                    "execution_status": row["status"],
                    "position_state": self.state(trade),
                }
            if row["status"] == "armed":
                state = self.state(trade)
                policy = str(row["policy"])
                if policy not in EXTENDED_CONDITIONAL_POLICIES:
                    raise StaleDecisionError("only conditional actions can be armed")
                if not executed:
                    self._event(
                        trade=trade, event_type="AI_CONDITIONAL_CANCEL",
                        source="human_confirmed_llm_shadow",
                        before=float(state["remaining_position_fraction"]),
                        closed=0.0, after=float(state["remaining_position_fraction"]),
                        review_id=row["review_id"], decision_id=f"{action_id}:cancel",
                        active_stop=float(state["active_stop_price"]),
                        take_price=float(state["take"]),
                        metadata={"policy": policy},
                    )
                    self._conn.execute(
                        "UPDATE llm_shadow_manual_actions SET status='cancelled',"
                        "acknowledged_ts=? WHERE action_id=?", (time.time(), action_id),
                    )
                    self._observe_ack(row, 'cancelled')
                    return {"ok": True, "idempotent": False, "action_id": action_id,
                            "execution_status": "cancelled", "position_state": self.state(trade)}
                price = _finite(execution_price)
                if price is None or float(state["remaining_position_fraction"]) <= 0:
                    raise StaleDecisionError("open position and execution price required")
                parameters = json.loads(row["parameters_json"] or "{}")
                if policy == "TIME_STOP" and time.time() < float(parameters["deadline_ts"]):
                    raise StaleDecisionError("time-stop deadline has not arrived")
                before = float(state["remaining_position_fraction"])
                relative = float(parameters["close_fraction"]) if policy == "SCALE_OUT_ON_SPIKE" else 1.0
                if not 0 < relative <= 1:
                    raise StaleDecisionError("invalid conditional close fraction")
                if policy == "SCALE_OUT_ON_SPIKE":
                    trigger = _finite(parameters.get("trigger_price"))
                    direction = _direction(trade)
                    if (trigger is None or
                            (direction == "long" and price < trigger) or
                            (direction == "short" and price > trigger) or
                            direction not in {"long", "short"}):
                        raise StaleDecisionError("broker fill did not reach the spike trigger")
                    armed = self._conn.execute(
                        "SELECT fraction_before FROM position_management_events "
                        "WHERE trade_id=? AND decision_id=? AND event_type='AI_SCALE_OUT_ARM'",
                        (int(trade["id"]), action_id),
                    ).fetchone()
                    if armed is None:
                        raise StaleDecisionError("conditional order size is unavailable")
                    closed = float(armed["fraction_before"]) * relative
                    if closed > before + 1e-12:
                        raise StaleDecisionError("broker order exceeds remaining position")
                else:
                    closed = before
                after = max(0.0, before - closed)
                self._event(
                    trade=trade,
                    event_type=("AI_SCALE_OUT_FILL" if policy == "SCALE_OUT_ON_SPIKE"
                                else "AI_TIME_STOP_FILL"),
                    source=("human_confirmed_ai_extended" if bool(
                        (json.loads(row["payload_json"] or "{}")).get(
                            "production_authority")) else "human_confirmed_llm_shadow"),
                    before=before,
                    closed=closed, after=after, review_id=row["review_id"],
                    decision_id=f"{action_id}:fill", execution_price=price,
                    execution_r=execution_r,
                    active_stop=float(state["active_stop_price"]),
                    take_price=float(state["take"]),
                    metadata={"policy": policy, "broker_confirmed": True,
                              "execution_price_source": execution_price_source,
                              "fraction_semantics": "fraction_of_current_remaining_position"},
                )
                self._conn.execute(
                    "UPDATE llm_shadow_manual_actions SET status='executed',"
                    "acknowledged_ts=?,execution_price=?,execution_r=? WHERE action_id=?",
                    (time.time(), price, _finite(execution_r), action_id),
                )
                self._observe_ack(row, 'executed', execution_price_source=execution_price_source,
                                  execution_price=price, execution_r=execution_r)
                return {"ok": True, "idempotent": False, "action_id": action_id,
                        "execution_status": "executed", "position_state": self.state(trade)}
            if (row['status'] in {'pending_execution', 'superseded'} and not executed):
                # A factual non-execution receipt is safe even for an old modal.
                # It cannot authorize stale execution or modify actual geometry.
                self._conn.execute(
                    "UPDATE llm_shadow_manual_actions SET status='recommended_not_executed',"
                    "acknowledged_ts=? WHERE action_id=?", (time.time(), action_id))
                self._observe_ack(row, 'recommended_not_executed')
                return {'ok': True, 'idempotent': False, 'action_id': action_id,
                        'execution_status': 'recommended_not_executed',
                        'position_state': self.state(trade)}
            if row["status"] != "pending_execution":
                raise StaleDecisionError(f"shadow action is {row['status']}")
            latest = self._conn.execute(
                "SELECT action_id FROM llm_shadow_manual_actions WHERE trade_id=? AND status<>'publication_failed' "
                "ORDER BY created_ts DESC,rowid DESC LIMIT 1",
                (int(trade["id"]),),
            ).fetchone()
            if latest is None or latest[0] != action_id:
                raise StaleDecisionError("newer review superseded this shadow action")
            state = self.state(trade)
            if row["geometry_version"] != self._geometry_version(trade, state):
                self._conn.execute(
                    "UPDATE llm_shadow_manual_actions SET status='superseded' "
                    "WHERE action_id=?", (action_id,),
                )
                raise StaleDecisionError("trade geometry or position state changed")
            policy = str(row["policy"])
            parameters = json.loads(row["parameters_json"] or "{}")
            before = float(state["remaining_position_fraction"])
            active_stop = float(state["active_stop_price"])
            active_take = float(state["take"])
            current_price = _finite(execution_price)
            if current_price is None:
                raise StaleDecisionError("current execution price unavailable")
            event_type: str
            final_status = "executed"
            authority = bool((json.loads(row["payload_json"] or "{}")).get(
                "production_authority"))
            event_metadata = {
                "policy": policy, "parameters": parameters,
                "accepted_ai_extended_action": authority,
                "production_authority": authority,
                "broker_confirmed": True,
            }
            if policy in EXTENDED_STOP_POLICIES:
                candidate = _finite(parameters.get("stop_price"))
                if candidate is None or not _is_tighter_stop(
                    trade, current_price, active_stop, candidate
                ):
                    raise StaleDecisionError("shadow stop is no longer a valid tighter stop")
                active_stop = candidate
                event_type = (
                    "AI_MOVE_TO_BE" if policy == "MOVE_TO_BE" else "AI_TIGHTEN_STOP"
                )
            elif policy in EXTENDED_TAKE_POLICIES:
                candidate = _finite(parameters.get("take_price"))
                direction = _direction(trade)
                if direction == "long":
                    valid = bool(
                        candidate is not None and candidate > current_price
                        and ((policy == "REDUCE_TAKE" and candidate < active_take)
                             or (policy == "EXTEND_TAKE" and candidate > active_take))
                    )
                elif direction == "short":
                    valid = bool(
                        candidate is not None and candidate < current_price
                        and ((policy == "REDUCE_TAKE" and candidate > active_take)
                             or (policy == "EXTEND_TAKE" and candidate < active_take))
                    )
                else:
                    valid = False
                if not valid:
                    raise StaleDecisionError("shadow take is no longer valid")
                active_take = float(candidate)
                event_type = "AI_ADJUST_TAKE"
            elif policy == "SCALE_OUT_ON_SPIKE":
                trigger = _finite(parameters.get("trigger_price"))
                fraction = _finite(parameters.get("close_fraction"))
                direction = _direction(trade)
                valid = bool(
                    trigger is not None and fraction is not None and 0 < fraction <= 1
                    and ((direction == "long" and current_price < trigger <= active_take)
                         or (direction == "short" and active_take <= trigger < current_price))
                )
                if not valid:
                    raise StaleDecisionError("conditional scale-out trigger is no longer valid")
                event_type, final_status = "AI_SCALE_OUT_ARM", "armed"
            elif policy == "TIME_STOP":
                deadline = _finite(parameters.get("deadline_ts"))
                if deadline is None or deadline <= time.time():
                    raise StaleDecisionError("time-stop deadline has already expired")
                event_type, final_status = "AI_TIME_STOP_ARM", "armed"
            else:
                raise ValueError("unsupported extended shadow policy")

            self._event(
                trade=trade, event_type=event_type,
                source=("human_confirmed_ai_extended" if authority
                        else "human_confirmed_llm_shadow"), before=before, closed=0.0,
                after=before, review_id=row["review_id"], decision_id=action_id,
                execution_price=current_price, execution_r=execution_r,
                active_stop=active_stop, take_price=active_take,
                metadata=event_metadata,
            )
            self._conn.execute(
                "UPDATE llm_shadow_manual_actions SET status=?,acknowledged_ts=?,"
                "execution_price=?,execution_r=? WHERE action_id=?",
                (final_status, time.time(), current_price, _finite(execution_r), action_id),
            )
            self._observe_ack(row, final_status, execution_price_source=execution_price_source,
                              execution_price=current_price, execution_r=execution_r)
        return {
            "ok": True, "idempotent": False, "action_id": action_id,
            "execution_status": final_status,
            "position_state": self.state(trade),
        }

    def acknowledge(self, *, decision_id: str, trade: dict, executed: bool,
                    execution_price: float | None, execution_r: float | None,
                    execution_price_source: str = "unspecified") -> dict:
        self.ensure_trade(trade)
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM management_decisions WHERE decision_id=?",
                (decision_id,)).fetchone()
            if row is None:
                raise ValueError("management decision not found")
            row = dict(row)
            if int(row["trade_id"]) != int(trade["id"]):
                raise StaleDecisionError("decision belongs to another trade")
            if row["status"] == "executed":
                return {"ok": True, "idempotent": True,
                        "decision_id": decision_id,
                        "execution_status": "executed",
                        "position_state": self.state(trade)}
            if (not executed and row["status"] in {"pending_execution", "superseded"}
                    and row["policy"] in POLICY_EVENTS):
                self._conn.execute(
                    "UPDATE management_decisions "
                    "SET status='recommended_not_executed' WHERE decision_id=?",
                    (decision_id,))
                self._observe_ack(row, 'recommended_not_executed')
                return {"ok": True, "idempotent": False,
                        "decision_id": decision_id,
                        "execution_status": "recommended_not_executed",
                        "position_state": self.state(trade)}
            if row["status"] != "pending_execution":
                raise StaleDecisionError(f"decision is {row['status']}")
            latest = self._conn.execute(
                "SELECT decision_id FROM management_decisions WHERE trade_id=? AND status<>'publication_failed' "
                "ORDER BY created_ts DESC,rowid DESC LIMIT 1",
                (int(trade["id"]),)).fetchone()
            if latest is None or latest[0] != decision_id:
                raise StaleDecisionError("newer review superseded this decision")
            state = self.state(trade)
            if row["geometry_version"] != self._geometry_version(trade, state):
                self._conn.execute(
                    "UPDATE management_decisions SET status='superseded' "
                    "WHERE decision_id=?", (decision_id,))
                raise StaleDecisionError("trade geometry or position state changed")
            policy = str(row["policy"])
            event_type = POLICY_EVENTS.get(policy)
            if event_type is None:
                raise ValueError("HOLD does not require execution")
            before = float(state["remaining_position_fraction"])
            relative = float(row["close_fraction_current"])
            closed, after = before * relative, before * (1.0 - relative)
            self._event(
                trade=trade, event_type=event_type,
                source="human_confirmed_ai", before=before, closed=closed,
                after=after, review_id=row["review_id"],
                decision_id=decision_id, execution_price=execution_price,
                execution_r=execution_r,
                active_stop=float(state["active_stop_price"]),
                metadata={"policy": policy, "accepted_ai_recommendation": True,
                          "execution_price_source": execution_price_source,
                          "fraction_semantics":
                              "fraction_of_current_remaining_position"})
            self._conn.execute(
                "UPDATE management_decisions SET status='executed',executed_ts=?,"
                "execution_price=?,execution_r=? WHERE decision_id=?",
                (time.time(), _finite(execution_price), _finite(execution_r),
                 decision_id))
            self._observe_ack(row, 'executed', execution_price_source=execution_price_source,
                              execution_price=execution_price, execution_r=execution_r)
        return {"ok": True, "idempotent": False, "decision_id": decision_id,
                "execution_status": "executed",
                "position_state": self.state(trade)}

    def supersede_trade(self, trade_id: int, reason: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE management_decisions SET status='superseded' "
                "WHERE trade_id=? AND status='pending_execution'",
                (int(trade_id),))
            self._conn.execute(
                "UPDATE llm_shadow_manual_actions SET status='superseded' "
                "WHERE trade_id=? AND status='pending_execution'",
                (int(trade_id),))

    def terminal_exit(self, trade: dict, *, event_type: str = "MANUAL_EXIT",
                      execution_price: float | None = None,
                      execution_r: float | None = None,
                      execution_price_source: str = 'unspecified',
                      manual_total_r: float | None = None) -> dict:
        if event_type not in {"STOP_EXIT", "BE_EXIT", "TAKE_EXIT", "MANUAL_EXIT"}:
            raise ValueError("invalid terminal exit type")
        with self._lock, self._conn:
            state = self.state(trade)
            before = float(state['remaining_position_fraction'])
            if before <= 1e-12:
                return state
            self._event(
                trade=trade, event_type=event_type, source="real_user_trade",
                before=before, closed=before, after=0.0,
                execution_price=execution_price, execution_r=execution_r,
                active_stop=float(state["active_stop_price"]),
                metadata={'execution_price_source': execution_price_source})
            if manual_total_r is not None:
                self._conn.execute(
                    "UPDATE trades SET result_r=?,result_basis='manual_total_override',"
                    "result_status='USER_REPORTED' WHERE id=?",
                    (manual_total_r, int(trade['id'])),
                )
                self._conn.execute('UPDATE policy_shadow_reviews SET final_result_r=? WHERE trade_id=?',
                                   (manual_total_r, int(trade['id'])))
            self.supersede_trade(int(trade["id"]), "position_closed")
        return self.state(trade)

    def record_manual_fill(self, trade: dict, *, request_id: str,
                           close_fraction_current: float, execution_price: float,
                           execution_r: float, ladder: bool = False,
                           expected_state_version: int | None = None) -> dict:
        if not request_id or len(request_id) > 100:
            raise ValueError('идентификатор исполнения обязателен')
        fraction = _finite(close_fraction_current)
        if fraction is None or not 0 < fraction <= 1:
            raise ValueError('доля фиксации должна быть больше 0 и не больше 100% остатка')
        decision_id = 'manual-fill-' + request_id
        with self._lock, self._conn:
            previous = self._conn.execute(
                'SELECT trade_id FROM position_management_events WHERE decision_id=?',
                (decision_id,),
            ).fetchone()
            if previous:
                if previous['trade_id'] != trade['id']:
                    raise StaleDecisionError('fill belongs to another trade')
                return {'ok': True, 'idempotent': True, 'position_state': self.state(trade)}
            state = self.state(trade)
            before = state['remaining_position_fraction']
            if (before <= 0 or trade['status'] != 'open' or
                    (expected_state_version is not None and expected_state_version != state['state_version'])):
                raise StaleDecisionError('остаток изменился; обновите форму фиксации')
            self._event(trade=trade, event_type='LADDER_REDUCTION' if ladder else 'MANUAL_REDUCTION',
                        source='user_supplied_broker_fill', before=before,
                        closed=before * fraction, after=before * (1 - fraction),
                        decision_id=decision_id, execution_price=execution_price,
                        execution_r=execution_r, active_stop=state['active_stop_price'],
                        take_price=state['take'],
                        metadata={'execution_price_source': 'user_supplied_broker_fill',
                                  'fraction_semantics': 'fraction_of_current_remaining_position'})
        return {'ok': True, 'idempotent': False, 'position_state': self.state(trade)}

    def close(self) -> None:
        with self._lock:
            self._conn.close()
