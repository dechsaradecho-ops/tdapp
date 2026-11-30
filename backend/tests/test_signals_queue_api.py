from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.main import app
from app.services import signal_queue
from app.api.routes import signals as signals_route
from tests.test_workers import FakeDatabase


async def call(path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path)


async def post(path: str, body: dict) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(path, json=body)


@pytest.fixture(autouse=True)
def reset_state():
    yield
    app.state.db = FakeDatabase()
    app.state.broker = object()


def signal(signal_id: str, asset: str = "EURUSD", *, score: float = 80.0,
           age_min: float = 0.0, approval: str = "pending",
           created_at: str | None = None) -> dict:
    return {
        "id": signal_id,
        "asset": asset,
        "direction": "buy",
        "confidence": score,
        "opportunity_score": score,
        "entry": 1.10,
        "stop_loss": 1.09,
        "take_profit": 1.12,
        "approval": approval,
        "created_at": created_at if created_at is not None else (
            datetime.now(timezone.utc) - timedelta(minutes=age_min)
        ).isoformat(),
    }


@pytest.mark.asyncio
async def test_queue_endpoint_returns_ranked_rows_and_score_breakdown():
    now = datetime.now(timezone.utc)
    db = FakeDatabase(rows={
        "trading_settings": [{"id": 1, "order_mode": "auto", "signal_ttl_min": 30}],
        "signals": [
            signal("old", score=70, age_min=10),
            signal("new", asset="GBPUSD", score=68, age_min=5),
            signal("history", asset="USDJPY", score=99, approval="approved"),
        ],
    })
    app.state.db = db
    before = copy.deepcopy(db.rows)

    response = await call("/api/signals/queue?limit=100")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["policy_version"] == 1
    assert body["ttl_minutes"] == 30
    assert body["total"] == 2
    assert len(body["rows"]) == 2
    assert body["rows"][0]["signal_id"] == "new"
    assert body["rows"][0]["effective_score"] >= 10
    assert body["rows"][0]["selection_reason"] == "preempted"
    assert body["rows"][0]["execution_gate_status"] == "deferred_to_execution"
    assert {
        "raw_score", "raw_score_source", "age_minutes", "ttl_minutes",
        "remaining_factor", "effective_score", "incumbent_id", "margin",
        "created_at", "evaluated_at",
    } <= set(body["rows"][0])
    assert db.rows == before
    assert db.inserted == []


@pytest.mark.asyncio
async def test_queue_endpoint_matches_pure_scoring_function():
    row = signal("s1", score=90, age_min=15)
    db = FakeDatabase(rows={
        "trading_settings": [{"id": 1, "signal_ttl_min": 30}],
        "signals": [row],
    })
    app.state.db = db

    response = await call("/api/signals/queue")
    assert response.status_code == 200
    result = response.json()["rows"][0]
    evaluated = datetime.fromisoformat(result["evaluated_at"].replace("Z", "+00:00"))
    expected = signal_queue.score_breakdown(row, evaluated, 30)
    for key in ("raw_score", "age_minutes", "ttl_minutes", "remaining_factor",
                "effective_score", "minimum_effective_score"):
        assert result[key] == pytest.approx(expected[key])


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [0, -5])
async def test_queue_endpoint_invalid_ttl_returns_error_not_empty_queue(ttl):
    db = FakeDatabase(rows={
        "trading_settings": [{"id": 1, "signal_ttl_min": ttl}],
        "signals": [signal("s1")],
    })
    app.state.db = db

    response = await call("/api/signals/queue")

    assert response.status_code == 400
    body = response.json()
    assert body["ok"] is False
    assert body["error"] == "invalid_signal_ttl"
    assert db.rows["signals"][0]["approval"] == "pending"
    assert db.inserted == []


@pytest.mark.asyncio
async def test_queue_endpoint_settings_read_failure_is_explicit(monkeypatch):
    monkeypatch.setattr(signals_route, "try_load_settings", lambda _db: None)
    app.state.db = FakeDatabase(rows={"signals": [signal("s1")]})

    response = await call("/api/signals/queue")

    assert response.status_code == 503
    assert response.json()["ok"] is False
    assert response.json()["error"] == "settings_unreadable"


@pytest.mark.asyncio
async def test_queue_endpoint_db_failure_is_explicit():
    class BrokenDB(FakeDatabase):
        def select_ex(self, table, **kwargs):
            if table == "signals":
                raise RuntimeError("signals read failed")
            return super().select_ex(table, **kwargs)

    app.state.db = BrokenDB(rows={
        "trading_settings": [{"id": 1, "signal_ttl_min": 30}],
        "signals": [signal("s1")],
    })

    response = await call("/api/signals/queue")

    assert response.status_code == 503
    assert response.json()["ok"] is False
    assert response.json()["error"] == "pending_read_failed"


@pytest.mark.asyncio
async def test_queue_endpoint_reports_exclusions_without_mutating_rows():
    db = FakeDatabase(rows={
        "trading_settings": [{
            "id": 1, "signal_ttl_min": 30,
            "allowed_assets": ["EURUSD", "GBPUSD", "AUDUSD"],
        }],
        "signals": [
            signal("eur"),
            signal("gbp", asset="GBPUSD"),
            signal("bad-time", created_at="not-a-date"),
            signal("not-allowed", asset="USDJPY"),
            signal("below-floor", score=9),
            signal("duplicate", asset="AUDUSD"),
            signal("history", approval="approved"),
        ],
        "paper_trades": [{"id": "p1", "asset": "AUDUSD", "status": "open"}],
    })
    app.state.db = db
    before = copy.deepcopy(db.rows)

    response = await call("/api/signals/queue")
    assert response.status_code == 200
    body = response.json()
    assert {row["signal_id"] for row in body["rows"]} == {"eur", "gbp"}
    assert body["total"] == 2
    assert body["excluded_count"] == 4
    assert body["excluded_by_reason"] == {
        "invalid_timestamp": 1,
        "asset_not_allowed": 1,
        "below_score_floor": 1,
        "duplicate_asset": 1,
    }
    assert db.rows == before
    assert db.inserted == []


@pytest.mark.asyncio
async def test_queue_endpoint_reports_truncation_and_applies_limit(monkeypatch):
    monkeypatch.setattr(signals_route, "QUEUE_SCAN_MAX", 10)
    assets = [
        "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "NZDUSD", "USDCAD",
        "USDCHF", "EURGBP", "EURJPY", "EURAUD", "EURNZD",
    ]
    db = FakeDatabase(rows={
        "trading_settings": [{
            "id": 1, "signal_ttl_min": 30, "allowed_assets": assets,
        }],
        "signals": [signal(f"s{i}", asset=asset) for i, asset in enumerate(assets)],
    })
    app.state.db = db

    response = await call("/api/signals/queue?limit=5")
    assert response.status_code == 200
    body = response.json()
    assert body["scan_truncated"] is True
    assert body["total"] == 10
    assert len(body["rows"]) == 5
    assert body["excluded_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 1001])
async def test_queue_endpoint_rejects_invalid_limit(limit):
    app.state.db = FakeDatabase(rows={
        "trading_settings": [{"id": 1, "signal_ttl_min": 30}],
    })
    response = await call(f"/api/signals/queue?limit={limit}")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_reject_endpoint_conflicts_on_terminal_signal_without_audit():
    db = FakeDatabase(rows={"signals": [signal("done", approval="rejected")]})
    app.state.db = db

    response = await post("/api/signals/approve", {
        "signal_id": "done", "approve": False,
    })

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "conflict"
    assert body["current_status"] == "rejected"
    assert db.rows["signals"][0]["approval"] == "rejected"
    assert not [row for (_table, row) in db.inserted
                if row.get("event") == "rejected"]


@pytest.mark.asyncio
async def test_queue_endpoint_does_not_call_quote_or_broker_helpers(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("queue API must not call quote/execution helpers")

    monkeypatch.setattr(signals_route.quotes, "fetch_display_prices", forbidden)
    monkeypatch.setattr(signals_route.quotes, "fetch_all_snapshots", forbidden)
    monkeypatch.setattr(signals_route.quotes, "fetch_spot_prices", forbidden)
    monkeypatch.setattr(signals_route.execution, "execute_signal", forbidden)

    class ForbiddenBroker:
        def __getattr__(self, name):
            raise AssertionError(f"queue API must not access broker.{name}")

    app.state.broker = ForbiddenBroker()
    app.state.db = FakeDatabase(rows={
        "trading_settings": [{"id": 1, "signal_ttl_min": 30}],
        "signals": [signal("s1")],
    })
    response = await call("/api/signals/queue")
    assert response.status_code == 200
    assert response.json()["total"] == 1
