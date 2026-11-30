"""Tests for the signal lifecycle log (signal_log service + endpoint + hooks).

Covers: log_event insert/skip/swallow/unknown-event, TTL purge (per-row
fallback path — FakeDatabase has no delete_before), summary aggregation,
GET /api/system/signal-logs, and the lifecycle hooks wired into the scanner
(created), execution (order_opened / order_blocked / expired), approve route
(rejected) and position guard (closed).

Run from backend/: d:\\tdapp\\.venv\\Scripts\\python.exe -m pytest tests/test_signal_log.py -v
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import signal_log
from tests.test_workers import FakeDatabase


def _row(days_old: float, event: str = "created", asset: str = "EURUSD") -> dict:
    created = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
    return {"id": f"row-{days_old}-{event}-{asset}", "created_at": created,
            "signal_id": f"sig-{asset}", "asset": asset, "direction": "buy",
            "event": event, "confidence": 80.0, "entry": 1.1, "source": "scanner",
            "reason": "test row", "ticket": "", "volume": None, "pnl": None,
            "exit_price": None}


# ---------------------------------------------------------------------------
# log_event
# ---------------------------------------------------------------------------
class TestLogEvent:
    def test_log_event_inserts_row(self):
        db = FakeDatabase()
        signal_log.log_event(db=db, event="created", signal_id="s1",
                             asset="XAUUSD", direction="BUY", confidence=88.5,
                             entry=2400.0, stop_loss=2350.0,
                             take_profit=2500.0, source="scanner",
                             reason="EMA cross + strong regime")
        assert len(db.inserted) == 1
        table, row = db.inserted[0]
        assert table == "signal_logs"
        assert row["event"] == "created"
        assert row["direction"] == "buy"  # lowercased
        assert row["confidence"] == 88.5
        assert row["asset"] == "XAUUSD"

    def test_log_event_ignores_malformed_numeric_fields(self):
        db = FakeDatabase()
        signal_log.log_event(
            db=db, event="order_blocked", signal_id="s1", confidence="bad",
            entry=object(), stop_loss=float("nan"), take_profit=float("inf"),
            volume=True, pnl="bad", exit_price=None,
        )
        row = db.inserted[0][1]
        assert row["event"] == "order_blocked"
        for field in ("confidence", "entry", "stop_loss", "take_profit",
                      "volume", "pnl", "exit_price"):
            assert field not in row

    def test_log_event_skips_when_db_none(self):
        signal_log.log_event(db=None, event="created")  # must not raise

    def test_log_event_skips_when_db_unavailable(self):
        class Dead:
            available = False
        signal_log.log_event(db=Dead(), event="created")  # must not raise

    def test_log_event_swallows_db_errors(self):
        class Boom:
            available = True

            def insert(self, *a, **k):
                raise RuntimeError("db down")
        signal_log.log_event(db=Boom(), event="order_opened")  # must not raise

    def test_unknown_event_falls_back_to_created(self):
        db = FakeDatabase()
        signal_log.log_event(db=db, event="nonsense")
        assert db.inserted[0][1]["event"] == "created"

    def test_sl_moved_is_a_first_class_event(self):
        """The guard's SL moves must NOT masquerade as `order_opened`.

        Prod (7 days, audit 2026-09-11) showed 44 `order_opened` rows while
        only 27 orders were really filled — the other 16 were SL moves plus
        one manual monitor-page move. `sl_moved` was added so the "ไม้ที่เปิด"
        counter and the closed-trade count stay comparable.
        """
        db = FakeDatabase()
        signal_log.log_event(db=db, event="sl_moved", ticket="PAPER-1",
                             asset="GBPCHF", direction="BUY",
                             entry=1.16, stop_loss=1.155, source="auto",
                             reason="SL ย้ายไป 1.155 (trailing) จาก 1.1551")
        row = db.inserted[0][1]
        assert row["event"] == "sl_moved"
        assert row["ticket"] == "PAPER-1"

    def test_sl_move_reason_prefix_kept_for_monitor_page(self):
        """monitor/page.tsx classifies SL/TP move lines by regex on reason."""
        db = FakeDatabase()
        signal_log.log_event(db=db, event="sl_moved", ticket="PAPER-1",
                             reason="SL ย้ายไป 1.155 (breakeven) จาก 1.1500")
        assert "SL ย้ายไป" in db.inserted[0][1]["reason"]

    def test_reason_truncated_to_500(self):
        db = FakeDatabase()
        signal_log.log_event(db=db, event="created", reason="x" * 900)
        assert len(db.inserted[0][1]["reason"]) == 500


# ---------------------------------------------------------------------------
# order_blocked dedup — auto-trader re-evaluates the same pending signal every
# minute; without dedup each cycle appends an identical ⛔ row to signal-logs.
# ---------------------------------------------------------------------------
class TestOrderBlockedDedup:
    def test_first_block_logs_second_skipped(self):
        db = FakeDatabase()
        signal_log.log_event(db=db, event="order_blocked", signal_id="s1",
                             asset="XAUUSD", reason="risk officer veto")
        signal_log.log_event(db=db, event="order_blocked", signal_id="s1",
                             asset="XAUUSD", reason="risk officer veto")
        blocked = [row for table, row in db.inserted
                   if table == "signal_logs" and row["event"] == "order_blocked"]
        assert len(blocked) == 1, "same signal blocked twice → one ⛔ row only"

    def test_different_signals_both_logged(self):
        db = FakeDatabase()
        signal_log.log_event(db=db, event="order_blocked", signal_id="s1")
        signal_log.log_event(db=db, event="order_blocked", signal_id="s2")
        assert len(db.inserted) == 2

    def test_empty_signal_id_always_logged(self):
        db = FakeDatabase()
        signal_log.log_event(db=db, event="order_blocked", signal_id="")
        signal_log.log_event(db=db, event="order_blocked", signal_id="")
        assert len(db.inserted) == 2

    def test_other_events_not_deduped(self):
        db = FakeDatabase()
        signal_log.log_event(db=db, event="created", signal_id="s1")
        signal_log.log_event(db=db, event="created", signal_id="s1")
        assert len(db.inserted) == 2

    def test_dedup_check_failure_still_logs(self):
        class FlakySelect(FakeDatabase):
            def select(self, *a, **k):
                raise RuntimeError("select down")

        db = FlakySelect()
        signal_log.log_event(db=db, event="order_blocked", signal_id="s1")
        assert len(db.inserted) == 1, "dedup probe failing must not swallow the log"

    def test_dedup_matches_real_auto_trader_flow(self):
        """Simulate 3 auto-trader cycles on one blocked pending signal."""
        db = FakeDatabase()
        for _ in range(3):
            signal_log.log_event(db=db, event="order_blocked",
                                 signal_id="sig-xau-1", asset="XAUUSD",
                                 reason="Reject Trade: confidence 66 < 70")
        assert len(db.inserted) == 1


# ---------------------------------------------------------------------------
# TTL purge — FakeDatabase has no delete_before → per-row fallback path
# ---------------------------------------------------------------------------
class TestPurge:
    def test_purge_deletes_rows_older_than_7_days(self):
        db = FakeDatabase(rows={"signal_logs": [
            _row(8), _row(10), _row(3)]})
        deleted = signal_log.purge_old_logs(db, force=True)
        assert deleted == 2
        assert len(db.rows["signal_logs"]) == 1

    def test_purge_keeps_rows_within_7_days(self):
        db = FakeDatabase(rows={"signal_logs": [_row(6.9)]})
        assert signal_log.purge_old_logs(db, force=True) == 0
        assert len(db.rows["signal_logs"]) == 1

    def test_purge_throttled(self):
        db = FakeDatabase(rows={"signal_logs": [_row(10)]})
        signal_log.purge_old_logs(db, force=True)
        assert signal_log.purge_old_logs(db) == 0  # skipped (no force)

    def test_purge_uses_delete_before_when_available(self):
        deleted_calls: list[tuple] = []

        class BulkDb(FakeDatabase):
            def delete_before(self, table, column, cutoff):
                deleted_calls.append((table, column))
                return 5

        db = BulkDb(rows={"signal_logs": [_row(10)]})
        assert signal_log.purge_old_logs(db, force=True) == 5
        assert deleted_calls == [("signal_logs", "created_at")]

    def test_purge_never_raises(self):
        class Boom:
            available = True

            def delete_before(self, *a):
                raise RuntimeError("boom")
        assert signal_log.purge_old_logs(Boom(), force=True) == 0


# ---------------------------------------------------------------------------
# summary
# ---------------------------------------------------------------------------
class TestSummary:
    def test_summary_aggregates_by_event(self):
        db = FakeDatabase(rows={"signal_logs": [
            _row(0.1, event="created"),
            _row(0.1, event="order_opened"),
            _row(0.1, event="order_blocked"),
            _row(0.1, event="order_blocked"),
            _row(0.1, event="expired"),
            _row(0.1, event="rejected"),
            _row(0.1, event="closed", asset="XAUUSD"),
        ]})
        s = signal_log.summary(db)
        assert s["total"] == 7
        assert s["opened"] == 1 and s["blocked"] == 2
        assert s["expired"] == 1 and s["rejected"] == 1 and s["closed"] == 1
        assert s["by_event"]["created"] == 1
        assert s["by_asset"]["XAUUSD"] == 1

    def test_summary_ignores_rows_older_than_7_days(self):
        db = FakeDatabase(rows={"signal_logs": [_row(9)]})
        assert signal_log.summary(db)["total"] == 0

    def test_summary_sl_moved_not_counted_as_opened(self):
        """Regression for the prod counter mismatch: SL moves used to be
        written as `order_opened`, inflating ไม้ที่เปิด (and looking like 44
        fills where only 27 orders existed)."""
        db = FakeDatabase(rows={"signal_logs": (
            [_row(0.1, event="order_opened") for _ in range(27)]
            + [_row(0.1, event="sl_moved") for _ in range(16)]
        )})
        s = signal_log.summary(db)
        assert s["opened"] == 27
        assert s["sl_moved"] == 16
        assert s["by_event"]["sl_moved"] == 16
        assert s["total"] == 43

    def test_summary_empty_db_has_sl_moved_key(self):
        s = signal_log.summary(FakeDatabase())
        assert s["sl_moved"] == 0

    def test_summary_empty_db(self):
        s = signal_log.summary(FakeDatabase())
        assert s["total"] == 0 and s["opened"] == 0

    def test_summary_counts_past_1000_rows(self):
        """Regression: one select(limit=1000) truncated the count — paging
        must keep counting rows beyond the first 1000."""
        events = ["created", "order_opened", "order_blocked",
                  "rejected", "expired", "closed"]
        db = FakeDatabase(rows={"signal_logs": [
            _row(0.1, event=events[i % len(events)])
            for i in range(1200)]})
        s = signal_log.summary(db)
        assert s["total"] == 1200
        assert s["opened"] == 200 and s["blocked"] == 200

    def test_summary_counts_past_20000_rows(self):
        """The 20000-row select_paged cap must not truncate the summary —
        count=exact stays exact at any table size."""
        events = ["created", "order_opened", "order_blocked",
                  "rejected", "expired", "closed"]
        db = FakeDatabase(rows={"signal_logs": [
            _row(0.1, event=events[i % len(events)])
            for i in range(21000)]})
        s = signal_log.summary(db)
        assert s["total"] == 21000
        assert s["opened"] == 3500 and s["blocked"] == 3500


# ---------------------------------------------------------------------------
# GET /api/system/signal-logs
# ---------------------------------------------------------------------------
class TestSignalLogsEndpoint:
    @pytest.mark.asyncio
    async def test_endpoint_returns_rows_and_summary(self):
        from app.main import app
        from tests.test_api_routes import call, set_state

        db = FakeDatabase(rows={"signal_logs": [
            _row(0.01, event="order_opened", asset="XAUUSD"),
            _row(0.01, event="created"),
        ]})
        set_state(db)
        res = await call("GET", "/api/system/signal-logs")
        assert res.status_code == 200
        body = res.json()
        assert body["verdict"] == "ok"
        assert len(body["logs"]) == 2
        assert body["summary"]["total"] == 2
        assert body["summary"]["opened"] == 1
        assert body["ttl_days"] == 7
        assert body["total"] == 2
        assert body["has_more"] is False

    @pytest.mark.asyncio
    async def test_endpoint_server_paging_and_event_filter(self):
        from app.main import app
        from tests.test_api_routes import call, set_state

        rows = [{**_row(0.01, event="created" if i % 2 else "order_opened"),
                   "id": f"s-{i}"}
                for i in range(7)]
        db = FakeDatabase(rows={"signal_logs": rows})
        set_state(db)
        page1 = (await call("GET", "/api/system/signal-logs?limit=5&offset=0")).json()
        assert len(page1["logs"]) == 5
        assert page1["total"] == 7
        assert page1["has_more"] is True
        page2 = (await call("GET", "/api/system/signal-logs?limit=5&offset=5")).json()
        assert len(page2["logs"]) == 2
        assert page2["has_more"] is False
        ids1 = {r["id"] for r in page1["logs"]}
        ids2 = {r["id"] for r in page2["logs"]}
        assert not ids1 & ids2, "pages must not repeat rows"
        blocked = (await call("GET", "/api/system/signal-logs?limit=500&event=created")).json()
        assert blocked["total"] == 3
        assert all(r["event"] == "created" for r in blocked["logs"])

    @pytest.mark.asyncio
    async def test_endpoint_unavailable_db(self):
        from app.main import app
        from tests.test_api_routes import call

        class Dead:
            available = False
            init_error = "no env"
        app.state.db = Dead()
        res = await call("GET", "/api/system/signal-logs")
        assert res.status_code == 200
        assert res.json()["verdict"] == "fail"


# ---------------------------------------------------------------------------
# Lifecycle hooks — scanner 'created', execution open/block/expire,
# approve reject, guard close
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_scanner_logs_created_event(monkeypatch):
    from app.workers import market_scanner
    from tests.test_workers import strong_snapshot

    db = FakeDatabase()

    async def snap(asset, news_sentiment=0.0):
        return strong_snapshot(asset, news_sentiment)

    monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
    # Tests may run on a weekend — force the market open so the emit block runs.
    monkeypatch.setattr(market_scanner, "_market_closed", lambda now=None: False)
    await market_scanner.scan_once(db)
    created = [row for table, row in db.inserted
               if table == "signal_logs" and row.get("event") == "created"]
    assert created, "scanner must log a 'created' event for each emitted signal"
    assert all(row["source"] == "scanner" for row in created)
    assert all(row.get("reason") for row in created)


@pytest.mark.asyncio
async def test_execute_signal_logs_opened_and_blocked(monkeypatch):
    from app.services import execution
    from tests.test_auto_trader import clean_settings, db_with_client

    # keep the live-price re-anchor feed offline
    async def fake_spot(assets, **_kw):
        return {}, {}
    monkeypatch.setattr(execution.quotes, "fetch_spot_prices", fake_spot)

    class OkBroker:
        async def place_order(self, order):
            return SimpleNamespace(ok=True, broker_order_id="TCK-1", message="ok")

    class Silent:
        async def notify(self, *a, **k):
            return None

    settings = clean_settings()
    # opened path
    db = db_with_client()
    report = await execution.execute_signal(
        db, OkBroker(), None, settings,
        user_id="demo", asset="EURUSD", direction="BUY", entry=1.1,
        stop_loss=1.09, take_profit=1.12, confidence=90.0, opportunity=90.0,
        signal_id="s1", source="approved")
    assert report.allowed
    opened = [row for table, row in db.inserted
              if table == "signal_logs" and row.get("event") == "order_opened"]
    assert len(opened) == 1
    assert opened[0]["ticket"] == "TCK-1"

    # blocked path (paused)
    execution.set_pause(db, True, "test pause")
    db.inserted.clear()
    report = await execution.execute_signal(
        db, OkBroker(), Silent(), settings,
        user_id="demo", asset="EURUSD", direction="BUY", entry=1.1,
        stop_loss=1.09, take_profit=1.12, confidence=90.0, opportunity=90.0,
        signal_id="s1", source="approved")
    assert not report.allowed
    blocked = [row for table, row in db.inserted
               if table == "signal_logs" and row.get("event") == "order_blocked"]
    assert len(blocked) == 1
    assert "pause" in blocked[0]["reason"].lower()


@pytest.mark.asyncio
async def test_expire_stale_logs_expired_event():
    from app.services import execution

    db = FakeDatabase(rows={"signals": [{
        "id": "s-old", "asset": "EURUSD", "direction": "buy",
        "confidence": 80.0, "entry": 1.1, "approval": "pending",
        "created_at": (datetime.now(timezone.utc)
                       - timedelta(minutes=45)).isoformat()}]})
    n = execution.expire_stale_pending_signals(db)
    assert n == 1
    expired = [row for table, row in db.inserted
               if table == "signal_logs" and row.get("event") == "expired"]
    assert len(expired) == 1
    assert expired[0]["signal_id"] == "s-old"
    assert db.rows["signals"][0]["approval"] == "expired"


@pytest.mark.asyncio
async def test_expire_unbaselined_expires_only_null_baseline():
    """P0-5 deploy cleanup: pending rows WITHOUT a baseline expire; a pending
    row that already carries a baseline is left untouched."""
    from app.services import execution

    db = FakeDatabase(rows={"signals": [
        {"id": "s-no-base", "asset": "USDJPY", "direction": "sell",
         "confidence": 80.0, "entry": 150.0, "approval": "pending",
         "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": "s-based", "asset": "GBPNZD", "direction": "buy",
         "confidence": 75.0, "entry": 2.1, "approval": "pending",
         "created_at": datetime.now(timezone.utc).isoformat(),
         "baseline_supertrend_dir": -1, "baseline_macd_hist": -0.2},
    ]})
    n = execution.expire_unbaselined_pending_signals(db)
    assert n == 1
    by_id = {r["id"]: r for r in db.rows["signals"]}
    assert by_id["s-no-base"]["approval"] == "expired"
    assert by_id["s-based"]["approval"] == "pending"
    expired = [row for table, row in db.inserted
               if table == "signal_logs" and row.get("event") == "expired"]
    assert len(expired) == 1
    assert expired[0]["signal_id"] == "s-no-base"


@pytest.mark.asyncio
async def test_approve_reject_logs_rejected_event():
    from app.main import app
    from tests.test_api_routes import call, set_state

    db = FakeDatabase(rows={"signals": [{
        "id": "s-rj", "asset": "XAUUSD", "direction": "buy",
        "confidence": 85.0, "entry": 2400.0, "approval": "pending"}]})
    set_state(db)
    res = await call("POST", "/api/signals/approve",
                     {"signal_id": "s-rj", "approve": False})
    assert res.status_code == 200
    rejected = [row for table, row in db.inserted
                if table == "signal_logs" and row.get("event") == "rejected"]
    assert len(rejected) == 1
    assert rejected[0]["asset"] == "XAUUSD"
    assert rejected[0]["source"] == "user"


@pytest.mark.asyncio
async def test_position_guard_logs_closed_event(monkeypatch):
    from app.integrations.brokers import Position
    from app.workers import position_guard

    # Pin the live spot feed so the guard uses OUR exit price (1.121),
    # not a real network quote (same trick test_auto_trader uses).
    registry: dict[str, float] = {}

    async def fake_fetch(assets):
        return ({a: registry[a] for a in assets if a in registry}, {})

    monkeypatch.setattr(position_guard.quotes, "fetch_spot_prices", fake_fetch)
    registry["EURUSD"] = 1.121

    class GuardBroker:
        def __init__(self, pos):
            self.pos = pos

        async def all_positions(self):
            return [self.pos]

        async def close_position(self, ticket):
            return SimpleNamespace(ok=True, broker_order_id=ticket, message="closed")

        async def mark_price(self, ticket):
            return 0.0

        async def quote(self, asset):
            return 0.0

    pos = Position(user_id="demo", ticket="TCK-9", asset="EURUSD",
                   direction="BUY", volume=0.01, entry_price=1.1,
                   stop_loss=1.09, take_profit=1.12, current_price=1.121)
    db = FakeDatabase()
    out = await position_guard.guard_once(db, GuardBroker(pos), None)
    assert out["closed"] == 1
    closed = [row for table, row in db.inserted
              if table == "signal_logs" and row.get("event") == "closed"]
    assert len(closed) == 1
    assert closed[0]["ticket"] == "TCK-9"
    assert closed[0]["exit_price"] == 1.121
    assert "TP" in closed[0]["reason"] or "tp" in closed[0]["reason"]
