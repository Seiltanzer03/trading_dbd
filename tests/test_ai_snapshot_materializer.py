import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from seiltanzer import app as app_module

from seiltanzer.ai_snapshot_materializer import (
    AISnapshotMaterializer,
    SnapshotNotReady,
    install_ai_snapshot_materializer,
)


class FakeJournal:
    def __init__(self, trade_id=1):
        self.trade_id = trade_id
        self.entry = 100.0
        self.stop = 90.0
        self.take = 130.0
        self.direction = "long"

    def active_trade(self):
        if self.trade_id is None:
            return None
        return {
            "id": self.trade_id,
            "entry": self.entry,
            "stop": self.stop,
            "take": self.take,
            "direction": self.direction,
        }


class FakeMarket:
    def __init__(self):
        self.price = {"value": 101.0}
        self.chain = {"asof_ts": 1000.0, "source": "test"}


class FakeEngine:
    def __init__(self, trade_id=1):
        self.journal = FakeJournal(trade_id)
        self.market = FakeMarket()

    def _current_instrument_price(self, _trade):
        return self.market.price["value"]


def test_status_returns_a_copy_of_precomputed_family_receipt_without_inference(monkeypatch):
    from seiltanzer import edge_family_market
    mat=AISnapshotMaterializer(FakeEngine(),lambda e:{})
    mat._family_runtime_status={'available_forecasts_at_capture':1,'families':{'session':{'target_symbol':'OANDA:NAS100USD'}}}
    monkeypatch.setattr(edge_family_market,'family_runtime_status',lambda s:(_ for _ in ()).throw(AssertionError('request-time inference')))
    result=mat.status()['family_market_forecasts']
    assert result['available_forecasts_at_capture']==1
    result['families']['session']['target_symbol']='changed'
    assert mat._family_runtime_status['families']['session']['target_symbol']=='OANDA:NAS100USD'


def snapshot(trade_id=1, current_r=0.10, next_rung=0.20):
    return {
        "captured_ts": time.time(),
        "trade_id": trade_id,
        "trade_geometry": {"current_r": current_r},
        "policy_manager": {
            "recommendation": {"next_rung_r": next_rung},
            "cancellation_boundary": {"available": False},
            "first_touch_clock": {"risk_barrier_r": -1.0},
        },
    }


def test_materializer_returns_same_review_without_periodic_heavy_rebuild():
    engine = FakeEngine()
    calls = []

    def builder(_engine):
        calls.append(1)
        return snapshot()

    mat = AISnapshotMaterializer(engine, builder, startup_delay_sec=0,
                                 watch_interval_sec=1)
    mat._build_once()
    mat._built_at = time.time() - 3600
    result = mat.cached_build_snapshot(engine)

    assert len(calls) == 1
    assert result["trade_id"] == 1
    assert result["materialization"]["request_path_recomputed"] is False
    assert result["next_review_trigger"]["movement_delta_r"] == 0.15
    assert result["next_review_trigger"]["lower_price"] == 99.5
    assert result["next_review_trigger"]["upper_price"] == 102.5
    assert mat.status()["periodic_heavy_recompute"] is False
    assert mat.status()["ready"] is True


@pytest.mark.parametrize("publication_timing", ["before_capture", "after_capture", "after_read"])
def test_family_source_publication_only_invalidates_when_not_frozen(
    tmp_path, monkeypatch, publication_timing,
):
    from seiltanzer import edge_family_market
    from seiltanzer.edge_family_source_runtime import CONTRACT, POLICY, PUBLICATION

    engine = FakeEngine()
    engine.settings = SimpleNamespace(data_dir=tmp_path)
    sha = "a" * 40
    monkeypatch.setattr("seiltanzer.runtime_git_identity.runtime_git_sha", lambda: sha)
    research = tmp_path / "research"
    research.mkdir()
    path = research / "edge_family_sources_runtime.json"

    def publish(source_id):
        now = time.time()
        source = {
            "source_id": source_id, "source_verified": True, "instrument": "BTCUSD",
            "observed_ts": now - 5, "received_ts": now - 4, "quality": 0.8,
            "linked_returns": [{"leader": "ETHUSD", "start_ts": now - 305,
                                "end_ts": now - 5, "start_price": 100, "end_price": 101}],
        }
        staged = research / "staged.json"
        staged.write_text(json.dumps({
            "contract_version": CONTRACT, "edge_policy": POLICY,
            "production_authority": False, "publication_contract_version": PUBLICATION,
            "published_for_sha": sha, "captured_ts": now - 3,
            "instruments": {"BTCUSD": {"edge_family_sources": {"intermarket": [source]}}},
        }))
        staged.replace(path)

    consumed = []

    def attach_context(_engine, row):
        records = row.get("edge_family_sources", {}).get("intermarket", [])
        consumed.extend(record["source_id"] for record in records)
        if publication_timing == "after_read":
            publish("after-read")

    monkeypatch.setattr(edge_family_market, "attach_market_family_context", attach_context)

    def builder(_engine):
        if publication_timing != "after_capture":
            publish("during-build")
        row = {**snapshot(), "strategy": {"instrument": "BTCUSD"}}
        if publication_timing == "after_capture":
            row["captured_ts"] -= 1
            publish("after-capture")
        return row

    publish("initial")
    mat = AISnapshotMaterializer(engine, builder, startup_delay_sec=0)
    mat._build_once()

    if publication_timing == "before_capture":
        assert consumed == ["during-build"]
        assert mat.cached_build_snapshot(engine)["trade_id"] == 1
    else:
        assert consumed == (["during-build"] if publication_timing == "after_read" else [])
        with pytest.raises(SnapshotNotReady, match="AI_SNAPSHOT_WARMING") as error:
            mat.cached_build_snapshot(engine)
        assert error.value.status["reason"] == "EXPERT_PUBLICATION_CHANGED"


def test_price_move_0_15r_invalidates_and_requests_refresh():
    engine = FakeEngine()
    mat = AISnapshotMaterializer(engine, lambda _: snapshot(),
                                 watch_interval_sec=1)
    mat._build_once()
    engine.market.price["value"] = 102.5

    with pytest.raises(SnapshotNotReady) as exc:
        mat.cached_build_snapshot(engine)

    assert exc.value.status["reason"] == "PRICE_MOVED_0_15R"
    assert exc.value.status["ready"] is False
    assert mat._wake.is_set()


def test_strategy_boundary_crossing_invalidates_before_0_15r():
    engine = FakeEngine()
    mat = AISnapshotMaterializer(engine, lambda _: snapshot(next_rung=0.18),
                                 watch_interval_sec=1)
    mat._build_once()
    engine.market.price["value"] = 101.9

    with pytest.raises(SnapshotNotReady) as exc:
        mat.cached_build_snapshot(engine)

    assert exc.value.status["reason"] == "STRATEGY_OR_RISK_BOUNDARY_CROSSED"


def test_new_option_chain_invalidates_review_without_network_call():
    engine = FakeEngine()
    mat = AISnapshotMaterializer(engine, lambda _: snapshot(),
                                 watch_interval_sec=1)
    mat._build_once()
    engine.market.chain["asof_ts"] = 1100.0

    with pytest.raises(SnapshotNotReady) as exc:
        mat.cached_build_snapshot(engine)

    assert exc.value.status["reason"] == "NEW_OPTION_CHAIN"


def test_materializer_never_serves_snapshot_after_active_trade_changes():
    engine = FakeEngine(1)
    mat = AISnapshotMaterializer(engine, lambda _: snapshot(1),
                                 watch_interval_sec=1)
    mat._build_once()
    engine.journal.trade_id = 2

    with pytest.raises(SnapshotNotReady) as exc:
        mat.cached_build_snapshot(engine)

    assert exc.value.status["reason"] == "TRADE_CHANGED"
    assert exc.value.status["ready"] is False


def test_failed_event_build_does_not_revalidate_old_crossed_snapshot():
    engine = FakeEngine()
    answers = [snapshot(), RuntimeError("boom")]

    def builder(_):
        value = answers.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    mat = AISnapshotMaterializer(engine, builder, watch_interval_sec=1)
    mat._build_once()
    first_built = mat._built_at
    mat.request_refresh("PRICE_MOVED_0_15R")
    mat._build_once()

    assert mat.status()["last_error"].startswith("RuntimeError:boom")
    assert mat._built_at == first_built
    with pytest.raises(SnapshotNotReady):
        mat.cached_build_snapshot(engine)


def test_slow_build_anchors_next_review_to_completion_market_state():
    engine = FakeEngine()
    engine.journal.active_trade = lambda: {
        "id": 1,
        "instrument": "NAS100",
        "entry": 100.0,
        "stop": 90.0,
        "take": 130.0,
        "direction": "long",
    }
    quote = {"value": 101.0, "status": "no_data", "fresh": False}
    engine.canonical_tick_payload = lambda **_: {
        "instrument": "NAS100",
        "feeds": {"price": dict(quote)},
    }

    def builder(_engine):
        # The quote becomes available and moves 0.20R while the expensive
        # deterministic build is in flight.
        quote.update({"value": 103.0, "status": "ok", "fresh": True})
        row = snapshot(current_r=0.10)
        row["strategy"] = {"instrument": "NAS100"}
        row["policy_manager"]["input_audit"] = {
            "rows": {"instrument_price": {"available": True}},
        }
        return row

    mat = AISnapshotMaterializer(engine, builder, watch_interval_sec=1)
    mat._build_once()

    status = mat.status()
    assert status["ready"] is True
    assert status["baseline_r"] == 0.3
    assert status["canonical_quote_available"] is True
    assert mat._event_reason() is None
    frozen = mat.cached_build_snapshot(engine)
    assert frozen["next_review_trigger"]["baseline_r"] == 0.3
    assert frozen["next_review_trigger"]["lower_price"] == 101.5
    assert frozen["next_review_trigger"]["upper_price"] == 104.5


def test_no_active_trade_is_fast_unavailable_not_a_fake_snapshot():
    engine = FakeEngine(None)
    mat = AISnapshotMaterializer(engine, lambda _: (_ for _ in ()).throw(AssertionError()),
                                 watch_interval_sec=1)
    mat._build_once()

    with pytest.raises(SnapshotNotReady) as exc:
        mat.cached_build_snapshot(engine)
    assert exc.value.status["reason"] == "SNAPSHOT_WARMING"
    assert exc.value.status["ready"] is False
    assert mat._snapshot is None


def test_status_distinguishes_normal_and_emergency_budget_compaction():
    engine = FakeEngine()
    answers = [
        {
            **snapshot(),
            "snapshot_budget": {
                "compacted": True,
                "final_bytes": 70_000,
                "target_bytes": 80_000,
                "limit_bytes": 96_000,
            },
        },
        {
            **snapshot(),
            "snapshot_budget": {
                "compacted": True,
                "final_bytes": 72_000,
                "target_bytes": 80_000,
                "limit_bytes": 96_000,
                "report_integrity_degraded": True,
                "degrade_reason": "BASE_REPORT_INTEGRITY_BYTE_BUDGET",
                "degrade_level": "STRICT_AUTHORITATIVE",
            },
        },
    ]
    mat = AISnapshotMaterializer(engine, lambda _: answers.pop(0),
                                 watch_interval_sec=1)

    mat._build_once()
    normal = mat.status()["snapshot_budget"]
    assert normal["normal_compaction"] is True
    assert normal["degraded"] is False
    assert normal["degraded_build_n"] == 0

    mat.request_refresh("TEST_REFRESH")
    mat._build_once()
    degraded = mat.status()["snapshot_budget"]
    assert degraded["degraded"] is True
    assert degraded["degrade_level"] == "STRICT_AUTHORITATIVE"
    assert degraded["degraded_build_n"] == 1
    assert degraded["strict_compaction_build_n"] == 1


def test_install_defers_worker_until_real_fastapi_lifespan(monkeypatch):
    app = FastAPI()
    engine = FakeEngine()

    @app.post("/api/ai/verdict")
    def verdict():
        return engine

    started = threading.Event()
    monkeypatch.setattr(app_module, "build_snapshot", lambda runtime: snapshot())
    monkeypatch.setattr(AISnapshotMaterializer, "start", lambda self: started.set())

    install_ai_snapshot_materializer(app)

    assert not started.is_set()

    async def exercise_lifespan():
        async with app.router.lifespan_context(app):
            assert started.is_set()

    asyncio.run(exercise_lifespan())
