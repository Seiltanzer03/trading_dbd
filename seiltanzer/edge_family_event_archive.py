"""Observed release timing response, without surprise or invented consensus."""
from __future__ import annotations

import re
from bisect import bisect_right

import numpy as np

from .mathematical_edge import fingerprint,number

CONTRACT='official-released-event-timing-market-response-v1'
RETAINED_CONTRACT='official-released-event-timing-market-response-v2'
KINDS=('CPI','NFP','ISM_MANUFACTURING','ISM_SERVICES','FOMC')
NAMES=('event.official_release_age_hours',)+tuple('event.official_release_is_'+kind for kind in KINDS)
MAX_AGE=14400.


def _kind(name):
    for prefix,kind in (('macro.cpi_','CPI'),('macro.nfp_','NFP'),
        ('macro.ism_manufacturing_','ISM_MANUFACTURING'),('macro.ism_services_','ISM_SERVICES'),('macro.fomc.','FOMC')):
        if name.startswith(prefix):
            return kind
    return None


def _features(kind,published,t0):
    return dict(zip(NAMES,((t0-published)/3600.,)+tuple(float(value==kind) for value in KINDS)))


def archive_event_state(archive,t0):
    from .edge_family_macro_archive import OfficialMacroArchive,FEATURES
    if not isinstance(archive,OfficialMacroArchive):
        raise ValueError('OFFICIAL_EVENT_ARCHIVE_NOT_VALIDATED')
    possible=[]
    for name in FEATURES:
        state=archive.state(name,t0);kind=_kind(name)
        if state is None or kind is None:
            continue
        # A conservative ALFRED next-day availability is not the event time.
        published=number(state.get('published_at'))
        if published is None or not 0<=t0-published<=MAX_AGE:
            continue
        possible.append((published,KINDS.index(kind),kind,state))
    if not possible:
        return None
    published,_,kind,state=max(possible,key=lambda row:(row[0],-row[1]))
    return dict(features=_features(kind,published,t0),source=state,
        consensus_available=False,surprise_computed=False)


def current_event_observation(macro, *, code, cutoff):
    from .edge_family_training import _feature_reason
    if not isinstance(macro,dict):
        return None
    possible=[]
    for name in macro.get('features',{}):
        kind=_kind(name);meta=macro.get('feature_provenance',{}).get(name)
        if kind is None or not isinstance(meta,dict):
            continue
        published=number(meta.get('published_at'))
        if published is None or not 0<=cutoff-published<=MAX_AGE:
            continue
        proof={**meta,'max_age_sec':MAX_AGE,'event_timing_contract':CONTRACT,
            'consensus_available':False,'surprise_computed':False}
        if _feature_reason(proof,code,'event',cutoff,allow_global=True) is not None:
            continue
        possible.append((published,KINDS.index(kind),kind,proof))
    if not possible:
        return None
    published,_,kind,proof=max(possible,key=lambda row:(row[0],-row[1]))
    values=_features(kind,published,cutoff)
    return dict(features=values,feature_provenance={name:dict(proof) for name in values})


QUARTER_CONTRACT='official-released-event-native-15m-target-v1'
QUARTER_AVAILABILITY='COMPLETED_NATIVE_15M_CLOSE_TO_CLOSE_NOT_RECORDED_HISTORICAL_RECEIPT'


def _quarter_reference(code, captured, bars, reference, quarter):
    """Check same-symbol closes. Keep the two bar grids completely separate."""
    from .reference_market_series import validate_reference_series
    from .edge_family_market import MIN_FAMILY_OBSERVATIONS
    if (validate_reference_series(quarter,code,captured,interval='15m',training=True) is not None
            or not isinstance(reference,dict) or not bars
            or quarter['bars'][0]['bar_end_ts'] >= bars[0]['bar_end_ts']):
        return None
    blocked=set((reference.get('training_history') or {}).get('excluded_conflict_ends',()))
    closes={row['bar_end_ts']:row['close'] for row in bars}
    usable=[]
    matched=0
    for row in quarter['bars']:
        end=row['bar_end_ts']
        if end in blocked:
            continue
        if end in closes:
            if row['close'] != closes[end]:
                continue
            matched+=1
        usable.append(row)
    if matched < MIN_FAMILY_OBSERVATIONS:
        return None
    proof={key:quarter[key] for key in ('provider','ticker','interval','instrument','contract_version',
        'source_sha256','request_started_ts','observed_ts','received_ts','resolved_symbol',
        'not_broker_execution_bars','canonical_execution_quote_replaced')}
    proof.update(matched_closes=matched, excluded_n=len(quarter['bars'])-len(usable), bar_count=len(usable),
                 bars_sha256=fingerprint(usable), crosscheck_5m_sha256=reference['source_sha256'],
                 mixed_intervals=False, gaps_filled=False)
    return usable,proof


def _quarter_proof_valid(model,trained,cutoff):
    from .reference_market_series import SYMBOLS,PROVIDER,EVENT_CONTRACT,MAX_BARS
    from .edge_family_market import MIN_FAMILY_OBSERVATIONS
    proof=model.get('event_training_reference')
    source=model.get('source')
    if not isinstance(proof,dict) or not isinstance(source,dict):
        return False
    code=model.get('instrument')
    stamps=[number(proof.get(key)) for key in ('observed_ts','request_started_ts','received_ts')]
    count,matched,excluded=(proof.get(k) for k in ('bar_count','matched_closes','excluded_n'))
    return (code in SYMBOLS and proof.get('instrument')==code and proof.get('provider')==PROVIDER
        and proof.get('contract_version')==EVENT_CONTRACT and proof.get('interval')=='15m'
        and proof.get('ticker')==proof.get('resolved_symbol')==SYMBOLS[code]
        and proof.get('not_broker_execution_bars') is True and proof.get('canonical_execution_quote_replaced') is False
        and proof.get('mixed_intervals') is False and proof.get('gaps_filled') is False
        and proof.get('crosscheck_5m_sha256')==source.get('bars_sha256')
        and all(isinstance(proof.get(k),str) and re.fullmatch('[a-f0-9]{64}',proof[k])
                for k in ('source_sha256','bars_sha256','crosscheck_5m_sha256'))
        and all(type(n) is int for n in (matched,count,excluded))
        and MIN_FAMILY_OBSERVATIONS<=matched<=count and excluded>=0 and count+excluded<=MAX_BARS
        and cutoff is not None and None not in stamps and 0<stamps[0]<=stamps[1]<=stamps[2]<=cutoff
        and stamps[0]%900==0 and 0<model['training_cutoff']<=stamps[0]<=trained
        and model['training_cutoff']%900==0
        and model.get('historical_bar_availability')==QUARTER_AVAILABILITY)


def archive_event_dataset(code,bars,captured,horizon,archive,*,extra=(),bar_minutes=5):
    from .edge_family_market import market_dataset
    base=market_dataset(code,'session',bars,captured,horizon,bar_minutes=bar_minutes)
    indices=[];values=[];groups=[]
    stamps=[stamp for stamp,_ in extra]
    for i,t0 in enumerate(base['times']):
        state=archive_event_state(archive,float(t0))
        pos=bisect_right(stamps,t0)-1
        if pos>=0 and t0<=min(archive.source_window_end, captured) and t0-stamps[pos]<=MAX_AGE:
            stamp,kind=extra[pos]
            if state is None or stamp>state['source']['published_at']:
                state=dict(features=_features(kind,stamp,t0),
                    source={'dependency_group':f'release:timing:{kind}:{int(stamp)}'})
        if state is None:
            continue
        indices.append(i);values.append([state['features'][name] for name in NAMES])
        # Every transform of the same release is purged together.
        groups.append((state['source']['dependency_group'],))
    return dict(x=np.asarray(values,dtype=float).reshape((-1,len(NAMES))),y=base['y'][indices],
        times=base['times'][indices],ends=base['ends'][indices],groups=groups,feature_names=list(NAMES))


def fit_archive_events(code,bars,captured,horizons,archive,source,*,target_source=None,event_receipts=None,event_series=None):
    from .edge_family_market import _fit_family
    event_proof=None;event_error=None
    if isinstance(target_source,dict) and 'event_window_archive' in target_source:
        try:
            from .binance_event_windows import event_target_bars
            bars=event_target_bars(target_source,bars,archive,captured)
            source={**source,'bars_sha256':fingerprint(bars)}
            event_proof=target_source['event_window_archive']
        except (ValueError,TypeError,KeyError) as exc:
            event_error=str(exc)[:180]
    from .reference_market_series import PROVIDER
    from .edge_family_event_receipts import supplemental_times,valid_proof
    extra=()
    if (source.get('provider')==PROVIDER and archive.captured_ts==captured
            and valid_proof(event_receipts,captured)):
        extra=supplemental_times(archive,event_receipts)
    datasets={h:archive_event_dataset(code,bars,captured,h,archive,extra=extra) for h in horizons}
    from .edge_family_market import MIN_FAMILY_OBSERVATIONS
    quarter_proof=None
    # Change grids only on a measured history shortfall, never on a score.
    if extra and len(datasets[min(horizons)]['times'])<MIN_FAMILY_OBSERVATIONS:
        candidate=_quarter_reference(code,captured,bars,target_source,event_series)
        if candidate is not None:
            native,proof=candidate
            alternative={h:archive_event_dataset(code,native,captured,h,archive,extra=extra,bar_minutes=15)
                         for h in horizons}
            if len(alternative[min(horizons)]['times'])>=MIN_FAMILY_OBSERVATIONS:
                datasets,bars,quarter_proof=alternative,native,proof
    result=_fit_family(code,'event',bars,captured,horizons,None,None,source,
        datasets_override=datasets,feature_variation_required=True)
    result.update(official_event_archive=archive.summary(),event_timing_contract=CONTRACT,
        features_are_captured_receipts=False,consensus_available=False,surprise_computed=False,
        historical_feature_availability='VERIFIED_OFFICIAL_RELEASE_TIMES_ACTUAL_RETRIEVAL_RETAINED')
    if extra:
        groups=datasets[min(horizons)]['groups']
        result['supplemental_event_n']=sum(group[0].startswith('release:timing:') for group in groups)
        result.update(event_timing_receipts=event_receipts,
            event_timing_contract=RETAINED_CONTRACT)
    if quarter_proof is not None:
        result.update(event_training_reference=quarter_proof,event_timing_contract=QUARTER_CONTRACT,
                      historical_bar_availability=QUARTER_AVAILABILITY)
    if event_proof is not None:
        result.update(event_window_target_archive=event_proof,event_target_bars_sha256=source['bars_sha256'])
    if event_error is not None:result['event_history_error']=event_error
    if result['status']=='TRAINED':
        result.pop('model_sha256',None);result['model_sha256']=fingerprint(result)
    return result


def archive_provenance_valid(model,trained,cutoff=None):
    from .edge_family_macro_archive import archive_model_provenance_valid
    contract=CONTRACT
    if 'event_timing_receipts' in model:
        from .reference_market_series import PROVIDER
        from .edge_family_event_receipts import valid_proof
        if (model.get('source',{}).get('provider')!=PROVIDER or 'event_window_target_archive' in model
                or not valid_proof(model['event_timing_receipts'],trained)):
            return False
        contract=RETAINED_CONTRACT
    if 'event_training_reference' in model or model.get('historical_bar_availability')==QUARTER_AVAILABILITY:
        if contract!=RETAINED_CONTRACT or not _quarter_proof_valid(model,trained,cutoff):
            return False
        contract=QUARTER_CONTRACT
    if (model.get('event_timing_contract')!=contract or model.get('consensus_available') is not False
            or model.get('surprise_computed') is not False
            or any(head.get('feature_names',list(NAMES))!=list(NAMES) for head in model['heads'].values())):
        return False
    if not archive_model_provenance_valid({**model,'official_macro_archive':model.get('official_event_archive')},trained):
        return False
    if 'event_window_target_archive' in model or 'event_target_bars_sha256' in model:
        from .binance_event_windows import event_archive_valid
        proof=model.get('event_window_target_archive');summary=model['official_event_archive']
        digest=model.get('event_target_bars_sha256')
        if (cutoff is None or not event_archive_valid(proof,model['instrument'],summary['bundle_sha256'],cutoff)
                or proof.get('calendar_cutoff_ts')!=trained
                or not isinstance(digest,str) or re.fullmatch('[0-9a-f]{64}',digest) is None
                or model.get('source',{}).get('bars_sha256')!=digest):
            return False
    return True
