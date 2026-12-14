"""Lossless optional fact transport under the existing 60 kB decision ceiling."""
from copy import deepcopy
import json

import pytest

from seiltanzer import ai_verdict
from seiltanzer.ai_snapshot_budget_guard import install_ai_snapshot_budget_guard
from seiltanzer.ai_verdict_budget_bridge import enforce_public_snapshot_budget
from seiltanzer.edge_family_adapters import build_edge_family_evidence
from seiltanzer.edge_regime import _events
from seiltanzer.research_working_context import attach_research_working_context, research_working_component
from test_research_working_context import inputs, T0


def _snapshot():
    engine, snap = inputs()
    attach_research_working_context(engine, snap)
    snap['frozen_expert_inputs'] = {'version':'ai-frozen-expert-inputs-v1','captured_ts':T0}
    snap['edge_family_sources'] = {'event': [], 'positioning': [], 'audit': 's'*7100}
    snap['macro_context_v1'] = {'audit': 'm'*7100, 'numeric_macro': {'releases': {'CPI': {
        'status':'VALID','official_source_verified':True, 'release_id':'actual-cpi',
        'published_at':T0-600, 'available_at':T0-590}}}}
    snap['treasury_context_v1'] = {'available': False, 'details':'z'*6700}
    snap['policy_manager'].update(
        position_economics={'proof':'x'*19500}, risk_constraint={'floor':-.8},
        execution_cost_model={'cost_r':.025}, management_decision={'policy':'HOLD'},
        inputs={'horizon_minutes':60,'required':'y'*19500})
    return snap


def test_overflow_preserves_frozen_inputs_across_repeated_enforcement():
    install_ai_snapshot_budget_guard()
    snap = _snapshot()
    before = deepcopy(snap)
    events = _events(before,T0,'NAS100')
    assert events and research_working_component(before)
    assert ai_verdict._impl._snapshot_bytes(snap) > 60000
    for _ in range(2):
        enforce_public_snapshot_budget(snap)
        snap = json.loads(json.dumps(snap))
        assert snap['snapshot_budget']['final_bytes'] == ai_verdict._impl._snapshot_bytes(snap) < 60000
        assert _events(snap,T0,'NAS100') == events
        assert research_working_component(snap) == research_working_component(before)
        for key in ('position_economics','risk_constraint','execution_cost_model','management_decision','inputs'):
            assert snap['policy_manager'][key] == before['policy_manager'][key]
        from seiltanzer.operational_edge_compaction import family_input_view
        view = family_input_view(snap)
        for key in ('edge_family_sources','macro_context_v1','treasury_context_v1','research_working_context'):
            assert view[key] == before[key]
        assert build_edge_family_evidence(snap) == build_edge_family_evidence(view)


def test_snapshot_compression_preserves_real_ranking_and_stale_rejections():
    from test_operational_edge_compaction import operational_snapshot, signatures
    from test_edge_family_adapters import family_fixture, snapshot as family_snapshot
    from seiltanzer.unified_edge_ensemble import build_unified_ensemble
    from seiltanzer.operational_edge_compaction import pack_family_inputs, family_input_view
    snap = operational_snapshot()
    snap.update(family_snapshot("macro", *family_fixture("macro")))
    snap['frozen_expert_inputs'] = {'version':'ai-frozen-expert-inputs-v1','captured_ts':snap['captured_ts']}
    snap['edge_family_sources']['debug'] = 'm'*2200
    before = deepcopy(snap)
    pack_family_inputs(snap)
    assert 'family_fact_encoding' in snap['edge_family_sources']
    assert family_input_view(snap) == before
    for delta in (0, 100*86400):
        assert signatures(build_unified_ensemble(dict(snap,captured_ts=snap['captured_ts']+delta))) == signatures(
            build_unified_ensemble(dict(before,captured_ts=before['captured_ts']+delta)))


@pytest.mark.parametrize('bad', ['digest', 'swap', 'trailing', 'large', 'field', 'invalid'])
def test_bad_frozen_transport_cannot_produce_a_forecast(bad):
    import base64, hashlib, zlib
    from seiltanzer.operational_edge_compaction import pack_family_inputs
    snap = _snapshot()
    pack_family_inputs(snap)
    key = 'macro_context_v1'
    packet = snap[key]
    if bad == 'digest':
        packet['sha256'] = '0'*64
    elif bad == 'swap':
        snap[key] = snap['edge_family_sources']
    elif bad == 'trailing':
        packet['payload'] = base64.b64encode(base64.b64decode(packet['payload']) + b'junk').decode()
    elif bad == 'large':
        raw = json.dumps({'padding':'a'*8000}).encode()
        packet['payload'] = base64.b64encode(zlib.compress(raw)).decode()
        packet['sha256'] = hashlib.sha256(key.encode()+b'\0'+raw).hexdigest()
    elif bad == 'field':
        packet['synthetic'] = True
    else:
        packet['payload'] = '**invalid**'
    with pytest.raises(ValueError,match='FROZEN_FAMILY_FACT_INVALID'):
        build_edge_family_evidence(snap)


def test_required_oversize_still_fails_without_increasing_the_limit():
    install_ai_snapshot_budget_guard()
    snap = _snapshot()
    snap['policy_manager']['risk_constraint']['required'] = 'r'*61000
    with pytest.raises(RuntimeError,match='hard byte budget'):
        enforce_public_snapshot_budget(snap)
    assert ai_verdict._impl.SNAPSHOT_LIMIT_BYTES == 60000


def test_valid_treasury_source_and_market_context_survive_as_one_capture():
    from test_edge_family_treasury_factors import treasury, T0 as asof
    from seiltanzer.operational_edge_compaction import pack_family_inputs
    from seiltanzer.edge_family_market import pack_market_context
    snap = _snapshot()
    snap.update(captured_ts=asof, treasury_context_v1=treasury())
    snap['frozen_expert_inputs']['captured_ts'] = asof
    snap['edge_family_market_context'] = pack_market_context({'families':{},'reason':'quiet'*500})
    before = build_edge_family_evidence(snap)['families']['value_carry']
    market = deepcopy(snap['edge_family_market_context'])
    assert before['features']['carry.us02y_yield_pct'] == 4.2
    pack_family_inputs(snap)
    assert 'family_fact_encoding' in snap['treasury_context_v1']
    assert build_edge_family_evidence(snap)['families']['value_carry'] == before
    assert snap['edge_family_market_context'] == market
    snap['captured_ts'] += 86400
    assert 'carry.us02y_yield_pct' not in build_edge_family_evidence(snap)['families']['value_carry']['features']


def test_idle_event_model_keeps_inventory_without_copying_unusable_coefficients(tmp_path, monkeypatch):
    from test_edge_family_market import runtime, T0 as asof
    from seiltanzer import edge_family_market as market, mathematical_edge
    from seiltanzer.edge_family_event_archive import NAMES
    engine, snap, report, _ = runtime(tmp_path,monkeypatch)
    # Isolate input selection after the independent model admission checks.
    event = {'status':'TRAINED','family_id':'event','official_event_archive':{},
             'model_sha256':'a'*64, 'source':{'provider':'Yahoo Finance via yfinance','ticker':'^NDX'},
             'heads':{'direction':{'feature_names':list(NAMES),'head':{}}}}
    report['family_market_models'] = {'NAS100':{'event':event}}
    monkeypatch.setattr(mathematical_edge,'load_artifact',lambda *args:report)
    monkeypatch.setattr(market,'_model_reason',lambda *args:None)
    for age in (14401, 600):
        snap['macro_context_v1'] = {'numeric_macro':{'candidate_vector':{'macro.cpi_core_yoy_pct':2.},
            'releases':{'CPI':{'status':'VALID','release_id':'actual-cpi','official_source_verified':True,
            'published_at':asof-age,'available_at':asof-age+1,'fetched_at':asof-age+1}}}}
        market.attach_market_family_context(engine, snap)
        context = market.unpack_market_context(snap['edge_family_market_context'])
        assert context['model_inventory']['event']['trained_model_valid'] is True
        if age > 14400:
            assert 'event' not in context['families']
            assert context['rejected_models']['event'] == 'NO_CURRENT_OFFICIAL_RELEASE_IN_EVENT_WINDOW'
        else:
            assert context['families']['event']['model'] == event
            assert set(context['families']['event']['features']) == set(NAMES)


@pytest.mark.parametrize('root', ['macro_context_v1', 'macro_t0_context', 'treasury_context_v1',
                                  'edge_family_sources', 'research_working_context'])
def test_decision_record_checks_source_clocks_inside_packed_facts(root):
    from seiltanzer.decision_research import canonical_snapshot
    from seiltanzer.operational_edge_compaction import pack_family_inputs
    for offset in (100, -1):
        snap = {'trade_id': 3, 'captured_ts': T0, 'frozen_expert_inputs': _snapshot()['frozen_expert_inputs'],
                root: {'rows': [{'fetched_at': T0+offset}], 'audit': 'x'*1500}}
        if offset > 0:
            with pytest.raises(ValueError, match=root+r'\.rows\.0\.fetched_at'):
                canonical_snapshot(snap)
        pack_family_inputs(snap)
        assert 'family_fact_encoding' in snap[root]
        before = deepcopy(snap)
        if offset > 0:
            with pytest.raises(ValueError, match=root+r'\.rows\.0\.fetched_at'):
                canonical_snapshot(snap)
        else:
            assert json.loads(canonical_snapshot(snap)["snapshot_json"]) == before
        assert snap == before
        snap[root]['sha256'] = '0'*64
        with pytest.raises(ValueError, match='FROZEN_FAMILY_FACT_INVALID'):
            canonical_snapshot(snap)


def test_provider_projection_has_identical_facts_and_masking_after_compression():
    from seiltanzer.ai_runtime_report_v20 import _independent_provider_facts
    from seiltanzer.llm_decision_shadow import _shadow_projection
    from seiltanzer.operational_edge_compaction import pack_family_inputs
    snap = _snapshot()
    snap['macro_context_v1']['nested'] = {'selected_policy': 'HOLD'}
    raw = deepcopy(snap)
    pack_family_inputs(snap)
    assert 'family_fact_encoding' in snap['macro_context_v1']
    projected = _shadow_projection(snap)
    assert projected == _shadow_projection(raw)
    assert projected['macro_context_v1']['nested'] == {}
    assert _independent_provider_facts(snap, snap) == _independent_provider_facts(raw, raw)
