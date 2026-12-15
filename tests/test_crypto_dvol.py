"""DVOL fixtures check timing and source contracts, not actual returns."""
from types import SimpleNamespace
import json
import math
import threading

import pytest

from seiltanzer import crypto_dvol as dvol
from test_crypto_open_interest import ORIGIN, training_inputs


def page(end=ORIGIN-300, n=16, code='BTCUSD', received=ORIGIN+5):
    rows = []
    for i in reversed(range(n)):
        v = 50 + math.sin(i/15)
        rows.append([int(end-60-i*60)*1000, v,v+1,v-1,v])
    return dvol.read_page(code, end, n, json.dumps({'jsonrpc':'2.0',
        'result':{'data':rows,'continuation':None}}).encode(), received)


def current(record):
    return dvol.live_input(record,code='BTCUSD',origin=ORIGIN,cutoff=ORIGIN+15)


def test_dvol_completed_minute_is_anchored_to_the_original_lagged_end():
    r=page()
    assert r['points'][-1]==[ORIGIN-300,50.]
    x=current(r)
    assert x['features'][dvol.NAMES[0]] == .5
    assert x['features'][dvol.NAMES[1]] == pytest.approx((50.-(50.+math.sin(1)))/100)
    assert dvol.valid_input(x['features'],x['feature_provenance'],'BTCUSD',ORIGIN,ORIGIN+15)
    p=x['feature_provenance'][dvol.NAMES[0]]
    assert p['observed_ts']==ORIGIN-300 and p['received_ts']==ORIGIN+5
    assert p['raw_option_probability_is_physical'] is False
    p['measurement_instrument']='ETH'
    assert not dvol.valid_input(x['features'],x['feature_provenance'],'BTCUSD',ORIGIN,ORIGIN+15)


@pytest.mark.parametrize('bad',['other','missing','future','early','old','newbar','hash','demo','sol','wrong_url'])
def test_dvol_rejects_bad_receipts(bad):
    r=page()
    if bad=='other':r=page(code='ETHUSD')
    if bad=='missing':r['points'].pop()
    if bad=='future':r=page(received=ORIGIN+16)
    if bad=='early':r=page(received=ORIGIN-30)
    if bad=='old':r=page(end=ORIGIN-600)
    if bad=='newbar':r=page(end=ORIGIN)
    if bad=='hash':r['points'][0][1]+=1
    if bad=='demo':r['demo']=True
    if bad=='wrong_url':r['url']+='&currency=ETH'
    if bad=='sol':
        assert dvol.live_input(r,code='SOLUSD',origin=ORIGIN,cutoff=ORIGIN+15) is None
        return
    assert current(r) is None


@pytest.mark.parametrize('bad',['empty','duplicate','negative','invalid_ohlc','bad_step','outside','partial','demo'])
def test_rejects_invalid_minute_pages(bad):
    row=[int(ORIGIN-360)*1000,50,51,49,50]
    x={'jsonrpc':'2.0','result':{'data':[row],'continuation':None}}
    if bad=='empty':x['result']['data']=[]
    if bad=='duplicate':x['result']['data'].append(row)
    if bad=='negative':row[3]=-1
    if bad=='invalid_ohlc':row[-1]=53
    if bad=='bad_step':row[0]-=1000
    if bad=='outside':row[0]+=60000
    if bad=='partial':x['result']['continuation']=row[0]
    if bad=='demo':x['demo']=True
    with pytest.raises(ValueError):
        dvol.read_page('BTCUSD',ORIGIN-300,16,json.dumps(x).encode(),ORIGIN+1)


def test_real_family_runtime_reuses_only_original_receipts_and_rejects_changed_archive(tmp_path,monkeypatch):
    from seiltanzer import mathematical_edge
    from seiltanzer.ai_frozen_expert_inputs import capture_market_inputs
    from seiltanzer.data.feeds import MarketData
    from seiltanzer.edge_family_market import train_market_families, attach_market_family_context, _model_reason
    from seiltanzer.edge_family_adapters import build_edge_family_evidence
    monkeypatch.setattr(dvol.time,'time',lambda:ORIGIN+15)
    source, _=training_inputs()
    history=[page(end=ORIGIN-300-i*900*60,n=900) for i in range(8)]
    def train():
        return train_market_families([source],ORIGIN,horizons=(15,),crypto_dvol_sources={'BTCUSD':history})
    models=train()
    m=models['BTCUSD']['option']
    assert m['status']=='TRAINED' and m['training_n']>=180
    assert _model_reason(m,'BTCUSD','option',ORIGIN+15) is None
    monkeypatch.setattr(mathematical_edge,'load_artifact',lambda *args:dict(family_market_models=models))
    monkeypatch.setattr(dvol,'fetch_record',lambda code:page())
    feed=SimpleNamespace(instrument_code='BTCUSD',demo=False,_intraday_lock=threading.RLock(),
        _price_revision=0,_dvol_retry_at=0,
        intraday_ohlcv=[[ORIGIN-i*60,100.,102.,99.,101.,10.] for i in range(5,0,-1)],
        intraday_source_authority=dict(provider='Binance',source_symbol='BTCUSDT',target_instrument='BTCUSD',
            source_verified=True,observed_ts=ORIGIN,available_at=ORIGIN+10,derived=False))
    MarketData.refresh_crypto_dvol(feed)
    frozen=capture_market_inputs(SimpleNamespace(market=feed,settings=SimpleNamespace(data_dir=tmp_path)))
    feed.crypto_dvol.clear()
    snap=dict(captured_ts=ORIGIN+15,strategy=dict(instrument='BTCUSD',direction='long'),
              policy_manager={'inputs':{'horizon_minutes':15}})
    attach_market_family_context(frozen,snap)
    assert build_edge_family_evidence(snap)['families']['option']['forecast_available']
    history[0]['points'][0][1]+=1
    assert train()['BTCUSD']['option']['status']!='TRAINED'
    m['crypto_dvol_archive']['currency']='SOL'
    m['model_sha256']=dvol.fingerprint({k:v for k,v in m.items() if k!='model_sha256'})
    assert _model_reason(m,'BTCUSD','option',ORIGIN+15)=='MARKET_DVOL_ARCHIVE_INVALID'


def test_collector_uses_only_selected_real_binance_targets_and_disjoint_minutes(monkeypatch):
    calls=[]
    def get(client, code, end, n, timeout):
        calls.append((code,end,n))
        return page(end=end,n=n,code=code)
    monkeypatch.setattr(dvol,'_fetch',get)
    from seiltanzer.mathematical_edge_sources import RequestBudget
    monkeypatch.setattr(RequestBudget,'acquire',lambda self:None)
    inputs=[dict(provider='Binance',instrument=code,ticker=sym,bars=[{'bar_end_ts':ORIGIN}])
            for code,sym in [('BTCUSD','BTCUSDT'),('ETHUSD','BTCUSDT'),('SOLUSD','SOLUSDT')]]
    pages,errors=dvol.collect(inputs,ORIGIN,10)
    assert not errors and set(pages)=={'BTCUSD'}
    assert calls==[('BTCUSD',ORIGIN-300-i*900*60,900) for i in range(8)]
    all_times=[t for p in pages['BTCUSD'] for t,_ in p['points']]
    assert len(set(all_times))==len(all_times)==8*180


def test_available_dvol_provider_does_not_require_an_open_position(monkeypatch):
    from scripts.production_model_consumption import verify_dvol_provider
    seen=[]
    monkeypatch.setattr(dvol.time,'time',lambda:ORIGIN+10)
    monkeypatch.setattr(dvol,'fetch_record',lambda code:seen.append(code) or page())
    report={'family_market_models':{'BTCUSD':{'option':{'status':'TRAINED',
        'crypto_dvol_archive':{'contract_version':dvol.CONTRACT}}}}}
    result=verify_dvol_provider(report)
    assert seen==['BTCUSD'] and result['BTCUSD']=='CURRENT_INPUT_VERIFIED'
    assert result['ETHUSD']=='TRAINED_DVOL_MODEL_UNAVAILABLE' and 'SOLUSD' not in result


def test_crypto_derivatives_use_a_fixed_utc_grid_independent_of_old_spot_prefix(monkeypatch):
    from seiltanzer.edge_family_market import train_market_families
    monkeypatch.setattr(dvol.time,'time',lambda:ORIGIN+15)
    source, oi=training_inputs()
    history=[page(end=ORIGIN-300-i*900*60,n=900) for i in range(8)]
    def train(bars):
        data=dict(source,bars=bars,source_sha256=dvol.fingerprint(bars))
        return train_market_families([data],ORIGIN,horizons=(15,30,60,120),
            crypto_dvol_sources={'BTCUSD':history},crypto_oi_sources={'BTCUSD':oi})['BTCUSD']
    full=train(source['bars'])
    shorter=train(source['bars'][1:])
    for family in ('positioning','option'):
        assert full[family]['dataset_sha256']==shorter[family]['dataset_sha256']
        assert full[family]['heads']==shorter[family]['heads']
        assert all(t%900==0 for t in full[family]['validation_time_boundaries'])
