"""One auditable, bounded ranking of already authorized management candidates.

Expert preferences are dimensionless. They never replace net economics, risk
admission, source authority, strategy events or manual execution confirmation.
A single shared comparison bank is priced once; ablations reuse frozen scores.
No provider call, training or network access occurs in this module.
"""
from __future__ import annotations

import hashlib
import json
import math
from copy import deepcopy
from .management_benefit import (
    benefit_assessment, quantitative_utility, QUANT_SCALE_R, HOLD_SCORE_MARGIN, TAIL_WEIGHT,
)

VERSION = "unified-edge-ensemble-v2"
BASE = {"HOLD": 0., "CLOSE_10": .1, "CLOSE_25": .25, "CLOSE_50": .5, "EXIT": 1.}
EXTENDED = ("MOVE_TO_BE", "TIGHTEN_STOP", "TRAIL_GAMMA_FLIP", "REDUCE_TAKE",
            "EXTEND_TAKE", "SCALE_OUT_ON_SPIKE", "TIME_STOP")
COMPONENTS = ("quantitative_base", "mathematical_edge", "active_edge",
              "historical_llm", "current_llm")
SCHEMES = {
    "balanced": dict(zip(COMPONENTS, (.40, .15, .15, .15, .15))),
    "llm20": dict(zip(COMPONENTS, (.40, .135, .135, .13, .20))),
    "quant100": dict(zip(COMPONENTS, (1., 0., 0., 0., 0.))),
}


def regime_label(snapshot):
    value = ((snapshot.get("policy_manager") or {}).get("market_regime")
             or snapshot.get("market_regime") or snapshot.get("regime"))
    if isinstance(value, dict):
        value = value.get("regime") or value.get("label")
    return value if isinstance(value, str) else None


def number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _unit(value, default=0.):
    value = number(value)
    return min(1., max(0., value if value is not None else default))


def _score(value):
    value = number(value)
    return min(1., max(-1., value)) if value is not None else None


def candidate_id(policy, parameters=None):
    if not parameters:
        return policy
    data = json.dumps(parameters, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return policy + ":" + hashlib.sha256(data.encode()).hexdigest()[:16]


def _lineage(value):
    aliases = {"option_chain": "option_distribution", "price_bars": "price_path"}
    value = str(value)
    if value.endswith(":option_distribution"):
        return "option_distribution"
    if value.endswith(":price_path"):
        return "price_path"
    return aliases.get(value, value)


def _manual_candidate_preflight(snapshot):
    """Admission to a manual comparison is separate from the legacy winner gate."""
    from .ai_report_semantics_guard import authoritative_current_price_available, execution_barrier_reached
    if not isinstance(snapshot, dict) or not authoritative_current_price_available(snapshot):
        return False
    from .real_input_integrity import simulated_evidence
    if simulated_evidence(snapshot, recursive=False):
        return False
    price = (((snapshot.get("policy_manager") or {}).get("input_audit") or {}).get("rows") or {}).get("instrument_price") or {}
    if price.get("production_authority") is not True:
        # Native feed audit rows predate the optional authority flag. Resolve
        # their exact configured source and provider clock; absence is not an
        # explicit rejection and must not veto the canonical price guard above.
        if price.get("production_authority") is not None:
            return False
        from .config import ALL_INSTRUMENTS
        code = (snapshot.get("strategy") or {}).get("instrument") or snapshot.get("instrument")
        configured = ALL_INSTRUMENTS.get(code)
        sources = set()
        if configured is not None:
            if configured.tradingview_symbol:
                sources.update({f"TradingView stream {configured.tradingview_symbol}",
                                f"TradingView snapshot {configured.tradingview_symbol}"})
            if configured.swissquote_pair:
                sources.add(f"Swissquote OTC {configured.swissquote_pair} bid/ask")
            if configured.binance_symbol:
                sources.update({f"Binance WS {configured.binance_symbol}",
                                f"Binance REST trade {configured.binance_symbol}"})
        # captured_ts is the final causal boundary after deterministic writes.
        # Quote freshness belongs to the original market observation, whose
        # geometry and common pricing stay frozen throughout the slow build.
        from .snapshot_clock import market_observation_cutoff
        cutoff = market_observation_cutoff(snapshot)
        stamp = number(price.get("timestamp"))
        quote_value = number(price.get("value"))
        current = number((snapshot.get("trade_geometry") or {}).get("current"))
        if (price.get("status") != "live" or price.get("source") not in sources
                or price.get("derived") is True or stamp is None or cutoff is None
                or not -5 <= cutoff - stamp <= 30
                or (quote_value is not None and quote_value != current)):
            return False
    state = snapshot.get("position_state") or {}
    remaining = number(state.get("remaining_position_fraction"))
    geometry = snapshot.get("trade_geometry") or {}
    coordinates = [number(geometry.get(key)) for key in (
        "entry", "original_stop", "active_risk_barrier", "final_take", "current")]
    if (remaining is None or not 0 < remaining <= 1
            or any(value is None or value <= 0 for value in coordinates)):
        return False
    entry, original, active, take, current = coordinates
    sign = 1. if original < entry else -1.
    if entry == original or sign * (take - active) <= 0:
        return False
    if execution_barrier_reached(snapshot) is not None:
        return False
    decision = (snapshot.get("policy_manager") or {}).get("management_decision") or {}
    # Native sequential decisions use automatic_broker_execution; newer
    # consumers use automatic_execution_allowed. Both declare manual-only
    # operation. Never let one False mask a conflicting or malformed flag.
    flags = [decision[key] for key in ("automatic_execution_allowed", "automatic_broker_execution")
             if key in decision]
    return bool(flags) and all(flag is False for flag in flags)


def _base_authorized(manager, policy, snapshot=None):
    if policy == "HOLD":
        return True, "HOLD_FEASIBLE"
    gate = manager.get("gate") or {}
    overlay = gate.get("degraded_authority_overlay") or {}
    summary = overlay.get("candidate_summary") or {}
    if isinstance(summary, list):
        summary = {r.get("policy"): r for r in summary if isinstance(r, dict)}
    if (summary.get(policy) or {}).get("qualified") is True:
        return True, "FROZEN_CANDIDATE_CONFIRMATION_PASS"
    chosen = gate.get("execution_policy") or gate.get("policy")
    if chosen == policy and (gate.get("working_action_confirmed") is True
                             or gate.get("automatic_execution_allowed") is True):
        return True, "FROZEN_SELECTED_CONFIRMATION_PASS"
    if _manual_candidate_preflight(snapshot):
        return True, "MANUAL_COMPARISON_PREFLIGHT_PASS"
    return False, "ACTION_CONFIRMATION_NOT_PASSED"


def collect_candidates(snapshot):
    manager = snapshot.get("policy_manager") or {}
    policies = manager.get("policies") or {}
    rule = manager.get("selection_rule") or {}
    floor = number((manager.get("risk_constraint") or {}).get("net_cvar_floor_r"))
    if floor is None:
        floor = number(rule.get("cvar_floor_r"))
    hold = policies.get("HOLD") or {}
    hold_e = number(hold.get("expected_final_r_net", hold.get("expected_final_r")))
    hold_c = number(hold.get("cvar10_r_net", hold.get("cvar10_r")))
    rows = []
    for policy in BASE:
        raw = policies.get(policy) or {}
        expected = number(raw.get("expected_final_r_net", raw.get("expected_final_r")))
        cvar = number(raw.get("cvar10_r_net", raw.get("cvar10_r")))
        authorized, reason = _base_authorized(manager, policy, snapshot)
        admission_authority = reason
        eligible = authorized
        if expected is None or cvar is None or hold_e is None or hold_c is None:
            eligible, reason = False, "NET_ECONOMICS_UNAVAILABLE"
        elif raw.get("outcomes_include_execution_costs") is not True:
            eligible, reason = False, "NET_COST_CONTRACT_UNAVAILABLE"
        elif floor is None:
            eligible, reason = False, "HARD_NET_CVAR_FLOOR_UNAVAILABLE"
        elif policy not in (rule.get("eligible") or []) or cvar < floor - 1e-8:
            eligible, reason = False, "HARD_CVAR_INFEASIBLE"
        rows.append({"candidate_id": policy, "policy": policy, "parameters": {},
                     "eligible": eligible, "reason": reason,
                     "admission_authority": admission_authority,
                     "expected_net_r": expected, "cvar10_net_r": cvar,
                     "delta_expected_r": expected - hold_e if expected is not None and hold_e is not None else None,
                     "delta_cvar_r": cvar - hold_c if cvar is not None and hold_c is not None else None,
                     "execution_cost_r": number(raw.get("execution_cost_r")),
                     "source": "authoritative_policy_paths"})
    seen = set(BASE)
    active_candidates = snapshot.get("active_management_candidates") or []
    malformed_collection = not isinstance(active_candidates, (list, tuple))
    if malformed_collection:
        active_candidates = []
    for index, raw in enumerate(active_candidates):
        if not isinstance(raw, dict):
            malformed_collection = True
            continue
        policy = raw.get("policy")
        if policy not in EXTENDED:
            continue
        invalid_reason = "INVALID_ACTION_PARAMETERS"
        try:
            parameters = raw.get("parameters", {})
            if not isinstance(parameters, dict):
                raise TypeError("action parameters must be an object")
            target_key = ("stop_price" if policy in (
                "MOVE_TO_BE", "TIGHTEN_STOP", "TRAIL_GAMMA_FLIP") else
                "take_price" if policy in ("REDUCE_TAKE", "EXTEND_TAKE") else
                "trigger_price" if policy == "SCALE_OUT_ON_SPIKE" else "deadline_ts")
            target = number(parameters.get(target_key))
            if target is None or target <= 0:
                raise ValueError("finite positive action target required")
            if policy == "SCALE_OUT_ON_SPIKE":
                fraction = number(parameters.get("close_fraction"))
                if fraction is None or not 0 < fraction < 1:
                    raise ValueError("partial close fraction required")
            if policy == "TIME_STOP":
                captured = number(snapshot.get("captured_ts"))
                if captured is None or target <= captured:
                    raise ValueError("future time stop required")
            identity = candidate_id(policy, parameters)
            invalid_reason = "INVALID_ACTION_EVALUATION"
            # The retained evaluator is part of the public audit and eventual
            # selected action. Do not publish nonfinite raw cost/metric values
            # even when a normalized top-level field would be null.
            json.dumps(raw, allow_nan=False)
            parameters = deepcopy(parameters)
        except (ValueError, TypeError):
            # A damaged parameterized action is not the parameter-free policy.
            # Keep a safe diagnostic row without leaking NaN/Inf into the audit
            # or letting this variant consume a valid variant's dedup identity.
            # A source guard deliberately omits parameters when no executable
            # anchor exists. Keep that original refusal rather than presenting
            # a normal unavailable anchor as a corrupted action. It remains
            # excluded, with no economics or execution authority.
            blocked_reason = raw.get('reason')
            source_blocked = (raw.get('status') == 'blocked'
                and isinstance(raw.get('parameters', {}), dict) and not raw.get('parameters', {})
                and isinstance(blocked_reason, str) and 0 < len(blocked_reason) <= 120
                and blocked_reason.replace('_', '').isalnum() and blocked_reason == blocked_reason.upper())
            diagnostic = 'unavailable' if source_blocked else 'invalid_parameters'
            rows.append({"candidate_id": f"{policy}:{diagnostic}:{index}",
                         "policy": policy, "parameters": {}, "eligible": False,
                         "reason": blocked_reason if source_blocked else invalid_reason,
                         "expected_net_r": None, "cvar10_net_r": None,
                         "delta_expected_r": None, "delta_cvar_r": None,
                         "execution_cost_r": None})
            continue
        if identity in seen:
            continue
        seen.add(identity)
        expected = number(raw.get("expected_variant_net_r"))
        cvar = number(raw.get("worst_seed_cvar10_net_r"))
        delta = number(raw.get("expected_delta_vs_hold_r"))
        eligible = raw.get("status") == "eligible"
        reason = raw.get("reason") or raw.get("status") or "UNAVAILABLE"
        if eligible and (expected is None or cvar is None or delta is None or floor is None):
            eligible, reason = False, "NET_ECONOMICS_UNAVAILABLE"
        if eligible and cvar < floor - 1e-8:
            eligible, reason = False, "HARD_CVAR_INFEASIBLE"
        # Until every evaluator shares the same scenario bank, use its paired
        # improvement against its own HOLD, anchored to the authoritative HOLD.
        # This is a model comparison, never a claim of realized profit.
        anchored = hold_e + delta if hold_e is not None and delta is not None else expected
        local_hold_c = number(raw.get("worst_seed_hold_cvar10_net_r"))
        cvar_delta = cvar - local_hold_c if cvar is not None and local_hold_c is not None else None
        rows.append({"candidate_id": identity, "policy": policy, "parameters": parameters,
                     "eligible": eligible, "reason": reason, "expected_net_r": anchored,
                     "cvar10_net_r": cvar, "delta_expected_r": delta, "delta_cvar_r": cvar_delta,
                     "execution_cost_r": number(raw.get("execution_cost_r")),
                     "quant_evaluation": deepcopy(raw), "source": raw.get("source") or "paired_extended_paths",
                     "independent_evaluation": {key: raw[key] for key in (
                         "status", "reason", "method", "expected_variant_net_r", "expected_hold_net_r",
                         "expected_delta_vs_hold_r", "paired_delta_ci95_lower_r",
                         "worst_seed_cvar10_net_r", "worst_seed_hold_cvar10_net_r",
                         "matched_seed_tail_gain_lower_r", "materiality_band_r", "hard_net_floor_r") if key in raw},
                     "paired_delta_ci95_lower_r": number(raw.get('paired_delta_ci95_lower_r')),
                     "matched_seed_tail_gain_lower_r": number(raw.get('matched_seed_tail_gain_lower_r')),
                     "economics_basis": "paired_delta_anchored_to_authoritative_hold",
                     "raw_expected_variant_net_r": expected})
    for policy in EXTENDED:
        if not any(row["policy"] == policy for row in rows):
            rows.append({"candidate_id": policy, "policy": policy, "parameters": {},
                         "eligible": False, "reason": ("INVALID_ACTION_CANDIDATE_COLLECTION"
                             if malformed_collection else "ACTION_PARAMETERS_OR_EVALUATION_UNAVAILABLE"),
                         "expected_net_r": None, "cvar10_net_r": None,
                         "delta_expected_r": None, "delta_cvar_r": None, "execution_cost_r": None})
    price = (((manager.get("input_audit") or {}).get("rows") or {}).get("instrument_price") or {})
    barrier = (snapshot.get("trade_geometry") or {}).get("active_risk_barrier_breached")
    invalid_price = bool(price) and (price.get("available") is not True
        or price.get("production_authority") is False
        or str(price.get("source") or "").startswith(("Bybit ", "yfinance ")))
    terminal = (snapshot.get("position_state") or {}).get("strategy_terminal_event")
    if barrier or invalid_price or terminal:
        reason = ("MANDATORY_STRATEGY_EVENT" if barrier or terminal else "AUTHORITATIVE_PRICE_UNAVAILABLE")
        for row in rows:
            if row["policy"] != "HOLD":
                if row.get('eligible') is False:
                    row['admission_reason'] = row.get('reason')
                row.update(eligible=False, reason=reason, operational_block_reason=reason)
    return rows


def _direction_scores(profile, candidates):
    direction = _score(profile.get("direction_score"))
    if direction is None:
        return {}
    allowed = profile.get("eligible_extended_roles")
    scores = {}
    for row in candidates:
        policy = row["policy"]
        if policy in BASE:
            if profile.get("base_policy_eligible") is not False:
                scores[row["candidate_id"]] = direction * (1. - 2. * BASE[policy])
        elif allowed is None or policy in allowed:
            scores[row["candidate_id"]] = direction if policy == "EXTEND_TAKE" else -direction
    return scores


def _llm_lineage(snapshot, llm, family_evidence=None):
    """LLM may cite observed families; it cannot invent independence labels."""
    manager = snapshot.get("policy_manager") or {}
    evidence = manager.get("evidence") or {}
    known = {"price_path", "option_distribution"}
    for key in ("adverse_confirmation_families", "supportive_confirmation_families"):
        known.update(_lineage(value) for value in evidence.get(key, []) if isinstance(value, str))
    for key in ("adverse_confirmations", "supportive_contradictions", "context_observations"):
        for row in evidence.get(key, []):
            if isinstance(row, dict) and row.get("family") and row.get("available") is True:
                known.add(_lineage(row["family"]))
    family_aliases = {"macro_events": ("macro", "event"), "cross_asset": ("intermarket",),
                      "live_tape": ("order_flow",)}
    expansion = {}
    for alias, families in family_aliases.items():
        expansion[alias] = {_lineage(origin) for family in families
            for row in [(family_evidence or {}).get(family) or {}]
            if row.get("available") is True for origin in row.get("evidence_family_ids", [])}
        known.update(expansion[alias])
    claimed = set()
    for value in llm.get("evidence_families", []):
        if isinstance(value, str):
            claimed.update(expansion.get(value) or {_lineage(value)})
    accepted = claimed.intersection(known)
    return sorted(accepted or {"price_path", "option_distribution"}), sorted(claimed - known)


def collect_components(snapshot, candidates, current_llm=None, excluded_working_family=None, *, family_evidence=None):
    from .real_input_integrity import simulated_evidence
    manager = snapshot.get("policy_manager") or {}
    captured = number(snapshot.get("captured_ts"))
    from .edge_family_adapters import build_edge_family_evidence
    evidence = family_evidence if family_evidence is not None else build_edge_family_evidence(snapshot)
    rows = [{"component_id": "quantitative_base", "available": True, "quality": 1.,
             "observed_ts": captured, "max_age_sec": 900., "scores": {},
             "source_ids": ["authoritative_execution_paths"],
             "evidence_family_ids": ["option_distribution", "price_path"],
             "model_version": manager.get("version"), "reason": "NET_ECONOMICS_VOICE"}]
    profiles = (("mathematical_edge", manager.get("mathematical_edge") or {}),
                ("active_edge", manager.get("active_edge_provisional_weight") or {}),
                ("historical_llm", manager.get("llm_edge_exploratory_weight") or {}))
    for identity, profile in profiles:
        if simulated_evidence(profile):
            profile = {'available': False, 'quality': 0., 'reason': 'SIMULATED_EXPERT_NOT_ADMISSIBLE'}
        families = profile.get("evidence_family_ids") or ["price_path"]
        observed = number(profile.get("latest_bar_end_ts", profile.get("observed_ts", captured)))
        quality = profile.get("quality_multiplier", profile.get("quality", 1.))
        rows.append({"component_id": identity, "available": profile.get("available") is True,
                     "quality": _unit(quality), "observed_ts": observed,
                     "max_age_sec": profile.get("max_age_sec", 900.),
                     "scores": _direction_scores(profile, candidates),
                     "source_ids": profile.get("source_ids") or [profile.get("model_sha256") or profile.get("contract_version") or identity],
                     "evidence_family_ids": families, "reason": profile.get("reason") or "MATCHED_WORKING_EDGE",
                     "instrument": profile.get("instrument"), "model_version": profile.get("model_sha256") or profile.get("contract_version"),
                     "supported_regimes": profile.get("supported_regimes"),
                     "regime_contract_version": profile.get("regime_contract_version"),
                     "score_semantics": "bounded_working_action_affinity_not_return"})
        if identity == "mathematical_edge":
            from .mathematical_action_preferences import mathematical_action_preferences
            path = mathematical_action_preferences(snapshot, candidates, profile)
            rows[-1]["path_target_applicability"] = path["applicability"]
            if profile.get("path_predictions") and not path.get("available") and not rows[-1]["available"]:
                rows[-1]["reason"] = path["reason"]
            if path.get("available"):
                target = rows[-1]
                legacy = target["scores"] if target["available"] else {}
                target["scores"] = {key: (legacy[key] + value) / 2 if key in legacy else value
                                    for key, value in path["scores"].items()} | {
                                    key: value for key, value in legacy.items() if key not in path["scores"]}
                target["quality"] = min(target["quality"], path["quality"]) if target["available"] else path["quality"]
                target["available"] = True
                target["reason"] = "MATCHED_PRICE_AND_PATH_ACTION_MODELS"
    llm = current_llm if isinstance(current_llm, dict) else {}
    if simulated_evidence(llm) or simulated_evidence(snapshot, recursive=False):
        llm = {'status': 'unavailable', 'reason': 'SIMULATED_EXPERT_NOT_ADMISSIBLE'}
    scores = {str(k): _score(v) for k, v in (llm.get("policy_scores") or {}).items()}
    scores = {k: v for k, v in scores.items() if v is not None}
    chosen_score = scores.get(llm.get('policy'))
    admissible_policies = {row['policy'] for row in candidates if row.get('eligible') is True}
    contradictory = (llm.get('policy') in admissible_policies and chosen_score is not None
        and any(value > chosen_score for policy, value in scores.items()
                if policy in admissible_policies))
    if contradictory:
        # Keep the provider's original output for audit. Neither a replacement
        # sparse choice nor its family interpretations may rescue this opinion.
        llm = {**llm, 'status': 'unavailable'}
    if not scores and llm.get("policy") in set(BASE) | set(EXTENDED):
        # A single explicit choice is a sparse opinion. Unscored actions are
        # absent, not synthetic votes against those actions.
        scores = {llm["policy"]: 1.}
    from .edge_family_working import working_family_preferences
    global_flat_scores = len(scores) > 1 and max(scores.values()) == min(scores.values())
    working = working_family_preferences(evidence.get('families'),
        {**llm, 'policy_scores': scores}, excluded_family=excluded_working_family)
    scores = working['scores']
    # Family interpretations share this one opinion's budget. They cannot
    # reverse a nonflat explicit choice after its global vector passed admission.
    final_chosen_score = scores.get(llm.get('policy'))
    contradictory = contradictory or (not global_flat_scores
        and llm.get('policy') in admissible_policies and final_chosen_score is not None
        and any(value > final_chosen_score for policy, value in scores.items()
                if policy in admissible_policies))
    if contradictory:
        llm = {**llm, 'status': 'unavailable'}
    # An explicitly flat vector contains no relative opinion. Preserve legacy
    # sparse choices and differentiated opinions, regardless of self-confidence.
    flat_scores = len(scores) > 1 and max(scores.values()) == min(scores.values())
    hold_only = admissible_policies == {"HOLD"}
    llm_available = llm.get("status") == "ok" and bool(scores) and not flat_scores and not hold_only
    action = llm.get("working_action") or {}
    llm_families, rejected_families = _llm_lineage(snapshot, llm, evidence.get("families"))
    if global_flat_scores and working['accepted_count']:
        # A flat global vector has no directional opinion or source to dedup.
        llm_families = []
    llm_families = sorted(set(llm_families) | {_lineage(value) for value in working['evidence_family_ids']})
    lineage_status = (manager.get("evidence") or {}).get("lineage_budget_status") or {}
    rows.append({"component_id": "current_llm", "available": llm_available,
                 "quality": 1. if llm_available else 0.,
                 "quality_basis": "STRUCTURED_PREFERENCE_ACCEPTANCE_NOT_CALIBRATED_ACCURACY",
                 "standalone_action_status": "NOT_ACTIONABLE" if contradictory else action.get("status"),
                 "standalone_action_reason": "CURRENT_LLM_POLICY_SCORE_CONTRADICTION" if contradictory else action.get("reason"),
                 "observed_ts": number(llm.get("captured_ts", captured)),
                 "max_age_sec": 900., "scores": scores,
                 "source_ids": ["current_snapshot_llm_interpretation", *working['source_ids']],
                 "evidence_family_ids": llm_families,
                 "unverified_claimed_family_ids": rejected_families,
                 "model_version": llm.get("model") or llm.get("contract_version"),
                 "reason": (("CURRENT_LLM_POLICY_SCORE_CONTRADICTION" if contradictory else
                             "STRUCTURED_LLM_PREFERENCE" if llm_available else
                             "HOLD_ONLY_ADMITTED_ACTION" if hold_only and llm.get("status") == "ok" else
                             "CURRENT_LLM_NO_RELATIVE_PREFERENCE" if flat_scores else "CURRENT_LLM_UNAVAILABLE")
                            + (";EVIDENCE_LINEAGE_EXCLUDED_BY_SNAPSHOT_BYTE_BUDGET"
                               if lineage_status.get("available") is False else "")),
                 "self_confidence_used_for_weight": False,
                 "working_family_attributions": working['attributions'],
                 "working_family_weights": working['attribution_weights'],
                 "working_family_count": working['accepted_count']})
    # Explicit model assessments can replace a legacy directional heuristic.
    # Family models consume an existing expert budget, never add new percentages.
    for spec in evidence.get("components") or []:
        if spec.get("component_id") not in COMPONENTS or spec.get("component_id") == "quantitative_base":
            continue
        target = next(row for row in rows if row["component_id"] == spec["component_id"])
        # Retain multiple model opinions inside their one component pool.
        target.setdefault("family_assessments", []).append(deepcopy(spec))
    for target in rows:
        admitted = [item for item in target.get("family_assessments", [])
                    if item.get("available") is True]
        if not admitted:
            continue
        opinions = ([target] if target.get("available") else []) + admitted
        buckets = {}
        for opinion in opinions:
            lineage = tuple(sorted(opinion.get("evidence_family_ids") or opinion.get("source_ids") or ["unknown_lineage"]))
            buckets.setdefault(lineage, []).append(opinion)
        keys = {str(key) for opinion in opinions for key in (opinion.get("scores") or {})}
        scores = {}
        for key in keys:
            samples = []
            for group in buckets.values():
                values = [_score((opinion.get("scores") or {}).get(key)) for opinion in group]
                values = [value for value in values if value is not None]
                if values:
                    samples.append(sum(values) / len(values))
            if samples:
                scores[key] = sum(samples) / len(samples)
        # Compute deadlines before mutating target: opinions may contain target
        # itself, whose original observation clock must not be overwritten first.
        expiries = [number(item.get('observed_ts'))+number(item.get('max_age_sec'))
                    for item in opinions if number(item.get('observed_ts')) is not None
                    and number(item.get('max_age_sec')) is not None]
        target["scores"] = scores
        target["available"] = bool(scores)
        target["reason"] = "VALIDATED_FAMILY_MODELS_WITHIN_EXISTING_COMPONENT_BUDGET"
        target["quality"] = min(_unit(item.get("quality"), 1.) for item in opinions)
        target["source_ids"] = sorted({str(source) for opinion in opinions for source in opinion.get("source_ids", [])})
        target["evidence_family_ids"] = sorted({str(family) for opinion in opinions for family in opinion.get("evidence_family_ids", [])})
        target["observed_ts"] = min((number(item.get("observed_ts")) for item in opinions
                                     if number(item.get("observed_ts")) is not None), default=None)
        target['max_age_sec'] = (min(expiries)-target['observed_ts']
                                 if expiries and target['observed_ts'] is not None else 900.)
    # A source-bound manual fallback never displaces a real trained opinion.
    mathematical = next(row for row in rows if row['component_id'] == 'mathematical_edge')
    if mathematical.get('available') is not True:
        from .research_working_context import research_working_component
        preliminary = research_working_component(snapshot)
        if preliminary is not None:
            mathematical.update(preliminary)
    overrides = manager.get("unified_component_assessments") or []
    for spec in overrides:
        if not isinstance(spec, dict):
            continue
        if spec.get("component_id") in COMPONENTS and spec.get("component_id") != "quantitative_base":
            index = COMPONENTS.index(spec["component_id"])
            if simulated_evidence(spec):
                rows[index].setdefault('rejected_assessments', []).append(
                    {'reason': 'SIMULATED_EXPERT_NOT_ADMISSIBLE'})
                continue
            rows[index] = {**rows[index], **deepcopy(spec)}
            if spec.get('component_id') == 'current_llm':
                for key in ('working_family_attributions', 'working_family_weights', 'working_family_count'):
                    rows[index].pop(key, None)
                for family in working['families'].values():
                    family.update(working_assessment_available=False, working_policy_scores={},
                                  working_assessment_reason='CURRENT_LLM_COMPONENT_OVERRIDDEN')
    return rows, working['families']


def _prepare_components(specs, snapshot, nominal, excluded=None):
    from .real_input_integrity import simulated_evidence
    simulated_snapshot = simulated_evidence(snapshot, recursive=False)
    captured = number(snapshot.get("captured_ts"))
    instrument = (snapshot.get("strategy") or {}).get("instrument") or snapshot.get("instrument")
    regime = regime_label(snapshot)
    rows = deepcopy(specs)
    for row in rows:
        identity = row["component_id"]
        row["evidence_family_ids"] = sorted({_lineage(value) for value in row.get("evidence_family_ids", [])})
        observed = number(row.get("observed_ts"))
        age = captured - observed if captured is not None and observed is not None else None
        maximum = number(row.get("max_age_sec"))
        freshness = max(0., 1. - age / maximum) if age is not None and maximum is not None and maximum > 0 and age >= 0 else 0.
        if identity == "quantitative_base" and captured is not None:
            freshness = 1.
        available = row.get("available") is True
        if simulated_snapshot and identity != 'quantitative_base':
            available, row['reason'] = False, 'SIMULATED_SNAPSHOT_NOT_ADMISSIBLE'
        if row.get("instrument") and row["instrument"] != instrument:
            available, row["reason"] = False, "INSTRUMENT_MISMATCH"
        supported = row.get("supported_regimes")
        classifier = snapshot.get("edge_regime") or {}
        if (supported and "ALL" not in supported and classifier.get("available") is True
                and row.get("regime_contract_version") != classifier.get("contract_version")):
            available, row["reason"] = False, "REGIME_CONTRACT_UNVERIFIED"
        if supported and "ALL" not in supported and (not regime or regime not in supported):
            available, row["reason"] = False, "REGIME_NOT_SUPPORTED"
        if freshness <= 0:
            available, row["reason"] = False, "STALE_OR_UNTIMED_EVIDENCE"
        row.update({"nominal_weight": nominal.get(identity, 0.), "available": available,
                    "availability": "AVAILABLE" if available else "UNAVAILABLE",
                    "age_sec": age, "freshness_multiplier": freshness,
                    "quality": _unit(row.get("quality"), 1.), "dependence_multiplier": 1.,
                    "excluded": identity == excluded})
    # Common lineage is counted once within additional opinion budgets. Quant
    # remains the fallback; its compulsory risk calculation is never discounted.
    live = [row for row in rows if row["available"] and not row["excluded"] and row["nominal_weight"] > 0]
    for row in live:
        if row["component_id"] == "quantitative_base":
            continue
        families = set(row.get("evidence_family_ids") or [])
        sources = set(row.get("source_ids") or [])
        peers = [p["component_id"] for p in live if p is not row and (
            families.intersection(p.get("evidence_family_ids") or [])
            or sources.intersection(p.get("source_ids") or []))]
        row["dependence_multiplier"] = 1. / (1. + len(peers))
        row["shared_with_components"] = peers
    for row in rows:
        row["effective_weight"] = (row["nominal_weight"] * row["quality"] * row["freshness_multiplier"]
                                   * row["dependence_multiplier"] if row["available"] and not row["excluded"] else 0.)
    # Missing budgets are shared proportionally by real admitted opinions.
    # Mandatory risk calculations run outside this preference budget.
    mass = sum(row["effective_weight"] for row in rows)
    for row in rows:
        row["admitted_weight_before_redistribution"] = row["effective_weight"]
        row["effective_weight"] = row["effective_weight"] / mass if mass > 0 else 0.
        row["budget_redistribution"] = "PROPORTIONAL_AVAILABLE_EXPERTS"
    return rows


def rank_candidates(candidates, specs, snapshot, nominal, excluded=None):
    rows = deepcopy(candidates)
    for row in rows:
        row.pop("dominated_by_candidate_ids", None)
        row.pop("ranking_reason", None)
    components = _prepare_components(specs, snapshot, nominal, excluded)
    feasible = [row for row in rows if row["eligible"]]
    hold = next((row for row in rows if row["policy"] == "HOLD"), {})
    values = [row["expected_net_r"] for row in feasible if row["expected_net_r"] is not None]
    scale = QUANT_SCALE_R
    band = number(((snapshot.get("policy_manager") or {}).get("selection_rule") or {}).get("indifference_band_r"))
    band = max(0., band if band is not None else .03)
    best_expected = max(values) if values else None
    best_reference = min((row for row in feasible if row['expected_net_r'] == best_expected),
                         key=lambda row: row['candidate_id'], default=None)
    # Common offsets are not expert preferences. Keep sparse opinions sparse;
    # only an explicitly provided HOLD score acts as the reference.
    references = {}
    for component in components:
        preferences = component.get('scores') or {}
        comparative = sum(_score(value) is not None for value in preferences.values()) > 1
        reference = _score(preferences.get(hold.get('candidate_id'), preferences.get('HOLD'))) if comparative else None
        deviations = [abs(score - reference) for value in preferences.values()
                      if (score := _score(value)) is not None] if reference is not None else []
        references[component['component_id']] = (reference, max(1., *deviations) if deviations else 1.)
    for row in rows:
        matched_tail = number(row.get('matched_seed_tail_gain_lower_r'))
        tail = (matched_tail if matched_tail is not None else
                None if row.get('economics_basis') == 'paired_delta_anchored_to_authoritative_hold'
                else row.get('delta_cvar_r'))
        utility = quantitative_utility(row.get('delta_expected_r'), tail, band)
        row['quant_utility'] = utility
        unclipped = utility['utility_delta_r'] / scale if utility['utility_delta_r'] is not None else None
        quant_score = _score(unclipped)
        utility.update(score_unclipped=unclipped,
                       score_clipped=abs(unclipped) > 1. if unclipped is not None else None)
        contributions = []
        for component in components:
            identity = component["component_id"]
            preferences = component.get("scores") or {}
            raw_score = quant_score if identity == "quantitative_base" else _score(preferences.get(row["candidate_id"], preferences.get(row["policy"])))
            reference, divisor = references[identity] if identity != 'quantitative_base' else (None, 1.)
            score = ((raw_score - reference) / divisor if reference is not None else raw_score) if raw_score is not None else None
            weight = component["effective_weight"]
            if score is None:
                weight = 0.
            contributions.append({"component_id": identity, "score": score, "raw_score": raw_score,
                                  "hold_reference_score": reference, "normalization_divisor": divisor, "effective_weight": weight,
                                  "contribution": weight * score if score is not None else 0.})
        # Sparse opinions abstain for this action; they are not synthetic zeros.
        mass = sum(item["effective_weight"] for item in contributions if item["score"] is not None)
        for item in contributions:
            item["effective_weight"] = item["effective_weight"] / mass if mass > 0 else 0.
            item["contribution"] = (item["score"] * item["effective_weight"]
                                    if item["score"] is not None else 0.)
        row["component_contributions"] = contributions
        row["score"] = round(sum(item["contribution"] for item in contributions), 8)
        row["score_scale_r"] = scale
        # Opinions cannot purchase an unlimited economic sacrifice. A qualified
        # risk overlay may pay a small explicit cost for a material tail gain.
        row["ranking_eligible"] = row["eligible"]
        benefit = benefit_assessment(row['policy'], row.get('delta_expected_r'), tail, band,
            expected_lower_r=row.get('paired_delta_ci95_lower_r'),
            tail_lower_r=row.get('matched_seed_tail_gain_lower_r'))
        row['benefit_assessment'] = benefit
        sacrifice = (best_expected - row['expected_net_r'] if best_expected is not None
                     and row.get('expected_net_r') is not None else None)
        if row["eligible"] and row["policy"] != "HOLD" and best_expected is not None:
            same_bank = (best_reference and row.get('bank_id')
                         and row.get('bank_id') == best_reference.get('bank_id')
                         and row.get('economics_basis') == best_reference.get('economics_basis')
                         == 'common_frozen_weighted_option_driver_paths')
            tail_difference = (row['cvar10_net_r'] - best_reference['cvar10_net_r']
                               if same_bank and row.get('cvar10_net_r') is not None
                               and best_reference.get('cvar10_net_r') is not None else None)
            row['expected_sacrifice_check'] = {
                'reference_candidate_id': best_reference['candidate_id'] if best_reference else None,
                'reference_expected_net_r': best_expected,
                'candidate_expected_net_r': row.get('expected_net_r'),
                'sacrifice_r': sacrifice, 'budget_r': band,
                'pass': sacrifice <= band + 1e-8 if sacrifice is not None else None,
                'reference_scope': 'BEST_ELIGIBLE_EXPECTED_BEFORE_RANKING_FILTER',
                'candidate_tail_gain_vs_reference_r': tail_difference,
                'economic_relation': ('EXPECTED_TAIL_TRADEOFF' if sacrifice is not None
                    and sacrifice > 1e-8 and tail_difference is not None and tail_difference > 1e-8
                    else 'REFERENCE_DOMINATES_OR_EQUALS' if tail_difference is not None
                    and tail_difference <= 0 else 'UNAVAILABLE'),
                'threshold_basis': 'CONFIGURED_POLICY_NOT_HISTORICAL_CALIBRATION',
            }
            if not benefit['allowed']:
                row["ranking_eligible"], row["ranking_reason"] = False, "NO_MATERIAL_NET_OR_BOUNDED_TAIL_BENEFIT"
            elif best_expected - row["expected_net_r"] > band + 1e-8:
                row["ranking_eligible"], row["ranking_reason"] = False, "EXPECTED_SACRIFICE_EXCEEDS_BUDGET"
        row["unconfirmed_tail_protection"] = (
            row["ranking_eligible"] and row["policy"] in BASE and row["policy"] != "HOLD"
            and hold.get("eligible") is True
            and row.get("admission_authority") == "MANUAL_COMPARISON_PREFLIGHT_PASS"
            and benefit["basis"] == "BOUNDED_TAIL_PROTECTION"
            and benefit["delta_expected_r"] < -1e-8
        )
    # Only same-path paired evidence can establish model Pareto dominance.
    # Missing evidence or an uncertain expected-return ordering keeps choices.
    from .unified_candidate_economics import PAIRED_PARETO_CONTRACT
    def supported_dominator(row,other):
        comparisons=row.get('pareto_comparisons') or {}
        if not isinstance(comparisons,dict):return False
        proof=comparisons.get(other['candidate_id']) or {}
        if not isinstance(proof,dict):return False
        lower=number(proof.get('expected_ci95_lower_r'))
        tail=number(proof.get('matched_seed_tail_gain_lower_r'))
        return (proof.get('contract_version')==PAIRED_PARETO_CONTRACT
            and proof.get('bank_id')==row['bank_id'] and proof.get('robust_dominance') is True
            and lower is not None and tail is not None and lower>=-1e-8 and tail>=-1e-8
            and (lower>1e-8 or tail>1e-8))
    comparable = [row for row in rows if row['ranking_eligible']
                  and row.get('economics_basis') == 'common_frozen_weighted_option_driver_paths'
                  and row.get('bank_id')]
    for row in comparable:
        dominators = [other['candidate_id'] for other in comparable
            if other['bank_id'] == row['bank_id']
            and other['expected_net_r'] >= row['expected_net_r']
            and other['cvar10_net_r'] >= row['cvar10_net_r']
            and (other['expected_net_r'] > row['expected_net_r'] + 1e-8
                 or other['cvar10_net_r'] > row['cvar10_net_r'] + 1e-8)
            and supported_dominator(row,other)]
        if dominators:
            row.update(ranking_eligible=False, ranking_reason='COMMON_BANK_PARETO_DOMINATED',
                       dominated_by_candidate_ids=sorted(dominators))
    allowed = [row for row in rows if row["ranking_eligible"]]
    # Preserve HOLD/smaller-base-intervention priority. Remaining exact score
    # ties use the existing declared policy order and identity, never the input
    # list order or an unbounded utility that would bypass the fixed score cap.
    policy_order = {policy: index for index, policy in enumerate((*BASE, *EXTENDED))}
    selected = min(allowed, key=lambda row: (-row['score'], row['policy'] != 'HOLD',
        BASE.get(row['policy'], .05), policy_order.get(row['policy'], len(policy_order)),
        row['candidate_id'])) if allowed else None
    hold = next((row for row in allowed if row['policy'] == 'HOLD'), None)
    margin_retained = False
    if hold and selected and selected['policy'] != 'HOLD' and selected['score'] <= hold['score'] + HOLD_SCORE_MARGIN + 1e-8:
        selected = hold
        margin_retained = True
    if selected:
        tied = [row for row in allowed if row['score'] == selected['score']]
        hold_only = selected['policy'] == 'HOLD' and not any(
            row.get('policy') != 'HOLD' and row.get('eligible') is True for row in rows)
        basis = ('HOLD_ONLY_ADMITTED_ACTION' if hold_only else
                 'HOLD_STABILITY_MARGIN' if margin_retained else
                 'WEIGHTED_SCORE' if len(tied) == 1 else
                 'HOLD_TIE_PRIORITY' if selected['policy'] == 'HOLD' else
                 'SMALLER_BASE_INTERVENTION' if len({BASE.get(row['policy'], .05) for row in tied}) > 1 else
                 'DECLARED_POLICY_ORDER_AND_CANDIDATE_ID')
        selected['selection_diagnostics'] = {'basis': basis,
            'weighted_score': None if hold_only else selected['score'],
            'equal_score_candidate_ids': sorted(row['candidate_id'] for row in tied),
            'hold_score_margin': HOLD_SCORE_MARGIN,
            'unclipped_utility_used_for_tie_break': False}
    return selected, rows, components


def _comparison(scheme, selected):
    return {"scheme": scheme, "selected_candidate_id": selected.get("candidate_id") if selected else None,
            "selected_policy": selected.get("policy") if selected else None,
            "expected_net_r": selected.get("expected_net_r") if selected else None,
            "cvar10_net_r": selected.get("cvar10_net_r") if selected else None,
            "execution_cost_r": selected.get("execution_cost_r") if selected else None,
            "delta_expected_r": selected.get("delta_expected_r") if selected else None,
            "intervention": bool(selected and selected["policy"] != "HOLD"),
            "evidence_type": "MODEL_SCENARIOS_NOT_HISTORICAL_PROFIT"}


def build_unified_ensemble(snapshot, current_llm=None, scheme="balanced", *, include_tail_confirmation_study=False):
    candidates = collect_candidates(snapshot)
    from .unified_candidate_economics import price_unified_candidates
    economics = price_unified_candidates(snapshot, candidates)
    if (not economics.get("available") and
            (snapshot.get("policy_manager") or {}).get("execution_cost_repricing_required") is True):
        economics = {**economics, "reason": "DECLARED_EXECUTION_COST_REPRICE_REQUIRED:" +
                     str(economics.get("reason"))}
    invalid_common = not economics.get("available") and (
        str(economics.get("reason") or "").startswith(("INVALID_", "FROZEN_", "DECLARED_", "BROKER_ROLLOVER_"))
        or economics.get("reason") == "EXECUTION_COST_MODEL_UNAVAILABLE")
    if invalid_common:
        for row in candidates:
            row.update(eligible=False, reason="INVALID_COMMON_ECONOMICS:" + str(economics.get("reason")))
    if not economics.get("available"):
        for row in candidates:
            if (row.get("eligible") and
                    row.get("admission_authority") == "MANUAL_COMPARISON_PREFLIGHT_PASS"):
                row.update(eligible=False, reason="MANUAL_COMPARISON_COMMON_ECONOMICS_REQUIRED:" +
                           str(economics.get("reason")))
    if economics.get("available"):
        for row in candidates:
            priced = (economics.get("candidates") or {}).get(row["candidate_id"]) or {}
            if priced.get("available") is not True:
                if row["eligible"]:
                    row.update(eligible=False, reason=priced.get("reason") or "COMMON_ECONOMICS_UNAVAILABLE")
                continue
            row["original_economics"] = {key: row.get(key) for key in (
                "expected_net_r", "cvar10_net_r", "delta_expected_r", "delta_cvar_r", "economics_basis")}
            row.update({key: value for key, value in priced.items() if key not in (
                "available", "reason", "original_candidate_eligible")})
            if row["eligible"] and priced.get("hard_risk_pass") is not True:
                row.update(eligible=False, reason="COMMON_SCENARIO_HARD_CVAR_INFEASIBLE")
            if row["eligible"] and row["policy"] != 'HOLD':
                band = number(((snapshot.get("policy_manager") or {}).get("selection_rule") or {}).get("indifference_band_r"))
                band = max(0., band if band is not None else .03)
                benefit = benefit_assessment(row['policy'], row.get('delta_expected_r'), row.get('delta_cvar_r'), band,
                    expected_lower_r=row.get('paired_delta_ci95_lower_r'),
                    tail_lower_r=row.get('matched_seed_tail_gain_lower_r'))
                if not benefit['allowed']:
                    row.update(eligible=False, reason="COMMON_SCENARIO_NO_ROBUST_MATERIAL_BENEFIT")
    from .edge_family_adapters import build_edge_family_evidence
    family_evidence = build_edge_family_evidence(snapshot)
    specs, families = collect_components(snapshot, candidates, current_llm, family_evidence=family_evidence)
    if economics.get("available"):
        bank = economics.get("bank") or {}
        for component in specs:
            if component.get("component_id") == "quantitative_base":
                component["source_ids"] = [
                    str(bank.get("source") or "common_frozen_scenario_comparison")
                    + ":" + str(bank.get("bank_id") or "unavailable_bank_id")]
                component["model_version"] = economics.get("version")
    from .expert_registry import resolve_expert_registry
    registered, schemes, registry = resolve_expert_registry(snapshot, SCHEMES, candidates)
    if scheme not in schemes:
        raise ValueError("unknown unified weight scheme")
    specs.extend(registered)
    component_ids = tuple(row["component_id"] for row in specs)
    selected, candidates, components = rank_candidates(candidates, specs, snapshot, schemes[scheme])
    counterfactuals = []
    for identity in component_ids:
        without, _, _ = rank_candidates(candidates, specs, snapshot, schemes[scheme], identity)
        counterfactuals.append({"excluded_component_id": identity, **_comparison("without_" + identity, without),
                               "risk_and_cost_evaluation_preserved": True})
    family_counterfactuals = []
    for family, row in families.items():
        if row.get('working_assessment_available') is not True:
            continue
        rebuilt_specs, _ = collect_components(snapshot, candidates, current_llm,
            excluded_working_family=family, family_evidence=family_evidence)
        rebuilt_llm = next(component for component in rebuilt_specs
                           if component['component_id'] == 'current_llm')
        # Only this interpretation changes; retain finalized bank identities,
        # overrides and registry components used in the original comparison.
        without_specs = [rebuilt_llm if component['component_id'] == 'current_llm' else component
                         for component in specs]
        without, _, _ = rank_candidates(candidates, without_specs, snapshot, schemes[scheme])
        family_counterfactuals.append({'excluded_family_id': family,
            **_comparison('without_working_' + family, without),
            'ablation_scope': 'CURRENT_LLM_FAMILY_INTERPRETATION_ONLY',
            'risk_and_cost_evaluation_preserved': True})
    _attach_working_family_contributions(candidates, components, families, selected)
    market_counterfactuals = []
    for candidate in candidates:
        candidate['model_family_contributions'] = []
    for family, row in families.items():
        if row.get('market_preference_available') is not True:
            continue
        reduced_evidence = {**family_evidence, 'components': [component for component in family_evidence['components']
            if not (component.get('prediction_measure') == 'OBSERVED_MARKET_DIRECTION_AND_MOVEMENT'
                    and family in component.get('family_ids', []))]}
        rebuilt, _ = collect_components(snapshot, candidates, current_llm, family_evidence=reduced_evidence)
        rebuilt_math = next(component for component in rebuilt if component['component_id'] == 'mathematical_edge')
        # Preserve finalized quantitative banks, registry and current LLM. Only
        # the trained market-family opinion is removed in this counterfactual.
        without_specs = [rebuilt_math if component['component_id'] == 'mathematical_edge' else component for component in specs]
        without, without_candidates, _ = rank_candidates(candidates, without_specs, snapshot, schemes[scheme])
        market_counterfactuals.append({'excluded_family_id': family, **_comparison('without_market_' + family, without),
            'ablation_scope': 'TRAINED_MARKET_RESPONSE_ONLY', 'risk_and_cost_evaluation_preserved': True})
        for candidate, control in zip(candidates, without_candidates):
            pool = next((part for part in candidate['component_contributions'] if part['component_id'] == 'mathematical_edge'), {})
            marginal = candidate['score'] - control['score']
            part = {'family_id': family, 'pool_effective_weight': pool.get('effective_weight'),
                'marginal_score_delta': marginal, 'attribution_semantics': 'EXACT_SCORE_CHANGE_ON_FAMILY_ABLATION_NOT_ADDITIVE_SHARE'}
            candidate['model_family_contributions'].append(part)
            if selected and candidate['candidate_id'] == selected['candidate_id']:
                row.update(model_pool_effective_weight=part['pool_effective_weight'], model_marginal_score_delta=marginal,
                           model_attribution_semantics=part['attribution_semantics'])
    comparisons = []
    for name, nominal in schemes.items():
        choice, _, _ = rank_candidates(candidates, specs, snapshot, nominal)
        comparisons.append(_comparison(name, choice))
    legacy = ((snapshot.get("policy_manager") or {}).get("management_decision") or {}).get("policy")
    legacy_row = next((row for row in candidates if row["policy"] == legacy), None)
    comparisons.append(_comparison("legacy_control", legacy_row))
    study = {}
    if include_tail_confirmation_study:
        study_candidates = [{**row, "eligible": False} if row["unconfirmed_tail_protection"] else row
                            for row in candidates]
        alternative, _, _ = rank_candidates(study_candidates, specs, snapshot, schemes[scheme])
        study["tail_confirmation_study"] = _comparison("require_confirmed_tail_protection", alternative)
    from .research_working_context import research_context_audit
    return {**study, "contract_version": VERSION, "available": selected is not None,
            "instrument": (snapshot.get("strategy") or {}).get("instrument") or snapshot.get("instrument"),
            "regime": regime_label(snapshot),
            "regime_context": {key: value for key, value in (snapshot.get("edge_regime") or {}).items()
                               if key in {"contract_version", "available", "reason", "quality", "price_regime",
                                          "threshold_status", "training_proof", "profit_proof"}},
            "scheme": scheme, "selected_candidate_id": selected.get("candidate_id") if selected else None,
            "expert_registry": registry, "component_order": list(component_ids),
            "nominal_weights": {identity: schemes[scheme].get(identity, 0.) for identity in component_ids},
            "selected_policy": selected.get("policy") if selected else None,
            "reason": ("HOLD_ONLY_ADMITTED_ACTION" if selected and
                       selected["selection_diagnostics"]["basis"] == "HOLD_ONLY_ADMITTED_ACTION"
                       else "WEIGHTED_AUTHORIZED_CANDIDATES" if selected else "NO_AUTHORIZED_CANDIDATE"),
            "selection_diagnostics": selected.get('selection_diagnostics') if selected else None,
            "candidates": candidates, "components": components, "edge_families": families,
            'research_working_context': deepcopy(research_context_audit(snapshot)) if 'research_working_context' in snapshot else {},
            'market_family_counterfactuals': market_counterfactuals,
            "counterfactuals": counterfactuals, "scheme_comparisons": comparisons,
            "family_counterfactuals": family_counterfactuals,
            "hard_risk_override": False, "automatic_execution_allowed": False,
            "score_semantics": "dimensionless_preferences_not_expected_return_or_probability",
            "decision_utility": {'contract_version': 'management-benefit-v1',
                'tail_weight': TAIL_WEIGHT, 'quant_scale_r': QUANT_SCALE_R,
                'positive_tail_credit_cap': 'indifference_band_r',
                'hold_score_margin': HOLD_SCORE_MARGIN,
                'expert_reference': 'explicit_HOLD_or_sparse_preference',
                'optimal_weights_proven': False},
            "economics_scope": ("one frozen option-driver comparison bank, piecewise-linear execution; "
                                "original source/risk/action gates remain mandatory"
                                if economics.get("available") else
                                "authoritative base and paired extended economics; common bank unavailable"),
            "shared_scenario_bank": economics.get("shared_scenario_bank") is True,
            "common_economics_reason": economics.get("reason"),
            "common_economics_invalid": invalid_common,
            "scenario_bank": economics.get("bank"),
            "authoritative_bank_reused": economics.get("authoritative_bank_reused") is True,
            "historical_profit_proven": False,
            "regime_weight_semantics": "validated_applicability_only; unknown regime uses stated priors"}


def _attach_working_family_contributions(candidates, components, families, selected):
    """Attribute the actual per-action LLM weight; absent opinions remain null."""
    current = next((row for row in components if row['component_id'] == 'current_llm'), {})
    attributions = current.get('working_family_attributions') or {}
    weights = current.get('working_family_weights') or {}
    for candidate in candidates:
        llm = next((row for row in candidate['component_contributions']
                    if row['component_id'] == 'current_llm'), {})
        applied = llm.get('effective_weight') or 0.
        key = candidate['policy']
        reference = llm.get('hold_reference_score')
        divisor = llm.get('normalization_divisor') or 1.
        hold = next((row for row in candidates if row['policy'] == 'HOLD'), {})
        hold_key = hold.get('policy', 'HOLD')
        candidate['working_family_contributions'] = []
        for family, row in families.items():
            score = (row.get('working_policy_scores') or {}).get(key)
            coefficient = (weights.get(key) or {}).get(family)
            contribution = (attributions.get(key) or {}).get(family)
            reference_part = (attributions.get(hold_key) or {}).get(family) if reference is not None else None
            relative = ((contribution or 0.) - (reference_part or 0.)) / divisor
            part = {'family_id': family, 'score': score,
                    'within_llm_weight': coefficient,
                    'effective_weight': applied * coefficient if coefficient is not None else 0.,
                    'hold_reference_contribution': reference_part,
                    'contribution': applied * relative if contribution is not None or reference_part is not None else None}
            candidate['working_family_contributions'].append(part)
            if selected and candidate['candidate_id'] == selected['candidate_id']:
                row.update(working_score=score, working_effective_weight=part['effective_weight'],
                           working_contribution=part['contribution'])
