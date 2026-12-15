"""Immutable decision records and realized-path counterfactual replay."""
from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import replace
from typing import Any, Iterable

from .execution_simulator import (
    SIMULATOR_VERSION,
    ExecutionSpec,
    replay_execution_path,
)


DECISION_SCHEMA_VERSION = "decision-snapshot-f2-v1"
REPLAY_VERSION = "counterfactual-replay-f1-exposure-v1"
POLICY_FRACTIONS = {
    "HOLD": 0.0, "CLOSE_10": 0.10, "CLOSE_25": 0.25,
    "CLOSE_50": 0.50, "EXIT": 1.0,
}


def _at(value: Any, *path: str, default=None):
    for key in path:
        if not isinstance(value, dict):
            return default
        value = value.get(key)
    return default if value is None else value


def _finite(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def validate_no_future_timestamps(snapshot: dict, captured_ts: float,
                                  tolerance_sec: float = 1.0) -> None:
    """Reject numeric source timestamps newer than the decision capture."""
    from .ai_provider_decision_packet import (INDEPENDENT_INPUT_MAX_BYTES, METRIC_TABLE_PACKET_VERSION,
                                               restore_decision_rows)
    from .option_metric_transport import is_encoded_option_state, unpack_option_state
    from .operational_edge_compaction import family_input_view
    has_metric_table = snapshot.get('decision_packet_version') == METRIC_TABLE_PACKET_VERSION
    snapshot = family_input_view(restore_decision_rows(snapshot))
    violations: list[str] = []

    def model_output_receipt(path: tuple[str, ...], timestamp: float) -> bool:
        # A provider answer arrives after the frozen market-input clock. This
        # one explicit model-output field is not a future market observation.
        # No source ts/received_ts elsewhere gains an exemption.
        if path != ("llm_shadow_decision", "provider_response_received_ts"):
            return False
        shadow = snapshot.get("llm_shadow_decision") or {}
        if not isinstance(shadow, dict):
            return False
        contract = shadow.get("input_contract") or {}
        if not isinstance(contract, dict):
            return False
        frozen_json = contract.get("frozen_input_json")
        response_json = shadow.get("provider_response_json")
        return bool(
            contract.get("version") in {"independent-llm-transport-v1", "independent-llm-transport-v2"}
            and contract.get("quant_selection_masked") is True
            and shadow.get("selection_masked") is True
            and _finite(shadow.get("input_captured_ts")) == captured_ts
            and _finite(contract.get("input_captured_ts")) == captured_ts
            and captured_ts <= timestamp <= time.time() + tolerance_sec
            and isinstance(frozen_json, str) and isinstance(response_json, str)
            and hashlib.sha256(frozen_json.encode("utf-8")).hexdigest()
                == contract.get("frozen_input_sha256")
            and hashlib.sha256(response_json.encode("utf-8")).hexdigest()
                == shadow.get("provider_response_sha256"))

    def planned_deadline(path: tuple[str, ...], policy: str | None) -> bool:
        # A frozen TIME_STOP order deadline is a future instruction, not a
        # future market observation. All source ts/asof timestamps stay guarded.
        if policy != "TIME_STOP":
            return False
        return (path == ("effective_management_decision", "parameters", "deadline_ts")
            or path == ("policy_manager", "management_decision", "parameters", "deadline_ts")
            or path == ("effective_management_decision", "quant_evaluation", "parameters", "deadline_ts")
            or path == ("policy_manager", "management_decision", "quant_evaluation", "parameters", "deadline_ts")
            or path == ("llm_shadow_decision", "working_action", "parameters", "deadline_ts")
            or path == ("llm_shadow_decision", "quant_evaluation", "parameters", "deadline_ts")
            or path == ("selected_management_action", "working_action", "parameters", "deadline_ts")
            or path == ("selected_management_action", "quant_evaluation", "parameters", "deadline_ts")
            or path == ("selected_management_action", "working_action", "quant_evaluation", "parameters", "deadline_ts")
            or (len(path) == 4 and path[0] == "active_management_candidates"
                and path[1].isdigit() and path[2:] == ("parameters", "deadline_ts"))
            or (path[:2] == ("policy_manager", "unified_edge_ensemble")
                and ((len(path) == 6 and path[2] == "candidates" and path[3].isdigit()
                      and path[4:] == ("parameters", "deadline_ts"))
                     or (len(path) == 7 and path[2] == "candidates" and path[3].isdigit()
                         and path[4:] == ("quant_evaluation", "parameters", "deadline_ts"))))
            or (len(path) == 5 and path[:2] == ("position_state", "armed_conditional_actions")
                and path[2].isdigit() and path[3:] == ("parameters", "deadline_ts")))

    def visit(value: Any, path: tuple[str, ...], policy: str | None = None) -> None:
        if is_encoded_option_state(value):
            value = unpack_option_state(value)
            if value.get('reason') == 'INVALID_OPTION_METRIC_TRANSPORT':
                raise ValueError('invalid frozen option metric transport')
        if isinstance(value, dict):
            policy = value.get("policy", policy)
            for key, child in value.items():
                child_path = (*path, str(key))
                metric_clock = (has_metric_table and len(path) == 2 and path[0] == 'decision_model_metrics'
                                and key in ('asof', 't0'))
                if key == "ts" or key.endswith("_ts") or key.endswith("_at") or metric_clock:
                    timestamp = _finite(child)
                    # Epoch-like values only. Durations and sample indices can
                    # also be named "ts" in third-party payloads.
                    if (timestamp is not None and timestamp > 1_000_000_000
                            and timestamp > captured_ts + tolerance_sec
                            and not planned_deadline(child_path, policy)
                            and not model_output_receipt(child_path, timestamp)):
                        violations.append(".".join(child_path))
                visit(child, child_path, policy)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, (*path, str(index)), policy)

    # The exact transport input is persisted as JSON text to avoid duplicating
    # audit views. Validate that embedded frozen document as market input too;
    # JSON strings must not become a hiding place for post-T0 source facts.
    shadow = snapshot.get("llm_shadow_decision") or {}
    contract = (shadow.get("input_contract") or {}) if isinstance(shadow, dict) else {}
    if isinstance(contract, dict) and contract.get("version") in {
            "independent-llm-transport-v1", "independent-llm-transport-v2"}:
        frozen_json = contract.get("frozen_input_json")
        if (not isinstance(frozen_json, str)
                or len(frozen_json.encode("utf-8")) > INDEPENDENT_INPUT_MAX_BYTES
                or hashlib.sha256(frozen_json.encode("utf-8")).hexdigest()
                    != contract.get("frozen_input_sha256")):
            raise ValueError("independent LLM frozen input integrity failure")
        try:
            frozen_input = json.loads(frozen_json)
        except (TypeError, ValueError) as exc:
            raise ValueError("independent LLM frozen input is not JSON") from exc
        if (not isinstance(frozen_input, dict)
                or _finite(frozen_input.get("captured_ts")) != captured_ts):
            raise ValueError("independent LLM frozen input capture mismatch")
        if contract['version'] == 'independent-llm-transport-v2':
            from .ai_provider_decision_packet import PACKET_VERSIONS, build_decision_packet
            packet_version = contract.get('decision_packet_version')
            full_json = contract.get('full_input_json')
            if (packet_version not in PACKET_VERSIONS
                    or frozen_input.get('decision_packet_version') != packet_version
                    or not isinstance(full_json, str) or len(full_json.encode('utf-8')) > 2_000_000
                    or hashlib.sha256(full_json.encode('utf-8')).hexdigest() != contract.get('full_input_sha256')):
                raise ValueError('independent LLM full audit integrity failure')
            try:
                full_input = json.loads(full_json)
            except (TypeError, ValueError) as exc:
                raise ValueError('independent LLM full audit is not JSON') from exc
            if not isinstance(full_input, dict) or _finite(full_input.get('captured_ts')) != captured_ts:
                raise ValueError('independent LLM full audit capture mismatch')
            validate_no_future_timestamps(full_input, captured_ts, tolerance_sec)
            expected, aliases = build_decision_packet(full_input, version=packet_version)
            expected_json = json.dumps(expected, ensure_ascii=False, sort_keys=True,
                                       separators=(',', ':'), allow_nan=False)
            if expected_json != frozen_json or aliases != contract.get('evidence_identity_aliases'):
                raise ValueError('independent LLM decision packet audit binding failure')
        elif frozen_input.get('decision_packet_version') is not None:
            raise ValueError('independent LLM packet requires full audit contract')
        validate_no_future_timestamps(frozen_input, captured_ts, tolerance_sec)
    visit(snapshot, ())
    if violations:
        raise ValueError(
            "decision snapshot contains post-capture timestamps: "
            + ", ".join(violations[:8]))


def observed_repriced_capture(snapshot: dict) -> tuple[float, float] | None:
    """Return the recorded live quote and R at the recorded review cutoff."""
    from .real_input_integrity import FLAGS
    from .unified_edge_ensemble import _manual_candidate_preflight, number

    refresh = _at(snapshot, 'market_refresh', default={})
    if (not isinstance(refresh, dict) or refresh.get('available') is not True
            or refresh.get('version') != 'cached-comparison-market-refresh-v1'):
        return None
    manager = snapshot.get('policy_manager')
    audit = _at(manager, 'input_audit', default={})
    rows = _at(audit, 'rows', default={})
    quote = _at(rows, 'instrument_price', default={})
    geometry = snapshot.get('trade_geometry')
    strategy = snapshot.get('strategy')
    decision = _at(manager, 'management_decision')
    if not all(isinstance(value, dict) for value in (manager, audit, rows, quote, geometry,
            strategy, decision, snapshot.get('position_state'))):
        return None
    authority = quote.get('production_authority')
    if authority is not None and authority is not True:
        return None
    for field in ('is_proxy', 'derived', *FLAGS):
        flag = quote.get(field)
        if flag is not None and flag is not False:
            return None
    if (not isinstance(quote.get('source'), str)
            or not isinstance(strategy.get('instrument') or snapshot.get('instrument'), str)):
        return None
    levels = [geometry.get(key) for key in ('entry', 'original_stop', 'current',
                                            'active_risk_barrier', 'final_take')]
    if any(type(value) not in (int, float) or number(value) is None for value in levels):
        return None
    # Check the configured native source even when the archived row has an
    # authority flag, as the live comparison does before it records the quote.
    native_quote = {key: value for key, value in quote.items() if key != 'production_authority'}
    native_audit = {**audit, 'rows': {**rows, 'instrument_price': native_quote}}
    if not _manual_candidate_preflight({**snapshot, 'policy_manager': {**manager, 'input_audit': native_audit}}):
        return None
    captured, clock, prior = (number(value) for value in (snapshot.get('captured_ts'),
        refresh.get('actual_provider_timestamp'), refresh.get('original_snapshot_ts')))
    if (captured is None or clock is None or prior is None or not 0 < prior <= captured
            or clock != number(quote.get('timestamp')) or not 0 < clock <= captured or captured-clock > 30):
        return None
    entry, stop, current, _, _ = levels
    if current != number(quote.get('value')):
        return None
    r = (current-entry) / (entry-stop)
    if (r != number(geometry.get('current_r')) or r != number(_at(manager, 'inputs', 'r0'))):
        return None
    return current, r


def canonical_snapshot(snapshot: dict) -> dict:
    captured = _finite(snapshot.get("captured_ts"))
    trade_id = snapshot.get("trade_id")
    if captured is None or trade_id is None:
        raise ValueError("decision snapshot requires captured_ts and trade_id")
    validate_no_future_timestamps(snapshot, captured)
    manager = snapshot.get("policy_manager") or {}
    decision = (snapshot.get("effective_management_decision")
                or manager.get("management_decision") or {})
    production = (
        _at(decision, "policy")
        or _at(manager, "recommendation", "policy")
        or "HOLD"
    )
    shadow = (
        _at(manager, "shadow_policy_contract", "new_candidate_policy")
        or _at(manager, "derived_scenario_ensemble", "candidate_policy")
    )
    payload = json.dumps(
        snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    review_prefix = f"review-{int(trade_id)}-{int(captured * 1_000_000)}-"
    review_id = snapshot.get("review_id") or review_prefix + digest[:10]
    if (not isinstance(review_id, str) or not review_id.startswith(review_prefix)
            or len(review_id) != len(review_prefix) + 10
            or any(char not in "0123456789abcdef" for char in review_id[-10:])):
        raise ValueError("decision snapshot review_id mismatch")
    if 'market_refresh' in snapshot:
        initial_price, initial_r = observed_repriced_capture(snapshot) or (None, None)
    else:
        initial_price = _finite(_at(snapshot, 'observation', 'exact_levels', 'current'))
        initial_r = _finite(_at(snapshot, 'observation', 'position', 'r'))
    return {
        "schema_version": DECISION_SCHEMA_VERSION,
        "review_id": review_id, "trade_id": int(trade_id),
        "captured_ts": captured, "snapshot_json": payload,
        "snapshot_sha256": digest,
        "production_policy": str(production),
        "shadow_candidate": str(shadow) if shadow else None,
        "policy_version": manager.get("version"),
        "simulator_version": (
            _at(manager, "scenario_geometry", "execution_contract", "simulator_version")
            or SIMULATOR_VERSION),
        "calibration_version": (
            _at(manager, "calibration_contract", "version") or "unpromoted-v1"),
        "scenario_version": (
            _at(manager, "derived_scenario_ensemble", "version") or "production-base"),
        "feature_contract_version": "phase-f-feature-contract-v1",
        "simulation_seed": _finite(_at(manager, "policies", "HOLD", "monte_carlo", "seed")),
        "initial_price": initial_price,
        "initial_r": initial_r,
    }


def _execution_spec(snapshot: dict) -> ExecutionSpec:
    manager = snapshot.get("policy_manager") or {}
    inputs = manager.get("inputs") or {}
    current = _finite(inputs.get("r0"))
    max_r = _finite(inputs.get("max_r"))
    take = _finite(inputs.get("T"))
    if current is None or max_r is None or take is None:
        raise ValueError("snapshot lacks authoritative execution inputs")
    return ExecutionSpec.from_values(
        current_r=current, max_r=max_r, take_r=take,
        rungs=inputs.get("rungs") or (),
        rung_fraction_original=float(inputs.get("rung_fraction") or 0.10),
        be_after_r=float(inputs.get("be_after") or 1.5),
    )


def _observed_capture_r(snapshot: dict, points: list[dict], current_r: float) -> float:
    """Use the measured capture point when r0 was serialized to four decimals."""
    if points and abs(float(points[0]['ts']) - float(snapshot['captured_ts'])) <= 1e-9:
        observed = _finite(points[0].get('r'))
        if observed is None or abs(observed - current_r) > 1e-4:
            raise ValueError('observed capture R differs from frozen inputs')
        return observed
    return current_r


def counterfactual_replay(snapshot: dict, path_points: Iterable[dict]) -> dict:
    """Replay all policies over one observed post-review R path."""
    spec = _execution_spec(snapshot)
    captured = float(snapshot["captured_ts"])
    points = sorted(
        ({"ts": float(row["ts"]), "r": float(row["r"]),
          "price": _finite(row.get("price"))}
         for row in path_points
         if _finite(row.get("ts")) is not None and _finite(row.get("r")) is not None
         and float(row["ts"]) >= captured - 1e-9),
        key=lambda row: row["ts"],
    )
    # Resolve actual duplicate writes before choosing the measured start. Never
    # insert a rounded synthetic point then let dedup replace it under a spec
    # that still expects the rounded value.
    points = list({row['ts']: row for row in points}.values())
    spec = replace(spec, current_r=_observed_capture_r(snapshot, points, spec.current_r))
    if not points or abs(points[0]["ts"] - captured) > 1e-9:
        points.insert(0, {"ts": captured, "r": spec.current_r,
                          "price": _finite(_at(snapshot, "observation", "exact_levels", "current"))})
    # Deduplicate identical timestamps deterministically, keeping the last write.
    points = list({row["ts"]: row for row in points}.values())
    points.sort(key=lambda row: row["ts"])
    baseline = replay_execution_path([row["r"] for row in points], spec)

    def event_timestamp(event: dict) -> float:
        step = int(event.get("step") or 0)
        if step <= 0 or len(points) == 1:
            return points[0]["ts"]
        step = min(step, len(points) - 1)
        left, right = points[step - 1]["ts"], points[step]["ts"]
        fraction = min(max(float(event.get("segment_fraction") or 0.0), 0.0), 1.0)
        return left + (right - left) * fraction

    timeline = [
        {**event, "ts": event_timestamp(event)} for event in baseline.events
    ]

    def risk_time(close_fraction: float) -> tuple[float, float]:
        if close_fraction >= 1.0 - 1e-12:
            return 0.0, 0.0
        exposure = initial_remaining * (1.0 - close_fraction)
        previous_ts = points[0]["ts"]
        integral_seconds = 0.0
        exit_ts = points[-1]["ts"]
        for event in timeline:
            ts = max(previous_ts, float(event["ts"]))
            integral_seconds += exposure * (ts - previous_ts)
            if event.get("type") == "rung":
                exposure = initial_remaining * (1.0 - close_fraction) * max(
                    0.0, float(event.get("remaining_after") or 0.0))
            elif event.get("type") in ("take", "stop", "breakeven", "horizon"):
                exposure = 0.0
                exit_ts = ts
                previous_ts = ts
                break
            previous_ts = ts
        return max(0.0, exit_ts - points[0]["ts"]) / 60.0, integral_seconds / 60.0

    manager = snapshot.get("policy_manager") or {}
    position = snapshot.get("position_state") or {}
    initial_remaining = max(0.0, min(1.0, float(
        position.get("remaining_position_fraction", 1.0))))
    already_realized = float(position.get("realized_r_weighted") or 0.0)
    costs = manager.get("execution_cost_model") or {}
    immediate = max(0.0, _finite(costs.get("immediate_full_close_r")) or 0.0)
    deferred = max(0.0, _finite(costs.get("deferred_full_close_r")) or 0.0)
    outcomes = {}
    for name, fraction in POLICY_FRACTIONS.items():
        if fraction >= 1.0:
            future_gross = spec.current_r
            future_net = spec.current_r - immediate
        else:
            future_gross = (fraction * spec.current_r
                            + (1.0 - fraction) * baseline.outcome_r)
            future_net = (fraction * (spec.current_r - immediate)
                          + (1.0 - fraction) * (baseline.outcome_r - deferred))
        gross = already_realized + initial_remaining * future_gross
        net = already_realized + initial_remaining * future_net
        outcomes[name] = {
            "initial_remaining_fraction": initial_remaining,
            "already_realized_r": round(already_realized, 6),
            "future_r_on_remaining": round(future_net, 6),
            "close_fraction": fraction,
            "gross_realized_r": round(gross, 6),
            "net_realized_r": round(net, 6),
            "execution_cost_r": round(gross - net, 6),
            "calendar_time_under_risk_minutes": round(risk_time(fraction)[0], 6),
            "exposure_weighted_risk_minutes": round(risk_time(fraction)[1], 6),
        }
    best = max(outcomes, key=lambda name: outcomes[name]["net_realized_r"])
    best_value = outcomes[best]["net_realized_r"]
    production = (
        _at(snapshot, "effective_management_decision", "policy")
        or _at(manager, "management_decision", "policy")
        or _at(manager, "recommendation", "policy") or "HOLD")
    shadow = (
        _at(manager, "shadow_policy_contract", "new_candidate_policy")
        or _at(manager, "derived_scenario_ensemble", "candidate_policy"))
    for row in outcomes.values():
        row["regret_r"] = round(best_value - row["net_realized_r"], 6)
    path_rs = [row["r"] for row in points]
    duration = max(0.0, points[-1]["ts"] - points[0]["ts"])
    return {
        "version": REPLAY_VERSION,
        "simulator_version": SIMULATOR_VERSION,
        "path_source": (
            "synthetic_demo_points" if snapshot.get("demo")
            else "observed_post_review_points"),
        "path_resolution_warning": (
            "barrier ordering between observations uses the published "
            "piecewise-linear barrier-fill/no-slippage contract"),
        "point_count": len(points), "start_ts": points[0]["ts"],
        "end_ts": points[-1]["ts"],
        "time_under_risk_minutes": round(duration / 60.0, 4),
        "mfe_r": round(max(path_rs) - spec.current_r, 6),
        "mae_r": round(min(path_rs) - spec.current_r, 6),
        "execution_path": {**baseline.as_dict(), "events": timeline},
        "execution_cost_contract": {
            "version": costs.get("version") or "unversioned",
            "immediate_full_close_r": immediate,
            "deferred_full_close_r": deferred,
            "rung_costs": "not_modelled",
            "price_impact": "assumed_zero",
        },
        "policies": outcomes, "best_realized_policy": best,
        "production_policy": production,
        "shadow_policy": shadow,
        "production_realized_r": outcomes.get(production, {}).get("net_realized_r"),
        "shadow_realized_r": outcomes.get(shadow, {}).get("net_realized_r"),
        "production_regret_r": outcomes.get(production, {}).get("regret_r"),
        "shadow_regret_r": outcomes.get(shadow, {}).get("regret_r"),
        "causal_claim": False,
    }
