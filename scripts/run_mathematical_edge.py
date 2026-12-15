#!/usr/bin/env python3
"""Bounded off-host search on actual bars, with a complete instrument matrix."""
import argparse
import json
import time
from pathlib import Path
from seiltanzer.config import ALL_INSTRUMENTS
from seiltanzer.mathematical_edge import (
    CONTRACT, SEARCH_HORIZONS, TARGET_CONTRACT, fingerprint, number, train_instrument,
)


def _fresh_sources(captured_ts):
    """Fetch independently; one unavailable provider series does not stop others."""
    from seiltanzer.mathematical_edge_sources import collect_fresh_sources
    sources, errors, _ = collect_fresh_sources(captured_ts)
    return sources, errors


def _validated_bars(raw, captured_ts):
    """Finite OHLC and one observation per completed timestamp; never fill gaps."""
    if not isinstance(raw, list) or len(raw) > 20000:
        raise ValueError('source bars must be a list of at most 20000 observations')
    unique = {}
    exclusions = {'future_or_unfinished': 0, 'invalid_ohlc': 0, 'duplicate_timestamp': 0}
    for row in raw:
        if not isinstance(row, dict):
            exclusions['invalid_ohlc'] += 1
            continue
        end = number(row.get('bar_end_ts'))
        values = [number(row.get(key)) for key in ('open', 'high', 'low', 'close')]
        if end is None or any(value is None or value <= 0 for value in values):
            exclusions['invalid_ohlc'] += 1
            continue
        open_, high, low, close = values
        if low > min(open_, close) or high < max(open_, close) or high < low:
            exclusions['invalid_ohlc'] += 1
            continue
        if end > captured_ts:
            exclusions['future_or_unfinished'] += 1
            continue
        clean = {'bar_end_ts': end, 'open': open_, 'high': high, 'low': low, 'close': close}
        if end in unique:
            if unique[end] != clean:
                raise ValueError('conflicting duplicate source bar')
            exclusions['duplicate_timestamp'] += 1
        unique[end] = clean
    return [unique[end] for end in sorted(unique)], exclusions


def _instrument_matrix(rows, sources, captured_ts):
    metadata = {source['instrument']: source for source in sources}
    matrix = {}
    for code, instrument in ALL_INSTRUMENTS.items():
        row = rows[code]
        source = metadata.get(code, {})
        cutoff = number(row.get('training_cutoff'))
        age = (captured_ts - cutoff) / 86400 if cutoff is not None else None
        supported = [name for name, diag in row.get('diagnostics', {}).items()
                     if diag.get('working_supported')]
        path_heads = row.get('path_heads') or {}
        admission = None
        if instrument.asset_class == 'crypto':
            from seiltanzer.mathematical_edge import crypto_training_source_admission
            admission = crypto_training_source_admission({'sources': sources}, row, code)
        matrix[code] = {
            'configured_price_source': instrument.price_label,
            'historical_ticker': source.get('ticker') or source.get('cached_ticker') or instrument.yahoo,
            'source_available': bool(source), 'status': row['status'],
            'reason': row.get('reason'), 'search_completed': bool(row.get('search_completed')),
            'requested_horizons_minutes': row.get('requested_horizons_minutes', []),
            'searched_horizons_minutes': [int(h) for h, value in row.get('candidate_audit', {}).items()
                                        if value.get('status') == 'VALIDATED_FOR_SELECTION'],
            'selected_horizon_minutes': row.get('horizon_minutes'), 'supported_heads': supported,
            'path_targets': {name: {'status': value['status'], 'working_supported': value['working_supported'],
                                   'horizon_minutes': value.get('horizon_minutes'),
                                   'gain_mbit': value.get('gain_mbit'), 'test_n': value.get('test_n'),
                                   'search_completed': value['search_completed']}
                             for name, value in path_heads.items()},
            'management_role': ('DIRECTION_SOFT_RANKING' if 'direction' in supported else
                                'TIME_STOP_REDUCE_TAKE_ONLY' if 'movement' in supported else
                                'GENERIC_PATH_MANAGEMENT' if any(value['working_supported'] for value in path_heads.values()) else 'NO_WEIGHT'),
            'training_price_source_admission': admission,
            'training_age_days': round(age, 2) if age is not None else None,
            'training_age_multiplier': round(max(0., 1-age/90), 6) if age is not None else 0.,
            'training_too_old_for_runtime': age is not None and age >= 90,
            'not_broker_execution_bars': source.get('not_broker_execution_bars', True),
            'net_economic_proof': False,
            'historical_provider': source.get('provider') or source.get('cached_provider'),
            'source_coverage': source.get('coverage'),
            'collection_fallback': source.get('collection_fallback'),
            'fresh_collection_errors': source.get('fresh_collection_errors', []),
            'source_semantics': source.get('source_semantics') or source.get('cached_semantics'),
        }
        if admission is not None and not admission['available'] and (supported or any(
                value.get('working_supported') for value in path_heads.values())):
            matrix[code]['management_role'] = 'DIAGNOSTIC_ONLY_PRICE_SERIES_MAPPING_UNVALIDATED'
    return matrix


def build_report(sources, errors, captured_ts, horizons=SEARCH_HORIZONS, *, family_history=None,
                 macro_archive=None,previous_family_reports=None,related_sources=None,family_target_sources=None,
                 futures_flow_sources=None, crypto_oi_sources=None, crypto_dvol_sources=None, treasury_archive=None, event_receipts=None, event_series=None):
    rows, audited_sources = {}, []
    errors = dict(errors)
    for source in sources:
        code = source.get('instrument')
        if code not in ALL_INSTRUMENTS:
            errors[str(code)] = 'INSTRUMENT_NOT_CONFIGURED'
            continue
        if code in rows:
            raise ValueError(f'duplicate source instrument: {code}')
        try:
            bars, exclusions = _validated_bars(source.get('bars'), captured_ts)
            rows[code] = train_instrument(code, bars, captured_ts, horizons=horizons)
            audited_sources.append({k: value for k, value in source.items() if k not in {'bars','trade_flow_history','event_window_bars'}} | {
                'bar_count': len(bars), 'validated_bars_sha256': fingerprint(bars),
                'bar_exclusions': exclusions,
                'first_bar_end_ts': bars[0]['bar_end_ts'] if bars else None,
                'last_bar_end_ts': bars[-1]['bar_end_ts'] if bars else None,
            })
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            errors[code] = f'INVALID_SOURCE_OR_TRAINING_ERROR: {type(exc).__name__}: {str(exc)[:300]}'
    for code in ALL_INSTRUMENTS:
        rows.setdefault(code, {
            'instrument': code, 'status': 'UNRESOLVED',
            'reason': errors.get(code, 'SOURCE_BARS_UNAVAILABLE'), 'weight_fraction': 0.,
            'search_completed': False, 'requested_horizons_minutes': list(horizons),
            'candidate_audit': {}, 'net_economic_proof': False,
        })
    from seiltanzer.mathematical_edge_archive import replay_frozen_fx_rule
    from seiltanzer.edge_family_market import train_market_families
    family_models = train_market_families(sources, captured_ts, horizons=horizons,
        feature_history=family_history,macro_archive=macro_archive,related_sources=related_sources,
        family_target_sources=family_target_sources,futures_flow_sources=futures_flow_sources,crypto_oi_sources=crypto_oi_sources,
        crypto_dvol_sources=crypto_dvol_sources,
        treasury_archive=treasury_archive, event_receipts=event_receipts, event_series=event_series)
    from seiltanzer.edge_family_model_retention import retain_fitted_families
    family_models,model_continuity=retain_fitted_families(family_models,previous_family_reports or [],captured_ts)
    return {
        'contract_version': CONTRACT, 'created_ts': captured_ts, 'instruments': rows,
        'production_authority': False, 'automatic_execution': False,
        'family_market_models': family_models,
        'family_reference_sources':[{k:s.get(k) for k in ('instrument','provider','ticker','interval',
            'received_ts','observed_ts','source_sha256','reference_scope')} | {
                'bar_count':len(s.get('bars',[])),
                'first_bar_end_ts':s['bars'][0]['bar_end_ts'] if s.get('bars') else None,
                'archive_input_count':len((s.get('training_history') or {}).get('inputs', ())),
                'excluded_conflicts':len((s.get('training_history') or {}).get('excluded_conflict_ends', ())),
            }
            for s in family_target_sources or [] if isinstance(s,dict)],
        'family_model_continuity':model_continuity,
        'historical_macro_source': ({'available':True,**macro_archive.summary()} if macro_archive is not None
            else {'available':False,'reason':'OFFICIAL_MACRO_ARCHIVE_NOT_REQUESTED'}),
        'family_market_model_summary': {
            'current_run_fitted_models':model_continuity['current_run_fitted'],
            'retained_fitted_models':model_continuity['retained_fitted'],
            'trained_models': sum(row.get('status') == 'TRAINED' for rows in family_models.values() for row in rows.values()),
            'working_supported_models': sum(any(head.get('working_supported') for head in row.get('heads', {}).values())
                for rows in family_models.values() for row in rows.values()),
            'market_forecast_not_net_action_profit': True,
        },
        'user_policy': 'PERSONAL_WORKING_EVIDENCE_BOUNDED_SOFT_RANKING', 'source_errors': errors,
        'configured_instruments': list(ALL_INSTRUMENTS), 'requested_horizons_minutes': list(horizons),
        'target_contract': dict(TARGET_CONTRACT),
        'target_coverage': {
            'conditional_direction': 'SEARCHED_WHERE_SOURCE_AVAILABLE',
            'movement_above_2bp': 'SEARCHED_WHERE_SOURCE_AVAILABLE',
            'barrier_first_passage': 'GENERIC_SYMMETRIC_2BP_UPPER_FIRST_SAME_BAR_TIES_EXCLUDED',
            'adverse_excursion': 'GENERIC_2BP_DOWNSIDE_AND_UPSIDE_PATH_TOUCH_PROBABILITIES',
            'time_to_barrier': 'GENERIC_2BP_FIRST_TOUCH_BY_HALF_HORIZON_5M_COMPLETED_BAR_RESOLUTION',
        },
        'validation_semantics': 'PROPER_SCORE_OUT_OF_SAMPLE_NOT_NET_PNL',
        'net_economic_proof': False, 'prospective_profit_proof': False,
        'instrument_matrix': _instrument_matrix(rows, audited_sources, captured_ts),
        'archived_fx_reproduction': replay_frozen_fx_rule(
            Path(__file__).resolve().parents[1] / 'research_fixtures/mathematical_edge'),
        'sources': audited_sources,
    }


def _load_official_macro_archive(args,captured):
    macro_archive=None;macro_error=None
    if args.historical_macro_bundle:
        try:
            from seiltanzer.edge_family_macro_archive import verified_macro_archive
            macro_path=Path(args.historical_macro_bundle)
            if macro_path.stat().st_size>96_000_000:
                raise ValueError('OFFICIAL_MACRO_ARCHIVE_INPUT_OVER_BOUND')
            data=json.loads(macro_path.read_text())
            if (isinstance(data,dict) and data.get('available') is False and data.get('read_only') is True
                    and data.get('archive_export_error') in ('OFFICIAL_MACRO_ARCHIVE_NOT_FOUND',
                        'OFFICIAL_MACRO_ARCHIVE_READ_FAILED','OFFICIAL_MACRO_ARCHIVE_INPUT_OVER_BOUND')):
                raise ValueError(data['archive_export_error'])
            if not args.macro_source_sha:
                raise ValueError('OFFICIAL_MACRO_ARCHIVE_SOURCE_SHA_MISSING')
            macro_archive=verified_macro_archive(data,
                expected_sha=args.macro_source_sha,captured_ts=captured)
        except (ValueError,TypeError,OSError) as exc:
            macro_error=str(exc)[:180]
    return macro_archive,macro_error


def _event_receipts(ism, captured):
    from seiltanzer.edge_family_event_receipts import BLS_KINDS, timing_receipts
    from scripts.research_official_event_impulse import RETAINED_RECEIPTS, retained_publications
    try:
        bls = [row for row in retained_publications(RETAINED_RECEIPTS, 0, captured, captured)
               if row['kind'] in BLS_KINDS]
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        bls = []
    return timing_receipts(bls, ism, captured)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--sources')
    parser.add_argument('--family-history', help='optional actual captured PIT family feature history; no invented broker cost requirement')
    parser.add_argument('--historical-macro-bundle', help='existing official public-vintage bundle, validated offline')
    parser.add_argument('--macro-source-sha', help='original bundle source SHA; distinct from current model publication SHA')
    parser.add_argument('--sources-output', help='save fetched real bars for exact offline reproduction')
    parser.add_argument('--refresh-sources', action='store_true', help='refresh public bars off-host; --sources supplies read-only fallback')
    parser.add_argument('--family-reference-sources',action='store_true',
                        help='collect independent configured family targets within the total refresh budget')
    parser.add_argument('--family-reference-history', type=Path,
                        help='previous exact reference chart windows recovered off-host')
    parser.add_argument('--model-cache-dir',help='Bounded local frozen family-model cache')
    parser.add_argument('--cache-dir', help='per-provider hash-verified off-host source cache')
    parser.add_argument('--source-days', type=int, default=60)
    parser.add_argument('--source-budget-seconds', type=float, default=360.)
    parser.add_argument('--output', required=True)
    parser.add_argument('--captured-ts', type=float, help='freeze causal observation cutoff for reproduction')
    parser.add_argument('--horizons', default=','.join(map(str, SEARCH_HORIZONS)))
    args = parser.parse_args()
    captured = args.captured_ts if args.captured_ts is not None else time.time()
    horizons = tuple(dict.fromkeys(int(item) for item in args.horizons.split(',')))
    if not horizons or any(h not in SEARCH_HORIZONS for h in horizons):
        parser.error('--horizons must be a subset of 15,30,60,120')
    macro_archive,macro_error=_load_official_macro_archive(args,captured)
    sources, errors, attempts = [], {}, {}
    diagnostic_sources = [];previous_family_reports=[]
    family_target_sources=[];reference_errors={}
    futures_flow_sources = {}
    futures_flow_errors = {}
    crypto_oi_sources, crypto_oi_errors = {}, {}
    crypto_dvol_sources, crypto_dvol_errors = {}, {}
    event_series = {}
    ism_receipts = []
    treasury_records = []
    treasury_errors = {}
    if args.sources:
        data = json.loads(Path(args.sources).read_text())
        sources, errors = data['sources'], data.get('errors', {})
        diagnostic_sources = data.get('diagnostic_sources', [])
        family_target_sources=data.get('family_target_sources',[])
        futures_flow_sources=data.get('futures_flow_sources',{})
        crypto_oi_sources=data.get('crypto_oi_sources',{})
        crypto_dvol_sources=data.get('crypto_dvol_sources',{})
        treasury_records=data.get('treasury_macro_sources',[])
        ism_receipts=data.get('historical_ism_receipts',[])
        event_series=data.get('event_reference_series',{})
        if isinstance(data.get('previous_family_model_report'),dict):
            previous_family_reports.append(data['previous_family_model_report'])
    event_receipts = _event_receipts(ism_receipts, captured)
    if args.refresh_sources or not args.sources:
        from seiltanzer.mathematical_edge_sources import collect_fresh_sources
        previous_related = diagnostic_sources
        diagnostic_sources = []
        refresh_started=time.monotonic()
        if args.family_reference_sources:
            from seiltanzer.reference_market_series import collect_reference_sources
            family_target_sources,reference_errors=collect_reference_sources(captured,
                budget_seconds=min(45.,args.source_budget_seconds/3.))
            if args.family_reference_history is not None:
                from scripts.restore_reference_market_history import MAX_RESTORED_BYTES
                from seiltanzer.reference_market_history import MAX_ARCHIVES, merge_reference_history
                try:
                    if args.family_reference_history.stat().st_size > MAX_RESTORED_BYTES:
                        raise ValueError('REFERENCE_ARCHIVE_MERGE_INPUT_OVER_BOUND')
                    archives = json.loads(args.family_reference_history.read_bytes())
                    if not isinstance(archives, list) or len(archives) > MAX_ARCHIVES:
                        raise ValueError('REFERENCE_ARCHIVE_COUNT_INVALID')
                    family_target_sources = merge_reference_history(family_target_sources, archives, captured)
                except (OSError, TypeError, ValueError, RecursionError) as exc:
                    reference_errors['archive'] = type(exc).__name__
            from seiltanzer.edge_family_futures_flow import collect_futures_flow_history
            available_budget = args.source_budget_seconds - (time.monotonic() - refresh_started)
            if available_budget > 1:
                futures_flow_sources, futures_flow_errors = collect_futures_flow_history(
                    captured, budget_seconds=min(20., available_budget))
            from seiltanzer.edge_family_treasury_macro import collect_treasury_archive
            available_budget = args.source_budget_seconds - (time.monotonic() - refresh_started)
            if available_budget > 1:
                new_records, treasury_errors = collect_treasury_archive(
                    captured, budget_seconds=min(16., available_budget))
                if new_records:
                    treasury_records = new_records
            available_budget = args.source_budget_seconds - (time.monotonic() - refresh_started)
            if macro_archive is not None and available_budget > 1:
                quarter, errors_15m = collect_reference_sources(captured, interval='15m',
                    budget_seconds=min(25., available_budget))
                event_series = {row['instrument']:row for row in quarter}
                reference_errors.update({'event_15m_'+k:v for k,v in errors_15m.items()})
        remaining_budget=(max(1.,args.source_budget_seconds-(time.monotonic()-refresh_started))
                          if args.family_reference_sources else args.source_budget_seconds)
        sources, errors, attempts = collect_fresh_sources(
            captured, seed_sources=sources, cache_dir=args.cache_dir, days=args.source_days,
            budget_seconds=remaining_budget, diagnostic_sources=diagnostic_sources,
            macro_archive=macro_archive,
        )
        if args.family_reference_sources:
            from seiltanzer.crypto_open_interest import collect
            available_budget = args.source_budget_seconds - (time.monotonic() - refresh_started)
            denied = any(failure.get('provider') == 'Binance public archive'
                and any(f'HTTP_{status}' in failure.get('error', '') for status in (403,418,429,451))
                for row in attempts.values() for failure in row.get('failures', []))
            if available_budget > 1 and not denied:
                crypto_oi_sources, crypto_oi_errors = collect(sources, captured, min(30., available_budget))
            else:
                crypto_oi_errors['archive'] = 'ARCHIVE_ACCESS_DENIED' if denied else 'COLLECTION_TIME_BUDGET_EXHAUSTED'
            from seiltanzer.crypto_dvol import collect as collect_dvol
            available_budget = args.source_budget_seconds - (time.monotonic() - refresh_started)
            if available_budget > 1:
                crypto_dvol_sources, crypto_dvol_errors = collect_dvol(sources, captured, min(25., available_budget))
            else:
                crypto_dvol_errors['archive'] = 'COLLECTION_TIME_BUDGET_EXHAUSTED'
        present = {item.get('instrument') for item in diagnostic_sources}
        diagnostic_sources += [item for item in previous_related if item.get('instrument') not in present
            and item.get('provider') == 'Coinbase Exchange'][:3-len(diagnostic_sources)]
    treasury_archive = None
    if treasury_records:
        from seiltanzer.edge_family_treasury_macro import verified_treasury_archive
        try:
            treasury_archive = verified_treasury_archive(treasury_records, received_by=time.time())
        except (ValueError, TypeError) as exc:
            treasury_errors['archive'] = str(exc)[:160]
    if args.sources_output:
        path = Path(args.sources_output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'sources': sources, 'errors': errors, 'exported_ts': captured,
                                   'diagnostic_sources': diagnostic_sources,
                                   'family_target_sources':family_target_sources,
                                   'futures_flow_sources':futures_flow_sources,
                                   'crypto_oi_sources':crypto_oi_sources,
                                   'crypto_dvol_sources':crypto_dvol_sources,
                                   'treasury_macro_sources': treasury_records if treasury_archive is not None else [],
                                   'historical_ism_receipts':event_receipts['ism'],
                                   'event_reference_series':event_series,
                                   'collection_attempts': attempts}, ensure_ascii=False, allow_nan=False, separators=(',', ':')))
    from seiltanzer.edge_family_model_retention import read_fitted_cache,write_fitted_cache
    if args.model_cache_dir:
        previous=read_fitted_cache(Path(args.model_cache_dir)/'latest.json')
        if previous is not None:previous_family_reports.append(previous)
    family_history = None
    if args.family_history:
        history_path = Path(args.family_history)
        if history_path.stat().st_size > 96_000_000:
            parser.error('--family-history exceeds bounded input size')
        family_history = json.loads(history_path.read_text())
        if not isinstance(family_history, dict):
            parser.error('--family-history must be an instrument/family matrix')
    report = build_report(sources, errors, captured, horizons, family_history=family_history,
                         macro_archive=macro_archive,previous_family_reports=previous_family_reports,
                         related_sources=diagnostic_sources,family_target_sources=family_target_sources,
                         futures_flow_sources=futures_flow_sources,crypto_oi_sources=crypto_oi_sources,
                         crypto_dvol_sources=crypto_dvol_sources, treasury_archive=treasury_archive, event_receipts=event_receipts, event_series=event_series)
    report['family_reference_source_errors']=reference_errors
    report['futures_flow_source_errors']=futures_flow_errors
    report['crypto_oi_source_errors']=crypto_oi_errors
    report['crypto_dvol_source_errors']=crypto_dvol_errors
    report['treasury_macro_source_errors'] = treasury_errors
    if macro_error is not None:
        report['historical_macro_source']={'available':False,'reason':macro_error}
    report['collection_attempts'] = attempts
    report['diagnostic_source_inventory'] = [{k: v for k, v in source.items() if k != 'bars'} | {
        'bar_count': len(source.get('bars', [])), 'runtime_admission': False,
    } for source in diagnostic_sources]
    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    from seiltanzer.mathematical_edge import MAX_ARTIFACT_BYTES,ARTIFACT_PUBLICATION_RESERVE_BYTES
    encoded=json.dumps(report,ensure_ascii=False,allow_nan=False).encode('utf-8')
    # Leave room for the normal fixed SHA/run/contract publication envelope.
    if len(encoded)>MAX_ARTIFACT_BYTES-ARTIFACT_PUBLICATION_RESERVE_BYTES:
        raise ValueError('MATHEMATICAL_REPORT_EXCEEDS_RUNTIME_BOUND')
    path.write_bytes(encoded)
    if args.model_cache_dir:
        try:write_fitted_cache(report,Path(args.model_cache_dir)/'latest.json')
        except (OSError,ValueError,TypeError):
            print('FAMILY_MODEL_CACHE_WRITE_UNAVAILABLE; fresh report preserved')
    print('FAMILY_MODEL_CONTINUITY',json.dumps(report['family_model_continuity'],sort_keys=True))
    print('EVENT_TRAINING_COVERAGE', json.dumps({
        code: {'n': row['event'].get('training_n'), 'status': row['event']['status'],
               'native_15m': 'event_training_reference' in row['event'],
               'supplemental_n': row['event'].get('supplemental_event_n', 0)}
        for code, row in report['family_market_models'].items() if 'event' in row}, sort_keys=True))
    print('FAMILY_MARKET_MODELS', json.dumps(report['family_market_model_summary'], sort_keys=True))
    for code, row in report['instruments'].items():
        print(code, row['status'], row.get('horizon_minutes'),
              {k: round(v['gain_mbit'], 3) if v.get('gain_mbit') is not None else None for k, v in row.get('diagnostics', {}).items()})

if __name__ == '__main__':
    main()
