"""Contract fixtures only. No synthetic observations are published."""
from datetime import datetime, timezone
import hashlib
import io
import math
import zipfile

import pytest

from seiltanzer import crypto_open_interest as oi

T = datetime(2026, 12, 13, tzinfo=timezone.utc).timestamp()
ORIGIN = T + 3600


def body(symbol='BTCUSDT', rows=None):
    if rows is None:
        rows = [(0, 100), (5, 120), (10, 125), (15, 110)]
    csv = oi.HEADER + '\n' + ''.join(
        f'2026-12-13 00:{minute:02d}:00,{symbol},{value},1,1,1,1,1\n' for minute, value in rows)
    b = io.BytesIO()
    with zipfile.ZipFile(b, 'w') as z:
        z.writestr('BTCUSDT-metrics-2026-12-13.csv', csv)
    return b.getvalue()


def parse(b):
    name = 'BTCUSDT-metrics-2026-12-13.zip'
    proof = (hashlib.sha256(b).hexdigest()+'  '+name+'\n').encode()
    return oi.parse_day(b, proof, symbol='BTCUSDT', day='2026-12-13')


def test_archive_reorders_without_filling_missing_intervals():
    assert parse(body(rows=[(5, 120),(0, 100),(15, 110)])) == [[T,100.],[T+300,120.],[T+900,110.]]
    with pytest.raises(ValueError):
        oi.parse_day(body(), b'0'*64, symbol='BTCUSDT', day='2026-12-13')


@pytest.mark.parametrize('bad', [body('ETHUSDT'), body(rows=[(5,1),(5,2)]),
                                 body(rows=[(1,2)]), body(rows=[(0,-1)]),body(rows=[(0,'nan')])])
def test_archive_rejects_mismatched_asset_duplicate_or_invalid_rows(bad):
    with pytest.raises(ValueError):
        parse(bad)


def live_record():
    return dict(provider=oi.PROVIDER, symbol='BTCUSDT', received_ts=ORIGIN+1, rows=[
        dict(timestamp=int((ORIGIN-300*i)*1000),symbol='BTCUSDT',sumOpenInterest=str(100+i))
        for i in range(8)])


def live(record):
    return oi.live_input(record, code='BTCUSD', origin=ORIGIN, cutoff=ORIGIN+15)


def test_live_uses_the_same_lagged_observations_and_validates_replay():
    record=live_record()
    result=live(record)
    assert result['features'][oi.NAMES[0]] == pytest.approx(math.log(102/103))
    assert result['features'][oi.NAMES[1]] == pytest.approx(math.log(102/105))
    assert oi.valid_input(result['features'],result['feature_provenance'],'BTCUSD',ORIGIN,ORIGIN+15)
    for proof in result['feature_provenance'].values():
        assert proof['observed_ts'] == ORIGIN-600 and proof['received_ts'] == ORIGIN+1
        assert proof['observed_broker_positions'] is False
    result['features'][oi.NAMES[0]] += 1
    assert not oi.valid_input(result['features'],result['feature_provenance'],'BTCUSD',ORIGIN,ORIGIN+15)


@pytest.mark.parametrize('bad',['late','old','duplicate','other','missing','demo','nonpositive','wrong_symbol'])
def test_live_rejects_invalid_data_and_missing_endpoints(bad):
    record=live_record()
    if bad=='late':record['received_ts']=ORIGIN+16
    if bad=='old':record['received_ts']=ORIGIN-60
    if bad=='duplicate':record['rows'][0]=record['rows'][1]
    if bad=='other':record['rows'][2]['symbol']='ETHUSDT'
    if bad=='missing':record['rows'].pop(5)
    if bad=='demo':record['demo']=True
    if bad=='nonpositive':record['rows'][2]['sumOpenInterest']='0'
    if bad=='wrong_symbol':record['symbol']='ETHUSDT'
    assert live(record) is None


def training_inputs():
    from test_edge_family_trade_flow import training_source, T0
    source = training_source()
    for b in source['bars']:
        b['bar_end_ts'] += ORIGIN-T0
    source.pop('trade_flow_history')
    source.pop('trade_flow_sha256')
    source['source_sha256'] = oi.fingerprint(source['bars'])
    history = {}
    for d in range(1,6):
        day_start = T-d*86400
        day = datetime.fromtimestamp(day_start,timezone.utc).date().isoformat()
        rows = [[day_start+300*i,100.+math.sin(i/5)+2*math.cos(i/17)] for i in range(288)]
        history[day] = dict(rows=rows, rows_sha256=oi.fingerprint(rows), received_ts=ORIGIN-1,
            url=f'{oi.BASE}/BTCUSDT/BTCUSDT-metrics-{day}.zip', sha256='a'*64, checksum_sha256='b'*64)
    return source, history


def test_fit_rechecks_archive_clocks_hashes_and_model_contract(monkeypatch):
    from seiltanzer.edge_family_market import train_market_families, _model_reason
    monkeypatch.setattr(oi.time,'time',lambda: ORIGIN+10)
    source, archive = training_inputs()
    def train():
        return train_market_families([source],ORIGIN,horizons=(15,),
            crypto_oi_sources={'BTCUSD':archive})['BTCUSD']
    models = train()
    m = models['positioning']
    assert m['status']=='TRAINED' and m['training_n']>=180
    assert _model_reason(m,'BTCUSD','positioning',ORIGIN+10) is None
    assert m['crypto_open_interest_archive']['historical_first_receipt_known'] is False
    m['crypto_open_interest_archive']['symbol']='ETHUSDT'
    m['model_sha256']=oi.fingerprint({k:v for k,v in m.items() if k!='model_sha256'})
    assert _model_reason(m,'BTCUSD','positioning',ORIGIN+10)=='MARKET_OI_ARCHIVE_INVALID'
    day=next(iter(archive))
    archive[day]['received_ts']=ORIGIN+100
    assert train()['positioning']['status']!='TRAINED'
    archive[day]['received_ts']=ORIGIN-1
    archive[day]['rows'][2][1]+=1
    bad=train()
    assert bad['positioning']['status']!='TRAINED'
    assert bad['session']['status']=='TRAINED'


def test_background_receipt_is_frozen_and_expired_inputs_are_not_reused(tmp_path,monkeypatch):
    from types import SimpleNamespace
    import threading
    from seiltanzer import mathematical_edge
    from seiltanzer.ai_frozen_expert_inputs import capture_market_inputs
    from seiltanzer.data.feeds import MarketData
    from seiltanzer.edge_family_market import train_market_families, attach_market_family_context, unpack_market_context
    from seiltanzer.edge_family_adapters import build_edge_family_evidence
    monkeypatch.setattr(oi.time,'time',lambda: ORIGIN+15)
    source, history=training_inputs()
    models=train_market_families([source],ORIGIN,horizons=(15,),crypto_oi_sources={'BTCUSD':history})
    monkeypatch.setattr(mathematical_edge,'load_artifact',lambda *args:dict(family_market_models=models))
    monkeypatch.setattr(oi,'fetch_record',lambda code:live_record())
    feed=SimpleNamespace(instrument_code='BTCUSD',demo=False,_intraday_lock=threading.RLock(),
        _price_revision=0,_futures_flow_retry_at=0,
        intraday_ohlcv=[[ORIGIN-i*60,100.,102.,99.,101.,10.] for i in range(5,0,-1)],
        intraday_source_authority=dict(provider='Binance',source_symbol='BTCUSDT',target_instrument='BTCUSD',
            source_verified=True,observed_ts=ORIGIN,available_at=ORIGIN+10,derived=False))
    MarketData.refresh_futures_trade_flow(feed)
    engine=SimpleNamespace(market=feed,settings=SimpleNamespace(data_dir=tmp_path))
    frozen=capture_market_inputs(engine)
    feed.crypto_open_interest.clear()
    snap=dict(captured_ts=ORIGIN+15,strategy=dict(instrument='BTCUSD',direction='long'),
              policy_manager={'inputs':{'horizon_minutes':15}})
    attach_market_family_context(frozen,snap)
    ctx=unpack_market_context(snap['edge_family_market_context'])
    assert 'positioning' in ctx['families'],ctx.get('rejected_models')
    assert build_edge_family_evidence(snap)['families']['positioning']['forecast_available']
    snap['edge_family_market_context']=ctx
    ctx['families']['positioning']['features'][oi.NAMES[1]]+=.1
    assert not build_edge_family_evidence(snap)['families']['positioning']['forecast_available']
    attach_market_family_context(capture_market_inputs(engine),snap)
    ctx=unpack_market_context(snap['edge_family_market_context'])
    assert ctx['rejected_models']['positioning']=='CURRENT_CRYPTO_OPEN_INTEREST_UNAVAILABLE'


def test_provider_check_works_without_a_position_and_skips_missing_models(monkeypatch):
    from scripts.production_model_consumption import verify_open_interest_provider
    seen=[]
    monkeypatch.setattr(oi.time,'time',lambda: ORIGIN+10)
    monkeypatch.setattr(oi,'fetch_record',lambda code:seen.append(code) or live_record())
    report={'family_market_models':{'BTCUSD':{'positioning':{'status':'TRAINED',
        'crypto_open_interest_archive':{'contract_version':oi.CONTRACT}}}}}
    result=verify_open_interest_provider(report)
    assert seen==['BTCUSD'] and result['BTCUSD']=='CURRENT_INPUT_VERIFIED'
    assert result['ETHUSD']=='TRAINED_OPEN_INTEREST_MODEL_UNAVAILABLE'


def test_archive_collector_uses_bounded_daily_files_and_stops_on_denial(monkeypatch):
    from seiltanzer import binance_public_archive
    calls=[]
    b=body()
    def download(client,url,budget,limit):
        calls.append(url)
        if len(calls)>2:
            raise RuntimeError('BINANCE_ARCHIVE_HTTP_403')
        if url.endswith('.CHECKSUM'):
            return (hashlib.sha256(b).hexdigest()+'  BTCUSDT-metrics-2026-12-13.zip').encode()
        return b
    monkeypatch.setattr(binance_public_archive,'_download',download)
    captured=T+86400+60
    monkeypatch.setattr(oi.time,'time',lambda: captured+2)
    result, errors=oi.collect([dict(instrument='BTCUSD',provider='Binance',ticker='BTCUSDT')],captured,10)
    assert len(calls)==3 and calls[0].endswith('BTCUSDT-metrics-2026-12-13.zip.CHECKSUM')
    assert result['BTCUSD']['2026-12-13']['rows']==parse(b)
    assert result['BTCUSD']['2026-12-13']['received_ts']==captured+2
    assert list(errors.values())==['BINANCE_ARCHIVE_HTTP_403']


def test_feed_does_not_store_response_after_an_instrument_switch(monkeypatch):
    from types import SimpleNamespace
    import threading
    from seiltanzer.data.feeds import MarketData
    feed=SimpleNamespace(instrument_code='BTCUSD',demo=False,_intraday_lock=threading.RLock(),
        _price_revision=3,_futures_flow_retry_at=0,crypto_open_interest={})
    def switch(code):
        feed.instrument_code='ETHUSD'
        feed._price_revision+=1
        return live_record()
    monkeypatch.setattr(oi,'fetch_record',switch)
    MarketData.refresh_futures_trade_flow(feed)
    assert not feed.crypto_open_interest
