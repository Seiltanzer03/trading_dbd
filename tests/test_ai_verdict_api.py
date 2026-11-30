from fastapi.testclient import TestClient
import pytest
import time

import seiltanzer.app as app_module
from seiltanzer.app import _refresh_management_decision, create_app
from seiltanzer.config import Settings


def _snapshot():
    return {
        "captured_ts": time.time(),
        "trade_id": 1,
        "policy_manager": {
            "version": "test",
            "recommendation": {"policy": "HOLD"},
            "policies": {},
        },
        "previous_reviews": [],
    }


def _client(tmp_path, monkeypatch, verdict):
    app = create_app(Settings(demo=True, data_dir=str(tmp_path)))
    trade = app.state.engine.journal.open_trade(3, "NAS100", "long", 100., 90., 125.)
    app.state.engine.position.open_trade(trade)
    monkeypatch.setattr(app_module, "build_snapshot", lambda _engine: _snapshot())
    monkeypatch.setattr(app_module, "render_policy_report", lambda _snapshot: "DETERMINISTIC")
    monkeypatch.setattr(app_module, "request_verdict", verdict)
    return app, TestClient(app, raise_server_exceptions=False)


def test_ai_request_reads_macro_context_without_waiting_for_research(tmp_path, monkeypatch):
    from seiltanzer import macro_t0_context
    seen = []
    app, client = _client(tmp_path, monkeypatch, lambda _snapshot: {
        'verdict': 'LLM', 'model': 'test-model', 'captured_ts': 1_700_000_000.0})
    app.state.engine.passive._macro_data_factory = object()
    def context(factory, captured_ts, *, nonblocking=False):
        seen.append(nonblocking)
        return {'available': False, 'reason': 'MACRO_CONTEXT_STORE_BUSY',
                'candidate_vector': {}, 'production_authority': False}
    monkeypatch.setattr(macro_t0_context, 'build_macro_t0_context', context)
    try:
        assert client.post('/api/ai/verdict').status_code == 200
        assert seen == [True]
    finally:
        app.state.engine.close()


def test_api_boundary_preview_preserves_rich_arbiter_decision():
    seen = {}

    class Position:
        @staticmethod
        def preview_decision(snapshot, _trade):
            seen["policy"] = snapshot["policy_manager"]["recommendation"]["policy"]
            return {
                "policy": "HOLD",
                "execution_status": "not_required",
                "geometry_version": "geometry-current",
                "decision_id": "decision-current",
                "incremental_close_fraction": 0.0,
                "remaining_fraction_after_action": 1.0,
            }

    engine = type("Engine", (), {"position": Position()})()
    snapshot = {
        "policy_manager": {
            "recommendation": {"policy": "CLOSE_50"},
            "management_decision": {
                "policy": "HOLD",
                "authority": "STRATEGY",
                "model_policy": "CLOSE_50",
                "arbiter_winner": "STRATEGY",
                "arbiter_reason": "evidence gate rejected active overlay",
                "continuity": "strategy_continues",
                "execution_status": "strategy_active",
            },
        }
    }

    decision = _refresh_management_decision(engine, snapshot, {"id": 1})

    assert seen["policy"] == "HOLD"
    assert decision["policy"] == "HOLD"
    assert decision["authority"] == "STRATEGY"
    assert decision["model_policy"] == "CLOSE_50"
    assert decision["arbiter_winner"] == "STRATEGY"
    assert decision["arbiter_reason"] == "evidence gate rejected active overlay"
    assert decision["continuity"] == "strategy_continues"
    assert decision["geometry_version"] == "geometry-current"
    assert decision["execution_status"] == "not_required"
    assert snapshot["policy_manager"]["management_decision"] == decision


def test_llm_success_has_stable_contract(tmp_path, monkeypatch):
    app, client = _client(tmp_path, monkeypatch, lambda _snapshot: {
        "verdict": "LLM", "model": "test-model", "captured_ts": 1_700_000_000.0})
    try:
        response = client.post("/api/ai/verdict")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/json")
        body = response.json()
        assert body["ok"] is True
        assert body["verdict"].startswith("LLM")
        assert "**ЕДИНЫЙ ВЫБОР ДЕЙСТВИЯ**" in body["verdict"]
        assert body["model"] == "test-model"
        assert body["mode"] == "llm"
        assert body["degraded"] is False
        assert body["request_id"].startswith("ai-")
    finally:
        app.state.engine.close()


def test_provider_timeout_returns_deterministic_fallback(tmp_path, monkeypatch):
    def timeout(_snapshot):
        raise RuntimeError("OpenRouter connection failed: ReadTimeout")
    app, client = _client(tmp_path, monkeypatch, timeout)
    try:
        response = client.post("/api/ai/verdict")
        body = response.json()
        assert response.status_code == 200
        assert body["verdict"].startswith("DETERMINISTIC")
        assert body["mode"] == "deterministic_fallback"
        assert body["provider_error"] == {"code": "provider_timeout", "retriable": True}
    finally:
        app.state.engine.close()


def test_malformed_provider_payload_returns_structured_fallback(tmp_path, monkeypatch):
    app, client = _client(tmp_path, monkeypatch, lambda _snapshot: {})
    try:
        response = client.post("/api/ai/verdict")
        body = response.json()
        assert response.status_code == 200
        assert body["mode"] == "deterministic_fallback"
        assert body["provider_error"]["code"] == "provider_invalid_payload"
    finally:
        app.state.engine.close()


def test_unexpected_application_error_is_safe_json_500(tmp_path, monkeypatch):
    def broken(_snapshot):
        raise ValueError("secret internal detail")
    app, client = _client(tmp_path, monkeypatch, broken)
    try:
        response = client.post("/api/ai/verdict")
        body = response.json()
        assert response.status_code == 500
        assert body["error"]["code"] == "ai_internal_error"
        assert "secret" not in body["error"]["message"]
    finally:
        app.state.engine.close()


def test_snapshot_and_journal_failures_are_distinct_json(tmp_path, monkeypatch):
    app = create_app(Settings(demo=True, data_dir=str(tmp_path)))
    monkeypatch.setattr(app_module, "build_snapshot", lambda _engine: (_ for _ in ()).throw(
        TypeError("snapshot")))
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.post("/api/ai/verdict")
            assert response.status_code == 500
            assert response.json()["error"]["code"] == "snapshot_error"
    finally:
        app.state.engine.close()


def test_journal_failure_and_rate_limit_are_structured(tmp_path, monkeypatch):
    app, client = _client(tmp_path, monkeypatch, lambda _snapshot: {
        "verdict": "LLM", "model": "test"})
    monkeypatch.setattr(app.state.engine.journal, "record_ai_verdict",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk")))
    try:
        first = client.post("/api/ai/verdict")
        second = client.post("/api/ai/verdict")
        assert first.status_code == 500
        assert first.json()["error"]["code"] == "journal_error"
        assert second.status_code == 429
        assert second.json()["error"]["code"] == "ai_rate_limited"
    finally:
        app.state.engine.close()


def test_prose_fallback_keeps_api_mode_honest_with_valid_independent_opinion(tmp_path, monkeypatch):
    app, client = _client(tmp_path, monkeypatch, lambda _: {
        'verdict': 'LOCAL REPORT', 'model': 'deterministic-policy-fallback',
        'provider_failure': {'code': 'provider_rate_limit', 'retriable': True},
        'provider_failure_scope': 'prose_only',
        'llm_shadow_decision': {'status': 'ok', 'policy': 'HOLD', 'model': 'structured-provider'}})
    try:
        body = client.post('/api/ai/verdict').json()
        assert body['mode'] == 'deterministic_fallback'
        assert body['degraded'] is True
        assert body['provider_error']['code'] == 'provider_rate_limit'
        assert body['provider_error']['scope'] == 'prose_only'
        assert body['llm_shadow_decision']['status'] == 'ok'
    finally:
        app.state.engine.close()


def test_total_provider_failure_cannot_carry_an_available_shadow(tmp_path, monkeypatch):
    app, client = _client(tmp_path, monkeypatch, lambda _: {
        'verdict': 'LOCAL REPORT', 'model': 'deterministic-policy-fallback',
        'provider_failure': {'code': 'provider_unavailable', 'retriable': True},
        'llm_shadow_decision': {'status': 'ok', 'policy': 'HOLD', 'model': 'old'}})
    try:
        response = client.post('/api/ai/verdict')
        assert response.status_code == 200
        assert response.json()['llm_shadow_decision']['status'] == 'unavailable'
        row = next(c for c in response.json()['unified_edge_ensemble']['components']
                   if c['component_id'] == 'current_llm')
        assert row['effective_weight'] == 0
    finally:
        app.state.engine.close()


@pytest.mark.parametrize("mode", ["STALE_DATA", "INPUTS_UNAVAILABLE"])
def test_insufficient_live_inputs_return_current_position_review(tmp_path, monkeypatch, mode):
    app, client = _client(tmp_path, monkeypatch, lambda _: pytest.fail("provider called"))
    snapshot = _snapshot()
    if mode == "STALE_DATA":
        snapshot["policy_manager"]["inputs"] = {"option_available": True, "chain_age_sec": 11225}
    else:
        snapshot["decision_input_blocker"] = "CURRENT_REFERENCE_MODEL_INPUTS_PENDING"
    monkeypatch.setattr(app_module, "build_snapshot", lambda _: snapshot)
    monkeypatch.setattr(app.state.engine.journal, "record_ai_verdict",
                        lambda *_args: pytest.fail("new review was recorded"))
    try:
        response = client.post("/api/ai/verdict")
        assert response.status_code == 200
        body = response.json()
        assert body["mode"] == "position_review"
        assert body["decision_data"]["mode"] == mode
        assert "Остаток от первоначального объёма 100%" in body["verdict"]
        assert "management_decision" not in body
        assert "unified_edge_ensemble" not in body
    finally:
        app.state.engine.close()


def test_indicative_price_returns_position_review_during_initial_snapshot_build(tmp_path, monkeypatch):
    from seiltanzer.ai_snapshot_materializer import install_ai_snapshot_materializer
    app, client = _client(tmp_path, monkeypatch, lambda _: pytest.fail("provider called"))
    engine = app.state.engine
    monkeypatch.setattr(engine, "canonical_tick_payload", lambda **_: {
        "instrument": "NAS100", "feeds": {"price": {
            "value": 110., "source": "Bybit indicative", "production_authority": False,
            "status": "delayed"}}})
    try:
        materializer = install_ai_snapshot_materializer(app)
        assert materializer.status()["ready"] is False
        assert materializer.status()["decision_input_blocker"] == "AUTHORITATIVE_PRICE_UNAVAILABLE"
        response = client.post("/api/ai/verdict")
        assert response.status_code == 200
        body = response.json()
        assert body["decision_data"]["mode"] == "PRICE_UNAVAILABLE"
        assert "Последняя доступная цена 110.00" in body["verdict"]
        assert "Открытая часть" not in body["verdict"]
    finally:
        engine.close()


def test_chain_expiring_during_enrichment_never_calls_provider(tmp_path, monkeypatch):
    from seiltanzer import active_management
    app, client = _client(tmp_path, monkeypatch, lambda _: pytest.fail("provider called"))
    snapshot = _snapshot()
    snapshot["policy_manager"]["inputs"] = {"option_available": True, "chain_age_sec": 100}
    monkeypatch.setattr(app_module, "build_snapshot", lambda _: snapshot)

    def expire_source(out):
        out["policy_manager"]["inputs"]["chain_age_sec"] = 1801

    monkeypatch.setattr(active_management, "select_active_management", expire_source)
    try:
        response = client.post("/api/ai/verdict")
        assert response.status_code == 200
        assert response.json()["decision_data"]["mode"] == "STALE_DATA"
        assert response.json()["analysis_source"] == "server"
        assert not app.state.engine.journal.recent_ai_verdicts(1, limit=1)
    finally:
        app.state.engine.close()


def test_stale_options_review_uses_fresh_quote_and_no_option_economics(tmp_path, monkeypatch):
    from seiltanzer import ai_context_review
    app, client = _client(tmp_path, monkeypatch, lambda _: pytest.fail("action provider called"))
    engine = app.state.engine
    trade = engine.journal.active_trade()
    engine.position.record_manual_fill(trade, request_id='partial', close_fraction_current=.1,
                                      execution_price=96.5, execution_r=-.35)
    monkeypatch.setattr(engine, 'canonical_tick_payload', lambda **_: {
        'instrument': 'NAS100',
        'feeds': {'price': {'source': 'TradingView stream OANDA:NAS100USD',
                            'value': 95., 'status': 'live', 'ts': time.time() - 1}},
        'market': {'expected_final_r': 7777}, 'cone': {'sigma_R': 8888}})
    snapshot = _snapshot()
    snapshot['policy_manager']['inputs'] = {'option_available': True, 'chain_age_sec': 11225}
    snapshot['policy_manager']['policies'] = {'CLOSE_10': {'expected_final_r': 9999}}
    monkeypatch.setattr(app_module, 'build_snapshot', lambda _: snapshot)
    monkeypatch.setattr(ai_context_review, '_explain', lambda notes: (
        'Близость стопа важна для оценки оставшейся позиции.', 'test-context-llm'))
    before = engine.journal._conn.total_changes, engine.position._conn.total_changes
    try:
        response = client.post('/api/ai/verdict')
        assert response.status_code == 200
        body = response.json()
        report = body['verdict']
        assert body['analysis_source'] == 'llm_explanation'
        assert 'по котировке -0.485 R' in report
        assert 'Остаток от первоначального объёма 90%' in report
        assert 'Зафиксировано по журналу -0.035 R' in report
        assert all(value not in report for value in ['7777', '8888', '9999'])
        assert not any(field in body for field in ('management_decision', 'llm_shadow_decision'))
        assert before == (engine.journal._conn.total_changes, engine.position._conn.total_changes)
    finally:
        engine.close()


def test_market_quote_expiry_during_repricing_returns_context_before_action_publication(tmp_path, monkeypatch):
    from seiltanzer import ai_snapshot_market_refresh
    app, client = _client(tmp_path, monkeypatch, lambda _: pytest.fail("action provider called"))
    engine = app.state.engine

    def expired(*_):
        raise ai_snapshot_market_refresh.ReviewMarketUnavailable('fresh provider timestamp unavailable')

    monkeypatch.setattr(ai_snapshot_market_refresh, 'refresh_frozen_comparison', expired)
    monkeypatch.setattr(engine, 'canonical_tick_payload', lambda **_: {
        'instrument': 'NAS100', 'feeds': {'price': {'value': 96., 'status': 'live',
            'source': 'TradingView stream OANDA:NAS100USD', 'ts': time.time() - 200}}})
    monkeypatch.delenv('OPENROUTER_API_KEY', raising=False)
    monkeypatch.setattr(app_module, '_publish_unified_review',
                        lambda *_args, **_kw: pytest.fail("invalid action published"))
    try:
        response = client.post('/api/ai/verdict')
        assert response.status_code == 200
        body = response.json()
        assert body['decision_data']['mode'] == 'MARKET_CHANGED'
        assert 'Последняя доступная цена 96.00' in body['verdict']
        assert 'Открытая часть' not in body['verdict']
        assert 'management_decision' not in body
    finally:
        engine.close()
