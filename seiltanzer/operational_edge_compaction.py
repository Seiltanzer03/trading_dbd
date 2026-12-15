"""Bound operational expert inputs without changing their causal semantics.

These profiles are consumed after snapshot caching and therefore are decision
inputs, even when an older report called them presentation-only. Oversized
operational payloads become explicitly unavailable; truncation never invents a
fresh timestamp, quality, role or independent information source.
"""
from __future__ import annotations

from copy import deepcopy
import json

PROFILE_KEYS = ("mathematical_edge", "active_edge_provisional_weight", "llm_edge_exploratory_weight")
SCALARS = (
    "contract_version", "available", "reason", "instrument", "regime", "market_regime",
    "model_version", "model_sha256", "status", "role", "direction_score",
    "weight_fraction", "max_weight_fraction", "quality", "quality_multiplier",
    "observed_ts", "latest_bar_end_ts", "captured_ts", "training_cutoff", "max_age_sec",
    "base_policy_eligible", "working_eligible", "formal_eligible", "horizon_minutes",
    "training_age_days", "automatic_execution_source", "hard_risk_modified",
    "independent_evidence_vote", "ranking_only", "net_economic_proof",
    "preferred_close_fraction", "eligible_policies", "eligible_extended_roles",
    "supported_regimes", "regime_contract_version",
    "evidence_family_ids", "source_ids", "applicability", "path_target_applicability",
)
PATH_KEYS = ("probability", "baseline_probability", "horizon_minutes", "target_semantics",
    "quality_multiplier", "training_age_days", "training_cutoff", "captured_ts", "observed_ts",
    "max_effective_weight_fraction", "test_n", "gain_mbit", "ranking_only",
    "net_economic_proof", "independent_evidence_vote", "intrabar_order_inferred",
    "generic_barriers_are_trade_stop_take", "evidence_tier")
PATH_NAMES = ("downside_excursion", "upside_excursion", "upper_before_lower", "early_first_touch")
FAMILY_ROOTS = ("edge_family_sources", "edge_family_models", "edge_family_market_context",
                "treasury_context_v1", "macro_context_v1", "macro_t0_context", "research_working_context")
FAMILY_AUDITS = ("edge_family_source_bundle_audit", "edge_family_event_reaction_audit",
                 "edge_family_event_novelty_audit")
# Several genuine family models must coexist with their intact hashes/heads.
# The enclosing review still has its independent, unchanged 60KB ceiling.
MARKET_CONTEXT_MAX_BYTES = 32_000
FAMILY_INPUT_MAX_BYTES = 40_000
LINEAGE_KEYS = ("adverse_confirmation_families", "supportive_confirmation_families",
                "adverse_confirmations", "supportive_contradictions", "context_observations")
EXCLUDED_REASON = "EXCLUDED_BY_SNAPSHOT_BYTE_BUDGET"


def _bytes(value):
    try:
        return len(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                              allow_nan=False).encode())
    except (TypeError, ValueError):
        return float("inf")


def compact_operational_profile(value):
    if not isinstance(value, dict):
        return {}
    if value.get("reason") == EXCLUDED_REASON:
        return {"available": False, "quality": 0., "quality_multiplier": 0.,
                "reason": EXCLUDED_REASON, "contract_version": "operational-edge-budget-v1"}
    result = {key: deepcopy(value[key]) for key in SCALARS if key in value}
    heads = value.get("path_predictions")
    if isinstance(heads, dict):
        result["path_predictions"] = {name: {key: deepcopy(heads[name][key])
            for key in PATH_KEYS if key in heads[name]}
            for name in PATH_NAMES if isinstance(heads.get(name), dict)}
    # Preserve small explanatory counters used by existing reports too.
    for key, item in value.items():
        if key not in result and (item is None or isinstance(item, (bool, int, float))
                                or isinstance(item, str) and len(item) <= 256):
            result[key] = item
    if _bytes(result) > 6000:
        return {"available": False, "quality": 0., "quality_multiplier": 0.,
                "reason": EXCLUDED_REASON, "contract_version": "operational-edge-budget-v1"}
    # Small probability/validation views substantiate the displayed forecast.
    # Large diagnostics remain removable explanations, never operational votes.
    for key in ("probabilities", "baseline_probabilities", "feature_values", "diagnostics", "h2"):
        item = value.get(key)
        if isinstance(item, dict) and _bytes(item) <= 2000 and _bytes({**result, key: item}) <= 6000:
            result[key] = deepcopy(item)
    return result


def compact_operational_edges(snapshot):
    """Project profiles; preserve bounded exact family inputs or name exclusion."""
    manager = snapshot.get("policy_manager")
    context=snapshot.get("edge_family_market_context")
    if isinstance(context,dict) and isinstance(context.get('families'),dict) and _bytes(snapshot)>54000:
        from .edge_family_market import freeze_context_models,pack_market_context
        packed=pack_market_context(context)
        if packed is context:
            freeze_context_models(context,force=True)
            packed=pack_market_context(context)
        snapshot['edge_family_market_context']=packed
    for key in FAMILY_AUDITS:
        if isinstance(snapshot.get(key), dict) and _bytes(snapshot[key]) > 4000:
            snapshot[key] = {field: deepcopy(snapshot[key][field]) for field in (
                "contract_version", "available", "reason", "network_calls", "source_record_n",
                "models_loaded", "authority_role", "source_id") if field in snapshot[key]}
    if "edge_regime" in snapshot and _bytes(snapshot["edge_regime"]) > 4000:
        snapshot["edge_regime"] = {"regime": "UNKNOWN", "available": False,
                                   "reason": EXCLUDED_REASON}
        snapshot["market_regime"] = "UNKNOWN"
        if isinstance(manager, dict):
            manager["market_regime"] = "UNKNOWN"
    if isinstance(manager, dict):
        for key in PROFILE_KEYS:
            if key in manager:
                manager[key] = compact_operational_profile(manager[key])
    prior = snapshot.get("edge_family_budget_status")
    status = deepcopy(prior) if isinstance(prior, dict) else {
        "contract_version": "edge-family-byte-budget-v1", "excluded_roots": [], "retained_roots": []}
    retained = []
    # Exact bounded roots avoid altering model coefficients, validation or PIT
    # availability. Large inputs are excluded as a whole, never partly fitted.
    total = 0
    for key in FAMILY_ROOTS:
        if key not in snapshot:
            continue
        size = _bytes(snapshot[key])
        limit = MARKET_CONTEXT_MAX_BYTES if key == "edge_family_market_context" else 8000
        if size > limit or total+size > FAMILY_INPUT_MAX_BYTES:
            snapshot.pop(key)
            status.setdefault("excluded_roots", []).append(key)
        else:
            total += size
            retained.append(key)
    if status.get("excluded_roots") or prior:
        status["excluded_roots"] = sorted(set(status.get("excluded_roots", [])))
        status["retained_roots"] = retained
        status["reason"] = EXCLUDED_REASON if status["excluded_roots"] else "BOUNDED_OPERATIONAL_INPUTS_PRESERVED"
        snapshot["edge_family_budget_status"] = status


def compact_evidence_lineage(evidence):
    """Preserve observed identities used to verify LLM independence claims."""
    if not isinstance(evidence, dict):
        return {}
    result = {}
    marker = evidence.get("lineage_budget_status")
    if isinstance(marker, dict) and marker.get("reason") == EXCLUDED_REASON:
        result["lineage_budget_status"] = {"available": False, "reason": EXCLUDED_REASON,
                                          "partial_lineage_retained": False}
    for key in ("adverse_confirmation_families", "supportive_confirmation_families"):
        if isinstance(evidence.get(key), list):
            result[key] = deepcopy(evidence[key])
    for key in ("adverse_confirmations", "supportive_contradictions", "context_observations"):
        if isinstance(evidence.get(key), list):
            result[key] = [{field: row[field] for field in (
                               "family", "available", "metric", "value", "threshold",
                               "context_only", "direction", "status", "source", "age_sec")
                           if field in row and (row[field] is None
                               or isinstance(row[field], (bool, int, float))
                               or isinstance(row[field], str) and len(row[field]) <= 256)}
                           for row in evidence[key] if isinstance(row, dict)]
    if _bytes(evidence.get("data_quality")) <= 2000:
        if "data_quality" in evidence:
            result["data_quality"] = deepcopy(evidence["data_quality"])
    if _bytes(result) > 6000:
        # Exact information sets matter; partial lineage would change weights.
        return {"lineage_budget_status": {"available": False, "reason": EXCLUDED_REASON,
                                          "partial_lineage_retained": False}}
    return result


# Each eligible root has already passed the ordinary standalone 8 kB bound.
# Keep the trained context on its own, independently verified wire contract.
_FACT_ROOTS = ('edge_family_sources', 'macro_context_v1', 'macro_t0_context',
               'treasury_context_v1', 'research_working_context')
_FACT_FORMAT = 'frozen-family-json-zlib-v1'
_FACT_LIMIT = 8000


def _fact_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()


def pack_family_inputs(snapshot):
    """Last transport tier. Never replace a raw fact unless it round-trips exactly."""
    import base64
    import hashlib
    import zlib
    from .ai_frozen_expert_inputs import expert_inputs_frozen
    if not snapshot.get('captured_ts') or not expert_inputs_frozen(snapshot):
        return
    for key in _FACT_ROOTS:
        value = snapshot.get(key)
        if not isinstance(value, dict) or 'family_fact_encoding' in value:
            continue
        raw = _fact_bytes(value)
        if not 512 <= len(raw) <= _FACT_LIMIT or json.loads(raw) != value:
            continue
        packed = {'family_fact_encoding': _FACT_FORMAT, 'root': key,
                  'sha256': hashlib.sha256(key.encode()+b'\0'+raw).hexdigest(),
                  'payload': base64.b64encode(zlib.compress(raw, 9)).decode('ascii')}
        if len(_fact_bytes(packed)) < len(raw):
            snapshot[key] = packed


def _decode_fact(key, packet):
    import base64
    import hashlib
    import zlib
    try:
        if (set(packet) != {'family_fact_encoding','root','sha256','payload'}
                or packet['family_fact_encoding'] != _FACT_FORMAT or packet['root'] != key
                or not isinstance(packet['payload'], str) or not 0 < len(packet['payload']) < _FACT_LIMIT
                or not isinstance(packet['sha256'], str) or len(packet['sha256']) != 64):
            raise ValueError
        reader = zlib.decompressobj()
        raw = reader.decompress(base64.b64decode(packet['payload'], validate=True), _FACT_LIMIT+1)
        if (len(raw) > _FACT_LIMIT or not reader.eof or reader.unused_data or reader.unconsumed_tail
                or hashlib.sha256(key.encode()+b'\0'+raw).hexdigest() != packet['sha256']):
            raise ValueError
        value = json.loads(raw)
        if (not isinstance(value, dict) or 'family_fact_encoding' in value
                or _fact_bytes(value) != raw):
            raise ValueError
        return value
    except (ValueError, TypeError, RecursionError, OverflowError, zlib.error):
        raise ValueError('FROZEN_FAMILY_FACT_INVALID') from None


def family_input_view(snapshot):
    """Decode bounded inputs for existing admission checks, without changing stored bytes."""
    view = snapshot
    for key in _FACT_ROOTS:
        packet = snapshot.get(key)
        if isinstance(packet, dict) and 'family_fact_encoding' in packet:
            if view is snapshot:
                view = dict(snapshot)
            view[key] = _decode_fact(key, packet)
    return view
