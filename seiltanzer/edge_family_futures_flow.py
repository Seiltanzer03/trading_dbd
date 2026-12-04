"""Observed trade flow from configured futures proxy instruments."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
import re
import time

import numpy as np

from .binance_public_archive import _download, parse_archive, MAX_ZIP_BYTES
from .mathematical_edge import fingerprint, number
from .real_input_integrity import simulated_evidence

SYMBOLS = {'NAS100': 'QQQUSDT', 'SP500': 'SPYUSDT', 'XAU': 'XAUUSDT', 'XAG': 'XAGUSDT'}
PROVIDER = 'Binance USD-M'
CONTRACT = 'binance-usdm-futures-flow-response-v1'
BASE = 'https://data.binance.vision/data/futures/um/monthly/klines'
NAMES = ('flow.futures_log_quote_volume', 'flow.futures_log_trades', 'flow.futures_taker_share')
LAG = 300
MAX_AGE = 600.


def _features(quote, count, buy):
    quote, count, buy = map(number, (quote, count, buy))
    if (None in (quote, count, buy) or quote <= 0 or count <= 0
            or count != int(count) or not 0 <= buy <= quote):
        return None
    return dict(zip(NAMES, (math.log1p(quote), math.log1p(count), buy / quote)))


def fetch_futures_flow_record(code):
    """Fetch a small current window. Original response clocks are retained."""
    import httpx

    symbol = SYMBOLS[code]
    with httpx.stream('GET', 'https://fapi.binance.com/fapi/v1/klines',
                      params={'symbol': symbol, 'interval': '5m', 'limit': 3},
                      timeout=6., follow_redirects=False) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > 8192:
                raise ValueError('FUTURES_FLOW_RESPONSE_EXCEEDS_BOUND')
    return {'provider': PROVIDER, 'symbol': symbol,
            'received_ts': time.time(), 'rows': json.loads(body)}


def live_futures_flow(record, *, code, cutoff, origin):
    symbol = SYMBOLS.get(code)
    if (symbol is None or not isinstance(record, dict) or simulated_evidence(record)
            or record.get('provider') != PROVIDER or record.get('symbol') != symbol
            or number(origin) is None or number(cutoff) is None
            or origin % 300 or not 0 <= cutoff - origin < 300):
        return None
    obs = origin - LAG
    received = number(record.get('received_ts'))
    rows = record.get('rows')
    if (received is None or not 0 < obs <= received <= cutoff or cutoff - received > 60
            or not isinstance(rows, list) or not 1 <= len(rows) <= 3):
        return None
    matching = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 12:
            return None
        start, end = number(row[0]), number(row[6])
        if start is None or end is None or start % 300000 or end != start + 299999:
            return None
        if end + 1 == obs * 1000:
            matching.append(row)
    if len(matching) != 1:
        return None
    row = matching[0]
    values = _features(row[7], row[8], row[10])
    if values is None:
        return None
    digest = fingerprint(record)
    proof = dict(source_verified=True, source_id=f'{PROVIDER}:{symbol}:{digest}',
        source_instrument=code, measurement_instrument=symbol, source_sha256=digest,
        observed_ts=obs, received_ts=received, available_at=received, max_age_sec=MAX_AGE,
        quality=.75, dependency_group='binance_usdm:' + symbol, factor_contract=CONTRACT,
        forecast_origin_ts=origin, lag_seconds=LAG, window_seconds=300,
        observed_broker_order_book=False, target_quote_authority=False)
    return dict(features=values, feature_provenance={name:dict(proof) for name in values})


def live_proof_matches(meta, *, code, cutoff, origin):
    if not isinstance(meta, dict) or code not in SYMBOLS:
        return False
    symbol = SYMBOLS[code]
    received = number(meta.get('received_ts'))
    digest = meta.get('source_sha256')
    return (received is not None and 0 <= cutoff - received <= 60
            and _digest(digest) and meta.get('source_id') == f'{PROVIDER}:{symbol}:{digest}'
            and meta.get('factor_contract') == CONTRACT and meta.get('measurement_instrument') == symbol
            and meta.get('forecast_origin_ts') == origin and meta.get('observed_ts') == origin - LAG
            and meta.get('available_at') == received and meta.get('lag_seconds') == LAG
            and meta.get('window_seconds') == 300 and meta.get('max_age_sec') == MAX_AGE
            and meta.get('dependency_group') == 'binance_usdm:' + symbol
            and meta.get('observed_broker_order_book') is False and meta.get('target_quote_authority') is False)


def _digest(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


def _verified_archive(proof, symbol, cutoff):
    if (not isinstance(proof, dict) or symbol not in SYMBOLS.values()
            or proof.get('contract_version') != CONTRACT or proof.get('provider') != PROVIDER
            or proof.get('symbol') != symbol or proof.get('lag_seconds') != LAG
            or proof.get('observed_broker_order_book') is not False
            or proof.get('historical_first_receipt_known') is not False
            or not _digest(proof.get('trade_flow_sha256'))):
        return False
    files = proof.get('files')
    if not isinstance(files, list) or not 1 <= len(files) <= 2:
        return False
    names = set()
    for row in files:
        name = row.get('filename') if isinstance(row, dict) else None
        if (not isinstance(name, str) or re.fullmatch(symbol + r'-5m-\d{4}-\d{2}\.zip', name) is None
                or name in names or row.get('url') != f'{BASE}/{symbol}/5m/{name}'
                or not _digest(row.get('sha256')) or not _digest(row.get('checksum_sha256'))):
            return False
        received = number(row.get('received_ts'))
        if received is None or not 0 < received <= cutoff:
            return False
        names.add(name)
    return True


def archive_provenance_valid(model, code, cutoff):
    from .reference_market_series import model_source_valid

    return (model_source_valid(model.get('source'), code)
            and _verified_archive(model.get('public_trade_flow_archive'), SYMBOLS.get(code), cutoff)
            and all(head.get('feature_names') == list(NAMES)
                    for head in (model.get('heads') or {}).values() if 'head' in head))


def collect_futures_flow_history(captured, budget_seconds):
    """Read at most two archived months per configured symbol on the runner."""
    import httpx
    from .mathematical_edge_sources import RequestBudget

    budget = RequestBudget(budget_seconds)
    month = datetime.fromtimestamp(captured, timezone.utc).date().replace(day=1)
    newest = (month - timedelta(days=1)).replace(day=1)
    oldest = newest - timedelta(days=1)
    report, errors = {}, {}
    with httpx.Client(follow_redirects=False) as client:
        for code, symbol in SYMBOLS.items():
            history, files = [], []
            for month_start in (oldest, newest):
                name = f'{symbol}-5m-{month_start:%Y-%m}.zip'
                url = f'{BASE}/{symbol}/5m/{name}'
                try:
                    checksum = _download(client, url + '.CHECKSUM', budget, 512)
                    raw = _download(client, url, budget, MAX_ZIP_BYTES)
                    _, flow = parse_archive(raw, checksum, filename=name, symbol=symbol,
                                            cutoff=captured, futures=True)
                    history.extend(flow)
                    files.append(dict(filename=name, url=url, sha256=sha256(raw).hexdigest(),
                                      checksum_sha256=sha256(checksum).hexdigest(), received_ts=time.time()))
                except (OSError, ValueError, RuntimeError, httpx.HTTPError) as exc:
                    errors[code] = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
                    if str(exc) in {f'BINANCE_ARCHIVE_HTTP_{status}' for status in (403, 418, 429, 451)}:
                        return report, errors
            if files and history:
                proof = dict(contract_version=CONTRACT, provider=PROVIDER, symbol=symbol, lag_seconds=LAG,
                             trade_flow_sha256=fingerprint(history), files=files,
                             historical_first_receipt_known=False, observed_broker_order_book=False)
                report[code] = {'proof':proof, 'history':history}
    return report, errors


def fit_futures_flow(code, bars, captured, horizons, archive, provenance):
    from .edge_family_market import market_dataset, _fit_family

    proof, history = archive.get('proof'), archive.get('history')
    if (not _verified_archive(proof, SYMBOLS.get(code), time.time())
            or not isinstance(history, list) or not 1 <= len(history) <= 20_000
            or fingerprint(history) != proof['trade_flow_sha256']):
        return dict(status='HISTORICAL_FEATURES_UNAVAILABLE', reason='FUTURES_FLOW_ARCHIVE_INVALID', forecast=None)
    inputs = {}
    for row in history:
        stamp = number(row.get('bar_end_ts')) if isinstance(row, dict) else None
        if stamp is None or not 0 < stamp <= captured or stamp % 300 or stamp in inputs or simulated_evidence(row):
            return dict(status='HISTORICAL_FEATURES_UNAVAILABLE', reason='FUTURES_FLOW_ARCHIVE_CLOCK_INVALID', forecast=None)
        inputs[stamp] = _features(row.get('quote_asset_volume'), row.get('trades'), row.get('taker_buy_quote_volume'))
    datasets = {}
    for horizon in horizons:
        base = market_dataset(code, 'session', bars, captured, horizon)
        indices = [i for i, t0 in enumerate(base['times']) if inputs.get(t0 - LAG) is not None]
        values = [[inputs[base['times'][i] - LAG][n] for n in NAMES] for i in indices]
        datasets[horizon] = dict(x=np.asarray(values, dtype=float).reshape((-1, len(NAMES))),
            y=base['y'][indices], times=base['times'][indices], ends=base['ends'][indices],
            groups=[base['groups'][i] for i in indices], feature_names=list(NAMES))
    result = _fit_family(code, 'order_flow', bars, captured, horizons, None, None, provenance, datasets_override=datasets)
    if result['status'] == 'TRAINED':
        result.pop('model_sha256')
        result.update(features_are_captured_receipts=False, public_trade_flow_archive=proof,
            historical_feature_availability='COMPLETED_FUTURES_CANDLE_WITH_FIXED_5M_LAG')
        result['model_sha256'] = fingerprint(result)
    return result
