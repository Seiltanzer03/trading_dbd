"""Materialize the expensive deterministic AI snapshot outside the HTTP path.

The Position Manager already tells the trader when a new review is useful:
new option chain, roughly +/-0.15R from the reviewed state, a strategy/risk
boundary, cancellation boundary, or a trade edit. Re-running the full 6,500-path
policy stack every few seconds would only burn the 2 GB VPS. This module therefore
keeps one full snapshot and rebuilds it only when one of those review events occurs.

The heavy policy/CVaR math is unchanged and remains authoritative. The HTTP route
only reads a same-trade, non-invalidated snapshot and then optionally asks the LLM
to explain it. While an event-triggered rebuild is in progress callers receive a
fast retryable 503 rather than sitting behind the reverse proxy until HTTP 504.
"""
from __future__ import annotations

import asyncio

import contextlib
import copy
import gc
import math
import threading
import time
from typing import Any, Callable

from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .canonical_market_context import (
    canonical_instrument_code,
    price_quote_available,
)


MATERIALIZER_VERSION = "ai-snapshot-materializer-v2-event-driven"
REVIEW_DELTA_R = 0.15
DEFAULT_WATCH_INTERVAL_SEC = 2.0
DEFAULT_STARTUP_DELAY_SEC = 8.0


class SnapshotNotReady(RuntimeError):
    def __init__(self, status: dict[str, Any]):
        super().__init__("AI_SNAPSHOT_WARMING")
        self.status = status


def _finite(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _trade_id(trade: Any) -> str | None:
    if not isinstance(trade, dict):
        return None
    value = trade.get("id")
    return str(value) if value not in (None, "") else None


def _price_from_r(trade: dict[str, Any], r_value: float | None) -> float | None:
    r_value = _finite(r_value)
    entry = _finite(trade.get("entry"))
    stop = _finite(trade.get("stop"))
    if r_value is None or entry is None or stop is None:
        return None
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    sign = 1.0 if str(trade.get("direction") or "long").lower() == "long" else -1.0
    return entry + sign * r_value * risk


def _r_from_price(trade: dict[str, Any], price: float | None) -> float | None:
    price = _finite(price)
    entry = _finite(trade.get("entry"))
    stop = _finite(trade.get("stop"))
    if price is None or entry is None or stop is None:
        return None
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    sign = 1.0 if str(trade.get("direction") or "long").lower() == "long" else -1.0
    return sign * (price - entry) / risk


def _crossed(left: float | None, right: float | None, boundary: float | None) -> bool:
    left, right, boundary = _finite(left), _finite(right), _finite(boundary)
    if left is None or right is None or boundary is None:
        return False
    return (left < boundary <= right) or (right <= boundary < left)


class AISnapshotMaterializer:
    def __init__(
        self,
        engine: Any,
        builder: Callable[[Any], dict[str, Any]],
        *,
        watch_interval_sec: float = DEFAULT_WATCH_INTERVAL_SEC,
        startup_delay_sec: float = DEFAULT_STARTUP_DELAY_SEC,
        review_delta_r: float = REVIEW_DELTA_R,
    ) -> None:
        self.engine = engine
        self.builder = builder
        self.watch_interval_sec = max(0.5, float(watch_interval_sec))
        self.startup_delay_sec = max(0.0, float(startup_delay_sec))
        self.review_delta_r = max(0.05, float(review_delta_r))
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._snapshot: dict[str, Any] | None = None
        self._snapshot_trade_id: str | None = None
        self._built_at: float | None = None
        self._build_started_at: float | None = None
        self._build_ms: float | None = None
        self._build_phase: str | None = None
        self._build_phase_started: float | None = None
        self._build_phase_ms: dict[str, float] = {}
        self._building = False
        self._last_error: str | None = None
        self._build_n = 0
        self._invalidated_reason: str | None = "INITIAL_BUILD"
        self._chain_marker: str | None = None
        self._baseline_r: float | None = None
        self._boundaries_r: tuple[float, ...] = ()
        self._baseline_quote_available: bool | None = None
        self._baseline_quote_authority: tuple | None = None
        self._baseline_publication: tuple | None = None
        self._changed_expert_sources: tuple[str, ...] = ()
        self._baseline_completed_bar: tuple | None = None
        self._baseline_instrument: str | None = None
        self._budget_degraded_build_n = 0
        self._strict_compaction_build_n = 0
        self._last_budget_status: dict[str, Any] = {}
        self._family_runtime_status: dict[str, Any] = {}

    def current_trade(self) -> dict[str, Any] | None:
        try:
            trade = self.engine.journal.active_trade()
            return dict(trade) if isinstance(trade, dict) else None
        except Exception:
            return None

    def current_trade_id(self) -> str | None:
        return _trade_id(self.current_trade())

    def _current_quote(self) -> tuple[str | None, bool | None, float | None]:
        canonical_tick = getattr(self.engine, "canonical_tick_payload", None)
        if not callable(canonical_tick):
            return None, None, None
        try:
            tick = canonical_tick(copy_payload=False)
        except Exception:  # canonical owner may still be warming during startup
            return None, None, None
        instrument = canonical_instrument_code(tick.get("instrument")) or None
        row = ((tick.get("feeds") or {}).get("price") or {})
        available = price_quote_available(row)
        return instrument, available, _finite(row.get("value")) if available else None

    @staticmethod
    def _quote_authority(row: Any) -> tuple | None:
        if not isinstance(row, dict) or not row.get('source'):
            return None
        return (str(row['source']), row.get('production_authority') is not False)

    def _current_quote_authority(self) -> tuple | None:
        canonical_tick = getattr(self.engine, 'canonical_tick_payload', None)
        if not callable(canonical_tick):
            return None
        try:
            tick = canonical_tick(copy_payload=False)
            return self._quote_authority((tick.get('feeds') or {}).get('price'))
        except Exception:
            return None

    def _indicative_price_only(self) -> bool:
        authority = self._current_quote_authority()
        return authority is not None and (
            authority[1] is False or authority[0].startswith(("Bybit ", "yfinance ")))

    def _current_price(self, trade: dict[str, Any] | None) -> float | None:
        if not trade:
            return None
        instrument, available, value = self._current_quote()
        if available is not None:
            trade_instrument = canonical_instrument_code(trade.get("instrument"))
            return value if instrument == trade_instrument and available else None
        try:
            value = self.engine._current_instrument_price(trade)
            value = _finite(value)
            if value is not None:
                return value
        except Exception:
            pass
        market = getattr(self.engine, "market", None)
        row = getattr(market, "price", None)
        return _finite(row.get("value")) if isinstance(row, dict) else None

    def _current_r(self, trade: dict[str, Any] | None) -> float | None:
        return _r_from_price(trade or {}, self._current_price(trade))

    def _current_chain_marker(self) -> str | None:
        """Return a cheap identity for the already-fetched option chain."""
        market = getattr(self.engine, "market", None)
        chain = getattr(market, "chain", None)
        if not isinstance(chain, dict):
            return None
        for key in ("asof", "as_of", "asof_ts", "ts", "fetched_at", "updated_at", "expiry"):
            value = chain.get(key)
            if value not in (None, ""):
                return f"{key}:{value}"
        source = chain.get("source")
        age = _finite(chain.get("age_sec"))
        if source not in (None, "") and age is not None:
            bucket = int(max(0.0, time.time() - age) // 60)
            return f"source:{source}|minute:{bucket}"
        return None

    @staticmethod
    def _snapshot_boundaries(snapshot: dict[str, Any], trade: dict[str, Any]) -> tuple[float, ...]:
        manager = snapshot.get("policy_manager") or {}
        recommendation = manager.get("recommendation") or {}
        cancellation = manager.get("cancellation_boundary") or {}
        switch = cancellation.get("hold_switch") if cancellation.get("available") else None
        clock = manager.get("first_touch_clock") or {}
        values = [
            recommendation.get("next_rung_r"),
            (switch or {}).get("r") if isinstance(switch, dict) else None,
            clock.get("risk_barrier_r"),
        ]
        take = _finite((snapshot.get("trade_geometry") or {}).get("final_take"))
        if take is None:
            take = _finite(trade.get("take"))
        if take is not None:
            values.append(_r_from_price(trade, take))
        output = []
        for value in values:
            number = _finite(value)
            if number is not None and all(abs(number - old) > 1e-9 for old in output):
                output.append(number)
        return tuple(sorted(output))

    def _annotate_review_trigger(
        self,
        snapshot: dict[str, Any],
        trade: dict[str, Any],
        *,
        completion_r: float | None = None,
    ) -> dict[str, Any]:
        geometry = snapshot.get("trade_geometry") or {}
        # A production build can take tens of seconds. Anchor the *next* rebuild
        # to the market state at completion, otherwise movement during the build
        # immediately invalidates the new snapshot and starts an endless rebuild
        # loop. The completed snapshot and its decision inputs remain unchanged.
        baseline_r = _finite(completion_r)
        if baseline_r is None:
            baseline_r = _finite(geometry.get("current_r"))
        if baseline_r is None:
            baseline_r = self._current_r(trade)
        lower_r = baseline_r - self.review_delta_r if baseline_r is not None else None
        upper_r = baseline_r + self.review_delta_r if baseline_r is not None else None
        lower_price = _price_from_r(trade, lower_r)
        upper_price = _price_from_r(trade, upper_r)
        boundaries = self._snapshot_boundaries(snapshot, trade)
        return {
            "contract_version": "ai-next-review-trigger-v1",
            "baseline_r": round(baseline_r, 6) if baseline_r is not None else None,
            "movement_delta_r": self.review_delta_r,
            "lower_r": round(lower_r, 6) if lower_r is not None else None,
            "upper_r": round(upper_r, 6) if upper_r is not None else None,
            "lower_price": round(lower_price, 6) if lower_price is not None else None,
            "upper_price": round(upper_price, 6) if upper_price is not None else None,
            "boundary_r": [round(x, 6) for x in boundaries],
            "also_on": [
                "NEW_OPTION_CHAIN", "STRATEGY_OR_RISK_BOUNDARY",
                "CANCELLATION_BOUNDARY", "TRADE_EDIT_OR_REPLACEMENT",
            ],
            "periodic_heavy_recompute": False,
        }

    def _event_reason(self) -> str | None:
        trade = self.current_trade()
        current_trade = _trade_id(trade)
        with self._lock:
            snapshot = self._snapshot
            snapshot_trade = self._snapshot_trade_id
            baseline_r = self._baseline_r
            boundaries = self._boundaries_r
            chain_marker = self._chain_marker
            baseline_quote_available = self._baseline_quote_available
            baseline_quote_authority = self._baseline_quote_authority
            baseline_publication = self._baseline_publication
            baseline_completed_bar = self._baseline_completed_bar
            baseline_instrument = self._baseline_instrument
            invalidated = self._invalidated_reason
        if invalidated:
            return invalidated
        if current_trade is None:
            return "NO_ACTIVE_TRADE" if snapshot is not None else None
        if snapshot is None:
            return "INITIAL_BUILD"
        if snapshot_trade != current_trade:
            return "TRADE_CHANGED"
        from .ai_frozen_expert_inputs import publication_marker
        if baseline_publication is not None:
            live_publication = publication_marker(self.engine)
            if live_publication != baseline_publication:
                before = {row[0]: row[1:] for row in baseline_publication}
                after = {row[0]: row[1:] for row in live_publication or ()}
                changed = tuple(sorted(name for name in before.keys() | after.keys()
                                       if before.get(name) != after.get(name)))
                with self._lock:
                    self._changed_expert_sources = changed
                return "EXPERT_PUBLICATION_CHANGED"
        from .ai_frozen_expert_inputs import completed_bar_marker, completed_bar_advanced
        live_completed_bar = completed_bar_marker(self.engine)
        if completed_bar_advanced(baseline_completed_bar,live_completed_bar):
            return "COMPLETED_MARKET_BAR_CHANGED"
        live_instrument, live_quote_available, _ = self._current_quote()
        if (
            baseline_instrument is not None
            and live_instrument is not None
            and live_instrument != baseline_instrument
        ):
            return "CANONICAL_MARKET_CONTEXT_CHANGED"
        if (
            baseline_quote_available is not None
            and live_quote_available is not None
            and live_quote_available != baseline_quote_available
        ):
            return "PRICE_AVAILABILITY_CHANGED"
        live_quote_authority = self._current_quote_authority()
        if (baseline_quote_authority is not None and live_quote_authority is not None
                and live_quote_authority != baseline_quote_authority):
            return 'PRICE_AUTHORITY_CHANGED'
        live_r = self._current_r(trade)
        if baseline_r is not None and live_r is not None:
            if abs(live_r - baseline_r) >= self.review_delta_r - 1e-9:
                return "PRICE_MOVED_0_15R"
            if any(_crossed(baseline_r, live_r, boundary) for boundary in boundaries):
                return "STRATEGY_OR_RISK_BOUNDARY_CROSSED"
        live_chain = self._current_chain_marker()
        if live_chain is not None and live_chain != chain_marker:
            return "NEW_OPTION_CHAIN"
        return None

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._run,
                name="ai-snapshot-materializer",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def request_refresh(self, reason: str = "EXPLICIT_REFRESH") -> None:
        with self._lock:
            self._invalidated_reason = str(reason)
        self._wake.set()

    def _run(self) -> None:
        if self.startup_delay_sec and self._stop.wait(self.startup_delay_sec):
            return
        while not self._stop.is_set():
            reason = self._event_reason()
            if reason and reason != "NO_ACTIVE_TRADE" and not self._indicative_price_only():
                self.request_refresh(reason)
                self._build_once()
            elif reason == "NO_ACTIVE_TRADE":
                with self._lock:
                    self._snapshot = None
                    self._snapshot_trade_id = None
                    self._baseline_r = None
                    self._boundaries_r = ()
                    self._chain_marker = None
                    self._baseline_quote_available = None
                    self._baseline_quote_authority = None
                    self._baseline_publication = None
                    self._baseline_completed_bar = None
                    self._baseline_instrument = None
                    self._invalidated_reason = None
            self._wake.wait(self.watch_interval_sec)
            self._wake.clear()

    @contextlib.contextmanager
    def _measure_build_phase(self, name: str):
        started = time.monotonic()
        with self._lock:
            self._build_phase = name
            self._build_phase_started = started
        try:
            yield
        finally:
            elapsed = round((time.monotonic() - started) * 1000, 1)
            with self._lock:
                self._build_phase_ms[name] = elapsed
                self._build_phase = None
                self._build_phase_started = None

    def _build_once(self) -> None:
        current_trade_row = self.current_trade()
        current_trade = _trade_id(current_trade_row)
        if current_trade is None:
            with self._lock:
                self._snapshot = None
                self._snapshot_trade_id = None
                self._built_at = time.time()
                self._build_ms = 0.0
                self._last_error = None
                self._baseline_r = None
                self._boundaries_r = ()
                self._chain_marker = None
                self._baseline_quote_available = None
                self._baseline_quote_authority = None
                self._baseline_publication = None
                self._baseline_completed_bar = None
                self._baseline_instrument = None
                self._invalidated_reason = None
                self._family_runtime_status = {}
            return
        started_wall = time.time()
        started_mono = time.monotonic()
        with self._lock:
            if self._building:
                return
            self._building = True
            self._build_started_at = started_wall
            self._build_phase_ms = {}
        try:
            from .ai_frozen_expert_inputs import freeze_expert_inputs, publication_marker, completed_bar_marker, merge_completed_bar_marker, capture_market_inputs
            # Start with the visible generation. The late source reader can
            # advance its entries using the identities it actually admitted.
            baseline_publication = publication_marker(self.engine)
            baseline_completed_bar = merge_completed_bar_marker(
                self._baseline_completed_bar,completed_bar_marker(self.engine))
            chain_marker = self._current_chain_marker()
            with self._measure_build_phase("capture_market_inputs"):
                market_inputs = capture_market_inputs(self.engine,lock_timeout_sec=.25)
            if getattr(market_inputs.market,'freeze_reason',None)=='MARKET_INPUT_FREEZE_BUSY':
                with self._lock:
                    self._invalidated_reason='MARKET_INPUT_FREEZE_BUSY'
                raise RuntimeError('MARKET_INPUT_FREEZE_BUSY')
            from .decision_metric_inputs import pinned_decision_context
            with self._measure_build_phase("deterministic_snapshot"):
                with pinned_decision_context(self.engine,getattr(market_inputs.market,'live_metric_context',None)):
                    snapshot = self.builder(self.engine)
            snapshot_trade = (
                str(snapshot.get("trade_id"))
                if isinstance(snapshot, dict) and snapshot.get("trade_id") is not None
                else None
            )
            if (
                not isinstance(snapshot, dict)
                or snapshot_trade != current_trade
                or not isinstance(snapshot.get("policy_manager"), dict)
            ):
                raise RuntimeError("BUILT_SNAPSHOT_TRADE_MISMATCH_OR_UNAVAILABLE")
            with self._measure_build_phase("freeze_expert_inputs"):
                source_publications = freeze_expert_inputs(
                    self.engine, snapshot, market_inputs=market_inputs)
                if baseline_publication is not None and source_publications:
                    baseline_publication = tuple(
                        (name, *source_publications.get(name, identity))
                        for name, *identity in baseline_publication
                    )
                from .edge_family_market import family_runtime_status
                family_status=family_runtime_status(snapshot)
            if (family_status.get('available_forecasts_at_capture')==0 and any(
                    row.get('trained_model_valid') is True
                    and row.get('target_provider')=='TradingView chart'
                    and str(row.get('reason') or '').startswith('REFERENCE_')
                    for row in (family_status.get('families') or {}).values())):
                # Freeze this gap until an input event changes. Repeating the
                # same calculation all weekend cannot produce a closed bar.
                snapshot['decision_input_blocker'] = 'CURRENT_REFERENCE_MODEL_INPUTS_PENDING'
            final_trade = self.current_trade() or current_trade_row or {}
            completion_instrument, completion_quote_available, _ = self._current_quote()
            completion_r = self._current_r(final_trade)
            trigger = self._annotate_review_trigger(
                snapshot, final_trade, completion_r=completion_r,
            )
            finished = time.time()
            build_ms = (time.monotonic() - started_mono) * 1000.0
            annotated = copy.deepcopy(snapshot)
            annotated["next_review_trigger"] = trigger
            annotated["materialization"] = {
                "version": MATERIALIZER_VERSION,
                "built_at": finished,
                "build_ms": round(build_ms, 1),
                "trade_id": snapshot_trade,
                "request_path_recomputed": False,
                "deterministic_snapshot": True,
                "event_driven": True,
                "periodic_heavy_recompute": False,
            }
            boundaries = self._snapshot_boundaries(snapshot, final_trade)
            baseline_r = _finite(trigger.get("baseline_r"))
            audit_price = (((snapshot.get("policy_manager") or {})
                            .get("input_audit") or {}).get("rows") or {}).get(
                                "instrument_price") or {}
            # Quote recovery during a slow build does not retroactively repair
            # the frozen input. Anchor authority to the snapshot, not completion.
            if 'available' in audit_price:
                baseline_quote_available = bool(audit_price.get("available") is True)
            else:
                baseline_quote_available = completion_quote_available
            baseline_quote_authority = self._quote_authority(audit_price)
            baseline_instrument = completion_instrument or canonical_instrument_code(
                ((snapshot.get("strategy") or {}).get("instrument")
                 or (final_trade or {}).get("instrument"))) or None
            snapshot_budget = snapshot.get("snapshot_budget") or {}
            budget_status = {
                "final_bytes": snapshot_budget.get("final_bytes"),
                "target_bytes": snapshot_budget.get("target_bytes"),
                "limit_bytes": snapshot_budget.get("limit_bytes"),
                "normal_compaction": bool(snapshot_budget.get("compacted")),
                "late_enrichment_compacted": bool(
                    snapshot_budget.get("late_enrichment_compacted")
                ),
                "degraded": bool(snapshot_budget.get("report_integrity_degraded")),
                "degrade_reason": snapshot_budget.get("degrade_reason"),
                "degrade_level": snapshot_budget.get("degrade_level"),
            }
            with self._lock:
                self._snapshot = annotated
                self._snapshot_trade_id = snapshot_trade
                self._built_at = finished
                self._build_ms = build_ms
                self._last_error = None
                self._build_n += 1
                self._family_runtime_status=family_status
                self._baseline_r = baseline_r
                self._boundaries_r = boundaries
                self._chain_marker = chain_marker
                self._baseline_quote_available = baseline_quote_available
                self._baseline_quote_authority = baseline_quote_authority
                self._baseline_publication = baseline_publication
                self._baseline_completed_bar = baseline_completed_bar
                self._baseline_instrument = baseline_instrument
                self._last_budget_status = budget_status
                if budget_status["degraded"]:
                    self._budget_degraded_build_n += 1
                if budget_status["degrade_level"] == "STRICT_AUTHORITATIVE":
                    self._strict_compaction_build_n += 1
                self._invalidated_reason = None
        except Exception as exc:
            with self._lock:
                self._last_error = f"{type(exc).__name__}:{str(exc)[:220]}"
                if self._invalidated_reason is None:
                    self._invalidated_reason = "BUILD_FAILED_RETRYING"
        finally:
            with self._lock:
                self._building = False
            gc.collect()

    def status(self) -> dict[str, Any]:
        now = time.time()
        trade = self.current_trade()
        current_trade = _trade_id(trade)
        live_r = self._current_r(trade)
        indicative = current_trade is not None and self._indicative_price_only()
        with self._lock:
            age = max(0.0, now - self._built_at) if self._built_at is not None else None
            ready = bool(
                self._snapshot is not None
                and self._snapshot_trade_id is not None
                and self._snapshot_trade_id == current_trade
                and self._invalidated_reason is None
            )
            from .management_contract import stale_option_decision_data
            data_block = stale_option_decision_data(self._snapshot or {}, now=now)
            blocker = ('AUTHORITATIVE_PRICE_UNAVAILABLE' if indicative else
                       (data_block or {}).get('reason') or (self._snapshot or {}).get('decision_input_blocker'))
            return {
                "version": MATERIALIZER_VERSION,
                "ready": ready,
                "decision_ready": ready and blocker is None,
                "decision_input_blocker": blocker,
                "building": self._building,
                "current_trade_id": current_trade,
                "current_instrument": canonical_instrument_code((trade or {}).get('instrument')),
                "snapshot_trade_id": self._snapshot_trade_id,
                "age_sec": round(age, 3) if age is not None else None,
                "watch_interval_sec": self.watch_interval_sec,
                "review_delta_r": self.review_delta_r,
                "baseline_r": round(self._baseline_r, 6) if self._baseline_r is not None else None,
                "live_r": round(live_r, 6) if live_r is not None else None,
                "canonical_quote_available": self._baseline_quote_available,
                "boundary_r": [round(x, 6) for x in self._boundaries_r],
                "invalidated_reason": self._invalidated_reason,
                "changed_expert_sources": (
                    list(self._changed_expert_sources)
                    if self._invalidated_reason == "EXPERT_PUBLICATION_CHANGED" else []
                ),
                "build_ms": round(self._build_ms, 1) if self._build_ms is not None else None,
                "build_phase": self._build_phase,
                "build_phase_elapsed_ms": (
                    round((time.monotonic() - self._build_phase_started) * 1000, 1)
                    if self._build_phase_started is not None else None
                ),
                "build_phase_ms": dict(self._build_phase_ms),
                "build_started_at": self._build_started_at,
                "build_n": self._build_n,
                "snapshot_budget": {
                    **self._last_budget_status,
                    "degraded_build_n": self._budget_degraded_build_n,
                    "strict_compaction_build_n": self._strict_compaction_build_n,
                },
                "last_error": self._last_error,
                "family_market_forecasts": copy.deepcopy(self._family_runtime_status),
                "request_path_heavy_build": False,
                "periodic_heavy_recompute": False,
            }

    def cached_build_snapshot(self, engine: Any) -> dict[str, Any]:
        """Drop-in cache-only replacement for app.build_snapshot."""
        if engine is not self.engine:
            raise SnapshotNotReady({**self.status(), "reason": "ENGINE_MISMATCH"})
        reason = self._event_reason()
        if reason:
            if reason != "NO_ACTIVE_TRADE":
                self.request_refresh(reason)
            raise SnapshotNotReady({**self.status(), "reason": reason})
        with self._lock:
            if self._snapshot is not None:
                return copy.deepcopy(self._snapshot)
        self.request_refresh("INITIAL_BUILD")
        raise SnapshotNotReady({**self.status(), "reason": "SNAPSHOT_WARMING"})


def _engine_from_ai_route(app: Any) -> Any:
    for route in getattr(app, "routes", []):
        if getattr(route, "path", None) != "/api/ai/verdict":
            continue
        endpoint = getattr(route, "endpoint", None)
        freevars = getattr(getattr(endpoint, "__code__", None), "co_freevars", ())
        closure = getattr(endpoint, "__closure__", None) or ()
        values = {name: cell.cell_contents for name, cell in zip(freevars, closure)}
        engine = values.get("engine")
        if engine is not None:
            return engine
    raise RuntimeError("AI_VERDICT_ENGINE_NOT_FOUND")


def _warming_response(status: dict[str, Any]) -> JSONResponse:
    reason = status.get("reason") or status.get("invalidated_reason") or "SNAPSHOT_WARMING"
    return JSONResponse(
        {
            "error": {
                "code": "ai_snapshot_warming",
                "message": "Детерминированный пересчёт сделки выполняется по достигнутому уровню; результат будет запрошен повторно автоматически.",
                "retriable": True,
            },
            "retry_after_sec": 2,
            "snapshot": {**status, "reason": reason},
        },
        status_code=503,
        headers={"Retry-After": "2"},
    )


def _defer_materializer_start(app: Any, materializer: AISnapshotMaterializer) -> None:
    """Start heavy snapshot work only at the bounded HTTP startup boundary."""
    original_lifespan = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def materializer_lifespan(inner_app):
        async with original_lifespan(inner_app):
            materializer.start()
            yield

    app.router.lifespan_context = materializer_lifespan


def install_ai_snapshot_materializer(app: Any) -> AISnapshotMaterializer:
    """Install one production materializer without changing deterministic math."""
    existing = getattr(app.state, "ai_snapshot_materializer", None)
    if existing is not None:
        return existing
    from . import app as app_module

    engine = _engine_from_ai_route(app)
    original_builder = app_module.build_snapshot
    materializer = AISnapshotMaterializer(engine, original_builder)
    app.state.ai_snapshot_materializer = materializer
    app_module.build_snapshot = materializer.cached_build_snapshot

    def preflight(request_id):
        # While the ledger is waiting for its owner, HTTP can still serve the
        # terminal. Keep pending execution ahead of snapshot readiness.
        trade = materializer.current_trade()
        position = getattr(engine, 'position', None)
        unresolved = (position.execution_reconciliation(trade)
                      if trade is not None and position is not None else None)
        if unresolved:
            from .ai_context_review import reconciliation_review
            return reconciliation_review(engine, trade, unresolved, request_id)
        if trade is not None and materializer._indicative_price_only():
            return None
        reason = materializer._event_reason()
        if reason:
            if reason != "NO_ACTIVE_TRADE":
                materializer.request_refresh(reason)
                if getattr(app.state, "ai_review_jobs", None) is not None:
                    return None
            return _warming_response({**materializer.status(), "reason": reason})
        return None

    @app.middleware("http")
    async def _ai_materializer_gate(request, call_next):
        if request.url.path == "/api/ai/verdict" and request.method.upper() == "POST":
            from .ai_request_trace import AIRequestTrace
            inherited = getattr(request.state, 'ai_request_trace', None)
            trace = inherited or AIRequestTrace()
            request.state.ai_request_trace = trace
            try:
                with trace.span('preflight'):
                    response = await run_in_threadpool(preflight, trace.request_id)
                if response is None:
                    response = await call_next(request)
                    # Preserve the race backstop and log the actual converted status.
                    if response.status_code == 500:
                        status = materializer.status()
                        if not status.get("ready") and (
                            status.get("building") or status.get("invalidated_reason")
                        ):
                            response = _warming_response(status)
            except BaseException as exc:
                trace.error('internal_error', exc)
                if inherited is None:
                    trace.finish(499 if isinstance(exc, asyncio.CancelledError) else 500)
                raise
            if inherited is None:
                trace.finish(response.status_code)
            return response
        return await call_next(request)

    @app.get("/api/ai/snapshot/status")
    def ai_snapshot_status():
        return materializer.status()

    _defer_materializer_start(app, materializer)
    return materializer
