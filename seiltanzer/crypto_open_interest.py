"""Lagged changes of reported USD-M open interest for configured spot targets."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import math
import re
import time
import zipfile

from .config import CRYPTO_INSTRUMENTS
from .mathematical_edge import fingerprint, number
from .real_input_integrity import simulated_evidence

PROVIDER = 'Binance USD-M'
CONTRACT = 'binance-usdm-lagged-open-interest-v1'
BASE = 'https://data.binance.vision/data/futures/um/daily/metrics'
HEADER = ('create_time,symbol,sum_open_interest,sum_open_interest_value,count_toptrader_long_short_ratio,'
          'sum_toptrader_long_short_ratio,count_long_short_ratio,sum_taker_long_short_vol_ratio')
NAMES = ['positioning.usdm_log_oi_change_5m', 'positioning.usdm_log_oi_change_15m']
LAG = 600
DAYS = 6


def parse_day(body, checksum, *, symbol, day):
    name = f'{symbol}-metrics-{day}.zip'
    if (len(body) > 128000 or len(checksum) > 512
            or checksum.decode('ascii').split() != [hashlib.sha256(body).hexdigest(), name]):
        raise ValueError('OI_ARCHIVE_CHECKSUM_INVALID')
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        members = z.infolist()
        if (len(members) != 1 or members[0].filename != name[:-4]+'.csv'
                or members[0].flag_bits & 1 or members[0].file_size > 256000):
            raise ValueError('OI_ARCHIVE_MEMBER_INVALID')
        with z.open(members[0]) as stream:
            raw = stream.read(256001)
    if len(raw) > 256000:
        raise ValueError('OI_ARCHIVE_SIZE_INVALID')
    reader = csv.reader(io.StringIO(raw.decode('ascii')))
    if next(reader, None) != HEADER.split(','):
        raise ValueError('OI_ARCHIVE_HEADER_INVALID')
    result = {}
    for row in reader:
        if len(row) != 8 or row[1] != symbol or len(result) >= 288:
            raise ValueError('OI_ARCHIVE_ROW_INVALID')
        at = datetime.strptime(row[0], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
        stamp, value = at.timestamp(), number(row[2])
        if (at.date().isoformat() != day or stamp % 300 or stamp in result
                or value is None or value <= 0):
            raise ValueError('OI_ARCHIVE_OBSERVATION_INVALID')
        result[stamp] = value
    if not result:
        raise ValueError('OI_ARCHIVE_EMPTY')
    return [[stamp, result[stamp]] for stamp in sorted(result)]


def _values(data, origin):
    end = origin-LAG
    return [data.get(end-delta) for delta in (0, 300, 900)]


def _changes(values):
    if any(number(v) is None or number(v) <= 0 for v in values):
        return None
    return dict(zip(NAMES, [math.log(values[0])-math.log(v) for v in values[1:]]))


def fetch_record(code):
    import httpx
    symbol = CRYPTO_INSTRUMENTS[code].binance_symbol
    with httpx.stream('GET', 'https://fapi.binance.com/futures/data/openInterestHist',
                      params=dict(symbol=symbol, period='5m', limit=8),
                      follow_redirects=False, timeout=6.) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > 8192:
                raise ValueError('OI_RESPONSE_EXCEEDS_BOUND')
    return dict(provider=PROVIDER, symbol=symbol, received_ts=time.time(), rows=json.loads(body))


def _proof(code, symbol, origin, receipt, values, digest):
    return dict(source_verified=True, source_id=f'{PROVIDER}:OI:{symbol}:{digest}',
                measurement_instrument=symbol, source_instrument=code, source_sha256=digest,
                observed_ts=origin-LAG, received_ts=receipt, available_at=receipt,
                max_age_sec=LAG+300, quality=.75, dependency_group='binance_usdm:'+symbol,
                factor_contract=CONTRACT, forecast_origin_ts=origin, lag_seconds=LAG,
                open_interest_end_5m_15m=values, observed_broker_positions=False,
                dealer_position_inferred=False, target_quote_authority=False)


def live_input(record, *, code, origin, cutoff):
    if code not in CRYPTO_INSTRUMENTS or not isinstance(record, dict) or simulated_evidence(record):
        return None
    symbol = CRYPTO_INSTRUMENTS[code].binance_symbol
    received = number(record.get('received_ts'))
    rows = record.get('rows')
    if (record.get('provider') != PROVIDER or record.get('symbol') != symbol or received is None
            or number(origin) is None or number(cutoff) is None or origin % 300
            or not 0 <= cutoff-origin < 300 or not 0 <= cutoff-received <= 60
            or not isinstance(rows, list) or not 3 <= len(rows) <= 8):
        return None
    data = {}
    for row in rows:
        if not isinstance(row, dict) or row.get('symbol') != symbol:
            return None
        stamp, value = number(row.get('timestamp')), number(row.get('sumOpenInterest'))
        if (isinstance(row.get('sumOpenInterest'),bool) or stamp is None or stamp % 300000 or not 0 < stamp <= received*1000
                or stamp/1000 in data or value is None or value <= 0):
            return None
        data[stamp/1000] = value
    values = _values(data, origin)
    features = _changes(values)
    if features is None:
        return None
    proof = _proof(code, symbol, origin, received, values, fingerprint(record))
    return dict(features=features, feature_provenance={k:dict(proof) for k in features})


def valid_input(features, proof, code, origin, cutoff):
    if (code not in CRYPTO_INSTRUMENTS or not isinstance(proof, dict) or set(proof) != set(NAMES)
            or not isinstance(proof[NAMES[0]], dict) or origin % 300 or not 0 <= cutoff-origin < 300):
        return False
    first = proof[NAMES[0]]
    receipt = number(first.get('received_ts'))
    digest = first.get('source_sha256')
    values = first.get('open_interest_end_5m_15m')
    if (not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest)
            or receipt is None or not 0 <= cutoff-receipt <= 60
            or not isinstance(values, list) or len(values) != 3
            or not all(type(v) in (int,float) and number(v) is not None and v > 0 for v in values)):
        return False
    expected = _proof(code, CRYPTO_INSTRUMENTS[code].binance_symbol, origin, receipt, values, digest)
    return features == _changes(values) and all(proof[k] == expected for k in NAMES)


def collect(sources, captured, budget_seconds):
    """Bounded off-host download. A denied host is never retried."""
    import httpx
    from .binance_public_archive import _download
    from .mathematical_edge_sources import RequestBudget

    budget = RequestBudget(budget_seconds)
    inputs, errors = {}, {}
    today = datetime.fromtimestamp(captured, timezone.utc).date()
    with httpx.Client(follow_redirects=False) as client:
        for i in range(1, DAYS+1):
            day = (today-timedelta(days=i)).isoformat()
            for code, instrument in CRYPTO_INSTRUMENTS.items():
                symbol = instrument.binance_symbol
                if not any(row.get('instrument') == code and row.get('ticker') == symbol
                           and row.get('provider') == 'Binance' for row in sources):
                    continue
                name = f'{symbol}-metrics-{day}.zip'
                url = f'{BASE}/{symbol}/{name}'
                try:
                    proof = _download(client, url+'.CHECKSUM', budget, 512)
                    body = _download(client, url, budget, 128000)
                    receipt = time.time()
                    rows = parse_day(body, proof, symbol=symbol, day=day)
                except (ValueError, RuntimeError, httpx.HTTPError, csv.Error, zipfile.BadZipFile) as exc:
                    errors[name] = str(exc)[:120]
                    if budget.remaining() <= 0 or str(exc) in {f'BINANCE_ARCHIVE_HTTP_{s}' for s in (403,418,429,451)}:
                        return inputs, errors
                    continue
                record = inputs.setdefault(code, {})
                record[day] = dict(rows=rows, url=url, received_ts=receipt,
                                   sha256=hashlib.sha256(body).hexdigest(),
                                   checksum_sha256=hashlib.sha256(proof).hexdigest(),
                                   rows_sha256=fingerprint(rows))
    return inputs, errors


def _valid_file(row, day, symbol, captured, cutoff):
    if (not isinstance(day, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day)
            or not isinstance(row, dict) or set(row) != {'url','sha256','checksum_sha256','rows_sha256','received_ts'}
            or row['url'] != f'{BASE}/{symbol}/{symbol}-metrics-{day}.zip'
            or any(not isinstance(row[k], str) or not re.fullmatch('[a-f0-9]{64}', row[k])
                   for k in ('sha256','checksum_sha256','rows_sha256'))):
        return False
    start = datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp()
    receipt = number(row['received_ts'])
    return (receipt is not None and start+86400 <= receipt <= cutoff and start+86400 <= captured
            and 0 < captured//86400 - start//86400 <= DAYS)


def archive_valid(model, code, cutoff):
    proof = model.get('crypto_open_interest_archive')
    if code not in CRYPTO_INSTRUMENTS or not isinstance(proof, dict):
        return False
    symbol = CRYPTO_INSTRUMENTS[code].binance_symbol
    files = proof.get('files')
    return (model.get('features_are_captured_receipts') is False
            and model.get('origin_grid') == 'UTC_EPOCH_HORIZON_BOUNDARIES'
            and proof.get('contract_version') == CONTRACT and proof.get('symbol') == symbol
            and proof.get('provider') == PROVIDER and proof.get('lag_seconds') == LAG
            and proof.get('historical_first_receipt_known') is False
            and proof.get('observed_broker_positions') is False and proof.get('target_quote_authority') is False
            and isinstance(files, dict) and 1 <= len(files) <= DAYS
            and all(_valid_file(row, day, symbol, model['trained_at'], cutoff) for day, row in files.items())
            and all(isinstance(head, dict) and ('head' not in head or head.get('feature_names') == NAMES)
                    for head in model['heads'].values()))


def fit(code, bars, captured, horizons, archive, provenance):
    import numpy as np
    from .edge_family_market import market_dataset, _fit_family

    try:
        symbol = CRYPTO_INSTRUMENTS[code].binance_symbol
        if not isinstance(archive, dict) or not 1 <= len(archive) <= DAYS or simulated_evidence(archive):
            raise ValueError('OI_ARCHIVE_INVALID')
        files, points = {}, {}
        cutoff = time.time()
        for day, item in archive.items():
            if not isinstance(item, dict):
                raise ValueError('OI_ARCHIVE_INVALID')
            rows = item.get('rows')
            meta = {k:v for k,v in item.items() if k != 'rows'}
            if (not _valid_file(meta, day, symbol, captured, cutoff) or not isinstance(rows, list)
                    or not 1 <= len(rows) <= 288 or fingerprint(rows) != meta['rows_sha256']):
                raise ValueError('OI_ARCHIVE_INTEGRITY_INVALID')
            start = datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp()
            for row in rows:
                if not isinstance(row, list) or len(row) != 2 or any(type(v) not in (int, float) for v in row):
                    raise ValueError('OI_ARCHIVE_ROW_INVALID')
                stamp, value = map(number, row)
                if (stamp is None or stamp % 300 or not start <= stamp < start+86400
                        or stamp in points or value is None or value <= 0):
                    raise ValueError('OI_ARCHIVE_OBSERVATION_INVALID')
                points[stamp] = value
            files[day] = meta
        datasets = {}
        for horizon in horizons:
            base = market_dataset(code,'session',bars,captured,horizon,align_utc=True)
            indices, x, groups = [], [], []
            for i, t0 in enumerate(base['times']):
                obs = _changes(_values(points, float(t0)))
                if obs is None:
                    continue
                indices.append(i)
                x.append([obs[name] for name in NAMES])
                groups.append(tuple(str(int(t0-LAG-delta)) for delta in (0,300,900)))
            datasets[horizon] = dict(x=np.asarray(x, dtype=float).reshape((-1,len(NAMES))),
                y=base['y'][indices], times=base['times'][indices], ends=base['ends'][indices],
                groups=groups, feature_names=list(NAMES))
        model = _fit_family(code,'positioning',bars,captured,horizons,None,None,provenance,
                            datasets_override=datasets,feature_variation_required=True)
        if model.get('status') == 'TRAINED':
            model.pop('model_sha256')
            model.update(features_are_captured_receipts=False, origin_grid='UTC_EPOCH_HORIZON_BOUNDARIES',
                historical_feature_availability='ARCHIVED_EXCHANGE_OBSERVATIONS_WITH_10M_LAG',
                crypto_open_interest_archive=dict(contract_version=CONTRACT, provider=PROVIDER,
                    symbol=symbol, lag_seconds=LAG, files=files, historical_first_receipt_known=False,
                    observed_broker_positions=False, target_quote_authority=False))
            model['model_sha256'] = fingerprint(model)
        return model
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        return dict(status='HISTORICAL_FEATURES_UNAVAILABLE', reason=str(exc)[:120], forecast=None)
