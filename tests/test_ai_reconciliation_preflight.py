import asyncio
import threading
import time

import httpx
import pytest

from seiltanzer import app as app_module
from seiltanzer.ai_review_jobs import install_ai_review_jobs
from seiltanzer.ai_snapshot_materializer import install_ai_snapshot_materializer
from seiltanzer.ai_snapshot_runtime_guard import install_ai_snapshot_runtime_guard
from test_ai_verdict_api import _client
from test_decision_publication import _snapshot, _extended


def _production_stack(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('reconciliation must precede snapshot/provider work')
    app, client = _client(tmp_path, monkeypatch, forbidden)
    monkeypatch.setattr(app_module, 'build_snapshot', forbidden)
    materializer = install_ai_snapshot_materializer(app)
    install_ai_snapshot_runtime_guard(app, materializer)
    install_ai_review_jobs(app)
    return app, client, materializer


def _pending(engine, policy):
    trade = engine.journal.active_trade()
    snapshot = _snapshot(engine.position, trade,
                         policy if policy != 'TIGHTEN_STOP' else 'HOLD', time.time())
    if policy == 'TIGHTEN_STOP':
        result = engine.position.register_shadow_action(snapshot, 'prior', trade, _extended(95.))
        return result['action_id']
    return engine.position.register_decision(snapshot, 'prior', trade)['decision_id']


@pytest.mark.parametrize('reason', ['INITIAL_BUILD', 'COMPLETED_MARKET_BAR_CHANGED',
                                  'EXPERT_PUBLICATION_CHANGED'])
@pytest.mark.parametrize('policy', ['CLOSE_25', 'EXIT', 'TIGHTEN_STOP'])
def test_production_preflight_exposes_pending_before_retryable_warmup(
        tmp_path, monkeypatch, reason, policy):
    app, client, materializer = _production_stack(tmp_path, monkeypatch)
    engine = app.state.engine
    try:
        identity = _pending(engine, policy)
        trade = engine.journal.active_trade()
        before = engine.position.state(trade)
        materializer._invalidated_reason = reason
        materializer._building = True
        monkeypatch.setattr(engine, 'canonical_tick_payload', lambda **_: {
            'instrument': trade['instrument'], 'feeds': {'price': {
                'value': 110., 'source': 'TradingView stream OANDA:NAS100USD',
                'status': 'live', 'ts': time.time() - 1}}})
        for _ in range(3):
            response = client.post('/api/ai/verdict')
            assert response.status_code == 409, response.text
            body = response.json()
            assert body['error']['code'] == 'broker_reconciliation_required'
            assert body['error']['retriable'] is False
            assert body['error']['request_id'].startswith('ai-')
            assert body['reconciliation']['trade_id'] == 1
            assert body['reconciliation']['broker_state_verified'] is False
            preview = body['position_review']
            assert preview['mode'] == 'position_review'
            assert preview['analysis_source'] == 'server'
            assert preview['decision_data']['mode'] == 'BROKER_RECONCILIATION_REQUIRED'
            assert 'Остаток по журналу' in preview['verdict']
            assert '110.00' in preview['verdict']
            assert 'Оценка всей позиции' not in preview['verdict']
            assert not ({'management_decision', 'llm_shadow_decision'} & preview.keys())
            assert [(c['decision_id'], c['policy'], c['execution_status'])
                    for c in body['reconciliation']['commands']] == [
                        (identity, policy, 'pending_execution')]
        assert engine.position.state(trade) == before
        assert before['remaining_position_fraction'] == 1.
        assert engine.journal._conn.execute('SELECT COUNT(*) FROM ai_verdicts').fetchone()[0] == 0
        assert app.state.ai_review_jobs.task is None
        assert not materializer._wake.is_set()
    finally:
        engine.close()


def test_explicit_non_execution_releases_preflight_for_context_review(tmp_path, monkeypatch):
    app, client, materializer = _production_stack(tmp_path, monkeypatch)
    engine = app.state.engine
    try:
        identity = _pending(engine, 'CLOSE_25')
        assert client.post('/api/ai/verdict').status_code == 409
        ack = client.post('/api/ai/decision/ack', json={
            'trade_id': 1, 'decision_id': identity, 'executed': False})
        assert ack.status_code == 200
        assert ack.json()['position_state']['remaining_position_fraction'] == 1.
        body = asyncio.run(_position_review(app))
        assert body['decision_data']['mode'] == 'SNAPSHOT_UPDATING'
        assert materializer._wake.is_set()
    finally:
        engine.close()


async def _position_review(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://test') as client:
        accepted = await client.post('/api/ai/verdict')
        assert accepted.status_code == 202
        job_url = accepted.json()['review_job']['poll_url']
        response = accepted
        deadline = time.monotonic() + 6.
        while response.status_code == 202 and time.monotonic() < deadline:
            await asyncio.sleep(.05)
            response = await client.get(job_url)
        assert response.status_code == 200, response.text
        return response.json()


def test_clear_ledger_gets_position_review_while_full_snapshot_is_rebuilding(tmp_path, monkeypatch):
    app, _, materializer = _production_stack(tmp_path, monkeypatch)
    engine = app.state.engine
    try:
        materializer._invalidated_reason = 'EXPERT_PUBLICATION_CHANGED'
        materializer._building = True
        monkeypatch.setattr(engine, 'canonical_tick_payload', lambda **_: {
            'instrument': 'NAS100', 'feeds': {'price': {
                'value': 110., 'source': 'TradingView stream OANDA:NAS100USD',
                'status': 'live', 'ts': time.time() - 1}}})
        monkeypatch.delenv('OPENROUTER_API_KEY', raising=False)
        before = engine.journal._conn.total_changes, engine.position._conn.total_changes
        body = asyncio.run(_position_review(app))
        assert body['mode'] == 'position_review'
        assert body['decision_data']['reason'] == 'EXPERT_PUBLICATION_CHANGED'
        assert 'Открытая часть +1.000 R' in body['verdict']
        assert 'management_decision' not in body
        assert 'unified_edge_ensemble' not in body
        assert before == (engine.journal._conn.total_changes, engine.position._conn.total_changes)
    finally:
        engine.close()


def test_production_no_trade_keeps_existing_fast_error(tmp_path, monkeypatch):
    app, client, materializer = _production_stack(tmp_path, monkeypatch)
    try:
        app.state.engine.journal.close_trade(1, 0.)
        response = client.post('/api/ai/verdict')
        assert response.status_code == 400
        assert response.json()['error']['code'] == 'no_active_trade'
        assert app.state.ai_review_jobs.task is None
    finally:
        app.state.engine.close()


@pytest.mark.parametrize('blocked_stage', ['journal', 'reconciliation'])
def test_ai_preflight_wait_does_not_block_terminal_reads(tmp_path, monkeypatch, blocked_stage):
    app, _, materializer = _production_stack(tmp_path, monkeypatch)
    engine = app.state.engine
    started = threading.Event()
    release = threading.Event()
    wait_finished = threading.Event()
    _pending(engine, 'CLOSE_25')
    owner, name = ((materializer, 'current_trade_id') if blocked_stage == 'journal'
                   else (engine.position, 'execution_reconciliation'))
    original = getattr(owner, name)

    def wait_for_owner(*args):
        started.set()
        release.wait(2)
        wait_finished.set()
        return original(*args)

    monkeypatch.setattr(owner, name, wait_for_owner)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url='http://test') as client:
            review = asyncio.create_task(client.post('/api/ai/verdict'))
            try:
                assert await asyncio.to_thread(started.wait, 1)
                status, journal = await asyncio.gather(client.get('/api/state'), client.get('/api/journal'))
                assert status.status_code == journal.status_code == 200
                assert journal.json()[0]['id'] == 1
                assert not wait_finished.is_set(), 'AI ledger wait pinned the HTTP event loop'
            finally:
                release.set()
                response = await review
            assert response.status_code == 409

    try:
        asyncio.run(scenario())
    finally:
        engine.close()
