"""Deribit volatility-index observations for a separate Binance spot response.

Only completed minute candles are eligible. No extrapolation, no skew or
option chain substitution, and no inferred first-receipt clock for archives.
"""
import hashlib
import json
import re
import time

import httpx
import numpy as np

from .config import CRYPTO_INSTRUMENTS
from .mathematical_edge import fingerprint, number
from .real_input_integrity import simulated_evidence

BASE = 'https://www.deribit.com/api/v2/public/get_volatility_index_data'
CURRENCIES = {k:v.deribit_currency for k,v in CRYPTO_INSTRUMENTS.items()
              if v.deribit_currency in ('BTC','ETH')}
NAMES = ['option.dvol_annual_fraction','option.dvol_change_15m']
CONTRACT = 'deribit-dvol-lagged-index-v1'
MINUTES = 900
PAGES = 8
LAG = 300


def _url(code, end, n):
    return (f'{BASE}?currency={CURRENCIES[code]}&resolution=60'
            f'&start_timestamp={int(end-n*60)*1000}&end_timestamp={int(end-60)*1000}')


def _numeric(v):
    return type(v) in (float,int) and number(v) is not None


def read_page(code, end, n, raw, received):
    if (code not in CURRENCIES or n not in (16, MINUTES) or end % 300 or not 0 < end <= received
            or len(raw)>128000):
        raise ValueError('DVOL_WINDOW_INVALID')
    doc = json.loads(raw)
    if (not isinstance(doc, dict) or doc.get('jsonrpc') != '2.0' or 'error' in doc
            or not isinstance(doc.get('result'),dict) or simulated_evidence(doc)):
        raise ValueError('DVOL_RESPONSE_INVALID')
    data = doc['result'].get('data')
    if (doc['result'].get('continuation') is not None or not isinstance(data,list)
            or not 1 <= len(data) <= n):
        raise ValueError('DVOL_HISTORY_UNAVAILABLE')
    points = []
    last = end-n*60
    for row in data:
        if (not isinstance(row,list) or len(row)!=5 or not all(_numeric(v) for v in row)
                or row[0]%60000 or min(row[1:]) <= 0 or row[3]>min(row[1],row[4])
                or row[2]<max(row[1],row[4])):
            raise ValueError('DVOL_CANDLE_INVALID')
        close = row[0]//1000+60
        if not last < close <= end:
            raise ValueError('DVOL_CANDLE_CLOCK_INVALID')
        last = close
        if close%300 == 0:
            points.append([close,row[4]])
    if not points:
        raise ValueError('DVOL_NO_ALIGNED_CLOSE')
    return dict(url=_url(code,end,n), window_end=end, received_ts=received,
                sha256=hashlib.sha256(raw).hexdigest(), points=points, points_sha256=fingerprint(points))


def _fetch(client, code, end, n, timeout):
    with client.stream('GET', _url(code,end,n),timeout=timeout) as response:
        response.raise_for_status()
        raw = bytearray()
        for part in response.iter_bytes():
            raw.extend(part)
            if len(raw)>128000:
                raise ValueError('DVOL_RESPONSE_SIZE_INVALID')
        return read_page(code,end,n,raw,time.time())


def fetch_record(code):
    with httpx.Client(follow_redirects=False) as client:
        return _fetch(client,code,int(time.time()//300)*300-LAG,16,6.)


def _metadata_valid(meta, code, cutoff, n):
    if not isinstance(meta,dict) or set(meta) != {'url','window_end','received_ts','sha256','points_sha256'}:
        return False
    end, received = meta['window_end'],meta['received_ts']
    return (code in CURRENCIES and _numeric(end) and _numeric(received) and end%300 == 0
            and 0 < end <= received <= cutoff and meta['url'] == _url(code,end,n)
            and all(isinstance(meta[k],str) and re.fullmatch('[a-f0-9]{64}',meta[k])
                    for k in ('sha256','points_sha256')))


def _verify(page, code, cutoff, n):
    if not isinstance(page,dict):
        raise ValueError('DVOL_PAGE_INVALID')
    meta = {k:v for k,v in page.items() if k != 'points'}
    points = page.get('points')
    if (not _metadata_valid(meta,code,cutoff,n) or not isinstance(points,list)
            or not 1 <= len(points) <= (n+4)//5 or meta['points_sha256'] != fingerprint(points)):
        raise ValueError('DVOL_PAGE_INTEGRITY_INVALID')
    last = page['window_end']-n*60
    for row in points:
        if (not isinstance(row,list) or len(row)!=2 or not all(_numeric(v) for v in row)
                or row[0]%300 or not last < row[0] <= page['window_end'] or row[1]<=0):
            raise ValueError('DVOL_POINT_INVALID')
        last = row[0]
    return meta


def _features(data, end):
    if end not in data or end-900 not in data:
        return None
    return dict(zip(NAMES, [data[end]/100.,(data[end]-data[end-900])/100.]))


def live_input(record, *, code, origin, cutoff):
    try:
        meta = _verify(record,code,cutoff,16)
        end, receipt = meta['window_end'],meta['received_ts']
        if (origin%300 or end!=origin-LAG or not 0<=cutoff-origin<300
                or not origin<=receipt<=cutoff or cutoff-receipt>90):
            return None
        values = _features(dict(record['points']),end)
        if values is None:
            return None
        symbol = CURRENCIES[code]+'-DVOL'
        proof = dict(source_verified=True,source_id=f"Deribit:{symbol}:{meta['sha256']}",
                     source_sha256=meta['sha256'],source_instrument=code,measurement_instrument=symbol,
                     observed_ts=end,received_ts=receipt,available_at=receipt,max_age_sec=LAG+300,
                     quality=.75,dependency_group=code+':option_distribution',factor_contract=CONTRACT,
                     forecast_origin_ts=origin,lag_seconds=LAG,index_receipt=record,
                     raw_option_probability_is_physical=False,target_quote_authority=False)
        return dict(features=values,feature_provenance={name:dict(proof) for name in NAMES})
    except (ValueError,TypeError,KeyError,OverflowError,RecursionError):
        return None


def valid_input(features, proof, code, origin, cutoff):
    row = proof.get(NAMES[0]) if isinstance(proof,dict) else None
    if not isinstance(row,dict):
        return False
    return live_input(row.get('index_receipt'),code=code,origin=origin,cutoff=cutoff) == dict(
        features=features,feature_provenance=proof)


def collect(sources,captured,budget_seconds):
    from .mathematical_edge_sources import RequestBudget
    budget = RequestBudget(budget_seconds)
    windows, errors = {}, {}
    for row in sources:
        code = row.get('instrument')
        if (code in CURRENCIES and row.get('provider')=='Binance'
                and row.get('ticker')==CRYPTO_INSTRUMENTS[code].binance_symbol and row.get('bars')):
            latest = max(b['bar_end_ts'] for b in row['bars'])
            if 0 <= captured-latest <= 3*86400 and latest%300 == 0:
                windows[code] = latest-LAG
    pages = {}
    with httpx.Client(follow_redirects=False) as client:
        for i in range(PAGES):
            for code, last in windows.items():
                if code in errors:
                    continue
                try:
                    budget.acquire()
                    page = _fetch(client,code,last-i*MINUTES*60,MINUTES,min(6.,budget.remaining()))
                    pages.setdefault(code,[]).append(page)
                except (httpx.HTTPError,ValueError,RuntimeError,RecursionError) as exc:
                    errors[code] = type(exc).__name__ if isinstance(exc,httpx.HTTPError) else str(exc)[:120]
                    if budget.remaining() <= 0 or (isinstance(exc,httpx.HTTPStatusError)
                            and exc.response.status_code in {403,418,429,451}):
                        return pages, errors
    return pages, errors


def _valid_windows(pages,code,captured,cutoff):
    if not isinstance(pages,list) or not 1<=len(pages)<=PAGES:
        return False
    if not all(_metadata_valid(p,code,cutoff,MINUTES) for p in pages):
        return False
    last = pages[0]['window_end']
    return (0 <= captured-last-LAG <= 3*86400 and
            all(p['window_end']==last-i*MINUTES*60 for i,p in enumerate(pages)))


def archive_valid(model,code,cutoff):
    archive = model.get('crypto_dvol_archive')
    return (code in CURRENCIES and isinstance(archive,dict)
            and archive.get('currency') == CURRENCIES[code] and archive.get('contract_version') == CONTRACT
            and archive.get('historical_first_receipt_known') is False and archive.get('lag_seconds') == LAG
            and archive.get('target_quote_authority') is False and model.get('features_are_captured_receipts') is False
            and model.get('origin_grid') == 'UTC_EPOCH_HORIZON_BOUNDARIES'
            and _valid_windows(archive.get('pages'),code,model['trained_at'],cutoff)
            and all(isinstance(h,dict) and ('head' not in h or h.get('feature_names')==NAMES)
                    for h in model['heads'].values()))


def fit(code,bars,captured,horizons,pages,provenance):
    from .edge_family_market import market_dataset, _fit_family
    try:
        now = time.time()
        if not isinstance(pages,list) or not 1 <= len(pages) <= PAGES:
            raise ValueError('DVOL_HISTORY_UNAVAILABLE')
        meta = [_verify(p,code,now,MINUTES) for p in pages]
        if not _valid_windows(meta,code,captured,now):
            raise ValueError('DVOL_WINDOW_INVALID')
        points = {k:v for p in pages for k,v in p['points']}
        datasets = {}
        for horizon in horizons:
            base = market_dataset(code,'session',bars,captured,horizon,align_utc=True)
            indices, x, groups = [], [], []
            for i, t0 in enumerate(base['times']):
                end = int(t0)-LAG
                obs = _features(points,end)
                if obs is None:
                    continue
                indices.append(i)
                x.append([obs[name] for name in NAMES])
                groups.append((str(end),str(end-900)))
            datasets[horizon] = dict(x=np.asarray(x,dtype=float).reshape((-1,len(NAMES))),
                y=base['y'][indices],times=base['times'][indices],ends=base['ends'][indices],
                groups=groups,feature_names=list(NAMES))
        model = _fit_family(code,'option',bars,captured,horizons,None,None,provenance,
                            datasets_override=datasets,feature_variation_required=True)
        if model.get('status')=='TRAINED':
            model.pop('model_sha256')
            model.update(features_are_captured_receipts=False, origin_grid='UTC_EPOCH_HORIZON_BOUNDARIES',
                historical_feature_availability='ARCHIVED_COMPLETED_INDEX_CANDLES_WITH_5M_LAG',
                crypto_dvol_archive=dict(contract_version=CONTRACT,currency=CURRENCIES[code],
                    lag_seconds=LAG,pages=meta,historical_first_receipt_known=False,target_quote_authority=False))
            model['model_sha256']=fingerprint(model)
        return model
    except (ValueError,KeyError,TypeError,OverflowError,RecursionError) as exc:
        return dict(status='HISTORICAL_FEATURES_UNAVAILABLE',reason=str(exc)[:120],forecast=None)
