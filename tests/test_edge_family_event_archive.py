"""Official release timing is available without fabricating a consensus."""
import importlib
import importlib.util
import math
from copy import deepcopy

import pytest

from test_edge_family_macro_archive import archive, _bundle, NOW


def module():
    assert importlib.util.find_spec('seiltanzer.edge_family_event_archive') is not None, 'official event timing training path missing'
    return importlib.import_module('seiltanzer.edge_family_event_archive')


def test_official_archive_event_state_has_known_release_age_but_no_surprise():
    bundle=_bundle();published=bundle['bls_records'][0]['spec']['published_at']
    result=module().archive_event_state(archive(bundle),published+1800)
    assert result['features']['event.official_release_age_hours']==.5
    assert result['features']['event.official_release_is_CPI']==1.
    assert result['consensus_available'] is False
    assert result['surprise_computed'] is False
    assert result['source']['fetched_at']>published
    assert 'received_ts' not in result['source']
    assert module().archive_event_state(archive(bundle),published-1) is None


def test_current_event_facts_match_archived_release_timing_with_actual_receipt():
    from seiltanzer.edge_family_adapters import build_edge_family_evidence
    bundle=_bundle();record=bundle['bls_records'][0]
    published=record['spec']['published_at'];cutoff=published+1800
    snapshot=dict(instrument='NAS100',captured_ts=cutoff,macro_context_v1={'numeric_macro':{
        'releases':{'CPI':{'status':'VALID','release_id':'official-cpi',
            'official_source_verified':True,'published_at':published,'available_at':published+60,
            'fetched_at':published+60,'payload':record['payload']}},
        'candidate_vector':{'macro.cpi_core_yoy_pct':record['payload']['core_yoy_pct']}}})
    family=build_edge_family_evidence(snapshot)['families']['event']
    assert family['features']==module().archive_event_state(archive(bundle),cutoff)['features']
    assert family['feature_provenance']['event.official_release_age_hours']['received_ts']==published+60
    snapshot['captured_ts']=published+14401
    assert not build_edge_family_evidence(snapshot)['families']['event']['features']


def test_archive_event_labels_remain_nonoverlapping_and_purge_shared_release():
    from test_edge_family_market import source
    bundle=_bundle();published=bundle['bls_records'][0]['spec']['published_at']
    bars=source(n=100)['bars']
    offset=published+300-bars[0]['bar_end_ts']
    bars=[{**bar,'bar_end_ts':bar['bar_end_ts']+offset} for bar in bars]
    result=module().archive_event_dataset('NAS100',bars,NOW,15,archive(bundle))
    assert 0<len(result['times'])<=16
    assert result['feature_names'][0]=='event.official_release_age_hours'
    assert len({tuple(group) for group in result['groups']})==1
    assert all(end-start==900 for start,end in zip(result['times'],result['ends']))


@pytest.mark.parametrize('family',['event','macro'])
def test_native_archive_contract_choice_does_not_use_final_test_labels(family):
    from test_edge_family_market import source,T0
    from seiltanzer.edge_family_market import train_market_families
    from seiltanzer.mathematical_edge import fingerprint
    raw=source(n=1800);price=100.;history=[];name=family+'.fixed_native_fact'
    for i,bar in enumerate(raw['bars']):
        close=price*math.exp(.001 if (i//9)%2==0 else -.001)
        bar.update(bar_end_ts=bar['bar_end_ts']+math.floor(NOW/300)*300-T0,
            open=price,close=close,high=max(price,close),low=min(price,close))
        price=close;t=bar['bar_end_ts']
        proof=dict(source_verified=True,source_id='actual-capture',source_instrument='NAS100',
            observed_ts=t,received_ts=t,available_at=t,max_age_sec=14400.,quality=1.,dependency_group='release:'+str(i))
        history.append(dict(captured_ts=t,features={name:math.sin(i)},feature_provenance={name:proof}))
    choices=[]
    for flatten in (False,True):
        candidate=deepcopy(raw)
        if flatten:
            price=candidate['bars'][1440]['close']
            for bar in candidate['bars'][1441:]:bar.update(open=price,close=price,high=price,low=price)
        candidate['source_sha256']=fingerprint(candidate['bars'])
        result=train_market_families([candidate],NOW,horizons=(15,),
            feature_history={'NAS100':{family:history}},macro_archive=archive())['NAS100'][family]
        choices.append('official_event_archive' in result or 'official_macro_archive' in result)
    assert choices==[False,False], 'held-out outcome cannot select a different feature source'


def test_pinned_publications_are_timing_only_and_cannot_precede_retrieval():
    from scripts.run_mathematical_edge import _event_receipts
    from seiltanzer.edge_family_event_receipts import valid_proof
    captured = 1797251806.
    packet = _event_receipts([], captured)
    assert [r['kind'] for r in packet['bls']] == ['cpi','empsit','cpi','empsit']
    assert valid_proof(packet, captured)
    assert not valid_proof(packet, min(r['received_at'] for r in packet['bls']) - 1)
    assert not _event_receipts([], NOW)['bls']
    packet['bls'][0]['published_at'] += 300
    assert not valid_proof(packet, captured)


def _ism_receipt():
    from test_macro_ism_historical_bootstrap import JUNE_SERVICES_HTML, JUNE_SERVICES_URL, _parse
    from seiltanzer.macro_ism_historical_bootstrap import ISM_HISTORICAL_BOOTSTRAP_VERSION, _sha
    parsed = _parse(JUNE_SERVICES_HTML, family='ISM_SERVICES', period='2025-06', url=JUNE_SERVICES_URL)
    row = {k: parsed[k] for k in ('family','period','published_at','source_kind','source_url','publication_date')}
    digest = _sha(JUNE_SERVICES_HTML)
    identity = _sha(f"ISM_SERVICES|2025-06|{row['published_at']:.6f}|{digest}")
    return dict(row, contract_version=ISM_HISTORICAL_BOOTSTRAP_VERSION, fetched_at=NOW-1,
                release_id='macro-ism-hist-'+identity[:28], source_sha256=digest)


def test_lost_ism_release_restores_only_post_publication_nonoverlapping_targets():
    from test_edge_family_market import source
    from seiltanzer.edge_family_event_receipts import timing_receipts, supplemental_times
    from seiltanzer.reference_market_series import PROVIDER
    row = _ism_receipt()
    proof = timing_receipts([], [row, row], NOW)
    assert proof['ism'] == [row]
    stamp = row['published_at']
    original = archive()
    assert original.state('macro.ism_services_pmi', stamp) is None
    extra = supplemental_times(original, proof)
    assert extra == [(stamp, 'ISM_SERVICES')]
    bars = source(n=100)['bars']
    offset = stamp-900-bars[0]['bar_end_ts']
    bars = [{**b, 'bar_end_ts':b['bar_end_ts']+offset} for b in bars]
    assert not len(module().archive_event_dataset('NAS100',bars,NOW,15,original)['times'])
    data = module().archive_event_dataset('NAS100',bars,NOW,15,original,extra=extra)
    assert data['times'][0] == stamp and data['times'][-1] <= stamp + 14400
    assert all(a <= b for a,b in zip(data['ends'],data['times'][1:]))
    assert len(set(data['groups'])) == 1
    assert original.state('macro.ism_services_pmi', stamp) is None
    result = module().fit_archive_events('NAS100',bars,NOW,(15,),original,{'provider':PROVIDER},event_receipts=proof)
    assert result['status'] == 'INSUFFICIENT_HISTORY' and result['training_n'] == len(data['times'])
    result.update(source={'provider':PROVIDER}, heads={})
    assert module().archive_provenance_valid(result,NOW)
    result['event_timing_receipts']['ism'][0]['source_sha256'] = 'f'*64
    assert not module().archive_provenance_valid(result,NOW)
    del result['event_timing_receipts']
    assert not module().archive_provenance_valid(result,NOW)


def test_conflicting_ism_dates_and_invalid_or_late_receipts_do_not_create_labels():
    from seiltanzer.edge_family_event_receipts import timing_receipts
    from seiltanzer.macro_ism_historical_bootstrap import _sha
    row = _ism_receipt()
    other = dict(row, published_at=row['published_at']-86400, publication_date='2025-07-02')
    other['release_id'] = 'macro-ism-hist-' + _sha(
        f"ISM_SERVICES|2025-06|{other['published_at']:.6f}|{other['source_sha256']}")[:28]
    assert timing_receipts([], [other], NOW)['ism']
    assert not timing_receipts([], [row,other], NOW)['ism']
    for patch in (dict(source_url='https://invalid/'),dict(pmi=55.),dict(fetched_at=NOW+1),
                  dict(fetched_at=row['published_at']-1),dict(synthetic=True),dict(release_id='unknown')):
        assert not timing_receipts([], [{**row,**patch}], NOW)['ism']


def test_native_quarter_grid_matches_closes_excludes_conflicts_and_never_fills_gaps():
    from test_family_reference_market import reference_window,T0
    from seiltanzer.reference_market_series import EVENT_CONTRACT
    from seiltanzer.mathematical_edge import fingerprint
    ref = reference_window(-899,0)
    rows = reference_window(-1200,0)['bars'][::3]
    rows[-4]['close'] += .01
    quarter = dict(ref,interval='15m',contract_version=EVENT_CONTRACT,bars=rows,source_sha256=fingerprint(rows))
    checked, proof = module()._quarter_reference('NAS100',T0,ref['bars'],ref,quarter)
    assert proof['matched_closes'] == 299 and proof['excluded_n'] == 1
    assert len(checked) == len(rows)-1 and rows[-4] not in checked
    from seiltanzer.edge_family_market import market_dataset
    data = market_dataset('NAS100','session',checked,T0,15,bar_minutes=15)
    assert all(end-start == 900 for start,end in zip(data['times'],data['ends']))
    assert rows[-5]['bar_end_ts'] not in data['times']
    for patch in (dict(ticker='OANDA:US30USD'),dict(source_sha256='0'*64),dict(interval='5m')):
        assert module()._quarter_reference('NAS100',T0,ref['bars'],ref,{**quarter,**patch}) is None


def test_event_fit_uses_only_one_target_grid_before_scoring_and_validates_provenance(monkeypatch):
    from test_family_reference_market import reference_window,T0
    from seiltanzer.reference_market_series import EVENT_CONTRACT
    from seiltanzer.mathematical_edge import fingerprint
    from seiltanzer import edge_family_event_receipts as receipts
    from seiltanzer.edge_family_market import train_market_families, _model_reason
    # Controlled transport and calendar fixtures isolate grid selection.
    def window(first,step):
        data = reference_window(first,0)
        end = NOW//900*900
        bars = [dict(b,bar_end_ts=b['bar_end_ts']+end-T0) for b in data['bars'][::step]]
        data.update(bars=bars,source_sha256=fingerprint(bars),request_started_ts=end+1,
                    received_ts=end+2,observed_ts=end)
        return data
    ref = window(-1800,1)
    quarter = dict(window(-3900,3),contract_version=EVENT_CONTRACT,interval='15m')
    grid = [(b['bar_end_ts'],'ISM_SERVICES') for b in quarter['bars'][10::96]]
    monkeypatch.setattr(receipts,'supplemental_times',lambda *_:grid)
    monkeypatch.setattr(module(),'archive_event_state',lambda *_:None)
    packet = receipts.timing_receipts([],[_ism_receipt()],NOW)
    def fit(series):
        return train_market_families([],NOW,horizons=(15,),macro_archive=archive(),event_receipts=packet,
            family_target_sources=[ref],event_series={'NAS100':series})['NAS100']['event']
    assert fit(None)['status'] == 'INSUFFICIENT_HISTORY'
    result = fit(quarter)
    assert result['status'] == 'TRAINED'
    assert result['event_training_reference']['bars_sha256'] == quarter['source_sha256']
    assert result['training_n'] == len(grid)*17
    assert _model_reason(result,'NAS100','event',NOW) is None
    for patch in (dict(gaps_filled=True),dict(mixed_intervals=True),dict(matched_closes=0),
                  dict(received_ts=NOW+1),dict(crosscheck_5m_sha256='0'*64)):
        changed = deepcopy(result)
        changed['event_training_reference'].update(patch)
        changed.pop('model_sha256')
        changed['model_sha256'] = fingerprint(changed)
        assert _model_reason(changed,'NAS100','event',NOW) == 'MARKET_EVENT_ARCHIVE_PROVENANCE_INVALID'
