import pytest

from seiltanzer.ai_snapshot_materializer import AISnapshotMaterializer
from test_ai_snapshot_materializer import FakeEngine,snapshot


def receipt(count=0,trained=True,provider='TradingView chart',reason='REFERENCE_LATEST_COMPLETED_BAR_UNAVAILABLE'):
    return {'contract_version':'family-runtime-forecast-receipt-v1','instrument':'GER40',
        'available_forecasts_at_capture':count,'families':{'session':{
            'trained_model_valid':trained,'target_provider':provider,
            'target_symbol':'FPMARKETS:GER40','forecast_available_at_capture':False,
            'reason':reason}}}


@pytest.mark.parametrize('had_ready_snapshot',[False,True])
@pytest.mark.parametrize('reason',['REFERENCE_LATEST_COMPLETED_BAR_UNAVAILABLE','REFERENCE_IDENTITY_INVALID'])
def test_missing_current_reference_finishes_once_but_blocks_new_decisions(monkeypatch,had_ready_snapshot,reason):
    from seiltanzer import edge_family_market
    current=receipt(count=1 if had_ready_snapshot else 0,reason=reason)
    monkeypatch.setattr(edge_family_market,'family_runtime_status',lambda _:current)
    mat=AISnapshotMaterializer(FakeEngine(),lambda _:snapshot())
    if had_ready_snapshot:
        mat._build_once()
        assert mat.status()['ready'] is True
        current=receipt(reason=reason)
    mat._build_once()
    assert mat.status()['ready'] is True
    assert mat.status()['decision_ready'] is False
    assert mat.status()['decision_input_blocker']=='CURRENT_REFERENCE_MODEL_INPUTS_PENDING'
    assert mat.status()['family_market_forecasts']['available_forecasts_at_capture']==0
    assert mat.cached_build_snapshot(mat.engine)['decision_input_blocker']=='CURRENT_REFERENCE_MODEL_INPUTS_PENDING'
    current=receipt(count=1)
    mat._build_once()
    assert mat.status()['ready'] is True
    assert mat.status()['last_error'] is None
    assert mat.status()['decision_ready'] is True


@pytest.mark.parametrize('current',[receipt(count=1),receipt(trained=False),receipt(provider='Yahoo Finance via yfinance'),{}])
def test_untrained_families_and_unrelated_missing_cash_inputs_do_not_block_ready_review(monkeypatch,current):
    from seiltanzer import edge_family_market
    monkeypatch.setattr(edge_family_market,'family_runtime_status',lambda _:current)
    mat=AISnapshotMaterializer(FakeEngine(),lambda _:snapshot())
    mat._build_once()
    assert mat.status()['ready'] is True


def test_math_report_distinguishes_preliminary_pool_from_missing_trained_forecast():
    from seiltanzer.mathematical_edge import render_math_edge
    text=render_math_edge({'reason':'COMPLETED_CAUSAL_5M_PRICE_FEATURES_UNAVAILABLE'},
        unified_component={'available':True,'effective_weight':.02,
            'reason':'PRELIMINARY_SOURCE_BOUND_RESEARCH_RULES'})
    assert 'Обученный математический блок: вес 0' in text
    assert '2.0%' in text
    assert 'предварительных правил' in text
    assert 'не обученный прогноз' in text


def test_a_busy_market_copy_cannot_run_the_heavy_builder_or_publish_ready():
    import threading
    engine=FakeEngine();engine.market._intraday_lock=threading.Lock()
    builds=[]
    mat=AISnapshotMaterializer(engine,lambda _:(builds.append(1) or snapshot()))
    engine.market._intraday_lock.acquire()
    try:
        mat._build_once()
        assert builds==[]
        assert mat.status()['ready'] is False
        assert mat.status()['invalidated_reason']=='MARKET_INPUT_FREEZE_BUSY'
    finally:engine.market._intraday_lock.release()
    mat._build_once()
    assert mat.status()['ready'] is True
