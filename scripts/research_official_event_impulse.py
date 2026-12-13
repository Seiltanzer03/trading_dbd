"""Off-host study of completed chart reactions to actual BLS and Fed releases."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from datetime import datetime
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
import numpy as np

from seiltanzer.edge_family_market import _fit_family, market_dataset
from seiltanzer.macro_bls_historical_bootstrap import (
    BLS_ARCHIVE_TEMPLATE, BLS_SCHEDULE_TEMPLATE, _TableTextParser, _parse_calendar_datetime,
)
from seiltanzer.macro_fomc_deterministic_bootstrap import (
    INDEX_TEMPLATE, parse_fomc_index, parse_release_timestamp,
)
from seiltanzer.mathematical_edge import gain, predict
from seiltanzer.mathematical_edge_sources import RequestBudget
from seiltanzer.reference_market_series import validate_reference_series


INSTRUMENTS = ('NAS100', 'SP500', 'XAU')
BLS_RELEASES = {
    'Consumer Price Index': 'cpi', 'Employment Situation': 'empsit',
    'Producer Price Index': 'ppi', 'U.S. Import and Export Price Indexes': 'ximpim',
    'Employment Cost Index': 'eci', 'Job Openings and Labor Turnover Survey': 'jolts',
    'Productivity and Costs': 'prod2',
}
PRODUCTION_RELEASE_TYPES = frozenset(('cpi', 'empsit', 'fomc'))
EASTERN = ZoneInfo('America/New_York')
HORIZON = 15
MAX_PAGE_BYTES = 2_000_000
MAX_RELEASES = 36
RETAINED_RECEIPTS = (Path(__file__).resolve().parents[1] / 'research_fixtures' / 'mathematical_edge'
                     / 'official_event_receipts_2026-12-10.json')
EMBARGO = re.compile(
    r'(?:release\s+is\s+embargoed\s+until|for release)\s+'
    r'(?:USDL[-\s]+\d{2}-\d{4}\s+)?(\d{1,2}:\d{2})\s*([ap])\.?\s*m\.?\s*'
    r'\((ET|EST|EDT)\)\s*(\w+day),?\s*(\w+ \d{1,2},\s*20\d{2})', re.I,
)


def bls_schedule(html, start, end):
    """Use the calendar to locate dated articles, never as publication proof."""
    parser = _TableTextParser()
    parser.feed(html)
    candidates = set()
    for row in parser.rows:
        if len(row) < 3:
            continue
        slug = next((slug for label, slug in BLS_RELEASES.items() if row[2].startswith(label)), None)
        scheduled = _parse_calendar_datetime(row[0], row[1]) if slug else None
        if scheduled is not None and start <= scheduled <= end:
            day = datetime.fromtimestamp(scheduled, EASTERN).strftime('%m%d%Y')
            candidates.add((scheduled, slug, day, BLS_ARCHIVE_TEMPLATE.format(slug=slug, date_code=day)))
    return candidates


def bls_publication(html, date_code):
    parser = _TableTextParser()
    parser.feed(html)
    match = EMBARGO.search(' '.join(parser.text_parts))
    if match is None:
        raise ValueError('BLS_ARCHIVE_EMBARGO_TIME_NOT_FOUND')
    clock, period, zone, weekday, date = match.groups()
    published = _parse_calendar_datetime(date, f'{clock} {period}M')
    if published is None:
        raise ValueError('BLS_ARCHIVE_EMBARGO_TIME_INVALID')
    local = datetime.fromtimestamp(published, EASTERN)
    if (local.strftime('%m%d%Y') != date_code or local.strftime('%A').lower() != weekday.lower()
            or zone.upper() not in ('ET', local.tzname())):
        raise ValueError('BLS_ARCHIVE_EMBARGO_DATE_MISMATCH')
    return published


def collect_publications(start, end):
    """Fetch only official dated releases, under one runner time/size bound."""
    budget = RequestBudget(45.)
    denied, errors, candidates, releases = set(), {}, set(), []

    def fetch(url):
        host = urlsplit(url).hostname
        if host in denied:
            errors[url] = 'OFFICIAL_EVENT_HOST_DENIED'
            return None
        if budget.remaining() <= 0:
            errors[url] = 'OFFICIAL_EVENT_TIME_BUDGET_EXHAUSTED'
            return None
        try:
            budget.acquire()
            with client.stream('GET', url, timeout=min(6., budget.remaining())) as response:
                response.raise_for_status()
                body = bytearray()
                for chunk in response.iter_bytes():
                    if budget.remaining() <= 0 or len(body) + len(chunk) > MAX_PAGE_BYTES:
                        raise ValueError('OFFICIAL_EVENT_BODY_OR_DEADLINE_BOUND')
                    body.extend(chunk)
            received = time.time()
            try:
                html = body.decode('utf-8-sig')
            except UnicodeDecodeError:
                html = body.decode('windows-1252')
            errors.pop(url, None)
            return html, received, sha256(body).hexdigest()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            errors[url] = f'HTTP_{status}'
            if status in {403, 429, 451}:
                denied.add(host)
        except (httpx.RequestError, RuntimeError, ValueError) as exc:
            errors[url] = type(exc).__name__
        return None

    def manifest(url):
        result = fetch(url)
        if result is None and errors.get(url) in {'ReadTimeout', 'ConnectTimeout'} and budget.remaining() > 5:
            result = fetch(url)
        return result

    with httpx.Client(follow_redirects=False) as client:
        years = range(datetime.fromtimestamp(start, EASTERN).year, datetime.fromtimestamp(end, EASTERN).year + 1)
        for year in years:
            calendar = manifest(BLS_SCHEDULE_TEMPLATE.format(year=year))
            if calendar:
                candidates.update(bls_schedule(calendar[0], start, end))
            index = manifest(INDEX_TEMPLATE.format(year=year))
            if index:
                for spec in parse_fomc_index(index[0]):
                    local = datetime.strptime(spec.date_code, '%Y%m%d').replace(tzinfo=EASTERN)
                    if start-86400 < local.timestamp() <= end:
                        candidates.add((local.timestamp(), 'fomc', spec.date_code, spec.source_url))
        for _, kind, day, url in sorted(candidates, reverse=True)[:MAX_RELEASES]:
            record = fetch(url)
            if record is None:
                continue
            html, received, digest = record
            try:
                published = (parse_release_timestamp(html, date_code=day) if kind == 'fomc'
                             else bls_publication(html, day))
            except ValueError as exc:
                errors[url] = str(exc)[:96]
                continue
            if start <= published <= min(end, received) and published % 300 == 0:
                releases.append({'kind':kind, 'published_at':published, 'received_at':received,
                                 'source_url':url, 'body_sha256':digest})
    return sorted(releases, key=lambda row: (row['published_at'], row['kind'])), errors


def retained_publications(path, start, end, cutoff):
    with path.open('rb') as handle:
        raw = handle.read(16_001)
    if len(raw) > 16_000:
        raise ValueError('OFFICIAL_EVENT_RETAINED_RECEIPTS_OVER_BOUND')
    packet = json.loads(raw)
    rows = packet.get('releases')
    if (packet.get('contract_version') != 'retained-official-event-receipts-v1'
            or not isinstance(rows, list) or len(rows) > MAX_RELEASES):
        raise ValueError('OFFICIAL_EVENT_RETAINED_RECEIPTS_INVALID')
    result = []
    for row in rows:
        stamp, receipt = row['published_at'], row['received_at']
        if (type(stamp) not in (int, float) or type(receipt) not in (int, float)
                or not 0 < stamp <= receipt <= cutoff or stamp % 300
                or re.fullmatch('[a-f0-9]{64}', row['body_sha256']) is None):
            raise ValueError('OFFICIAL_EVENT_RETAINED_CLOCK_OR_DIGEST_INVALID')
        local = datetime.fromtimestamp(stamp, EASTERN)
        kind = row['kind']
        if kind == 'fomc':
            url = f'https://www.federalreserve.gov/newsevents/pressreleases/monetary{local:%Y%m%d}a.htm'
        elif kind in BLS_RELEASES.values():
            url = BLS_ARCHIVE_TEMPLATE.format(slug=kind, date_code=local.strftime('%m%d%Y'))
        else:
            raise ValueError('OFFICIAL_EVENT_RETAINED_TYPE_INVALID')
        if url != row['source_url']:
            raise ValueError('OFFICIAL_EVENT_RETAINED_URL_INVALID')
        if start <= stamp <= end:
            result.append({**row, 'retained_receipt':True})
    return result


def merge_publications(retained, fetched):
    selected, conflicts = {}, set()
    for row in (*retained, *fetched):
        url = row['source_url']
        previous = selected.get(url)
        if previous is not None and previous['published_at'] != row['published_at']:
            conflicts.add(url)
        elif previous is None or 'retained_receipt' not in row:
            selected[url] = row
    releases = [row for url, row in selected.items() if url not in conflicts]
    return sorted(releases, key=lambda row: (row['published_at'],row['kind'])), sorted(conflicts)


def event_dataset(source, cutoff, publications):
    """Each row uses bars completed before its origin and one release group."""
    stamps = sorted({row['published_at'] for row in publications})
    base = market_dataset(source['instrument'], 'session', source['bars'], cutoff, HORIZON)
    prices = {bar['bar_end_ts']: bar['close'] for bar in source['bars']}
    indices, features, groups = [], [], []
    for i, origin in enumerate(base['times']):
        index = bisect_right(stamps, origin) - 1
        if index < 0:
            continue
        stamp = stamps[index]
        age = origin - stamp
        if not 600 <= age < 14400 or index + 1 < len(stamps) and stamps[index+1] <= base['ends'][i]:
            continue
        closes = [prices.get(t) for t in range(int(stamp)-3600, int(stamp)+301, 300)]
        if None in closes:
            continue
        changes = np.diff(np.log(closes))
        prior_rms = math.sqrt(float(np.mean(changes[:-1]**2)))
        impulse = math.log1p(abs(changes[-1]) / max(2e-5, prior_rms))
        indices.append(i)
        features.append([age/3600., impulse])
        groups.append((str(int(stamp)),))
    return dict(x=np.asarray(features).reshape(-1, 2), y=base['y'][indices], times=base['times'][indices],
                ends=base['ends'][indices], groups=groups,
                feature_names=['event.release_age_hours', 'event.first_5m_impulse'])


def evaluate(source, cutoff, publications):
    code = source['instrument']
    data = event_dataset(source, cutoff, publications)
    stamp_by_window = np.array([int(group[0]) for group in data['groups']])
    provenance = {key: source[key] for key in ('provider', 'ticker', 'source_sha256', 'received_ts')}
    fit_args = (code, 'event', source['bars'], cutoff, (HORIZON,), None, None, provenance)
    # Choose the grid once before scoring. A release supplies multiple 15m
    # windows, so the first origin of its group must start each new fold.
    boundaries = []
    if len(stamp_by_window):
        for fraction in (.4, .55, .7, .8):
            group = stamp_by_window[int(len(stamp_by_window) * fraction)]
            start = np.searchsorted(stamp_by_window, group, side='left')
            boundaries.append(float(data['times'][start]))
    options = dict(boundaries_override=boundaries, feature_variation_required=True)
    model = _fit_family(*fit_args, datasets_override={HORIZON: data}, **options)
    result = {'status':model['status'], 'observation_n':len(stamp_by_window),
              'release_n':len(set(stamp_by_window)), 'source':provenance,
              'validation_time_boundaries':boundaries}
    fit = model.get('heads', {}).get('movement', {})
    if 'head' not in fit:
        return {**result, 'reason':model.get('reason') or fit.get('reason')}
    timing_data = {**data, 'x':data['x'][:, :1], 'feature_names':data['feature_names'][:1]}
    timing_model = _fit_family(*fit_args, datasets_override={HORIZON: timing_data}, **options)
    timing_gain = timing_model.get('heads', {}).get('movement', {}).get('test_gain_mbit')
    mask = data['times'] >= fit['test_start_ts']
    head = fit['head']
    rows = []
    wired_stamps = {int(row['published_at']) for row in publications if row['kind'] in PRODUCTION_RELEASE_TYPES}
    for stamp in np.unique(stamp_by_window[mask]):
        group = mask & (stamp_by_window == stamp)
        rows.append({'published_at':int(stamp), 'test_n':int(group.sum()),
                     'gain_mbit':gain(data['y'][group, 1], predict(head, data['x'][group]), head['baseline'])})
    wired = mask & np.isin(stamp_by_window, sorted(wired_stamps))
    return {**result, 'test_n':fit['test_n'], 'test_gain_mbit':fit['test_gain_mbit'],
            'timing_only_test_gain_mbit':timing_gain,
            'incremental_impulse_test_gain_mbit':fit['test_gain_mbit']-timing_gain if timing_gain is not None else None,
            'validation_gains_mbit':fit['validation_gains_mbit'], 'test_releases':rows,
            'historical_movement_support':fit['working_supported'],
            'production_release_type_test_n':int(wired.sum()),
            'production_release_type_test_gain_mbit':(
                gain(data['y'][wired, 1], predict(head,data['x'][wired]),head['baseline']) if wired.any() else None),
            'target':'ABS_15M_LOG_RETURN_GREATER_THAN_0_0002'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sources', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cutoff = time.time()
    with args.sources.open('rb') as files:
        raw = files.read(100_000_001)
    if len(raw) > 100_000_000:
        raise ValueError('REFERENCE_RESEARCH_SOURCE_OVER_BOUND')
    packet = json.loads(raw)
    sources = [source for source in packet.get('family_target_sources', [])
               if isinstance(source, dict) and source.get('instrument') in INSTRUMENTS
               and validate_reference_series(source, source['instrument'], cutoff, training=True) is None
               and source['received_ts'] <= cutoff]
    report = {'contract_version':'official-release-chart-impulse-research-v1', 'cutoff_ts':cutoff,
              'historical_publication_reconstruction':True, 'consensus_available':False,
              'surprise_computed':False, 'runtime_admission':False, 'instruments':{}}
    if sources:
        start = max(cutoff - 120*86400, min(source['bars'][0]['bar_end_ts'] for source in sources))
        end = max(source['observed_ts'] for source in sources)
        fetched, errors = collect_publications(start, end)
        retained = retained_publications(RETAINED_RECEIPTS, start, end, cutoff)
        releases, conflicts = merge_publications(retained, fetched)
        report.update(releases=releases, collection_errors=errors, publication_conflicts=conflicts,
                      retained_release_n=sum(row.get('retained_receipt') is True for row in releases),
                      instruments={source['instrument']:evaluate(source, cutoff, releases) for source in sources})
    else:
        report['reason'] = 'CURRENT_EXACT_CHART_ARCHIVE_UNAVAILABLE'
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + '\n')
    print('OFFICIAL_EVENT_IMPULSE_RESEARCH', len(report.get('releases', ())),
          {code:row.get('observation_n', 0) for code,row in report['instruments'].items()})


if __name__ == '__main__':
    main()
