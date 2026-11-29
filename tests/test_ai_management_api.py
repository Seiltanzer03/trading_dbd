import pytest
import time
import json
import hashlib
from pathlib import Path
from fastapi.testclient import TestClient
from seiltanzer.app import create_app
from seiltanzer.config import Settings
from seiltanzer.app import _acknowledged_execution, _extended_manual_decision


def test_extended_action_cannot_replace_a_pending_partial_close():
    base = {"policy": "CLOSE_25", "manual_execution_required": True,
            "remaining_fraction_before_action": 1.0}
    action = {"policy": "TIGHTEN_STOP", "action_id": "shadow-action-1",
              "execution_status": "pending_execution"}
    assert _extended_manual_decision(base, action) is base


def test_broker_fill_price_supplies_r_when_market_quote_is_absent():
    trade = {"entry": 100.0, "stop": 90.0, "direction": "long"}
    assert _acknowledged_execution(trade, {"feeds": {}, "prob": {}}, 115.0) == (115.0, 1.5)


def test_position_endpoint_exposes_unconfirmed_stop_without_changing_actual_state(client):
    from test_llm_shadow_action_execution import _shadow, _register
    engine = client.app.state.engine
    trade = engine.journal.active_trade()
    target = (trade['entry'] + trade['stop']) / 2
    action = _register(engine.position, trade, _shadow('TIGHTEN_STOP', {'stop_price': target}),
                       captured=time.time(), review='pending-reference')
    body = client.get('/api/position').json()
    context = body['stop_execution_context']
    assert context['action_id'] == action['action_id']
    assert context['recorded_stop_price'] == trade['stop']
    assert context['proposed_stop_price'] == target
    assert context['pending_age_sec'] >= 0
    assert context['broker_execution_confirmed'] is False
    assert context['distance_r'] is None  # This endpoint does not acquire a quote.
    assert body['position_state']['active_stop_price'] == trade['stop']
    acknowledged = client.post('/api/ai/decision/ack', json={
        'trade_id': trade['id'], 'decision_id': action['action_id'],
        'executed': True, 'execution_price': trade['entry']})
    assert acknowledged.status_code == 200
    assert acknowledged.json()['stop_execution_context'] is None
    assert client.get('/api/position').json()['stop_execution_context'] is None

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    app = create_app(Settings(demo=True, data_dir=str(tmp_path)))
    engine = app.state.engine
    engine.market.refresh_price()
    price = engine.market.price["value"]
    trade = engine.journal.open_trade(3, "NAS100", "long", price,
                                      price*.99, price*1.025)
    engine.position.open_trade(trade)
    engine.on_trade_opened(trade)
    with TestClient(app) as c:
        yield c

def test_fallback_returns_structured_management_decision(client):
    response = client.post("/api/ai/verdict")
    assert response.status_code == 200
    body = response.json()
    decision = body["management_decision"]
    assert decision["policy"] in {"HOLD","CLOSE_10","CLOSE_25","CLOSE_50","EXIT"}
    assert decision["fraction_semantics"] == "fraction_of_current_remaining_position"
    assert body["mode"] == "deterministic_fallback"
    edge = body["edge_management"]
    assert edge["action_now"] == decision["policy"]
    assert edge["hard_risk_cvar_preserved"] is True
    assert edge["may_widen_stop"] is False
    assert edge["may_increase_position"] is False
    assert edge["automatic_execution_allowed"] is False


@pytest.mark.parametrize('coverage_compacted', [False, True])
def test_provider_timeout_is_retained_in_frozen_review_without_claiming_llm_opinion(client, monkeypatch, coverage_compacted):
    def timeout(snapshot):
        if coverage_compacted:
            # The live emergency compactor drops this presentation field; the
            # installed route must still normalize risk, authority and audit.
            snapshot.pop('metric_coverage', None)
        raise RuntimeError('provider_timeout_after_6.0s')
    monkeypatch.setattr('seiltanzer.app.request_verdict', timeout)
    response = client.post('/api/ai/verdict')
    assert response.status_code == 200
    body = response.json()
    assert body['provider_error']['code'] == 'provider_timeout'
    assert body['llm_shadow_decision']['status'] == 'unavailable'
    assert body['llm_shadow_decision']['reason_code'] == 'provider_timeout'
    raw = client.app.state.engine.journal._conn.execute(
        'SELECT snapshot_json FROM ai_verdicts ORDER BY id DESC LIMIT 1').fetchone()[0]
    frozen = json.loads(raw)
    assert frozen['ai_provider_status'] == {
        'mode': 'deterministic_fallback', 'code': 'provider_timeout', 'retriable': True,
        'scope': 'current_inference'}
    assert frozen['llm_shadow_decision']['status'] == 'unavailable'
    current = next(row for row in body['unified_edge_ensemble']['components']
                   if row['component_id'] == 'current_llm')
    assert current['effective_weight'] == 0
    assert body['management_decision']['automatic_execution_allowed'] is False
    assert 'FULL METRIC AUDIT' in body['verdict']
    assert 'Net selection floor:' in body['verdict']
    assert 'Покрытие: 0/0' not in body['verdict']
    assert 'HOLD проходит hard CVaR:' not in body['verdict']
    assert 'Арбитр: AI →' not in body['verdict']


def test_prospective_reaction_unavailability_is_frozen_before_provider_review_identity(client, monkeypatch):
    from seiltanzer.decision_research import canonical_snapshot
    seen = []
    def provider(snapshot):
        audit = snapshot['edge_family_event_reaction_audit']
        assert audit['network_calls'] is False and audit['available'] is False
        assert snapshot['review_id'] == canonical_snapshot(snapshot)['review_id']
        seen.append(audit)
        return {'verdict': 'bounded unavailable observed reaction', 'model': 'fixture'}
    monkeypatch.setattr('seiltanzer.app.request_verdict', provider)
    response = client.post('/api/ai/verdict')
    assert response.status_code == 200
    assert len(seen) == 1 and seen[0]['reason'] == 'RECEIVED_FOMC_STORE_UNAVAILABLE'


@pytest.mark.parametrize('commentary', [
    'Данные ограничивают вывод; следующий пересчёт при обновлении снимка.',
    '', 'Сейчас нужно закрыть позицию.'])
def test_actual_provider_transport_review_freezes_independent_input_and_response(client, monkeypatch, commentary):
    """Exercise the installed provider path, not a replacement request_verdict."""
    from seiltanzer import ai_runtime_report_v20 as report
    from seiltanzer import ai_provider_guard as guard
    from seiltanzer import ai_provider_explanation as provider
    from seiltanzer import app as app_module
    from seiltanzer.llm_decision_shadow import VALID_POLICIES

    calls = []
    reply = json.dumps({
        "explanation_ru": commentary,
        "shadow_decision": {"policy": "HOLD", "confidence": .7,
            "policy_scores": {name: float(name == "HOLD") for name in VALID_POLICIES},
            "reason_ru": "Оценка всех доступных действий с сохранением риска.",
            "key_evidence": ["Опционная геометрия и текущая цена"],
            "counter_evidence": ["Модельное исполнение не гарантировано"],
            "evidence_families": ["option_distribution", "price_path"],
            "invalidation_conditions": ["Новый снимок цены"]}}, ensure_ascii=False)

    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {"model": "transport-fixture", "choices": [{"message": {"content": reply}}]}

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is False
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def post(self, url, **kwargs):
            assert url == "https://openrouter.ai/api/v1/chat/completions"
            calls.append(kwargs["json"])
            return Response()

    monkeypatch.setenv("OPENROUTER_API_KEY", "transport-secret-not-to-persist")
    # This exact-generation source is read through the real bounded local
    # loader and reaches the real masked provider request before publication.
    source_cutoff = time.time() - 1
    generation = "a" * 40
    monkeypatch.setattr("seiltanzer.runtime_git_identity.runtime_git_sha", lambda: generation)
    source = {"source_id": "fixture:macro:rate", "source_verified": True,
        "instrument": "NAS100", "observed_ts": source_cutoff - 10,
        "received_ts": source_cutoff - 8, "quality": .8,
        "features": {"macro.expected_rate_change": -.2}}
    bundle = {"contract_version": "edge-family-source-bundle-v1",
        "edge_policy": "g1s-manual-trader-high-risk-edge-policy-v1",
        "production_authority": False,
        "publication_contract_version": "active-edge-exact-sha-publication-v1",
        "published_for_sha": generation, "captured_ts": source_cutoff,
        "instruments": {"NAS100": {"edge_family_sources": {"macro": [source]},
            "readiness": {"macro": {"available": True, "reason": "SOURCE_CONTEXT_ONLY"}}}}}
    directory = Path(client.app.state.engine.settings.data_dir) / "research"
    directory.mkdir(exist_ok=True)
    (directory / "edge_family_sources_latest.json").write_text(json.dumps(bundle))
    monkeypatch.setattr(report.httpx, "Client", Client)
    # create_app alone does not run __main__'s production provider installers.
    # Install precisely those layers, restoring module globals after this test.
    monkeypatch.setattr(app_module, "request_verdict", app_module.request_verdict)
    monkeypatch.setattr(provider, "request_explanation", provider.request_explanation)
    for name in ("_quality_lines", "_metric_audit_lines", "normalize_structured_report"):
        monkeypatch.setattr(report._v19, name, getattr(report._v19, name))
    monkeypatch.setattr(report, "_INSTALLED", False)
    provider.install_ai_provider_explanation()
    report.install_ai_runtime_report_v20()
    guard._close_circuit()
    response = client.post("/api/ai/verdict")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mode"] == "llm", body
    assert len(calls) == 1
    shadow = body["llm_shadow_decision"]
    assert shadow["selection_masked"] is True
    assert set(shadow["policy_scores"]) == set(VALID_POLICIES)
    current_llm = next(row for row in body["unified_edge_ensemble"]["components"]
                       if row["component_id"] == "current_llm")
    assert current_llm["available"] is True
    assert current_llm["effective_weight"] > 0
    assert current_llm["self_confidence_used_for_weight"] is False
    sent = json.loads(calls[0]["messages"][1]["content"].split("\n", 1)[1])
    hidden = {"management_decision", "recommendation", "management_arbiter",
              "winner", "selected_policy", "selected_candidate", "selected"}
    def check_masked(value):
        if isinstance(value, dict):
            assert not hidden.intersection(value)
            for child in value.values():
                check_masked(child)
        elif isinstance(value, list):
            for child in value:
                check_masked(child)
    check_masked(sent)
    from seiltanzer.ai_provider_decision_packet import restore_decision_rows
    sent_rows = restore_decision_rows(sent)
    assert len(sent_rows["active_management_candidates"]) == 7
    assert sent["edge_family_facts"]["macro"]["features"]["macro.expected_rate_change"] == -.2
    assert "edge_family_source_bundle_audit" not in sent
    assert {row["policy"] for row in sent_rows["active_management_candidates"]} == set(VALID_POLICIES) - {
        "HOLD", "CLOSE_10", "CLOSE_25", "CLOSE_50", "EXIT"}
    contract = shadow["input_contract"]
    assert contract["version"] == "independent-llm-transport-v2"
    assert contract["quant_selection_masked"] is True
    full = json.loads(contract['full_input_json'])
    assert full["edge_family_source_bundle_audit"]["source_record_n"] == 1
    assert full["edge_family_source_bundle_audit"]["models_loaded"] == 0
    assert json.loads(contract["provider_request_json"]) == calls[0]
    assert sent == json.loads(contract["frozen_input_json"])
    assert "transport-secret-not-to-persist" not in json.dumps(shadow)

    stored = client.app.state.engine.journal._conn.execute(
        "SELECT snapshot_json,snapshot_sha256 FROM decision_snapshots ORDER BY recorded_ts DESC LIMIT 1").fetchone()
    frozen = json.loads(stored["snapshot_json"])
    assert frozen["llm_shadow_decision"] == shadow
    assert frozen["edge_family_sources"]["macro"] == [source]
    assert frozen["edge_family_source_bundle_audit"]["reason"] == "EXACT_SHA_LOCAL_SOURCE_FACTS"
    assert frozen["llm_shadow_decision"]["provider_response_json"] == reply
    assert stored["snapshot_sha256"] == hashlib.sha256(stored["snapshot_json"].encode()).hexdigest()
    assert shadow["input_captured_ts"] == frozen["captured_ts"]
    assert shadow["provider_response_received_ts"] >= shadow["input_captured_ts"]
    assert contract["frozen_input_sha256"] == hashlib.sha256(contract["frozen_input_json"].encode()).hexdigest()


def test_local_family_bundle_merge_preserves_existing_records_and_deduplicates_ids(monkeypatch):
    from seiltanzer.app import _attach_family_source_bundle
    first = {"source_id": "same", "features": {"macro.value": 1}}
    extra = {"source_id": "new", "features": {"macro.value": 2}}
    snapshot = {"edge_family_sources": {"macro": first, "session": "preserve-malformed"}}
    monkeypatch.setattr("seiltanzer.edge_family_source_runtime.load_family_source_context",
        lambda *args, **kwargs: {"edge_family_sources": {
            "macro": [{"source_id": "same", "features": {"macro.value": 999}}, extra],
            "session": [{"source_id": "calendar"}]},
            "edge_family_source_bundle_audit": {"available": True}})
    _attach_family_source_bundle(object(), snapshot)
    assert snapshot["edge_family_sources"]["macro"] == [first, extra]
    assert snapshot["edge_family_sources"]["session"] == "preserve-malformed"
    assert snapshot["edge_family_source_bundle_audit"]["existing_families_preserved_unmergeable"] == ["session"]


def test_extended_shadow_action_is_registered_and_manually_acknowledged(
    client, monkeypatch,
):
    from seiltanzer.app import _refresh_management_decision

    initial = True
    def legacy_close(engine, snapshot, trade):
        nonlocal initial
        if initial:
            # A legacy close does not suppress evaluation of extended actions.
            snapshot["policy_manager"]["management_decision"]["policy"] = "CLOSE_25"
            initial = False
        return _refresh_management_decision(engine, snapshot, trade)

    monkeypatch.setattr("seiltanzer.app._refresh_management_decision", legacy_close)
    _install_adverse_frozen_candidates(monkeypatch, explicit_common_bank=True)

    def fake_verdict(snapshot):
        geometry = snapshot["trade_geometry"]
        current = float(geometry["current"])
        active_stop = float(geometry["active_risk_barrier"])
        target = active_stop + (current - active_stop) * 0.5
        return {
            "verdict": "test shadow action",
            "model": "test-provider",
                "llm_shadow_decision": {
                    "status": "ok",
                    "policy": "TIGHTEN_STOP",
                    "confidence": 0.8,
                    "policy_scores": {name: float(name == 'TIGHTEN_STOP') for name in (
                        'HOLD', 'CLOSE_10', 'CLOSE_25', 'CLOSE_50', 'EXIT', 'MOVE_TO_BE',
                        'TIGHTEN_STOP', 'TRAIL_GAMMA_FLIP', 'REDUCE_TAKE', 'EXTEND_TAKE',
                        'SCALE_OUT_ON_SPIKE', 'TIME_STOP')},
                    "production_authority": False,
                    "quant_evaluation": {"status": "eligible", "production_authority": True,
                                         "reason": "ROBUST_EXPECTED_GAIN_AND_CVAR_PASS"},
                "automatic_execution_allowed": False,
                "working_action": {
                    "contract_version": "llm-shadow-manual-action-v1",
                    "status": "READY_FOR_MANUAL_CONFIRMATION",
                    "policy": "TIGHTEN_STOP",
                    "confidence": 0.8,
                    "instruction_ru": f"Подтянуть стоп к {target:g}",
                    "parameters": {"stop_price": target, "anchor": "TEST"},
                    "manual_confirmation_required": True,
                    "automatic_execution_allowed": False,
                    "may_widen_stop": False,
                    "may_increase_position": False,
                },
            },
        }

    monkeypatch.setattr("seiltanzer.app.request_verdict", fake_verdict)
    response = client.post("/api/ai/verdict")
    assert response.status_code == 200
    body = response.json()
    # The independently supplied LLM opinion is retained. The common ranking
    # publishes its selected, quantified action in a different field.
    assert body["llm_shadow_decision"]["production_authority"] is False
    assert body["llm_shadow_decision"]["policy"] == "TIGHTEN_STOP"
    assert next(row for row in body['unified_edge_ensemble']['scheme_comparisons']
                if row['scheme'] == 'legacy_control')['selected_policy'] == 'CLOSE_25'
    assert len(body['unified_edge_ensemble']['candidates']) == 12
    assert 'selected_management_action' in body, {
        'policy':body['unified_edge_ensemble']['selected_policy'],
        'candidates':[{k:row.get(k) for k in ('policy','eligible','reason','score','expected_net_r','cvar10_net_r')}
            for row in body['unified_edge_ensemble']['candidates']]}
    action = body["selected_management_action"]["working_action"]
    assert body["selected_management_action"]["production_authority"] is True
    assert action["action_id"].startswith("management-action-")
    assert action["execution_status"] == "pending_execution"
    assert action["production_authority"] is True
    decision = body["management_decision"]
    assert decision["policy"] in {"TIME_STOP", "TIGHTEN_STOP", "MOVE_TO_BE"}
    assert decision["decision_id"] == action["action_id"]
    assert decision["quant_baseline_policy"] == "HOLD"
    assert decision["authority"] == "AI_RISK_OVERLAY_EXTENDED"
    assert decision["automatic_execution_allowed"] is False
    assert body["edge_management"]["action_now"] == decision["policy"]
    assert body["edge_management"]["instruction_ru"] == action["instruction_ru"]

    journal = client.app.state.engine.journal
    stored = journal._conn.execute(
        "SELECT review_id,production_policy,snapshot_json FROM decision_snapshots "
        "ORDER BY recorded_ts DESC LIMIT 1").fetchone()
    assert stored["production_policy"] == decision["policy"]
    assert journal._conn.execute(
        "SELECT review_id FROM management_decisions WHERE review_id=?",
        (stored["review_id"],)).fetchone()[0] == stored["review_id"]
    assert client.app.state.engine.position._conn.execute(
        "SELECT review_id FROM llm_shadow_manual_actions WHERE action_id=?",
        (action["action_id"],)).fetchone()[0] == stored["review_id"]

    acknowledged = client.post("/api/ai/decision/ack", json={
        "decision_id": decision["decision_id"],
        "trade_id": action["trade_id"],
        "executed": True,
        "execution_price": client.app.state.engine._current_instrument_price(
            client.app.state.engine.journal.active_trade()),
    })
    assert acknowledged.status_code == 200
    result = acknowledged.json()
    expected_status = "armed" if decision["policy"] == "TIME_STOP" else "executed"
    assert result["execution_status"] == expected_status
    if decision["policy"] == "TIGHTEN_STOP":
        assert result["position_state"]["active_stop_type"] == "TIGHTENED"
    assert client.get("/api/position").json()["shadow_actions"][-1]["status"] == expected_status


def test_unquantified_llm_action_cannot_replace_production_hold(client, monkeypatch):
    monkeypatch.setattr("seiltanzer.app.request_verdict", lambda snapshot: {
        "verdict": "Unverified candidate", "model": "test-provider",
        "llm_shadow_decision": {
            "status": "ok", "policy": "TIGHTEN_STOP", "confidence": .9,
            "working_action": {
                "status": "READY_FOR_MANUAL_CONFIRMATION", "policy": "TIGHTEN_STOP",
                "confidence": .9, "parameters": {"stop_price": 1},
                "manual_confirmation_required": True,
                "automatic_execution_allowed": False,
            },
        },
    })
    response = client.post("/api/ai/verdict")
    assert response.status_code == 200
    assert response.json()["management_decision"]["policy"] in {
        "HOLD", "CLOSE_10", "CLOSE_25", "CLOSE_50", "EXIT"}
    assert client.get("/api/position").json()["shadow_actions"] == []


def test_deterministic_active_action_without_llm_is_saved_and_manually_confirmed(client, monkeypatch):
    from seiltanzer.app import _refresh_management_decision
    def hold(engine, snapshot, trade):
        snapshot['policy_manager']['management_decision']['policy'] = 'HOLD'
        snapshot['policy_manager']['selection_rule']['eligible'] = ['HOLD']
        return _refresh_management_decision(engine, snapshot, trade)
    monkeypatch.setattr('seiltanzer.app._refresh_management_decision', hold)
    _install_adverse_frozen_candidates(monkeypatch)
    def offline(snapshot):
        # A controlled adverse model fixture exercises the actual selector and
        # ledger; no candidate or quant gate is mocked.
        raise RuntimeError('OpenRouter connection failed: ReadTimeout')
    monkeypatch.setattr('seiltanzer.app.request_verdict', offline)
    response = client.post('/api/ai/verdict')
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['mode'] == 'deterministic_fallback'
    action = body['management_decision']
    assert action['policy'] in {'TIME_STOP', 'TIGHTEN_STOP', 'MOVE_TO_BE'}
    assert action['automatic_execution_allowed'] is False
    assert '**РАСШИРЕННОЕ РЕШЕНИЕ' in body['verdict']
    assert len(body['active_management_candidates']) == 7
    assert body['management_calculation_audit']['status'] == 'AVAILABLE'
    result = client.post('/api/ai/decision/ack', json={
        'decision_id': action['decision_id'], 'trade_id': action['trade_id'],
        'executed': True,
        'execution_price': client.app.state.engine._current_instrument_price(
            client.app.state.engine.journal.active_trade()),
    })
    assert result.status_code == 200, result.text
    assert result.json()['execution_status'] == ('armed' if action['policy'] == 'TIME_STOP' else 'executed')
    assert result.json()['position_state']['remaining_position_fraction'] == 1


def _install_adverse_frozen_candidates(monkeypatch, explicit_common_bank=False):
    from seiltanzer.active_management import select_active_management
    def quantify(snapshot):
        # Set the model before the shared frozen candidate calculations. The
        # provider cannot retroactively replace the scenario inputs.
        manager = snapshot['policy_manager']
        manager['decision_reliability'] = {'level': 'высокая'}
        manager['evidence']['data_quality']['reliability'] = {'level': 'высокая'}
        snapshot['metric_coverage'] = {}
        manager['gate']['data_reliability'] = 'высокая'
        manager['input_audit']['rows']['instrument_price'].update(
            available=True, status='live', source='test direct', production_authority=True)
        manager['inputs'].update(drift_R=-2, sigma_R=.3)
        if explicit_common_bank:
            # Isolate the current model's vote from unrelated demo historical
            # opinions; all candidates still pass the real economic/risk gates.
            manager['active_edge_provisional_weight'] = {'available': False}
            manager['llm_edge_exploratory_weight'] = {'available': False}
            manager['mathematical_edge'] = {'available': False}
            start = manager['inputs']['r0']
            stop = manager['inputs']['stop_r']
            manager['unified_scenario_bank'] = {
                'captured_ts': snapshot['captured_ts'],
                'horizon_minutes': manager['inputs']['horizon_minutes'],
                'state_space': 'R_multiple_of_initial_risk',
                # Retain upside on one path and an adverse tail on the other:
                # a tighter stop can beat both HOLD and the now-admitted EXIT.
                # Two uniformly falling paths correctly select EXIT instead;
                # that is not a fixture for extended-action registration.
                # Enough varied model paths for the real paired uncertainty
                # check; two paths alone correctly fail its benefit bound.
                # These are test scenarios, not observed independent trades.
                'r_paths': [[start, start + .6 + .005*i, start + .6 + .005*i]
                            for i in range(16)] +
                           [[start, (start + stop) / 2 - .05 - .003*i, stop - .1 - .002*i]
                            for i in range(16)],
                'weights': [1/32]*32, 'source': 'controlled_paired_execution_fixture',
                'measure': 'explicit_test_measure', 'distribution_kind': 'supplied_weighted_paths'}
        return select_active_management(snapshot)
    monkeypatch.setattr('seiltanzer.active_management.select_active_management', quantify)


def test_journal_failure_restores_prior_pending_decision(client, monkeypatch):
    engine = client.app.state.engine
    trade = engine.journal.active_trade()
    previous = {"captured_ts": time.time() - 1., "trade_id": trade["id"],
        "position_state": engine.position.state(trade),
        "policy_manager": {"recommendation": {"policy": "CLOSE_25"}}}
    old = engine.position.preview_decision(previous, trade)
    previous["policy_manager"]["management_decision"] = old
    engine.position.register_decision(previous, "previous-published-review", trade)
    monkeypatch.setattr('seiltanzer.app.request_verdict', lambda snapshot: {
        "verdict": "test", "model": "test", "llm_shadow_decision": {
            "policy": "HOLD", "status": "ok", "production_authority": False}})
    monkeypatch.setattr(engine.journal, 'record_ai_verdict',
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk unavailable")))
    response = client.post('/api/ai/verdict')
    assert response.status_code == 500
    assert response.json()['error']['code'] == 'journal_error'
    rows = [dict(row) for row in engine.position._conn.execute(
        'SELECT decision_id,status FROM management_decisions')]
    assert next(row for row in rows if row['decision_id'] == old['decision_id'])['status'] == 'pending_execution'
    assert all(row['status'] == 'publication_failed' for row in rows
               if row['decision_id'] != old['decision_id'])
    acknowledged = engine.position.acknowledge(
        decision_id=old['decision_id'], trade=trade, executed=True,
        execution_price=trade['entry'], execution_r=0.)
    assert acknowledged['execution_status'] == 'executed'


def test_trade_edit_during_provider_call_rejects_stale_model(client, monkeypatch):
    engine = client.app.state.engine
    def provider(snapshot):
        trade = engine.journal.active_trade()
        engine.journal.edit_trade(trade['id'], entry=trade['entry'] + 1.)
        return {"verdict": "old model", "model": "test"}
    monkeypatch.setattr('seiltanzer.app.request_verdict', provider)
    response = client.post('/api/ai/verdict')
    assert response.status_code == 409
    assert response.json()['error']['code'] == 'stale_decision'
    assert engine.position._conn.execute('SELECT COUNT(*) FROM management_decisions').fetchone()[0] == 0


def test_market_family_forecast_freezes_current_macro_and_event_inputs(client, monkeypatch):
    engine = client.app.state.engine
    monkeypatch.setattr(engine.passive, '_macro_data_factory', object(), raising=False)
    monkeypatch.setattr('seiltanzer.macro_t0_context.build_macro_t0_context',
                        lambda *args, **kwargs: {'captured_current_macro': True})
    observed = []
    def attach(engine, snapshot):
        assert snapshot.get('macro_context_v1') == {'captured_current_macro': True}
        assert 'edge_family_event_reaction_audit' in snapshot
        observed.append(snapshot['captured_ts'])
    monkeypatch.setattr('seiltanzer.edge_family_market.attach_market_family_context', attach)
    response = client.post('/api/ai/verdict')
    assert response.status_code == 200
    assert len(observed) == 1
