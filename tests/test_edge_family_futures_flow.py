import math

import pytest

from seiltanzer.edge_family_futures_flow import CONTRACT, SYMBOLS, live_futures_flow, live_proof_matches

ORIGIN = 1796376600.


def record(code='XAU'):
    end = int(ORIGIN - 300) * 1000
    fields = [end - 300_000, '4000', '4001', '3999', '4000', '4',
              end - 1, '10000', 40, '1', '6500', '0']
    return {'provider': 'Binance USD-M', 'symbol': SYMBOLS[code],
            'received_ts': ORIGIN + 8, 'rows': [fields]}


@pytest.mark.parametrize('code', tuple(SYMBOLS))
def test_futures_flow_uses_a_completed_lagged_bar_and_original_receipt(code):
    result = live_futures_flow(record(code), code=code, origin=ORIGIN, cutoff=ORIGIN + 15)
    assert result is not None
    assert result['features'] == {
        'flow.futures_log_quote_volume': math.log1p(10000),
        'flow.futures_log_trades': math.log1p(40),
        'flow.futures_taker_share': .65,
    }
    proof = result['feature_provenance']['flow.futures_taker_share']
    assert proof['observed_ts'] == ORIGIN - 300
    assert proof['received_ts'] == ORIGIN + 8
    assert proof['measurement_instrument'] == SYMBOLS[code]
    assert proof['target_quote_authority'] is False
    assert proof['observed_broker_order_book'] is False
    assert live_proof_matches(proof, code=code, origin=ORIGIN, cutoff=ORIGIN + 15)
    assert not live_proof_matches(proof, code=code, origin=ORIGIN + 300, cutoff=ORIGIN + 301)


@pytest.mark.parametrize('bad', ['identity', 'late_receipt', 'incomplete', 'wrong_lag', 'stale_receipt'])
def test_futures_flow_never_promotes_mismatched_stale_or_incomplete_rows(bad):
    observation = record()
    cutoff = ORIGIN + 15
    if bad == 'identity':
        observation['symbol'] = 'XAGUSDT'
    elif bad == 'late_receipt':
        observation['received_ts'] = cutoff + 1
    elif bad == 'incomplete':
        observation['rows'][0][6] -= 200
    elif bad == 'wrong_lag':
        observation['rows'][0][0] += 300_000
        observation['rows'][0][6] += 300_000
    else:
        cutoff += 60
    assert live_futures_flow(observation, code='XAU', origin=ORIGIN, cutoff=cutoff) is None


def test_provider_check_can_verify_current_input_without_a_position(monkeypatch):
    from scripts.production_model_consumption import verify_futures_flow_provider

    calls = []

    def fetch(code):
        calls.append(code)
        return record(code)

    monkeypatch.setattr('seiltanzer.edge_family_futures_flow.fetch_futures_flow_record', fetch)
    monkeypatch.setattr('scripts.production_model_consumption.time.time', lambda: ORIGIN + 15)
    report = {'family_market_models': {'XAU': {'order_flow': {
        'status': 'TRAINED', 'public_trade_flow_archive': {'contract_version': CONTRACT}
    }}}}
    assert verify_futures_flow_provider(report) == {
        'NAS100': 'TRAINED_FUTURES_FLOW_MODEL_UNAVAILABLE',
        'SP500': 'TRAINED_FUTURES_FLOW_MODEL_UNAVAILABLE',
        'XAU': 'CURRENT_INPUT_VERIFIED', 'XAG': 'TRAINED_FUTURES_FLOW_MODEL_UNAVAILABLE'}
    assert calls == ['XAU']
