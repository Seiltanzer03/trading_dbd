"""Fit the macro family on official daily yields using the live curve's units."""

from bisect import bisect_right
from hashlib import sha256
import re
import time

import numpy as np

from .edge_discovery.rates import _month_keys, parse_treasury_daily_csv, treasury_month_url
from .edge_family_treasury_factors import MAX_AGE, treasury_observation
from .mathematical_edge import fingerprint, number
from .real_input_integrity import simulated_evidence


INSTRUMENTS = frozenset(('NAS100', 'SP500', 'XAU'))
CONTRACT = 'official-treasury-daily-macro-response-v1'
AVAILABILITY = 'NEXT_UTC_DAY_BOUND_ACTUAL_ARCHIVE_RECEIPT_RETAINED'
FEATURES = {
    'macro.treasury_2y_pct': 'carry.us02y_yield_pct',
    'macro.treasury_2s10s_pp': 'carry.curve_2s10s_pp',
}
MAX_FILES = 4
MAX_CSV_BYTES = 64_000


def collect_treasury_archive(cutoff, *, budget_seconds):
    """Fetch only the bounded official monthly files on the research runner."""
    import httpx
    from .mathematical_edge_sources import RequestBudget

    budget = RequestBudget(budget_seconds)
    records, errors = [], {}
    with httpx.Client(follow_redirects=False) as client:
        for month in reversed(_month_keys(cutoff - 60 * 86400, cutoff)):
            url = treasury_month_url(month)
            try:
                budget.acquire()
                with client.stream('GET', url, timeout=min(6., budget.remaining())) as response:
                    response.raise_for_status()
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        if len(body) + len(chunk) > MAX_CSV_BYTES:
                            raise ValueError('TREASURY_ARCHIVE_RESPONSE_OVER_BOUND')
                        body.extend(chunk)
                records.append({
                    'month': month, 'url': url, 'sha256': sha256(body).hexdigest(),
                    'received_at': time.time(), 'csv': body.decode('utf-8'),
                })
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                errors[month] = type(exc).__name__
                if budget.remaining() <= 0 or (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code in {403, 429, 451}
                ):
                    break
    return records, errors


def _file_valid(record, received_by):
    if not isinstance(record, dict):
        return False
    month = record.get('month')
    receipt = number(record.get('received_at'))
    digest = record.get('sha256')
    return (
        isinstance(month, str)
        and re.fullmatch(r'20[0-9]{2}(?:0[1-9]|1[0-2])', month) is not None
        and record.get('url') == treasury_month_url(month)
        and receipt is not None and 0 < receipt <= received_by
        and isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest) is not None
    )


def verified_treasury_archive(records, *, received_by):
    if not isinstance(records, list) or not 1 <= len(records) <= MAX_FILES or simulated_evidence(records):
        raise ValueError('TREASURY_ARCHIVE_RECORDS_INVALID')
    rates, files, months = [], [], set()
    for record in records:
        if not _file_valid(record, received_by) or record['month'] in months:
            raise ValueError('TREASURY_ARCHIVE_IDENTITY_INVALID')
        month = record['month']
        months.add(month)
        csv = record.get('csv')
        if not isinstance(csv, str) or not 0 < len(csv) <= MAX_CSV_BYTES:
            raise ValueError('TREASURY_ARCHIVE_CSV_INVALID')
        raw = csv.encode('utf-8')
        if len(raw) > MAX_CSV_BYTES or sha256(raw).hexdigest() != record['sha256']:
            raise ValueError('TREASURY_ARCHIVE_DIGEST_MISMATCH')
        rows = parse_treasury_daily_csv(csv.removeprefix('\ufeff'))
        if any(
            time.strftime('%Y%m', time.gmtime(row.source_date_ts)) != month
            or row.source_date_ts > record['received_at']
            or not -100 <= row.us02y <= 100 or not -100 <= row.us10y <= 100
            for row in rows
        ):
            raise ValueError('TREASURY_ARCHIVE_OBSERVATION_INVALID')
        rates.extend(rows)
        files.append({key: record[key] for key in ('month', 'url', 'sha256', 'received_at')})
    return tuple(sorted(rates, key=lambda row: row.asof)), tuple(files)


def _dataset(code, bars, cutoff, horizon, rates):
    from .edge_family_market import market_dataset

    base = market_dataset(code, 'session', bars, cutoff, horizon)
    asofs = [row.asof for row in rates]
    indices, values, groups = [], [], []
    for i, origin in enumerate(base['times']):
        pos = bisect_right(asofs, origin) - 1
        if pos < 0 or origin - asofs[pos] >= MAX_AGE:
            continue
        row = rates[pos]
        indices.append(i)
        values.append([row.us02y, row.curve_2s10s])
        groups.append(('treasury-date:' + row.source_date,))
    return {
        'x': np.asarray(values, dtype=float).reshape((-1, len(FEATURES))),
        'y': base['y'][indices], 'times': base['times'][indices],
        'ends': base['ends'][indices], 'groups': groups, 'feature_names': list(FEATURES),
    }


def fit_treasury_macro(code, bars, cutoff, horizons, archive, source):
    """Freeze historical eligibility before scoring the held-out period."""
    from .edge_family_market import _fit_family

    rates, files = archive
    datasets = {h: _dataset(code, bars, cutoff, h, rates) for h in horizons}
    fit_args = (code, 'macro', bars, cutoff, horizons, None, None, source)
    selected = _fit_family(*fit_args, datasets_override=datasets,
                           feature_variation_required=True, pretest_selection_only=True)
    if selected['status'] != 'PRETEST_SELECTED':
        return None
    result = _fit_family(*fit_args, datasets_override=datasets, feature_variation_required=True)
    if result['status'] == 'TRAINED':
        result.update(
            features_are_captured_receipts=False,
            historical_feature_availability=AVAILABILITY,
            treasury_macro_archive={
                'contract_version': CONTRACT, 'files': list(files),
                'retrospective_publication_archive': True,
            },
        )
        result.pop('model_sha256')
        result['model_sha256'] = fingerprint(result)
    return result


def archive_provenance_valid(model, code, cutoff):
    from .reference_market_series import model_source_valid

    proof = model.get('treasury_macro_archive')
    if not isinstance(proof, dict):
        return False
    files = proof.get('files')
    heads = model.get('heads')
    return (
        code in INSTRUMENTS and model_source_valid(model.get('source'), code)
        and model.get('features_are_captured_receipts') is False
        and model.get('historical_feature_availability') == AVAILABILITY
        and proof.get('contract_version') == CONTRACT
        and proof.get('retrospective_publication_archive') is True
        and isinstance(files, list) and 1 <= len(files) <= MAX_FILES
        and all(_file_valid(record, cutoff) for record in files)
        and len({record['month'] for record in files}) == len(files)
        and isinstance(heads, dict)
        and all(isinstance(head, dict) and ('head' not in head or head.get('feature_names') == list(FEATURES))
                for head in heads.values())
    )


def live_treasury_macro(block, *, code, cutoff):
    if code not in INSTRUMENTS:
        return None
    observed = treasury_observation(block, code=code, cutoff=cutoff)
    if observed is None:
        return None
    return {
        'features': {name: observed['features'][source] for name, source in FEATURES.items()},
        'feature_provenance': {name: observed['feature_provenance'][source] for name, source in FEATURES.items()},
    }
