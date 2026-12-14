"""Timing-only historical evidence, never a current macro observation or PMI."""
from datetime import datetime
import re
from zoneinfo import ZoneInfo

from .macro_ism_historical_bootstrap import (
    ISM_HISTORICAL_BOOTSTRAP_VERSION, ISM_RELEASE_CALENDAR_URL,
    _candidate_roundup_urls, _direct_report_url, _previous_period, _sha,
)
from .mathematical_edge import fingerprint

# Canonical retained_publications() subset of official_event_receipts_2026-12-10.
# The serving process can check its identity without reading runner fixtures.
BLS_PIN = '416189e68b16186e391833c5d239696ff5b299ee4497e5a0a98d0c18d8fd5638'
BLS_KINDS = {'cpi': 'CPI', 'empsit': 'NFP'}
ISM_KINDS = ('ISM_MANUFACTURING', 'ISM_SERVICES')
EASTERN = ZoneInfo('America/New_York')
CONTRACT = 'historical-release-timing-receipts-v1'


def _ism_valid(row, captured):
    if not isinstance(row, dict) or not isinstance(row.get('period'), str):
        return False
    family, period = row.get('family'), row.get('period')
    stamp, fetched = row.get('published_at'), row.get('fetched_at')
    sha = row.get('source_sha256')
    if (family not in ISM_KINDS or row.get('contract_version') != ISM_HISTORICAL_BOOTSTRAP_VERSION
            or type(stamp) not in (int, float) or type(fetched) not in (int, float)
            or not captured - 120*86400 <= stamp <= fetched <= captured or stamp % 300
            or not isinstance(sha, str) or not re.fullmatch('[a-f0-9]{64}', sha)
            or row.get('release_id') != 'macro-ism-hist-' + _sha(f'{family}|{period}|{stamp:.6f}|{sha}')[:28]):
        return False
    local = datetime.fromtimestamp(stamp, EASTERN)
    if (local.strftime('%H:%M') != '10:00' or period != _previous_period(local.strftime('%Y-%m'))
            or row.get('publication_date') != local.strftime('%Y-%m-%d')):
        return False
    keys = {'family','period','published_at','fetched_at','release_id','source_sha256',
            'source_url','contract_version','source_kind','publication_date'}
    if row.get('source_kind') == 'OFFICIAL_DATED_ROUNDUP_POST_RELEASE_REPRODUCTION':
        return set(row) == keys and row.get('source_url') in _candidate_roundup_urls(family, period)
    calendar = row.get('release_calendar_source_sha256')
    return (set(row) == keys | {'release_calendar_source_sha256','release_calendar_source_url'}
            and row.get('source_kind') == 'OFFICIAL_MONTHLY_REPORT_WITH_OFFICIAL_RELEASE_CALENDAR'
            and row.get('source_url') == _direct_report_url(family, period)
            and row.get('release_calendar_source_url') == ISM_RELEASE_CALENDAR_URL
            and isinstance(calendar, str) and re.fullmatch('[a-f0-9]{64}', calendar) is not None)


def timing_receipts(bls, ism, captured):
    """Deduplicate by release month. Two dates for one report block that month."""
    if (not isinstance(bls, list) or len(bls) != 4 or fingerprint(bls) != BLS_PIN
            or any(row['received_at'] > captured for row in bls)):
        bls = []
    grouped = {}
    if isinstance(ism, list) and len(ism) <= 64:
        for row in ism:
            if _ism_valid(row, captured):
                grouped.setdefault((row['family'],row['period']), []).append(row)
    retained = [min(rows, key=lambda r:(r['fetched_at'],r['release_id']))
                for _, rows in sorted(grouped.items()) if len({r['published_at'] for r in rows}) == 1]
    return dict(contract_version=CONTRACT, bls=bls, ism=retained, raw_html_revalidated=False,
                historical_timing_only=True, prospective_observation=False, production_authority=False)


def valid_proof(proof, captured):
    if not isinstance(proof, dict) or not (proof.get('bls') or proof.get('ism')):
        return False
    try:
        return proof == timing_receipts(proof.get('bls'), proof.get('ism'), captured)
    except (ValueError, TypeError, RecursionError, OverflowError):
        return False


def supplemental_times(archive, proof):
    """The validated bundle wins, including over a conflicting receipt date."""
    from .edge_family_event_archive import archive_event_state
    def key(kind, stamp):
        return kind, datetime.fromtimestamp(stamp, EASTERN).strftime('%Y-%m')
    occupied = set()
    for stamp in archive.published_release_times():
        state = archive_event_state(archive, stamp)
        if state is not None:
            for kind in (*BLS_KINDS.values(), *ISM_KINDS):
                if state['features']['event.official_release_is_' + kind]:
                    occupied.add(key(kind, stamp))
    rows = [(r['published_at'], BLS_KINDS[r['kind']]) for r in proof['bls']]
    rows.extend((r['published_at'], r['family']) for r in proof['ism'])
    return sorted((stamp, kind) for stamp, kind in rows
                  if archive.captured_ts-120*86400 <= stamp <= archive.source_window_end
                  and key(kind, stamp) not in occupied)
