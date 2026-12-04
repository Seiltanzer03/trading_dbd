"""Off-host retention of completed family reference bars."""

import re

from .mathematical_edge import fingerprint
from .reference_market_series import MAX_TRAINING_BARS, SYMBOLS, number, validate_reference_series

CONTRACT = 'configured-family-reference-history-5m-v1'
MAX_ARCHIVES = 4
MAX_HISTORY_AGE_SEC = 120 * 86400
MAX_CONFLICTS = 1024


def history_proof_valid(source):
    history = source['training_history']
    if not isinstance(history, dict):
        return False
    inputs = history.get('inputs')
    conflicts = history.get('excluded_conflict_ends')
    if (history.get('contract_version') != CONTRACT or history.get('gaps_filled') is not False
            or history.get('merged_source_sha256') != source.get('source_sha256')
            or not isinstance(inputs, list) or not 2 <= len(inputs) <= 1 + MAX_ARCHIVES
            or not isinstance(conflicts, list) or len(conflicts) > MAX_CONFLICTS):
        return False
    if any(number(end) is None or end <= 0 or end % 300 for end in conflicts):
        return False
    if conflicts != sorted(set(conflicts)):
        return False
    for item in inputs:
        if not isinstance(item, dict) or not isinstance(item.get('source_sha256'), str):
            return False
        if re.fullmatch('[0-9a-f]{64}', item['source_sha256']) is None:
            return False
        first, last, started, received = (
            number(item.get(key)) for key in
            ('first_bar_end_ts', 'last_bar_end_ts', 'request_started_ts', 'received_ts')
        )
        if None in (first, last, started, received) or not 0 < first <= last <= started <= received:
            return False
    return history.get('proof_sha256') == fingerprint(
        {key: value for key, value in history.items() if key != 'proof_sha256'}
    )


def _index_batch(sources):
    if not isinstance(sources, list) or len(sources) > len(SYMBOLS):
        return {}
    indexed = {}
    for source in sources:
        code = source.get('instrument') if isinstance(source, dict) else None
        if isinstance(code, str) and code in SYMBOLS:
            indexed[code] = None if code in indexed else source
    return indexed


def _merge_series(sources, captured):
    newest = max(sources, key=lambda source: source['request_started_ts'])
    if len(sources) == 1:
        return newest

    floor = captured - MAX_HISTORY_AGE_SEC
    conflicts = {
        end for source in sources
        for end in (source.get('training_history') or {}).get('excluded_conflict_ends', ())
        if end > floor
    }
    bars = {}
    for source in sources:
        for bar in source['bars']:
            end = bar['bar_end_ts']
            if end <= floor or end in conflicts:
                continue
            if end in bars and bars[end] != bar:
                conflicts.add(end)
                del bars[end]
            else:
                bars[end] = bar
    if not bars or len(conflicts) > MAX_CONFLICTS:
        return newest
    retained = [bars[end] for end in sorted(bars)[-MAX_TRAINING_BARS:]]
    conflicts = sorted(conflicts)
    digest = fingerprint(retained)
    history = {
        'contract_version': CONTRACT,
        'gaps_filled': False,
        'merged_source_sha256': digest,
        'excluded_conflict_ends': conflicts,
        'inputs': [{
            'source_sha256': source['source_sha256'],
            'request_started_ts': source['request_started_ts'],
            'received_ts': source['received_ts'],
            'first_bar_end_ts': source['bars'][0]['bar_end_ts'],
            'last_bar_end_ts': source['bars'][-1]['bar_end_ts'],
        } for source in sources],
    }
    history['proof_sha256'] = fingerprint(history)
    return {**newest, 'bars': retained, 'source_sha256': digest,
            'observed_ts': retained[-1]['bar_end_ts'], 'training_history': history}


def merge_reference_history(current, archives, captured):
    """Keep recorded same-symbol bars and discard ambiguous timestamps."""
    fresh = _index_batch(current)
    prior = [_index_batch(batch) for batch in archives[:MAX_ARCHIVES]]
    result = []
    for code in SYMBOLS:
        sources = []
        latest = fresh.get(code)
        if validate_reference_series(latest, code, captured) is None:
            sources.append(latest)
        for batch in prior:
            source = batch.get(code)
            if (validate_reference_series(source, code, captured, training=True) is None
                    and source['received_ts'] <= captured
                    and source['observed_ts'] > captured - MAX_HISTORY_AGE_SEC):
                sources.append(source)
        if sources:
            result.append(_merge_series(sources, captured))
    return result
