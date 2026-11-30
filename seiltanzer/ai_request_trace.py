"""Failure-isolated request timings; no request or financial payloads are owned."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
import json
import logging
import time

from .ai_api import provider_failure_reason, request_id

LOGGER = logging.getLogger('seiltanzer.ai_request_trace')
_CURRENT = ContextVar('ai_request_trace', default=None)
_STAGES = frozenset(('runtime_guard', 'preflight', 'route', 'cached_snapshot', 'position_finalization', 'position_review',
    'family_bundle', 'runtime_context', 'macro_context', 'reaction_capture', 'market_refresh',
    'regime_management', 'review_identity', 'provider', 'ensemble', 'publication',
    'response', 'snapshot_error', 'provider_fallback', 'internal_error',
    'stale_decision', 'journal_error', 'provider_render', 'provider_prepare',
    'provider_http', 'provider_decode', 'provider_validate', 'provider_transport',
    'provider_extended_validation'))
_PROVIDER_COUNTS = frozenset(('input_bytes', 'request_bytes', 'response_bytes',
    'output_bytes', 'max_output_tokens', 'prompt_tokens', 'completion_tokens', 'total_tokens'))
_FINISH_REASONS = frozenset(('stop', 'length', 'content_filter', 'tool_calls',
    'function_call', 'error'))


def current_trace():
    return _CURRENT.get()


class AIRequestTrace:
    def __init__(self):
        self.request_id = request_id()
        self.started = time.monotonic()
        self.executor = None

    def _emit(self, stage, event, *, since=None, exc=None, status_code=None, metrics=None):
        # Only code-owned stage/event names and numeric diagnostics reach logs.
        try:
            if stage not in _STAGES:
                return
            now = time.monotonic()
            row = dict(request_id=self.request_id, stage=stage, event=event,
                       elapsed_ms=round(max(0., now-self.started)*1000., 3))
            if since is not None:
                row['duration_ms'] = round(max(0., now-since)*1000., 3)
            if exc is not None:
                row['exception_class'] = type(exc).__name__[:80]
                reason = provider_failure_reason(exc)
                if stage.startswith('provider') and reason is not None:
                    row['provider_reason'] = reason
            if status_code is not None:
                row['status_code'] = int(status_code)
            if stage == 'provider_transport' and isinstance(metrics, dict):
                for key in _PROVIDER_COUNTS:
                    value = metrics.get(key)
                    if type(value) is int and 0 <= value <= 1_000_000_000:
                        row[key] = value
                if 'finish_reason' in metrics:
                    reason = metrics['finish_reason']
                    row['finish_reason'] = reason if isinstance(reason, str) and reason in _FINISH_REASONS else 'unknown'
            LOGGER.warning(json.dumps(row, separators=(',', ':'), ensure_ascii=True))
        except Exception:
            # An unavailable handler cannot break successful work or hide errors.
            pass

    @contextmanager
    def activate(self):
        token = _CURRENT.set(self)
        try:
            yield self
        finally:
            _CURRENT.reset(token)

    @contextmanager
    def span(self, stage):
        started = time.monotonic()
        self._emit(stage, 'start')
        try:
            yield
        except BaseException as exc:
            self._emit(stage, 'end', since=started, exc=exc)
            raise
        else:
            self._emit(stage, 'end', since=started)

    def error(self, stage, exc):
        self._emit(stage, 'error', exc=exc)

    def provider_metrics(self, **metrics):
        """Emit only bounded counters and a normalized provider completion enum."""
        self._emit('provider_transport', 'metrics', metrics=metrics)

    def submitted_worker(self, stage, function, *args, **kwargs):
        submitted = time.monotonic()
        self._emit(stage, 'submitted')
        # Keep exactly one end event regardless of return/error/cancellation.
        def measured_worker():
            started = time.monotonic()
            self._emit(stage, 'worker_start', since=submitted)
            error = None
            try:
                return function(*args, **kwargs)
            except BaseException as exc:
                error = exc
                raise
            finally:
                self._emit(stage, 'worker_end', since=started, exc=error)
        return measured_worker

    async def to_thread(self, stage, function, *args, **kwargs):
        worker = self.submitted_worker(stage, function, *args, **kwargs)
        if self.executor is None:
            return await asyncio.to_thread(worker)
        context = copy_context()
        return await asyncio.get_running_loop().run_in_executor(self.executor, context.run, worker)

    def finish(self, status_code):
        self._emit('response', 'finish', status_code=status_code)
