from copy import deepcopy
import json

import pytest

from seiltanzer.unified_edge_ensemble import build_unified_ensemble, candidate_id, SCHEMES, EXTENDED


def snapshot():
    policies = {}
    for policy, expected in (("HOLD", .10), ("CLOSE_10", .15), ("CLOSE_25", .16),
                             ("CLOSE_50", .12), ("EXIT", -.50)):
        policies[policy] = {"expected_final_r": expected, "cvar10_r": -.20,
                            "outcomes_include_execution_costs": True, "execution_cost_r": .005}
    policies["EXIT"]["cvar10_r"] = -.50
    return {"captured_ts": 1790870000., "strategy": {"instrument": "NAS100"},
            "policy_manager": {"policies": policies,
                "risk_constraint": {"net_cvar_floor_r": -.40},
                "selection_rule": {"eligible": ["HOLD", "CLOSE_10", "CLOSE_25", "CLOSE_50"],
                                   "indifference_band_r": .03},
                "gate": {"degraded_authority_overlay": {"candidate_summary": {
                    "CLOSE_10": {"qualified": True}, "CLOSE_25": {"qualified": True}}}},
                "evidence": {"context_observations": [{"family": "independent_macro_text", "available": True},
                                                        {"family": "same_news", "available": True}]},
                "management_decision": {"policy": "CLOSE_25"}}}


def llm(**extra):
    return {"status": "ok", "policy": "CLOSE_10", "confidence": 0.,
            "policy_scores": {"HOLD": 0., "CLOSE_10": 1., "CLOSE_25": -1.},
            "evidence_families": ["independent_macro_text"], **extra}


def test_current_llm_changes_authorized_ranking_without_confidence_weights():
    frozen = snapshot()
    control = deepcopy(frozen)
    audit = build_unified_ensemble(frozen, llm())
    assert audit["selected_policy"] == "CLOSE_10"
    assert next(c for c in audit["counterfactuals"] if c["excluded_component_id"] == "current_llm")["selected_policy"] == "CLOSE_25"
    current = next(c for c in audit["components"] if c["component_id"] == "current_llm")
    assert current["nominal_weight"] == pytest.approx(.15)
    assert current["effective_weight"] == pytest.approx(.15 / (.4 + .15))
    assert current["self_confidence_used_for_weight"] is False
    assert frozen == control
    assert len(audit["candidates"]) == 12
    assert len(audit["counterfactuals"]) == 5
    assert len(audit["scheme_comparisons"]) == 4
    json.dumps(audit, allow_nan=False)


def test_only_hold_admitted_has_no_relative_llm_vote():
    frozen = snapshot()
    frozen["policy_manager"]["selection_rule"]["eligible"] = ["HOLD"]
    audit = build_unified_ensemble(frozen, llm(policy="HOLD", policy_scores={
        "HOLD": 1., "CLOSE_10": -1., "CLOSE_25": -1.}))
    current = next(c for c in audit["components"] if c["component_id"] == "current_llm")
    assert audit["selected_policy"] == "HOLD"
    assert audit["reason"] == "HOLD_ONLY_ADMITTED_ACTION"
    assert audit["selection_diagnostics"]["basis"] == audit["reason"]
    assert audit["selection_diagnostics"]["weighted_score"] is None
    assert current["effective_weight"] == 0


@pytest.mark.parametrize("value", [0., .7, -1.])
def test_flat_llm_scores_do_not_consume_ranking_budget(value):
    audit = build_unified_ensemble(snapshot(), llm(policy="HOLD", policy_scores={
        "HOLD": value, "CLOSE_10": value, "CLOSE_25": value}))
    current = next(c for c in audit["components"] if c["component_id"] == "current_llm")
    assert current["effective_weight"] == 0.
    assert current["quality"] == 0.
    assert current["reason"] == "CURRENT_LLM_NO_RELATIVE_PREFERENCE"
    assert audit["selected_policy"] == "CLOSE_25"


def test_current_llm_quality_describes_contract_acceptance_not_success_probability():
    audit = build_unified_ensemble(snapshot(), llm(working_action={
        "status": "NOT_ACTIONABLE", "reason": "LLM_CONFIDENCE_BELOW_MANUAL_ACTION_THRESHOLD"}))
    current = next(c for c in audit["components"] if c["component_id"] == "current_llm")
    assert current["quality_basis"] == "STRUCTURED_PREFERENCE_ACCEPTANCE_NOT_CALIBRATED_ACCURACY"
    assert current["standalone_action_status"] == "NOT_ACTIONABLE"
    assert current["standalone_action_reason"] == "LLM_CONFIDENCE_BELOW_MANUAL_ACTION_THRESHOLD"


def test_sparse_llm_choice_remains_a_valid_preference_without_scores():
    opinion = llm(policy="HOLD")
    del opinion["policy_scores"]
    current = next(c for c in build_unified_ensemble(snapshot(), opinion)["components"]
                   if c["component_id"] == "current_llm")
    assert current["available"] is True
    assert current["scores"] == {"HOLD": 1.}
    assert current["effective_weight"] > 0.


def test_unavailable_returns_budget_to_quant_and_keeps_absence_null():
    audit = build_unified_ensemble(snapshot())
    assert audit["selected_policy"] == "CLOSE_25"
    quant = next(c for c in audit["components"] if c["component_id"] == "quantitative_base")
    assert quant["effective_weight"] == 1.
    row = next(c for c in audit["candidates"] if c["policy"] == "CLOSE_25")
    assert next(c for c in row["component_contributions"] if c["component_id"] == "current_llm")["score"] is None


@pytest.mark.parametrize("reason", ["hard_risk", "confirmation", "price", "stop", "cost"])
def test_all_expert_votes_cannot_resurrect_blocked_action(reason):
    frozen = snapshot()
    if reason == "hard_risk":
        frozen["policy_manager"]["policies"]["CLOSE_10"]["cvar10_r"] = -.5
    elif reason == "confirmation":
        frozen["policy_manager"]["gate"]["degraded_authority_overlay"]["candidate_summary"]["CLOSE_10"]["qualified"] = False
    elif reason == "price":
        frozen["policy_manager"]["input_audit"] = {"rows": {"instrument_price": {
            "available": True, "production_authority": False, "source": "Bybit reference"}}}
    elif reason == "stop":
        frozen["trade_geometry"] = {"active_risk_barrier_breached": True}
    elif reason == "cost":
        frozen["policy_manager"]["policies"]["CLOSE_10"]["outcomes_include_execution_costs"] = False
    audit = build_unified_ensemble(frozen, llm())
    assert audit["selected_policy"] != "CLOSE_10"
    row = next(c for c in audit["candidates"] if c["policy"] == "CLOSE_10")
    assert not row["eligible"]


def test_stale_and_future_expert_receive_zero_and_nominal_schemes_sum_one():
    frozen = snapshot()
    for timestamp in (frozen["captured_ts"] - 1000, frozen["captured_ts"] + 5):
        audit = build_unified_ensemble(frozen, llm(captured_ts=timestamp))
        assert next(c for c in audit["components"] if c["component_id"] == "current_llm")["effective_weight"] == 0.
        assert audit["selected_policy"] == "CLOSE_25"
    assert all(sum(weights.values()) == pytest.approx(1.) for weights in SCHEMES.values())


def test_duplicate_origin_reduces_additional_weight_without_double_counting():
    frozen = snapshot()
    frozen["policy_manager"]["active_edge_provisional_weight"] = {
        "available": True, "direction_score": -.8, "evidence_family_ids": ["same_news"]}
    audit = build_unified_ensemble(frozen, llm(evidence_families=["same_news"]))
    for identity in ("active_edge", "current_llm"):
        row = next(c for c in audit["components"] if c["component_id"] == identity)
        assert row["admitted_weight_before_redistribution"] == pytest.approx(.075)
        assert row["effective_weight"] == pytest.approx(.075 / (.4 + .075 + .075))
        assert row["dependence_multiplier"] == .5
    assert sum(c["effective_weight"] for c in audit["components"]) == pytest.approx(1.)


def test_llm_cannot_self_declare_unseen_independent_news_family():
    frozen = snapshot()
    frozen["policy_manager"]["evidence"]["lineage_budget_status"] = {"available": False}
    audit = build_unified_ensemble(frozen, llm(evidence_families=["made_up_news"]))
    current = next(c for c in audit["components"] if c["component_id"] == "current_llm")
    assert current["unverified_claimed_family_ids"] == ["made_up_news"]
    assert current["dependence_multiplier"] == .5
    assert "made_up_news" not in current["evidence_family_ids"]
    assert "EVIDENCE_LINEAGE_EXCLUDED_BY_SNAPSHOT_BYTE_BUDGET" in current["reason"]


def test_instrument_qualified_option_lineage_is_shared_with_quant_and_llm():
    frozen = snapshot()
    frozen['policy_manager']['active_edge_provisional_weight'] = {
        'available': True, 'direction_score': -.5,
        'evidence_family_ids': ['NAS100:option_distribution']}
    audit = build_unified_ensemble(frozen, llm(evidence_families=['option_chain']))
    current = next(c for c in audit['components'] if c['component_id'] == 'current_llm')
    active = next(c for c in audit['components'] if c['component_id'] == 'active_edge')
    assert current['dependence_multiplier'] == pytest.approx(1/3)
    assert active['dependence_multiplier'] == pytest.approx(1/3)
    assert current['evidence_family_ids'] == ['option_distribution']
    assert not current['unverified_claimed_family_ids']


def test_movement_only_math_is_not_a_directional_close_vote():
    frozen = snapshot()
    frozen["policy_manager"]["mathematical_edge"] = {
        "available": True, "direction_score": -.9, "base_policy_eligible": False,
        "eligible_extended_roles": ["TIME_STOP", "REDUCE_TAKE"],
        "latest_bar_end_ts": frozen["captured_ts"]}
    audit = build_unified_ensemble(frozen)
    for row in audit["candidates"]:
        math_row = next(c for c in row["component_contributions"] if c["component_id"] == "mathematical_edge")
        if row["policy"] in {"HOLD", "CLOSE_10", "CLOSE_25", "CLOSE_50", "EXIT", "EXTEND_TAKE"}:
            assert math_row["score"] is None


def test_extended_candidates_compete_with_closes_and_keep_economics_separate():
    frozen = snapshot()
    params = {"stop_price": 19999.}
    frozen["active_management_candidates"] = [{"policy": "TIGHTEN_STOP", "parameters": params,
        "status": "eligible", "reason": "ROBUST_EXPECTED_GAIN_AND_CVAR_PASS",
        "expected_variant_net_r": .27, "expected_hold_net_r": .11,
        "expected_delta_vs_hold_r": .16, "worst_seed_cvar10_net_r": -.1,
        "worst_seed_hold_cvar10_net_r": -.2, "execution_cost_r": .01}]
    audit = build_unified_ensemble(frozen, llm())
    assert audit["selected_policy"] == "TIGHTEN_STOP"
    row = next(c for c in audit["candidates"] if c["policy"] == "TIGHTEN_STOP")
    assert row["candidate_id"] == candidate_id("TIGHTEN_STOP", params)
    assert row["expected_net_r"] == pytest.approx(.26)
    assert row["raw_expected_variant_net_r"] == .27
    assert audit["historical_profit_proven"] is False


@pytest.mark.parametrize("policy", EXTENDED)
@pytest.mark.parametrize("parameters", [
    {"stop_price": float("nan")}, {"stop_price": float("inf")},
    [19999.], "stop=19999",
])
def test_invalid_extended_parameters_cannot_win_or_corrupt_audit(policy, parameters):
    frozen = snapshot()
    frozen["active_management_candidates"] = [{"policy": policy, "parameters": parameters,
        "status": "eligible", "expected_variant_net_r": .30,
        "expected_delta_vs_hold_r": .20, "worst_seed_cvar10_net_r": -.1,
        "worst_seed_hold_cvar10_net_r": -.2, "execution_cost_r": .01}]
    before = deepcopy(frozen)
    audit = build_unified_ensemble(frozen)
    row = next(c for c in audit["candidates"] if c["policy"] == policy)
    assert row["eligible"] is False
    assert row["ranking_eligible"] is False
    assert row["reason"] == "INVALID_ACTION_PARAMETERS"
    assert audit["selected_policy"] != policy
    json.dumps(audit, allow_nan=False)
    # Compare serialized input so NaN identity/equality does not obscure mutation.
    assert json.dumps(frozen, sort_keys=True) == json.dumps(before, sort_keys=True)


def test_invalid_variant_does_not_hide_valid_parameterized_actions():
    frozen = snapshot()
    frozen["active_management_candidates"] = [{"policy": "TIGHTEN_STOP",
        "parameters": parameters, "status": "eligible", "expected_variant_net_r": .30,
        "expected_delta_vs_hold_r": .20, "worst_seed_cvar10_net_r": -.1,
        "worst_seed_hold_cvar10_net_r": -.2, "execution_cost_r": .01}
        for parameters in ({"stop_price": float("nan")},
                           {"stop_price": 19999.}, {"stop_price": 20001.})]
    audit = build_unified_ensemble(frozen)
    rows = [c for c in audit["candidates"] if c["policy"] == "TIGHTEN_STOP"]
    assert len(rows) == 3
    assert rows[0]["eligible"] is False
    assert {c["candidate_id"] for c in rows[1:]} == {
        candidate_id("TIGHTEN_STOP", {"stop_price": p}) for p in (19999., 20001.)}
    assert all(c["eligible"] for c in rows[1:])
    assert audit["selected_candidate_id"] in {c["candidate_id"] for c in rows[1:]}
    json.dumps(audit, allow_nan=False)


@pytest.mark.parametrize("policy,parameters", [
    (p, {}) for p in EXTENDED
] + [("TIGHTEN_STOP", {"stop_price": v}) for v in ([], {}, "banana", True, -1.)]
  + [("SCALE_OUT_ON_SPIKE", {"trigger_price": 20001., "close_fraction": v})
     for v in (None, True, 0., 1.)]
  + [("TIME_STOP", {"deadline_ts": 1790869999.})])
def test_required_action_values_are_validated_even_without_common_bank(policy, parameters):
    frozen = snapshot()
    frozen["active_management_candidates"] = [{"policy": policy, "parameters": parameters,
        "status": "eligible", "expected_variant_net_r": .30,
        "expected_delta_vs_hold_r": .20, "worst_seed_cvar10_net_r": -.1}]
    audit = build_unified_ensemble(frozen)
    row = next(c for c in audit["candidates"] if c["policy"] == policy)
    assert row["eligible"] is False
    assert row["reason"] == "INVALID_ACTION_PARAMETERS"
    assert audit["selected_policy"] != policy


@pytest.mark.parametrize("bad", [None, "bad", 42, []])
def test_malformed_entry_does_not_abort_valid_action(bad):
    frozen = snapshot()
    frozen["active_management_candidates"] = [bad, {"policy": "TIGHTEN_STOP",
        "parameters": {"stop_price": 19999.}, "status": "eligible",
        "expected_variant_net_r": .30, "expected_delta_vs_hold_r": .20,
        "worst_seed_cvar10_net_r": -.1}]
    audit = build_unified_ensemble(frozen)
    assert audit["selected_candidate_id"] == candidate_id("TIGHTEN_STOP", {"stop_price": 19999.})
    json.dumps(audit, allow_nan=False)


def test_malformed_candidate_collection_keeps_base_choice_available():
    frozen = snapshot()
    frozen["active_management_candidates"] = {"policy": "TIGHTEN_STOP"}
    audit = build_unified_ensemble(frozen)
    assert audit["selected_policy"] == "CLOSE_25"
    assert all(not c["eligible"] for c in audit["candidates"] if c["policy"] in EXTENDED)


@pytest.mark.parametrize("field", ["execution_cost_r", "expected_hold_net_r"])
def test_nonfinite_raw_evaluation_cannot_corrupt_audit(field):
    frozen = snapshot()
    raw = {"policy": "TIGHTEN_STOP", "parameters": {"stop_price": 19999.},
        "status": "eligible", "expected_variant_net_r": .30,
        "expected_delta_vs_hold_r": .20, "worst_seed_cvar10_net_r": -.1,
        field: float("nan")}
    frozen["active_management_candidates"] = [raw]
    audit = build_unified_ensemble(frozen)
    json.dumps(audit, allow_nan=False)
    row = next(c for c in audit["candidates"] if c["policy"] == "TIGHTEN_STOP")
    assert row["eligible"] is False
    assert row["reason"] == "INVALID_ACTION_EVALUATION"


def test_hard_floor_unavailable_cannot_be_replaced_by_zero_or_expert_vote():
    frozen = snapshot()
    frozen["policy_manager"]["risk_constraint"] = {}
    assert not build_unified_ensemble(frozen, llm())["available"]


@pytest.mark.parametrize("reason", ["INVALID_SCENARIO_BANK",
    "BROKER_ROLLOVER_SOURCE_IDENTITY_OR_CLOCK_INVALID",
    "BROKER_ROLLOVER_HORIZON_NOT_COVERED", "EXECUTION_COST_MODEL_UNAVAILABLE"])
def test_invalid_common_bank_blocks_new_expert_selection(monkeypatch, reason):
    monkeypatch.setattr("seiltanzer.unified_candidate_economics.price_unified_candidates",
                        lambda *_: {"available": False, "reason": reason})
    audit = build_unified_ensemble(snapshot(), llm())
    assert not audit["available"]
    assert audit["common_economics_invalid"] is True
    assert audit["selected_candidate_id"] is None
    assert all(not row["eligible"] for row in audit["candidates"])


def test_rejected_real_rollover_contract_never_falls_back_to_original_economics():
    from test_unified_candidate_economics import snapshot as bank_snapshot
    frozen = snapshot()
    bank = bank_snapshot([[1, 1, 1]], [1.])
    for key in ("inputs", "execution_cost_model", "unified_scenario_bank"):
        frozen["policy_manager"][key] = bank["policy_manager"][key]
    frozen["broker_rollover_schedule"] = {"source_verified": False}
    audit = build_unified_ensemble(frozen, llm())
    assert audit["common_economics_reason"].startswith("BROKER_ROLLOVER_")
    assert audit["common_economics_invalid"] is True
    assert audit["selected_policy"] is None
    assert all(not row["eligible"] for row in audit["candidates"])


def test_changed_declared_costs_require_common_repricing_before_any_selection(monkeypatch):
    frozen = snapshot()
    frozen["policy_manager"]["execution_cost_repricing_required"] = True
    monkeypatch.setattr("seiltanzer.unified_candidate_economics.price_unified_candidates",
                        lambda *_: {"available": False, "reason": "OPTION_PATH_DISTRIBUTION_UNAVAILABLE"})
    audit = build_unified_ensemble(frozen, llm())
    assert audit["common_economics_invalid"] is True
    assert audit["selected_policy"] is None


def test_profile_regime_and_freshness_limits_are_applied():
    frozen = snapshot()
    frozen["market_regime"] = {"regime": "RANGE"}
    frozen["policy_manager"]["active_edge_provisional_weight"] = {
        "available": True, "direction_score": -.8, "supported_regimes": ["TREND"],
        "observed_ts": frozen["captured_ts"] - 20, "max_age_sec": 30}
    audit = build_unified_ensemble(frozen)
    active = next(row for row in audit["components"] if row["component_id"] == "active_edge")
    assert active["effective_weight"] == 0
    assert active["reason"] == "REGIME_NOT_SUPPORTED"
    frozen["market_regime"] = "TREND"
    audit = build_unified_ensemble(frozen)
    active = next(row for row in audit["components"] if row["component_id"] == "active_edge")
    assert active["freshness_multiplier"] == pytest.approx(1/3)
    assert active["effective_weight"] > 0
    frozen["edge_regime"] = {"available": True, "contract_version": "edge-regime-working-v1"}
    audit = build_unified_ensemble(frozen)
    active = next(row for row in audit["components"] if row["component_id"] == "active_edge")
    assert active["effective_weight"] == 0
    assert active["reason"] == "REGIME_CONTRACT_UNVERIFIED"
    frozen["policy_manager"]["active_edge_provisional_weight"]["regime_contract_version"] = "edge-regime-working-v1"
    audit = build_unified_ensemble(frozen)
    assert next(row for row in audit["components"] if row["component_id"] == "active_edge")["effective_weight"] > 0


def test_family_pool_preserves_absolute_expiry_when_observation_ages_differ(monkeypatch):
    from seiltanzer.unified_edge_ensemble import collect_components
    s = snapshot(); now = s['captured_ts']
    s['policy_manager']['mathematical_edge'] = {
        'available': True, 'direction_score': .5, 'observed_ts': now-100.,
        'max_age_sec': 200., 'evidence_family_ids': ['price_path']}
    monkeypatch.setattr('seiltanzer.edge_family_adapters.build_edge_family_evidence', lambda _: {
        'families': {}, 'components': [{'component_id': 'mathematical_edge', 'available': True,
            'quality': 1., 'scores': {'HOLD': 0., 'CLOSE_25': 1.},
            'observed_ts': now-10000., 'max_age_sec': 11000.,
            'source_ids': ['older-source'], 'evidence_family_ids': ['macro']}]})
    rows, _ = collect_components(s, [], None)
    math_row = next(r for r in rows if r['component_id'] == 'mathematical_edge')
    assert math_row['observed_ts'] == now-10000.
    assert math_row['observed_ts']+math_row['max_age_sec'] == pytest.approx(now+100.)
