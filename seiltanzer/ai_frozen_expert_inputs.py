"""Freeze bounded local expert inputs with the background review, never later."""
from __future__ import annotations

import asyncio
import json
import math
import threading
import time
from pathlib import Path
from types import SimpleNamespace

VERSION = "ai-frozen-expert-inputs-v1"


def _bounded_copy(value, budget=None, depth=0):
    """Bound allocation before copying optional in-memory provider payloads."""
    budget = budget if budget is not None else [20_000, 1_000_000]
    budget[0] -= 1
    if depth > 12 or budget[0] < 0:
        raise ValueError("MARKET_INPUT_FREEZE_BOUND")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        budget[1] -= len(value.encode("utf-8"))
        if budget[1] < 0:
            raise ValueError("MARKET_INPUT_FREEZE_BOUND")
        return value
    if isinstance(value, dict) and len(value) <= 1000:
        return {_bounded_copy(k, budget, depth+1): _bounded_copy(v, budget, depth+1)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)) and len(value) <= 4096:
        return [_bounded_copy(v, budget, depth+1) for v in value]
    raise ValueError("MARKET_INPUT_FREEZE_BOUND")


class _EngineInputView:
    def __init__(self, engine, market):
        object.__setattr__(self, "_engine", engine)
        object.__setattr__(self, "market", market)

    def __getattr__(self, name):
        return getattr(self._engine, name)

    def __setattr__(self, name, value):
        # In particular the bounded reaction admission lock remains shared with
        # the real engine, including after a timed-out private worker.
        setattr(self._engine, name, value)


def capture_market_inputs(engine, *, include_decision_metrics=True, lock_timeout_sec=0.):
    """Copy coherent existing bars/proof before expensive snapshot computation."""
    if (not isinstance(lock_timeout_sec, (int, float)) or isinstance(lock_timeout_sec, bool)
            or not math.isfinite(lock_timeout_sec) or not 0 <= lock_timeout_sec <= .25):
        raise ValueError('MARKET_INPUT_LOCK_WAIT_BOUND')
    feed = getattr(engine, "market", None)
    market = SimpleNamespace(instrument_code=getattr(feed, "instrument_code", None),
        demo=getattr(feed, "demo", False), intraday_is_offset=False,
        intraday_ohlcv=[], intraday_source_authority={}, binance_trade_flow={}, futures_trade_flow={}, crypto_open_interest={}, crypto_dvol={}, chain=None,
        family_reference_series=None,decision_minute_reference=None,frozen_inputs_captured_ts=None,
        treasury_context_v1=None,
        price={},daily={},correlation={},live_metric_context=None,
        _intraday_lock=threading.Lock())
    lock = getattr(feed, "_intraday_lock", None)
    acquired = lock is None or (lock.acquire(timeout=lock_timeout_sec) if lock_timeout_sec
                               else lock.acquire(blocking=False))
    if not acquired:
        market.freeze_reason = "MARKET_INPUT_FREEZE_BUSY"
        return _EngineInputView(engine, market)
    try:
        market.instrument_code = getattr(feed, "instrument_code", None)
        for name in ('price','daily','correlation'):
            try:
                setattr(market,name,_bounded_copy(getattr(feed,name,{})))
            except (ValueError,TypeError,RecursionError):
                setattr(market,name+'_freeze_reason','METRIC_INPUT_FREEZE_BOUND')
        market.intraday_is_offset = getattr(feed, "intraday_is_offset", False)
        market.intraday_ohlcv = _bounded_copy(getattr(feed, "intraday_ohlcv", []))
        market.intraday_source_authority = _bounded_copy(getattr(feed, "intraday_source_authority", {}))
        # Independent optional budget, same lock and instrument as the bars.
        # Invalid flow cannot erase valid frozen prices or option inputs.
        try:
            market.binance_trade_flow = _bounded_copy(getattr(feed,'binance_trade_flow',{}))
        except (ValueError,TypeError,RecursionError):
            market.flow_freeze_reason='FLOW_INPUT_FREEZE_BOUND'
        try:
            market.futures_trade_flow = _bounded_copy(getattr(feed, 'futures_trade_flow', {}))
        except (ValueError, TypeError, RecursionError):
            market.futures_flow_freeze_reason = 'FUTURES_FLOW_INPUT_FREEZE_BOUND'
        try:
            market.crypto_open_interest = _bounded_copy(getattr(feed, 'crypto_open_interest', {}))
        except (ValueError, TypeError, RecursionError):
            market.crypto_oi_freeze_reason = 'CRYPTO_OI_INPUT_FREEZE_BOUND'
        try:
            market.crypto_dvol = _bounded_copy(getattr(feed, 'crypto_dvol', {}))
        except (ValueError, TypeError, RecursionError):
            market.crypto_dvol_freeze_reason = 'CRYPTO_DVOL_INPUT_FREEZE_BOUND'
        try:
            market.family_reference_series = _bounded_copy(getattr(feed,'family_reference_series',None))
        except (ValueError,TypeError,RecursionError):
            market.reference_freeze_reason='REFERENCE_INPUT_FREEZE_BOUND'
        try:
            market.decision_minute_reference=_bounded_copy(getattr(feed,'decision_minute_reference',None))
        except (ValueError,TypeError,RecursionError):
            market.minute_reference_freeze_reason='MINUTE_REFERENCE_INPUT_FREEZE_BOUND'
        try:
            market.chain = _bounded_copy(getattr(feed, "chain", None))
        except (ValueError, TypeError, RecursionError):
            market.option_freeze_reason = "OPTION_INPUT_FREEZE_BOUND"
        market.frozen_inputs_captured_ts=time.time()
    except (ValueError, TypeError, RecursionError):
        market.intraday_ohlcv = []
        market.intraday_source_authority = {}
        market.freeze_reason = "MARKET_INPUT_FREEZE_BOUND"
    finally:
        if lock is not None:
            lock.release()
    # Copy the existing rate cache before the slow builder. Reading it only at
    # completion could substitute a later fetch for the original review inputs.
    # context_at is an in-memory projection, never a refresh/provider request.
    try:
        runtime = getattr(getattr(engine, 'passive', None), '_treasury_live_runtime', None)
        if runtime is not None and market.frozen_inputs_captured_ts is not None:
            treasury = _bounded_copy(runtime.context_at(market.frozen_inputs_captured_ts),
                                     budget=[2000, 16384])
            if (not isinstance(treasury, dict) or
                    len(json.dumps(treasury, allow_nan=False, separators=(',', ':')).encode()) > 16384):
                raise ValueError('TREASURY_INPUT_FREEZE_BOUND')
            market.treasury_context_v1 = treasury
    except Exception as exc:
        # An optional parent cannot erase the independently frozen price lane.
        market.treasury_freeze_reason = 'TREASURY_INPUT_FREEZE_UNAVAILABLE:'+type(exc).__name__
    if include_decision_metrics:
        # Keep the related 5m window on the same clock as the target bars.
        # The local file can rotate while the policy builder is running.
        # Never do file work under the feed lock or on the metric polling loop.
        if (market.instrument_code and market.frozen_inputs_captured_ts is not None
                and getattr(getattr(engine, 'settings', None), 'data_dir', None)):
            from .edge_family_source_runtime import load_family_source_context, MAX_SELECTED_BYTES
            from .runtime_git_identity import runtime_git_sha
            market.frozen_intermarket_sources = []
            try:
                request = {'instrument': market.instrument_code,
                           'captured_ts': market.frozen_inputs_captured_ts}
                market.intermarket_release_sha = runtime_git_sha()
                bundle = load_family_source_context(engine, request, expected_sha=market.intermarket_release_sha)
                records = bundle['edge_family_sources'].get('intermarket', [])
                market.frozen_intermarket_sources = _bounded_copy(records, [2000, MAX_SELECTED_BYTES])
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
                market.intermarket_freeze_reason = 'INTERMARKET_INPUT_FREEZE_UNAVAILABLE'
        runtime=getattr(engine,'decision_metric_runtime',None)
        if runtime is not None:
            current=runtime.context_at(market.instrument_code,market.frozen_inputs_captured_ts)
            if current is not None:
                from copy import deepcopy
                market.live_metric_context=deepcopy(current)
    return _EngineInputView(engine, market)


def expert_inputs_frozen(snapshot: dict) -> bool:
    marker = snapshot.get("frozen_expert_inputs")
    if not isinstance(marker, dict) or marker.get("version") != VERSION:
        return False
    if marker.get("captured_ts") == snapshot.get("captured_ts"):
        return True
    # Quote-only repricing advances the review clock, not the capture clock of
    # the cached source/model facts. Keep their original identity so the request
    # path cannot replace them with a later publication or a mutable feed view.
    refresh = snapshot.get("market_refresh") or {}
    return ((snapshot.get("materialization") or {}).get("deterministic_snapshot") is True
            and refresh.get("version") == "cached-comparison-market-refresh-v1"
            and refresh.get("available") is True
            and refresh.get("original_snapshot_ts") == marker.get("captured_ts"))


def publication_marker(engine):
    """Local publication identities; no JSON reads, network or SQL scans."""
    data_dir = getattr(getattr(engine, "settings", None), "data_dir", None)
    if not data_dir:
        return None
    from .edge_family_source_runtime import source_file_identity
    result = []
    for name in ("mathematical_edge_latest.json", "edge_family_sources_latest.json",'edge_family_sources_runtime.json',
                 'active_ml_latest.json',*[f'active_structured_{h}m_latest.json'
                                           for h in (15,30,60,120,240)]):
        try:
            stat = (Path(data_dir)/"research"/name).stat()
            result.append((name, *source_file_identity(stat)))
        except OSError:
            result.append((name, None))
    lifecycle=getattr(getattr(engine,'short_horizon',None),'_llm_edge_decision_marker',None)
    result.append(('historical_llm',lifecycle))
    # Derived metrics are pinned to the frozen capture. Their source candles
    # and option chain already have independent materializer triggers.
    return tuple(result)


def completed_bar_marker(engine):
    """Observed bar progress only; wall time and quote ticks are not events."""
    feed=getattr(engine,'market',None)
    reference=getattr(feed,'family_reference_series',None)
    reference_marker=None
    if isinstance(reference,dict):
        from .reference_market_series import CONTRACT,PROVIDER,SYMBOLS
        code=getattr(feed,'instrument_code',None)
        observed=reference.get('observed_ts')
        bars=reference.get('bars')
        if (reference.get('contract_version')==CONTRACT and reference.get('provider')==PROVIDER
                and code in SYMBOLS and reference.get('instrument')==code and reference.get('ticker')==SYMBOLS[code]
                and isinstance(observed,(int,float)) and not isinstance(observed,bool)
                and math.isfinite(observed) and observed>0 and isinstance(bars,list) and bars
                and isinstance(bars[-1],dict) and bars[-1].get('bar_end_ts')==observed):
            reference_marker=(code,math.floor(observed/300))
    authority = getattr(feed, "intraday_source_authority", None)
    legacy=None
    if isinstance(authority,dict):
        try:
            observed=float(authority['observed_ts'])
            if math.isfinite(observed):legacy=math.floor(observed/300)
        except (KeyError,TypeError,ValueError,OverflowError):pass
    ref=reference_marker[1] if reference_marker is not None else None
    if legacy is None and ref is None:return None
    return (getattr(feed,'instrument_code',None) or (authority if isinstance(authority,dict) else {}).get('target_instrument'),legacy,ref)


def merge_completed_bar_marker(previous,current):
    """Keep the last observed lane clocks across a temporary refresh gap."""
    if current is None:return previous
    if previous is None or previous[0]!=current[0]:return current
    return (current[0],*[max(previous[i],current[i]) if previous[i] is not None and current[i] is not None
                        else current[i] if current[i] is not None else previous[i] for i in (1,2)])


def completed_bar_advanced(previous,current):
    """A newly observed target bar matters even when another lane is ahead."""
    if current is None:return False
    if previous is None or previous[0]!=current[0]:return True
    return any(current[i] is not None and (previous[i] is None or current[i]>previous[i])
               for i in (1,2))


def freeze_expert_inputs(engine, snapshot: dict, *, market_inputs=None) -> dict[str, tuple]:
    if expert_inputs_frozen(snapshot):
        return {}
    # Legacy minimal callers have no local publication root.
    if not getattr(getattr(engine, "settings", None), "data_dir", None):
        return {}
    market_inputs = market_inputs if market_inputs is not None else capture_market_inputs(engine)
    current=getattr(market_inputs.market,'live_metric_context',None)
    if isinstance(current,dict):
        from .decision_metric_inputs import pack_decision_metrics
        snapshot['decision_metric_inputs']=pack_decision_metrics(current,market_inputs.market.instrument_code)
    from .app import _attach_family_source_bundle
    from .edge_family_event_reaction import attach_observed_event_reaction_bounded
    from .edge_family_market import attach_market_family_context
    from .ai_verdict_budget_bridge import enforce_public_snapshot_budget

    source_publications = _attach_family_source_bundle(engine, snapshot)
    treasury = getattr(market_inputs.market, 'treasury_context_v1', None)
    if isinstance(treasury, dict):
        snapshot['treasury_context_v1'] = _bounded_copy(treasury, budget=[2000, 16384])
    factory = getattr(getattr(engine, "passive", None), "_macro_data_factory", None)
    if factory is not None:
        from .macro_t0_context import build_macro_t0_context
        snapshot["macro_context_v1"] = build_macro_t0_context(
            factory, float(snapshot["captured_ts"]), nonblocking=True)

    # This runs on the materializer thread. Closing the loop uses nonblocking
    # executor shutdown: asyncio.run would wait for an abandoned capture worker
    # and undo the existing 250ms deadline. The worker only owns a private copy.
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(attach_observed_event_reaction_bounded(market_inputs, snapshot))
    finally:
        loop.close()
    attach_market_family_context(market_inputs, snapshot)
    from .research_working_context import attach_research_working_context
    attach_research_working_context(market_inputs, snapshot)
    reason = getattr(market_inputs.market, "freeze_reason", None)
    if reason:
        snapshot["edge_family_market_context"].update(available=False, reason=reason)
    snapshot["frozen_expert_inputs"] = {"version": VERSION,
                                        "captured_ts": snapshot["captured_ts"]}
    enforce_public_snapshot_budget(snapshot)
    return source_publications
