"""Auto-trader Phase 1 tests — gate pipeline, sizing, pause switch, workers.

Covers the three Phase-1 fixes:
  1. Safety gate: /approve (and the auto trader) run pause → kill switch →
     frequency → news → correlation → risk officer BEFORE place_order, and
     volume comes from risk_to_lot(settings), not the old hardcoded 0.01.
  2. SL/TP enforcement: position_guard closes paper positions on SL/TP touch
     and journals the close into paper_trades.
  3. Real kill switch: /pause, LINE /pause and the gate share one state.

Run from backend/: C:/Python314/python.exe -m pytest tests/test_auto_trader.py -v
"""
from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.models.schemas import AppSettings
from app.integrations import quotes as quotes_mod
from app.services import execution
from app.workers import auto_trader, position_guard
from tests.test_workers import FakeDatabase


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class FakeBroker:
    """Records orders; returns configurable results."""

    def __init__(self):
        self.orders: list = []
        self._next = 1

    async def connect(self):
        return True

    async def place_order(self, order):
        self.orders.append(order)
        ticket = f"PAPER-{self._next:06d}"
        self._next += 1
        return SimpleNamespace(ok=True, broker_order_id=ticket, message="opened")

    async def close_position(self, ticket):
        return SimpleNamespace(ok=True, broker_order_id=ticket, message="closed")

    async def positions(self, user_id):
        return []

    async def all_positions(self):
        return []

    async def quote(self, asset):
        return 0.0

    async def mark_price(self, ticket):
        return 0.0


class FakeNotifier:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    async def notify(self, user_id, ntype, message):
        self.sent.append((ntype, message))


class SimpleResult:
    def __init__(self, data):
        self.data = data


class FakeKVQuery:
    """Chainable supabase-style query limited to what execution.py uses."""

    def __init__(self, store: dict, table: str):
        self._store, self._table, self._id = store, table, None

    def select(self, *_a):
        return self

    def eq(self, _col, val):
        self._id = val
        return self

    def limit(self, _n):
        return self

    def upsert(self, row):
        self._store.setdefault(self._table, {})[row.get("id")] = dict(row)
        return self

    def execute(self):
        rows = self._store.get(self._table, {})
        data = [rows[self._id]] if self._id is not None and self._id in rows else []
        return SimpleResult(data)


class FakeKVClient:
    """Key-value supabase stand-in for trading_pause + trading_settings rows."""

    def __init__(self, tables: dict[str, dict] | None = None):
        self.store: dict[str, dict] = tables or {}

    def table(self, name: str) -> FakeKVQuery:
        return FakeKVQuery(self.store, name)


def db_with_client(tables: dict[str, list] | None = None) -> FakeDatabase:
    """FakeDatabase + _client so pause/settings round-trips behave like prod.

    ``tables`` seeds both db.rows (dict-table queries) and the fake supabase
    client (settings/pause KV reads)."""
    db = FakeDatabase(rows={k: list(v) for k, v in (tables or {}).items()})
    db._client = FakeKVClient()
    return db


class OrderedSignalDB(FakeDatabase):
    """FakeDatabase that honors created_at ordering for signal queue tests."""

    def select(self, table: str, filters: dict | None = None,
               order: str = "created_at", desc: bool = True, limit: int = 50,
               offset: int = 0, columns: str = "*") -> list[dict]:
        rows = list(self.rows.get(table, []))
        for col, val in (filters or {}).items():
            rows = [row for row in rows if row.get(col) == val]
        if table == "signals":
            rows.sort(key=lambda row: str(row.get("created_at") or ""),
                      reverse=desc)
        return rows[offset:offset + limit]


def _neutral_thesis_snapshot(asset: str) -> dict:
    """P0-5 offline fake: a snapshot with NO trend/Supertrend/regime signal, so
    ``thesis_validation`` skips those checks and never spuriously blocks the
    offline approve/auto tests. Matches the field set of
    ``quotes.snapshot_from_candles``."""
    snap = {
        "asset": asset, "price": 1.0,
        "ema_fast": 0.0, "ema_slow": 0.0, "adx": 0.0, "supertrend_dir": 0,
        "rsi": 50.0, "macd_hist": 0.0, "price_change_pct_20": 0.0,
        "atr_pct": 0.0, "volatility_index": 0.0, "news_sentiment": 0.0,
        "high_impact_event": False, "breakout_state": 0, "breakout_level": 0.0,
    }
    if str(asset or "").upper() == "XAUUSD":
        # Task 6: gold BUY requires a live breakout/retest structure when
        # gold_breakout_only (default True) — the neutral fake carries one
        # so offline BUY paths keep testing the gates, not the breakout.
        snap["breakout_state"] = 2
        snap["breakout_level"] = snap.get("price") or 1.0
    return snap


def clean_settings(**over) -> AppSettings:
    """Settings that pass every gate by default."""
    base = dict(
        capital=10_000.0, min_confidence=70.0,
        kill_daily_loss_pct=2.0, kill_weekly_loss_pct=5.0,
        kill_monthly_loss_pct=8.0, max_drawdown_pct=10.0,
        max_trades_daily=6, max_trades_weekly=30, max_open_positions=4,
        risk_per_trade_pct=1.0, correlation_cap=80.0,
        news_block_minutes=30, order_mode="auto",
    )
    base.update(over)
    return AppSettings(**base)


@pytest.fixture
def broker():
    return FakeBroker()


@pytest.fixture
def notifier():
    return FakeNotifier()


# ---------------------------------------------------------------------------
# 1. Gate pipeline + position sizing
# ---------------------------------------------------------------------------
class TestGatePipeline:
    @pytest.fixture(autouse=True)
    def _no_network_execution_spot(self, monkeypatch):
        """execute_signal re-anchors entry/SL/TP at the LIVE spot price before
        opening an order — patch the feed so tests stay offline. Default fake
        returns NO prices → the signal prices pass through untouched (the
        exact re-anchor behaviour has its own dedicated tests below).
        Class-scoped on purpose: TestPositionGuard patches the SAME module
        attribute with its own registry fake — a module-level autouse here
        would clobber it depending on fixture ordering."""
        async def fake_spot(assets, **_kw):
            return {}, {}
        monkeypatch.setattr(execution.quotes, "fetch_spot_prices", fake_spot)
        # P0-5: execute_signal fetches a FRESH snapshot for final thesis
        # validation; offline the real feed's random-walk values would
        # spuriously fail the trend/Supertrend checks. Return a NEUTRAL
        # snapshot (zero trend inputs) so the thesis checks are skipped.
        async def fake_snaps(assets, **_kw):
            return {a: _neutral_thesis_snapshot(a) for a in (assets or [])}
        monkeypatch.setattr(execution.quotes, "fetch_all_snapshots", fake_snaps)
        # Task 6: gold orders require a trusted quote — stub the store so
        # offline XAUUSD paths read like a fresh Biquote tick (spread 0.30
        # keeps the per-symbol builtin-spread fill test byte-identical).
        monkeypatch.setattr(
            execution.quotes, "trusted_quote",
            lambda asset: quotes_mod.TrustedQuote(
                price=2400.0, bid=2399.85, ask=2400.15, spread=0.30,
                source="biquote", timestamp=0.0, age_seconds=0.0)
            if str(asset or "").upper() == "XAUUSD" else None)

    @pytest.mark.asyncio
    async def test_clean_signal_fires_and_journals(self, broker, notifier):
        db = FakeDatabase()
        s = clean_settings()
        # EURUSD, SL 50 pips → risk_to_lot: $100 risk / (0.0050 × 100k) = 0.20 lots
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="EURUSD", direction="BUY",
            entry=1.0850, stop_loss=1.0800, take_profit=1.0950,
            confidence=85.0, opportunity=80.0, signal_id="sig-1", source="auto",
        )
        assert report.allowed, report.rejects
        assert len(broker.orders) == 1
        assert broker.orders[0].volume == pytest.approx(0.2, abs=0.02)
        journal = db.rows.get("paper_trades", [])
        assert len(journal) == 1
        assert journal[0]["status"] == "open"
        assert journal[0]["source"] == "auto"
        assert journal[0]["ticket"] == "PAPER-000001"

    @pytest.mark.asyncio
    async def test_gold_confidence_override_reaches_risk_officer(self, broker, notifier):
        """Regression: XAUUSD 65.8% passed the scanner (Min Confidence (gold)
        = 60) but Gate 5's RiskOfficer vetoed it with a hardcoded 'confidence
        65 < 70'. The officer must use the same effective threshold."""
        db = FakeDatabase()
        s = clean_settings(min_confidence_gold=60.0)
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2390.0, take_profit=2420.0,
            confidence=65.8, opportunity=65.0, signal_id="sig-gold", source="auto",
        )
        assert report.allowed, report.rejects
        assert len(broker.orders) == 1
        # and the same confidence on the base bar still blocks
        db2 = FakeDatabase()
        s2 = clean_settings()  # min_confidence=70, no gold override
        report2 = await execution.execute_signal(
            db2, broker, notifier, s2,
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2390.0, take_profit=2420.0,
            confidence=65.8, opportunity=65.0, signal_id="sig-gold2", source="auto",
        )
        assert not report2.allowed
        assert any("confidence" in r for r in report2.rejects)

    @pytest.mark.asyncio
    async def test_gold_min_lot_override_reaches_order(self, broker, notifier):
        """min_lot_gold (ขนาด Lot ขั้นต่ำ gold) floors the REAL XAUUSD order
        volume; an FX order in the same settings keeps the base min_lot."""
        db = FakeDatabase()
        # kill budget raised: the 0.05 floor risks ~$250 on $100 capital —
        # Gate 6 (heat) would block it under the default 2% budget, which
        # would hide the floor behaviour this test isolates.
        # Gate 3b/4b disabled too: the spread guard would otherwise mask the
        # floor when the P0-6 spread SL-floor widens the gold stop.
        # capital=1000 so the widened 0.9-unit stop × 0.05 lots ($4.50) fits
        # inside the 2% (= $20) budget and P0-2 does not pre-empt the floor.
        s = clean_settings(capital=1000.0, risk_per_trade_pct=2.0,
                           min_lot=0.01, min_lot_gold=0.05,
                           kill_daily_loss_pct=500.0,
                           max_currency_exposure_pct=0.0,
                           spread_guard_max_pct=0.0)
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2350.0, take_profit=2450.0,
            confidence=85.0, opportunity=80.0, signal_id="sig-goldlot", source="auto",
        )
        assert report.allowed, report.rejects
        assert len(broker.orders) == 1
        # risk_to_lot gives ~0.0002 lots → floored to the gold override 0.05
        assert broker.orders[0].volume == pytest.approx(0.05, abs=1e-9)
        # FX order under the same settings keeps the base floor 0.01 — a very
        # wide stop drives the raw risk_to_lot far below 0.01 so the base
        # min_lot (not the gold override) is what shows through.
        db2 = FakeDatabase()
        report2 = await execution.execute_signal(
            db2, broker, notifier, s,
            user_id="demo", asset="EURUSD", direction="BUY",
            entry=1.0850, stop_loss=0.9850, take_profit=1.2850,
            confidence=85.0, opportunity=80.0, signal_id="sig-fxlot", source="auto",
        )
        assert report2.allowed, report2.rejects
        assert broker.orders[1].volume == pytest.approx(0.01, abs=1e-9)

    @pytest.mark.asyncio
    async def test_sl_distance_mode_short_widens_tightens_sl(self, broker, notifier):
        """sl_distance_mode=สั้น (short, ×1.0 ATR): SL re-derived from the
        stored กลาง (×1.5) row — distance ×(1.0/1.5), TP keeps the row's RR.
        Sizing follows the re-derived (tighter) SL → more lots."""
        db = FakeDatabase()
        s = clean_settings(sl_distance_mode="short")
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="EURUSD", direction="BUY",
            entry=1.0850, stop_loss=1.0800, take_profit=1.0950,  # กลาง: 50 pips, RR 2
            confidence=85.0, opportunity=80.0, signal_id="sig-sl", source="auto",
        )
        assert report.allowed, report.rejects
        order = broker.orders[0]
        assert order.stop_loss == pytest.approx(round(1.0850 - 0.0050 * (1.0 / 1.5), 5), abs=1e-9)  # 33.3 pips
        assert order.take_profit == pytest.approx(round(1.0850 + 0.0033 * 2, 5), abs=1e-4)          # RR kept
        # sizing uses the re-derived SL: $100 / (0.00333 × 100k) ≈ 0.30 lots
        assert order.volume == pytest.approx(0.3, abs=0.03)

    @pytest.mark.asyncio
    async def test_sl_distance_mode_long_widens_sl(self, broker, notifier):
        """sl_distance_mode=ยาว (long, ×2.0 ATR): distance ×(2.0/1.5)."""
        db = FakeDatabase()
        s = clean_settings(sl_distance_mode="long")
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="EURUSD", direction="BUY",
            entry=1.0850, stop_loss=1.0800, take_profit=1.0950,
            confidence=85.0, opportunity=80.0, signal_id="sig-ll", source="auto",
        )
        assert report.allowed, report.rejects
        order = broker.orders[0]
        assert order.stop_loss == pytest.approx(round(1.0850 - 0.0050 * (2.0 / 1.5), 5), abs=1e-9)  # 66.7 pips

    @pytest.mark.asyncio
    async def test_sl_distance_mode_medium_keeps_stored_prices(self, broker, notifier):
        """Default (กลาง) → stored row prices pass through untouched."""
        db = FakeDatabase()
        s = clean_settings(sl_distance_mode="medium")
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="EURUSD", direction="BUY",
            entry=1.0850, stop_loss=1.0800, take_profit=1.0950,
            confidence=85.0, opportunity=80.0, signal_id="sig-md", source="auto",
        )
        assert report.allowed, report.rejects
        order = broker.orders[0]
        assert order.stop_loss == 1.0800
        assert order.take_profit == 1.0950

    @pytest.mark.asyncio
    async def test_live_reanchor_shifts_entry_sl_tp(self, broker, notifier, monkeypatch):
        """The stored row's entry can be up to 30 min old — execute_signal
        must fire the order at the CURRENT spot price, shifting SL/TP
        proportionally so distances (and therefore risk) stay honest."""
        async def live_spot(assets, **_kw):
            return {"XAUUSD": 2420.0}, {}
        monkeypatch.setattr(execution.quotes, "fetch_spot_prices", live_spot)
        db = FakeDatabase()
        s = clean_settings()
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2350.0, take_profit=2500.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-ra", source="auto",
        )
        assert report.allowed, report.rejects
        order = broker.orders[0]
        shift = 2420.0 / 2400.0
        assert order.stop_loss == pytest.approx(round(2350.0 * shift, 5))
        assert order.take_profit == pytest.approx(round(2500.0 * shift, 5))
        # fill = re-anchored entry ± half of the per-symbol spread
        assert order.entry_price == pytest.approx(
            execution.apply_spread(2420.0, "BUY",
                                   execution.effective_spread(s, "XAUUSD")))
        # sizing uses the re-anchored (live) entry/SL, not the stale row
        assert order.volume == pytest.approx(execution.size_position(
            s, 2420.0, round(2350.0 * shift, 5), asset="XAUUSD"), abs=1e-9)
        # journal row + lifecycle log carry the re-anchored order
        journal = db.rows.get("paper_trades", [])
        assert journal[0]["entry_price"] == pytest.approx(order.entry_price)
        opened = [row for table, row in db.inserted
                  if table == "signal_logs" and row.get("event") == "order_opened"]
        assert opened and "re-anchor" in opened[0]["reason"]

    @pytest.mark.asyncio
    async def test_reanchor_refuses_a_daily_fallback_rate(
            self, broker, notifier, monkeypatch):
        """Prod 2026-09-14: a stale NZDUSD DAILY rate (0.5812 — a price the
        market never printed) re-anchored a whole position's entry/SL/TP.
        execute_signal must re-anchor only off an intraday tick."""
        async def daily_spot(assets, **_kw):
            return {"XAUUSD": 2420.0}, {}

        monkeypatch.setattr(execution.quotes, "fetch_spot_prices", daily_spot)
        monkeypatch.setattr(execution.quotes, "spot_source", lambda a: "daily")
        db = FakeDatabase()
        s = clean_settings()
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2350.0, take_profit=2500.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-dl", source="auto",
        )
        assert report.allowed, report.rejects
        order = broker.orders[0]
        # NO shift: the signal's own prices survive (only the spread is added)
        assert order.entry_price == pytest.approx(
            execution.apply_spread(2400.0, "BUY",
                                   execution.effective_spread(s, "XAUUSD")))
        assert order.stop_loss == pytest.approx(2350.0)
        assert order.take_profit == pytest.approx(2500.0)
        opened = [row for table, row in db.inserted
                  if table == "signal_logs" and row.get("event") == "order_opened"]
        assert opened and "re-anchor" not in opened[0]["reason"]

    @pytest.mark.asyncio
    async def test_heat_gate_blocks_new_order_when_portfolio_full(self, broker, notifier):
        """Gate 6 (portfolio heat): open risk $52 + new ~$10 exceeds the 60%
        daily budget → the new order is blocked with a Thai heat message
        instead of firing on top of a full book."""
        db = FakeDatabase(rows={"paper_trades": [{
            "id": "open-1", "asset": "GBPUSD", "direction": "BUY",
            "volume": 0.02, "entry_price": 1.35557, "stop_loss": 1.34940,
            "status": "open", "created_at": "2026-09-09T00:00:00+00:00"}]})
        # capital $20: open heat $12.34 = 61.7% > 60% budget → block
        s = clean_settings(capital=20.0, kill_daily_loss_pct=60.0)
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="EURUSD", direction="BUY",
            entry=1.16138, stop_loss=1.15654, take_profit=1.16800,
            confidence=85.0, opportunity=80.0, signal_id="sig-heat", source="auto",
        )
        assert not report.allowed
        assert any("heat" in c for c in report.checks)
        assert any("heat" in r or "Heat" in r for r in report.rejects)
        assert len(broker.orders) == 0

    @pytest.mark.asyncio
    async def test_heat_gate_allows_trade_inside_budget(self, broker, notifier):
        """Same setup with room in the budget → the order fires normally."""
        db = FakeDatabase(rows={"paper_trades": [{
            "id": "open-1", "asset": "GBPUSD", "direction": "BUY",
            "volume": 0.02, "entry_price": 1.35557, "stop_loss": 1.34940,
            "status": "open", "created_at": "2026-09-09T00:00:00+00:00"}]})
        s = clean_settings(capital=10_000.0, kill_daily_loss_pct=2.0)
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="EURUSD", direction="BUY",
            entry=1.0850, stop_loss=1.0800, take_profit=1.0950,
            confidence=85.0, opportunity=80.0, signal_id="sig-heatok", source="auto",
        )
        assert report.allowed, report.rejects
        assert len(broker.orders) == 1

    def test_asset_class_covers_all_fx_pairs(self):
        """USDJPY/EURCHF (no USD suffix) are FX — never 'indices'."""
        from app.models.schemas import CorrelationEngine
        assert CorrelationEngine.asset_class("USDJPY") == "forex"
        assert CorrelationEngine.asset_class("EURCHF") == "forex"
        assert CorrelationEngine.asset_class("XAUUSD") == "gold"
        # 4 CHF longs + candidate = concentrated → above a CHF users cap
        assert CorrelationEngine.portfolio_correlation(
            ["USDCHF", "EURCHF", "GBPCHF", "CADCHF", "CHFJPY"]) > 40

    @pytest.mark.asyncio
    async def test_fill_uses_per_symbol_builtin_spread(self, broker, notifier):
        """Paper fills use the per-symbol built-in spread by default — one
        global paper_spread can never fit every asset (gold ~0.30 vs
        EURUSD ~0.0001). paper_spread stays 0 here: the fill cost comes
        from DEFAULT_SPREADS via effective_spread."""
        db = FakeDatabase()
        s = clean_settings()  # paper_spread=0, spread_overrides={}
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2350.0, take_profit=2500.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-spd", source="auto",
        )
        assert report.allowed, report.rejects
        order = broker.orders[0]
        # gold's built-in spread 0.30 → BUY fills at entry + 0.15
        assert order.entry_price == pytest.approx(2400.0 + 0.15)

        db2 = FakeDatabase()
        report2 = await execution.execute_signal(
            db2, broker, notifier, s,
            user_id="demo", asset="EURUSD", direction="SELL",
            entry=1.0850, stop_loss=1.0800, take_profit=1.0950,
            confidence=85.0, opportunity=80.0, signal_id="sig-spd2", source="auto",
        )
        assert report2.allowed, report2.rejects
        # EURUSD's built-in spread 0.00010 → SELL fills at entry − 0.00005
        assert broker.orders[1].entry_price == pytest.approx(1.0850 - 0.00005)

    @pytest.mark.asyncio
    async def test_fill_prefers_spread_override_over_builtin(self, broker, notifier, monkeypatch):
        """A user override (spread_overrides) replaces the built-in spread
        for that symbol; other symbols keep theirs."""
        # Task 6: live Biquote spread wins over the override — neutralize it
        # so this test keeps asserting override-beats-builtin (no live quote).
        monkeypatch.setattr(execution.quotes, "live_spread",
                            lambda asset: None)
        db = FakeDatabase()
        s = clean_settings(spread_overrides={"XAUUSD": 0.50})
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="XAUUSD", direction="SELL",
            entry=2400.0, stop_loss=2350.0, take_profit=2500.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-spd3", source="auto",
        )
        assert report.allowed, report.rejects
        # override 0.50 → SELL fills at entry − 0.25 (not the built-in 0.15)
        assert broker.orders[0].entry_price == pytest.approx(2400.0 - 0.25)

    @pytest.mark.asyncio
    async def test_live_reanchor_runs_before_sl_tier_rederive(self, broker, notifier, monkeypatch):
        """Ordering matters: sl_distance_mode tiers must be derived from the
        LIVE entry (after re-anchor), not from the stale stored prices."""
        async def live_spot(assets, **_kw):
            return {"XAUUSD": 2420.0}, {}
        monkeypatch.setattr(execution.quotes, "fetch_spot_prices", live_spot)
        db = FakeDatabase()
        report = await execution.execute_signal(
            db, broker, notifier, clean_settings(sl_distance_mode="long"),
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2350.0, take_profit=2500.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-ra2", source="auto",
        )
        assert report.allowed, report.rejects
        order = broker.orders[0]
        # live base distance = 2420 − 2350·(2420/2400) then ×(2.0/1.5) tier
        live_sl = round(2350.0 * (2420.0 / 2400.0), 5)
        dist = (2420.0 - live_sl) * (2.0 / 1.5)
        assert order.stop_loss == pytest.approx(round(2420.0 - dist, 5), abs=1e-4)

    @pytest.mark.asyncio
    async def test_live_reanchor_failsafe_keeps_signal_prices(self, broker, notifier, monkeypatch):
        """Feed down → keep the signal prices (old behaviour) — never block
        or distort the trade because a quote API hiccuped."""
        async def dead_spot(assets, **_kw):
            raise RuntimeError("feed down")
        monkeypatch.setattr(execution.quotes, "fetch_spot_prices", dead_spot)
        db = FakeDatabase()
        report = await execution.execute_signal(
            db, broker, notifier, clean_settings(sl_distance_mode="medium"),
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2350.0, take_profit=2500.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-ra3", source="auto",
        )
        assert report.allowed, report.rejects
        order = broker.orders[0]
        assert order.stop_loss == 2350.0
        assert order.take_profit == 2500.0
        # fail-safe keeps the SIGNAL prices; the fill still carries the
        # per-symbol spread (gold's built-in 0.30 → BUY at +0.15)
        assert order.entry_price == pytest.approx(2400.15, abs=1e-3)

    @pytest.mark.asyncio
    async def test_sl_cap_tightens_wide_sl_to_budget(self, broker, notifier):
        """Option A: SL กว้าง + floor ดันเสี่ยงเกินงบ → รัด SL ลงมาให้พอดีงบ.

        Prod AUDNZD: SL 0.00676 × floor 0.02 × 100k = $13.52 = 6.76% vs
        งบ 4% = $8 → capped SL 0.00400, TP ขยับตาม RR เดิม, order เสี่ยง $8."""
        db = FakeDatabase()
        s = clean_settings(capital=200.0, risk_per_trade_pct=4.0, min_lot=0.02,
                           kill_daily_loss_pct=500.0)
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="AUDNZD", direction="BUY",
            entry=1.10000, stop_loss=1.09324, take_profit=1.11352,  # SL 0.00676, RR 2
            confidence=85.0, opportunity=80.0, signal_id="sig-cap", source="auto",
        )
        assert report.allowed, report.rejects
        order = broker.orders[0]
        assert order.stop_loss == pytest.approx(1.10000 - 0.00400, abs=1e-9)
        assert order.take_profit == pytest.approx(1.10000 + 0.00400 * 2, abs=1e-4)
        assert order.volume == pytest.approx(0.02, abs=1e-9)
        risk = abs(order.entry_price - order.stop_loss) * order.volume * 100_000
        # fill = entry + spread/2 (AUDNZD 0.00035 → +0.000175) so the fill-to-SL
        # risk is $8.35, not $8.00 — mid-to-SL is exactly on budget:
        assert abs(entry_risk := (1.10000 - order.stop_loss) * order.volume * 100_000 - 8.0) < 1e-6
        assert risk <= 8.0 + 0.5

    @pytest.mark.asyncio
    async def test_sl_cap_off_keeps_wide_sl(self, broker, notifier):
        """P0-2: sl_cap_enabled=False + wide SL + floor ⇒ BLOCK (was allowed).

        The old behaviour opened a 0.02-lot order risking $13.52 (6.76% of a
        $200 account) against a 4% budget — silently over-risk. With no cap to
        tighten the stop, the smallest allowed order already exceeds the
        per-trade budget, so the ONLY correct action is to block with a
        machine-readable reason; the SL is left untouched (never widened, never
        shrunk) and no order reaches the broker.
        """
        db = FakeDatabase()
        s = clean_settings(capital=200.0, risk_per_trade_pct=4.0, min_lot=0.02,
                           sl_cap_enabled=False, kill_daily_loss_pct=500.0)
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="AUDNZD", direction="BUY",
            entry=1.10000, stop_loss=1.09324, take_profit=1.11352,
            confidence=85.0, opportunity=80.0, signal_id="sig-nocap", source="auto",
        )
        assert not report.allowed
        assert any("minimum_lot_exceeds_risk_budget" in r
                   for r in report.rejects), report.rejects
        assert report.size_lots == 0.0
        assert broker.orders == []          # nothing reached the broker

    @pytest.mark.asyncio
    async def test_sl_cap_never_widens_tight_sl(self, broker, notifier):
        """SL แคบกว่างบอยู่แล้ว → ไม่แตะ (รัดอย่างเดียว ไม่ขยาย)."""
        db = FakeDatabase()
        s = clean_settings()  # capital 10k × 1% = $100, floor 0.01 → cap 0.10
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="EURUSD", direction="BUY",
            entry=1.0850, stop_loss=1.0800, take_profit=1.0950,
            confidence=85.0, opportunity=80.0, signal_id="sig-tight", source="auto",
        )
        assert report.allowed, report.rejects
        order = broker.orders[0]
        assert order.stop_loss == 1.0800
        assert order.volume == pytest.approx(0.2, abs=0.02)

    @pytest.mark.asyncio
    async def test_sl_cap_skipped_for_extended_open_volume(self, broker, notifier):
        """extended-open ส่ง volume ชัดเจน → ไม่รัด SL (SL/TP เป็นของแผน)."""
        db = FakeDatabase()
        s = clean_settings(capital=200.0, risk_per_trade_pct=4.0, min_lot=0.02,
                           kill_daily_loss_pct=500.0)
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="AUDNZD", direction="BUY",
            entry=1.10000, stop_loss=1.09324, take_profit=1.11352,
            confidence=85.0, opportunity=80.0, signal_id="sig-ext", source="extended",
            volume=0.01,
        )
        assert report.allowed, report.rejects
        order = broker.orders[0]
        assert order.stop_loss == pytest.approx(1.09324, abs=1e-9)
        assert order.volume == pytest.approx(0.01, abs=1e-9)

    def test_sl_cap_distance_uses_gold_contract_and_floor(self):
        """Gold: cap = budget ÷ (floor_gold × 100oz); ปิดสวิตช์ → 0.0."""
        from app.models.schemas import apply_sl_cap, sl_cap_distance
        s = clean_settings(capital=10_000.0, risk_per_trade_pct=1.0,
                           min_lot=0.01, min_lot_gold=0.05)
        assert sl_cap_distance(s, "XAUUSD") == pytest.approx(100 / (0.05 * 100))
        assert sl_cap_distance(s, "EURUSD") == pytest.approx(100 / (0.01 * 100_000))
        off = clean_settings(sl_cap_enabled=False)
        assert sl_cap_distance(off, "EURUSD") == 0.0
        # SELL direction: cap เหนือ entry (SL 1.2700 ห่าง 0.185 > ฝา 0.10 → รัดที่ 1.1850)
        sl, dist, capped = apply_sl_cap(s, 1.0850, 1.2700, "EURUSD", "SELL")
        assert capped and sl == pytest.approx(1.0850 + 0.10, abs=1e-9)
        assert dist == pytest.approx(0.10, abs=1e-9)

    def test_effective_sl_tp_short_tightens_and_keeps_rr(self):
        """effective_sl_tp short: กลาง 50 pips → 33.3 pips, TP ตาม RR เดิม."""
        from app.models.schemas import effective_sl_tp
        s = clean_settings(sl_distance_mode="short")
        sl, tp, dist, tiered, capped = effective_sl_tp(
            s, 1.0850, 1.0800, 1.0950, "EURUSD", "BUY")
        assert tiered and not capped
        assert dist == pytest.approx(0.0050 * (1.0 / 1.5), abs=1e-9)
        assert sl == pytest.approx(round(1.0850 - 0.0050 * (1.0 / 1.5), 5), abs=1e-9)
        assert tp == pytest.approx(round(1.0850 + dist * 2, 5), abs=1e-4)

    def test_effective_sl_tp_long_widens(self):
        """effective_sl_tp long: 50 pips → 66.7 pips."""
        from app.models.schemas import effective_sl_tp
        s = clean_settings(sl_distance_mode="long")
        sl, tp, dist, tiered, capped = effective_sl_tp(
            s, 1.0850, 1.0800, 1.0950, "EURUSD", "BUY")
        assert tiered and not capped
        assert dist == pytest.approx(0.0050 * (2.0 / 1.5), abs=1e-9)
        assert sl == pytest.approx(round(1.0850 - 0.0050 * (2.0 / 1.5), 5), abs=1e-9)

    def test_effective_sl_tp_medium_passthrough(self):
        """medium → ราคาเดิมผ่าน, tier_applied False."""
        from app.models.schemas import effective_sl_tp
        s = clean_settings(sl_distance_mode="medium")
        sl, tp, dist, tiered, capped = effective_sl_tp(
            s, 1.0850, 1.0800, 1.0950, "EURUSD", "BUY")
        assert (sl, tp, tiered, capped) == (1.0800, 1.0950, False, False)
        assert dist == pytest.approx(0.0050, abs=1e-9)

    def test_effective_sl_tp_tier_then_cap(self):
        """tier + cap ต่อกัน: short รัดก่อนแล้ว cap รัดซ้ำ, TP ตาม tier RR."""
        from app.models.schemas import effective_sl_tp
        s = clean_settings(capital=200.0, risk_per_trade_pct=4.0, min_lot=0.02,
                           sl_distance_mode="long", kill_daily_loss_pct=500.0)
        # row กลาง SL 0.00676 RR2 → long ×(2/1.5) = 0.00901 → cap 0.004 รัด
        sl, tp, dist, tiered, capped = effective_sl_tp(
            s, 1.10000, 1.09324, 1.11352, "AUDNZD", "BUY")
        assert tiered and capped
        assert dist == pytest.approx(0.00400, abs=1e-9)
        assert sl == pytest.approx(1.10000 - 0.00400, abs=1e-9)
        assert tp == pytest.approx(1.10000 + 0.00400 * 2, abs=1e-4)

    def test_effective_sl_tp_sell_and_skip_cap(self):
        """SELL คิดฝั่งถูก + apply_cap=False ข้าม cap (extended-open)."""
        from app.models.schemas import effective_sl_tp
        s = clean_settings(capital=200.0, risk_per_trade_pct=4.0, min_lot=0.02,
                           kill_daily_loss_pct=500.0)
        sl, tp, dist, tiered, capped = effective_sl_tp(
            s, 1.10000, 1.10676, 1.08648, "AUDNZD", "SELL")
        assert capped and sl == pytest.approx(1.10000 + 0.00400, abs=1e-9)
        assert tp == pytest.approx(1.10000 - 0.00400 * 2, abs=1e-4)
        sl2, _, _, _, capped2 = effective_sl_tp(
            s, 1.10000, 1.10676, 1.08648, "AUDNZD", "SELL",
            apply_cap=False)
        assert not capped2 and sl2 == pytest.approx(1.10676, abs=1e-9)

    def test_effective_sl_tp_failsafe_passthrough(self):
        """input เสีย (entry/SL 0) → ส่งค่าเดิมกลับ ไม่พัง."""
        from app.models.schemas import effective_sl_tp
        s = clean_settings()
        sl, tp, dist, tiered, capped = effective_sl_tp(
            s, 0.0, 0.0, 0.0, "EURUSD", "BUY")
        assert (sl, tp, dist, tiered, capped) == (0.0, 0.0, 0.0, False, False)

    # ---- P0-6: a stop inside the spread must never open -------------------
    @pytest.mark.asyncio
    async def test_blocks_stop_narrower_than_spread(self, broker, notifier):
        """P0-6: a stop that risks more than the budget even at the spread
        floor is BLOCKED (machine-readable), and nothing reaches the broker.

        USDJPY min lot 0.02, capital $500 @ 2% = $10 budget. With the FX-aware
        cap a 0.045 (3×spread) stop risks 0.045×0.02×100k ÷ 157.024 ≈ $0.57 —
        easily funded, so the P0-6 block would NOT fire (that is the 2026-09-22
        fix working). To exercise the block we force a symbol whose min-lot
        risk at the floor still exceeds the budget by shrinking the account:
        capital $10 @ 2% = $0.002 budget, while the min-lot risk of the 0.045
        (3×spread) stop is 0.045×0.02×100k ÷ 157.024 ≈ $0.57 USD ≫ $0.002 →
        no valid size → BLOCK (``sl_cap_below_spread`` True).

        Both the P0-2 min-lot guard and P0-6 fire on this shape (they are two
        views of the same "no valid size" condition); the point of the test is
        that NO order reaches the broker and the block is machine-readable.
        """
        db = FakeDatabase()
        s = clean_settings(capital=10.0, risk_per_trade_pct=2.0, min_lot=0.02,
                           sl_distance_mode="short", sl_cap_enabled=True,
                           spread_guard_max_pct=500.0,
                           kill_daily_loss_pct=500.0)
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="USDJPY", direction="SELL",
            entry=157.024, stop_loss=157.069, take_profit=156.9565,
            confidence=85.0, opportunity=80.0, signal_id="sig-spread",
            source="auto",
        )
        assert not report.allowed, report.rejects
        assert any("sl_narrower_than_spread" in r
                   or "minimum_lot_exceeds_risk_budget" in r
                   for r in report.rejects), report.rejects
        assert report.size_lots == 0.0
        assert broker.orders == []          # nothing reached the broker

    @pytest.mark.asyncio
    async def test_usdjpy_spread_clearing_stop_is_allowed_after_fx_fix(
            self, broker, notifier):
        """The 2026-09-22 fix: capital $500 @ 2% on USDJPY is NOT blocked.

        Pre-fix the cap solved the budget in yen-as-dollars and squeezed the
        stop to 0.005 (inside the spread); the P0-6 guard then had to block.
        With the FX-correct cap the stop sits at ~0.047 (clears the 0.045
        floor), the USD min-lot risk is ~$0.60 — inside the $10 budget — so a
        normal USDJPY trade now opens with a stop the market cannot instantly
        take out.
        """
        db = FakeDatabase()
        s = clean_settings(capital=500.0, risk_per_trade_pct=2.0, min_lot=0.02,
                           sl_distance_mode="short", sl_cap_enabled=True,
                           spread_guard_max_pct=500.0,
                           kill_daily_loss_pct=500.0)
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="USDJPY", direction="SELL",
            entry=157.024, stop_loss=157.069, take_profit=156.9565,
            confidence=85.0, opportunity=80.0, signal_id="sig-yen",
            source="auto",
        )
        assert report.allowed, report.rejects
        assert broker.orders, "expected an order to reach the broker"
        order = broker.orders[0]
        _dist = abs(order.stop_loss - 157.024)
        assert _dist >= 0.045 - 1e-9, (order.stop_loss, _dist)

    @pytest.mark.asyncio
    async def test_no_spread_block_when_the_budget_clears_it(self, broker, notifier):
        """A bigger account CAN fund a spread-clearing stop → no P0-6 block."""
        db = FakeDatabase()
        s = clean_settings(capital=50_000.0, risk_per_trade_pct=1.0,
                           min_lot=0.02, kill_daily_loss_pct=500.0)
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="USDJPY", direction="BUY",
            entry=157.024, stop_loss=156.700, take_profit=157.500,
            confidence=85.0, opportunity=80.0, signal_id="sig-big",
            source="auto",
        )
        assert not any("sl_narrower_than_spread" in r for r in report.rejects), \
            report.rejects

    @pytest.mark.asyncio
    async def test_spread_block_exempt_for_caller_volume(self, broker, notifier):
        """extended-open passes an explicit reviewed volume → exempt from P0-6,
        same as the P0-2 min-lot guard."""
        db = FakeDatabase()
        s = clean_settings(capital=500.0, risk_per_trade_pct=2.0, min_lot=0.02,
                           spread_guard_max_pct=500.0,
                           kill_daily_loss_pct=500.0)
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="USDJPY", direction="SELL",
            entry=157.024, stop_loss=157.029, take_profit=157.0165,
            confidence=85.0, opportunity=80.0, signal_id="sig-plan",
            source="extended", volume=0.02,
        )
        assert not any("sl_narrower_than_spread" in r for r in report.rejects), \
            report.rejects

    @pytest.mark.asyncio
    async def test_spread_block_skipped_when_symbol_spread_is_zero(self, broker, notifier):
        """A symbol the user deliberately zeroed keeps the old behaviour — the
        guard must not invent a spread that is configured as 0."""
        db = FakeDatabase()
        s = clean_settings(capital=500.0, risk_per_trade_pct=2.0, min_lot=0.02,
                           spread_overrides={"USDJPY": 0.0},
                           spread_guard_max_pct=500.0,
                           kill_daily_loss_pct=500.0)
        report = await execution.execute_signal(
            db, broker, notifier, s,
            user_id="demo", asset="USDJPY", direction="SELL",
            entry=157.024, stop_loss=157.029, take_profit=157.0165,
            confidence=85.0, opportunity=80.0, signal_id="sig-zerospread",
            source="auto",
        )
        assert not any("sl_narrower_than_spread" in r for r in report.rejects), \
            report.rejects

    @pytest.mark.asyncio
    async def test_pause_blocks_execution(self, broker, notifier):
        db = db_with_client()
        execution.set_pause(db, True, "testing")
        report = await execution.execute_signal(
            db, broker, notifier, clean_settings(),
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2350.0, take_profit=2500.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-2", source="auto",
        )
        assert not report.allowed
        assert any("paused" in r.lower() for r in report.rejects)
        assert broker.orders == []
        assert db.rows.get("paper_trades", []) == []

    @pytest.mark.asyncio
    async def test_kill_switch_blocks_after_losses(self, broker, notifier):
        db = FakeDatabase()
        now = datetime.now(timezone.utc).isoformat()
        # journal shows a big daily loss → kill switch must engage
        db.rows["paper_trades"] = [{
            "asset": "XAUUSD", "direction": "SELL", "volume": 0.5,
            "status": "closed", "pnl": -400.0,  # 4% of 10k > 2% daily limit
            "closed_at": now, "created_at": now,
        }]
        report = await execution.execute_signal(
            db, broker, notifier, clean_settings(),
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2350.0, take_profit=2500.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-3", source="auto",
        )
        assert not report.allowed
        assert any("kill switch" in r.lower() for r in report.rejects)
        assert broker.orders == []

    @pytest.mark.asyncio
    async def test_daily_trade_limit_blocks(self, broker, notifier):
        db = FakeDatabase()
        now = datetime.now(timezone.utc).isoformat()
        db.rows["paper_trades"] = [
            {"asset": "EURUSD", "direction": "BUY", "volume": 0.01,
             "status": "open", "pnl": 0, "created_at": now}
            for _ in range(6)
        ]
        report = await execution.execute_signal(
            db, broker, notifier, clean_settings(max_trades_daily=6),
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2350.0, take_profit=2500.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-4", source="auto",
        )
        assert not report.allowed
        assert any("daily limit" in r.lower() for r in report.rejects)

    @pytest.mark.asyncio
    async def test_low_confidence_rejected(self, broker, notifier):
        db = FakeDatabase()
        report = await execution.execute_signal(
            db, broker, notifier, clean_settings(min_confidence=70),
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2350.0, take_profit=2500.0,
            confidence=55.0, opportunity=90.0, signal_id="sig-5", source="auto",
        )
        assert not report.allowed
        assert any("confidence" in r.lower() for r in report.rejects)

    @pytest.mark.asyncio
    async def test_gold_min_confidence_blocks_gold_order(self, broker, notifier):
        """Min Confidence (gold) applies to ORDER OPENING: confidence 75 passes
        the base gate (70) but must be blocked by the gold override (90)."""
        db = FakeDatabase()
        report = await execution.execute_signal(
            db, broker, notifier,
            clean_settings(min_confidence=70.0, min_confidence_gold=90.0),
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2350.0, take_profit=2500.0,
            confidence=75.0, opportunity=90.0, signal_id="sig-gold-1",
            source="auto",
        )
        assert not report.allowed
        assert any("confidence" in r.lower() for r in report.rejects)
        assert broker.orders == []
        assert db.rows.get("paper_trades", []) == []

    @pytest.mark.asyncio
    async def test_gold_min_confidence_does_not_block_fx_order(self, broker, notifier):
        """The gold override must NOT leak into other assets — the same
        confidence 75 on EURUSD still passes the base gate (70)."""
        db = FakeDatabase()
        report = await execution.execute_signal(
            db, broker, notifier,
            clean_settings(min_confidence=70.0, min_confidence_gold=90.0),
            user_id="demo", asset="EURUSD", direction="BUY",
            entry=1.0850, stop_loss=1.0800, take_profit=1.0950,
            confidence=75.0, opportunity=90.0, signal_id="sig-gold-2",
            source="auto",
        )
        assert report.allowed, report.rejects
        assert len(broker.orders) == 1

    @pytest.mark.asyncio
    async def test_gold_min_confidence_unset_uses_base(self, broker, notifier):
        """No gold override → gold orders gate at the base threshold."""
        db = FakeDatabase()
        report = await execution.execute_signal(
            db, broker, notifier, clean_settings(min_confidence=70.0),
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2350.0, take_profit=2500.0,
            confidence=75.0, opportunity=90.0, signal_id="sig-gold-3",
            source="auto",
        )
        assert report.allowed, report.rejects
        assert len(broker.orders) == 1

    @pytest.mark.asyncio
    async def test_news_danger_blocks(self, broker, notifier):
        db = FakeDatabase()
        soon = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        db.rows["economic_calendar"] = [
            {"event": "FOMC", "currency": "USD", "event_time": soon,
             "impact": "high"}]
        report = await execution.execute_signal(
            db, broker, notifier, clean_settings(),
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=2400.0, stop_loss=2350.0, take_profit=2500.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-6", source="auto",
        )
        assert not report.allowed
        assert any("news" in r.lower() for r in report.rejects)

    def test_size_position_uses_risk_to_lot(self):
        s = clean_settings(capital=10_000.0, risk_per_trade_pct=1.0)
        # $100 risk / (0.0050 × 100k) = 0.20 lots (EURUSD, 50-pip stop)
        assert execution.size_position(s, 1.0850, 1.0800) == pytest.approx(0.2, abs=0.02)

    def test_size_position_gold_stop_gives_reasonable_lots(self):
        s = clean_settings(capital=10_000.0, risk_per_trade_pct=1.0)
        # XAUUSD SL 50 pts against the 100k FX contract: 0.02 lots, min-floor applies
        lots = execution.size_position(s, 2400.0, 2350.0)
        assert 0.01 <= lots <= 0.03

    def test_size_position_floor_at_min_lot(self):
        s = clean_settings(capital=100.0, risk_per_trade_pct=0.1)
        assert execution.size_position(s, 1.0850, 1.0800) >= 0.01

    def test_size_position_honors_min_lot_setting(self):
        """min_lot from Settings replaces the old hardcoded 0.01 floor."""
        s = clean_settings(capital=100.0, risk_per_trade_pct=0.1, min_lot=0.02)
        # risk_to_lot gives ~0.0002 lots → floored to the user's 0.02
        assert execution.size_position(s, 1.0850, 1.0800) == pytest.approx(0.02, abs=1e-9)

    def test_size_position_min_lot_does_not_shrink_risk_lots(self):
        """min_lot is a FLOOR — a large risk-based size is never reduced."""
        s = clean_settings(capital=10_000.0, risk_per_trade_pct=1.0, min_lot=0.02)
        # $100 risk / (0.0050 × 100k) = 0.20 lots > 0.02 → sizing unchanged
        assert execution.size_position(s, 1.0850, 1.0800) == pytest.approx(0.2, abs=0.02)

    def test_size_position_gold_override_applies_to_gold_only(self):
        """min_lot_gold raises the floor for XAUUSD; FX keeps the base min_lot."""
        s = clean_settings(capital=100.0, risk_per_trade_pct=0.1,
                           min_lot=0.01, min_lot_gold=0.05)
        # risk_to_lot gives ~0.0002 lots → gold floored to 0.05, FX to 0.01
        assert execution.size_position(s, 2400.0, 2350.0, asset="XAUUSD") == pytest.approx(0.05, abs=1e-9)
        assert execution.size_position(s, 1.0850, 1.0800, asset="EURUSD") == pytest.approx(0.01, abs=1e-9)

    def test_size_position_gold_override_unset_uses_base(self):
        """No min_lot_gold → gold uses the base min_lot (backwards compatible)."""
        s = clean_settings(capital=100.0, risk_per_trade_pct=0.1, min_lot=0.02)
        assert execution.size_position(s, 2400.0, 2350.0, asset="XAUUSD") == pytest.approx(0.02, abs=1e-9)

    def test_size_position_gold_override_does_not_shrink_risk_lots(self):
        """min_lot_gold is a FLOOR — a large risk-based gold size is never reduced."""
        s = clean_settings(capital=10_000.0, risk_per_trade_pct=1.0,
                           min_lot=0.01, min_lot_gold=0.05)
        # XAUUSD SL 50 pts against the 100-oz gold contract: $100/(50×100) = 0.02 lots
        # < 0.05 → floored to min_lot_gold
        assert execution.size_position(s, 2400.0, 2350.0, asset="XAUUSD") == pytest.approx(0.05, abs=1e-9)
        # huge risk-based size stays untouched: $400k risk / (50 pts × 100 oz) = 80 lots
        s2 = clean_settings(capital=20_000_000.0, risk_per_trade_pct=2.0,
                            min_lot=0.01, min_lot_gold=0.05)
        assert execution.size_position(s2, 2400.0, 2350.0, asset="XAUUSD") == pytest.approx(80.0, abs=1e-9)

    def test_size_position_gold_contract_value_not_fx(self):
        """XAUUSD is sized with the 100-oz contract, NOT the 100k FX contract."""
        s = clean_settings(capital=10_000.0, risk_per_trade_pct=1.0)
        # $100 risk / (50 pts × 100 oz) = 0.02 lots (was ~0.000002 with the FX contract)
        assert execution.size_position(s, 2400.0, 2350.0, asset="XAUUSD") == pytest.approx(0.02, abs=0.005)
        # FX pair still uses the 100k contract: $100 / (0.0050 × 100k) = 0.20 lots
        assert execution.size_position(s, 1.0850, 1.0800, asset="EURUSD") == pytest.approx(0.2, abs=0.02)


# ---------------------------------------------------------------------------
# 2. AutoTrader worker
# ---------------------------------------------------------------------------
class TestAutoTrader:
    @pytest.fixture(autouse=True)
    def _no_network_execution_spot(self, monkeypatch):
        """trade_once → execute_signal re-anchors at the live spot — keep the
        feed offline (same class-scoping rationale as TestGatePipeline)."""
        async def fake_spot(assets, **_kw):
            return {}, {}
        monkeypatch.setattr(execution.quotes, "fetch_spot_prices", fake_spot)
        # P0-5: execute_signal also fetches a FRESH snapshot for final thesis
        # validation; offline the real feed's random-walk values would
        # spuriously fail the trend/Supertrend checks. Return a NEUTRAL
        # snapshot (zero trend inputs) so the thesis checks are skipped.
        async def fake_snaps(assets, **_kw):
            return {a: _neutral_thesis_snapshot(a) for a in (assets or [])}
        monkeypatch.setattr(execution.quotes, "fetch_all_snapshots", fake_snaps)
        # Task 6: gold orders require a trusted quote — stub the store so
        # offline XAUUSD paths read like a fresh Biquote tick.
        monkeypatch.setattr(
            execution.quotes, "trusted_quote",
            lambda asset: quotes_mod.TrustedQuote(
                price=2400.0, bid=2399.85, ask=2400.15, spread=0.30,
                source="biquote", timestamp=0.0, age_seconds=0.0)
            if str(asset or "").upper() == "XAUUSD" else None)

    @pytest.mark.asyncio
    async def test_semi_auto_mode_does_nothing(self, broker, notifier):
        db = db_with_client()
        db._client.store["trading_settings"] = {1: {"id": 1, "order_mode": "semi_auto"}}
        db.rows["signals"] = [
            {"id": "s1", "asset": "XAUUSD", "direction": "buy", "confidence": 90.0,
             "entry": 2400.0, "stop_loss": 2350.0, "take_profit": 2500.0,
             "approval": "pending"}]
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["picked"] == 0 and out["fired"] == 0
        assert broker.orders == []

    @pytest.mark.asyncio
    async def test_auto_mode_fires_pending_signal(self, broker, notifier):
        db = FakeDatabase(rows={"signals": [
            {"id": "s1", "asset": "XAUUSD", "direction": "buy", "confidence": 90.0,
             "entry": 2400.0, "stop_loss": 2350.0, "take_profit": 2500.0,
             "approval": "pending",
             "created_at": datetime.now(timezone.utc).isoformat()}]})
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 1
        assert len(broker.orders) == 1
        assert db.rows["signals"][0]["approval"] == "approved"
        assert len(db.rows.get("paper_trades", [])) == 1

    @pytest.mark.asyncio
    async def test_auto_trader_scans_beyond_batch_limit(self, broker, notifier):
        now = datetime.now(timezone.utc)
        signals = [{
            "id": "best", "asset": "XAUUSD", "direction": "buy",
            "confidence": 99.0, "opportunity_score": 99.0,
            "entry": 2400.0, "stop_loss": 2350.0, "take_profit": 2500.0,
            "approval": "pending", "created_at": (now - timedelta(minutes=20)).isoformat(),
        }]
        for i in range(19):
            signals.append({
                "id": f"decoy-{i}", "asset": "XAUUSD", "direction": "buy",
                "confidence": 70.0, "opportunity_score": 70.0,
                "entry": 2400.0, "stop_loss": 2350.0, "take_profit": 2500.0,
                "approval": "pending",
                "created_at": (now - timedelta(minutes=19 - i)).isoformat(),
            })
        db = OrderedSignalDB(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 1, "signal_ttl_min": 120}],
            "signals": signals,
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 1
        assert next(s for s in db.rows["signals"] if s["id"] == "best")["approval"] == "approved"

    @pytest.mark.asyncio
    async def test_auto_trader_pages_oldest_first(self, broker, notifier, monkeypatch):
        async def allowed_signal(*args, **kwargs):
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])
        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        base = datetime.now(timezone.utc) - timedelta(minutes=10)
        signals = []
        for i in range(450):
            target = i == 400
            signals.append({
                "id": "target" if target else f"decoy-{i}",
                "asset": "EURUSD" if target else "XAUUSD",
                "direction": "buy", "confidence": 90 if target else 50,
                "opportunity_score": 90 if target else 50,
                "entry": 1.1 if target else 2400.0,
                "stop_loss": 1.09 if target else 2350.0,
                "take_profit": 1.12 if target else 2500.0,
                "approval": "pending",
                "created_at": (base + timedelta(seconds=i)).isoformat(),
            })
        db = OrderedSignalDB(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 1, "signal_ttl_min": 120}],
            "signals": signals,
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["picked"] == 450
        assert out["fired"] == 1, out
        assert next(s for s in db.rows["signals"] if s["id"] == "target")["approval"] == "approved"

    @pytest.mark.asyncio
    async def test_auto_trader_scan_stops_at_1000_and_logs_truncation(
            self, broker, notifier, caplog):
        class CountingQueueDB(OrderedSignalDB):
            def __init__(self, rows):
                super().__init__(rows)
                self.signal_calls: list[dict] = []

            def select_ex(self, table, **kwargs):
                if table == "signals":
                    self.signal_calls.append(kwargs)
                return super().select_ex(table, **kwargs)

        now = datetime.now(timezone.utc)
        signals = [{
            "id": f"s{i}", "asset": "XAUUSD", "direction": "buy",
            "confidence": 70, "opportunity_score": 70, "entry": 2400.0,
            "stop_loss": 2350.0, "take_profit": 2500.0,
            "approval": "pending",
            "created_at": (now - timedelta(seconds=1001 - i)).isoformat(),
        } for i in range(1001)]
        db = CountingQueueDB(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 1, "signal_ttl_min": 120}],
            "signals": signals,
        })
        with caplog.at_level("WARNING", logger="app.workers.auto_trader"):
            out = await auto_trader.trade_once(db, broker, notifier)
        assert out["picked"] == 1000
        assert out["queue_scan_truncated"] is True
        assert [call["limit"] for call in db.signal_calls] == [200] * 5
        assert [call["offset"] for call in db.signal_calls] == [0, 200, 400, 600, 800]
        assert all(call["filters"] == {"approval": "pending"} for call in db.signal_calls)
        assert any("1000-row cap" in record.message for record in caplog.records)

    @pytest.mark.asyncio
    async def test_invalid_timestamp_rows_do_not_permanently_starve_valid_rows(
            self, broker, notifier, monkeypatch):
        async def allowed_signal(*args, **kwargs):
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])
        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        now = datetime.now(timezone.utc).isoformat()
        poison = [{
            "id": f"poison-{i}", "asset": "EURUSD", "direction": "buy",
            "confidence": 90, "opportunity_score": 90, "entry": 1.1,
            "stop_loss": 1.09, "take_profit": 1.12,
            "approval": "pending", "created_at": "",
        } for i in range(1000)]
        valid = {"id": "valid", "asset": "GBPUSD", "direction": "buy",
                 "confidence": 90, "opportunity_score": 90, "entry": 1.25,
                 "stop_loss": 1.23, "take_profit": 1.28,
                 "approval": "pending", "created_at": now}
        db = OrderedSignalDB(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 1, "signal_ttl_min": 120}],
            "signals": poison + [valid],
        })
        first = await auto_trader.trade_once(db, broker, notifier)
        assert first["picked"] == 1000
        assert first["expired"] == 1000
        assert first["fired"] == 0
        second = await auto_trader.trade_once(db, broker, notifier)
        assert second["picked"] == 1
        assert second["fired"] == 1
        assert next(s for s in db.rows["signals"] if s["id"] == "valid")["approval"] == "approved"

    @pytest.mark.asyncio
    async def test_batch_limit_caps_fires_not_scan(self, broker, notifier, monkeypatch):
        async def allowed_signal(*args, **kwargs):
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])
        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        now = datetime.now(timezone.utc)
        specs = [
            ("best", "XAUUSD", 2400.0, 2350.0, 2500.0, 99.0, 20),
            ("s1", "EURUSD", 1.10, 1.09, 1.12, 70.0, 19),
            ("s2", "GBPUSD", 1.25, 1.23, 1.28, 70.0, 18),
            ("s3", "AUDUSD", 0.65, 0.64, 0.67, 70.0, 17),
            ("s4", "NZDUSD", 0.55, 0.54, 0.57, 70.0, 16),
        ]
        signals = [{
            "id": sid, "asset": asset, "direction": "buy", "confidence": score,
            "opportunity_score": score, "entry": entry, "stop_loss": sl,
            "take_profit": tp, "approval": "pending",
            "created_at": (now - timedelta(minutes=age)).isoformat(),
        } for sid, asset, entry, sl, tp, score, age in specs]
        db = OrderedSignalDB(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 5, "auto_trader_batch_limit": 2,
                                  "signal_ttl_min": 120}],
            "signals": signals,
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 2, out
        assert sum(1 for s in db.rows["signals"] if s["approval"] == "approved") == 2
        assert next(s for s in db.rows["signals"] if s["id"] == "best")["approval"] == "approved"

    @pytest.mark.asyncio
    async def test_later_signal_preempts_at_effective_margin(self, broker, notifier, monkeypatch):
        async def allowed_signal(*args, **kwargs):
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])
        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        now = datetime.now(timezone.utc)
        signals = [
            {"id": "old", "asset": "EURUSD", "direction": "buy", "confidence": 70,
             "opportunity_score": 70, "entry": 1.1, "stop_loss": 1.09,
             "take_profit": 1.12, "approval": "pending",
             "created_at": (now - timedelta(minutes=10)).isoformat()},
            {"id": "new", "asset": "GBPUSD", "direction": "buy", "confidence": 68,
             "opportunity_score": 68, "entry": 1.25, "stop_loss": 1.23,
             "take_profit": 1.28, "approval": "pending",
             "created_at": (now - timedelta(minutes=5)).isoformat()},
        ]
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 1, "signal_ttl_min": 30}],
            "signals": signals,
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 1
        assert next(s for s in db.rows["signals"] if s["id"] == "new")["approval"] == "approved"

    @pytest.mark.asyncio
    async def test_later_signal_does_not_preempt_below_effective_margin(
            self, broker, notifier, monkeypatch):
        async def allowed_signal(*args, **kwargs):
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])
        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        now = datetime.now(timezone.utc)
        signals = [
            {"id": "old", "asset": "EURUSD", "direction": "buy", "confidence": 70,
             "opportunity_score": 70, "entry": 1.1, "stop_loss": 1.09,
             "take_profit": 1.12, "approval": "pending",
             "created_at": (now - timedelta(minutes=10)).isoformat()},
            {"id": "new", "asset": "GBPUSD", "direction": "buy", "confidence": 67,
             "opportunity_score": 67, "entry": 1.25, "stop_loss": 1.23,
             "take_profit": 1.28, "approval": "pending",
             "created_at": (now - timedelta(minutes=5)).isoformat()},
        ]
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 1, "signal_ttl_min": 30}],
            "signals": signals,
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 1
        assert next(s for s in db.rows["signals"] if s["id"] == "old")["approval"] == "approved"

    @pytest.mark.asyncio
    async def test_blocked_preemption_candidate_recomputes_incumbent_margin(
            self, broker, notifier, monkeypatch):
        async def gate_signal(*args, **kwargs):
            if kwargs.get("signal_id") == "best":
                return SimpleNamespace(allowed=False, size_lots=0.0,
                                       rejects=["blocked by test gate"])
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])
        monkeypatch.setattr(execution, "execute_signal", gate_signal)
        now = datetime.now(timezone.utc)
        signals = [
            {"id": "old", "asset": "EURUSD", "direction": "buy", "confidence": 70,
             "opportunity_score": 70, "entry": 1.1, "stop_loss": 1.09,
             "take_profit": 1.12, "approval": "pending",
             "created_at": (now - timedelta(minutes=10)).isoformat()},
            {"id": "mid", "asset": "GBPUSD", "direction": "buy", "confidence": 65,
             "opportunity_score": 65, "entry": 1.25, "stop_loss": 1.23,
             "take_profit": 1.28, "approval": "pending",
             "created_at": (now - timedelta(minutes=5)).isoformat()},
            {"id": "best", "asset": "USDJPY", "direction": "buy", "confidence": 90,
             "opportunity_score": 90, "entry": 150.0, "stop_loss": 149.0,
             "take_profit": 152.0, "approval": "pending",
             "created_at": (now - timedelta(minutes=5)).isoformat()},
        ]
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 1, "signal_ttl_min": 30}],
            "signals": signals,
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 1
        assert out["blocked"] == 1
        assert next(s for s in db.rows["signals"] if s["id"] == "old")["approval"] == "approved"
        assert next(s for s in db.rows["signals"] if s["id"] == "mid")["approval"] == "pending"

    @pytest.mark.asyncio
    async def test_older_incumbent_loses_priority_as_score_decays(
            self, broker, notifier, monkeypatch):
        async def allowed_signal(*args, **kwargs):
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])
        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        now = datetime.now(timezone.utc)
        signals = [
            {"id": "old", "asset": "EURUSD", "direction": "buy", "confidence": 90,
             "opportunity_score": 90, "entry": 1.1, "stop_loss": 1.09,
             "take_profit": 1.12, "approval": "pending",
             "created_at": (now - timedelta(minutes=25)).isoformat()},
            {"id": "new", "asset": "GBPUSD", "direction": "buy", "confidence": 70,
             "opportunity_score": 70, "entry": 1.25, "stop_loss": 1.23,
             "take_profit": 1.28, "approval": "pending",
             "created_at": (now - timedelta(minutes=5)).isoformat()},
        ]
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 1, "signal_ttl_min": 30}],
            "signals": signals,
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 1
        assert next(s for s in db.rows["signals"] if s["id"] == "new")["approval"] == "approved"

    @pytest.mark.asyncio
    async def test_preemption_does_not_close_open_position(self, broker, notifier):
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 2, "signal_ttl_min": 30}],
            "signals": [{"id": "new", "asset": "EURUSD", "direction": "buy",
                         "confidence": 99, "opportunity_score": 99, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
            "paper_trades": [{"id": "p1", "asset": "EURUSD", "status": "open"}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 0
        assert out["skipped"] == 1
        assert broker.orders == []
        assert db.rows["paper_trades"][0]["status"] == "open"

    @pytest.mark.asyncio
    async def test_queue_logs_ranking_and_selection_breakdown(
            self, broker, notifier, monkeypatch, caplog):
        async def allowed_signal(*args, **kwargs):
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])
        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        now = datetime.now(timezone.utc)
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 1, "signal_ttl_min": 30}],
            "signals": [{"id": "s1", "asset": "EURUSD", "direction": "buy",
                         "confidence": 80, "opportunity_score": 80, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending",
                         "created_at": (now - timedelta(minutes=5)).isoformat()}],
        })
        with caplog.at_level("INFO", logger="app.workers.auto_trader"):
            out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 1
        ranked = [r.message for r in caplog.records
                  if r.message.startswith("signal_queue_ranked")]
        selected = [r.message for r in caplog.records
                    if r.message.startswith("signal_queue_selected")]
        assert len(ranked) == 1
        assert len(selected) == 1
        assert "policy_version=1" in ranked[0]
        assert "incumbent_id=s1" in ranked[0]
        assert "raw_score=80" in ranked[0]
        assert "evaluated_at=" in ranked[0]
        assert "reason=incumbent" in selected[0]
        assert "effective_score=" in selected[0]
        assert "margin=" in selected[0]
        assert "remaining_factor=" in selected[0]

    @pytest.mark.asyncio
    async def test_queue_pause_gate_aborts_before_execution(
            self, broker, notifier, monkeypatch):
        calls = 0

        async def allowed_signal(*args, **kwargs):
            nonlocal calls
            calls += 1
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])

        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        monkeypatch.setattr(
            execution, "get_pause",
            lambda *args, **kwargs: SimpleNamespace(paused=True, reason="test pause"))
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto"}],
            "signals": [{"id": "s1", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["aborted"] == "trading_paused"
        assert calls == 0
        assert broker.orders == []
        events = [row for (_table, row) in db.inserted
                  if row.get("event") == "order_blocked"]
        assert len(events) == 1
        assert "Trading paused" in events[0]["reason"]

    @pytest.mark.asyncio
    async def test_global_block_audit_is_bounded_by_batch_limit(
            self, broker, notifier, monkeypatch):
        monkeypatch.setattr(
            execution, "get_pause",
            lambda *args, **kwargs: SimpleNamespace(paused=True, reason="test pause"))
        now = datetime.now(timezone.utc).isoformat()
        signals = [{
            "id": f"s{i}", "asset": "EURUSD", "direction": "buy",
            "confidence": 90, "opportunity_score": 90, "entry": 1.1,
            "stop_loss": 1.09, "take_profit": 1.12,
            "approval": "pending", "created_at": now,
        } for i in range(20)]
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "auto_trader_batch_limit": 2}],
            "signals": signals,
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["aborted"] == "trading_paused"
        events = [row for (_table, row) in db.inserted
                  if row.get("event") == "order_blocked"]
        assert len(events) == 2

    @pytest.mark.asyncio
    async def test_queue_kill_switch_aborts_before_execution(
            self, broker, notifier, monkeypatch):
        calls = 0

        async def allowed_signal(*args, **kwargs):
            nonlocal calls
            calls += 1
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])

        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        monkeypatch.setattr(
            execution, "evaluate_kill",
            lambda *args, **kwargs: SimpleNamespace(engaged=True, message="kill test"))
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto"}],
            "signals": [{"id": "s1", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["aborted"] == "kill_switch"
        assert calls == 0

    @pytest.mark.asyncio
    async def test_queue_market_closed_aborts_before_execution(
            self, broker, notifier, monkeypatch):
        calls = 0

        async def allowed_signal(*args, **kwargs):
            nonlocal calls
            calls += 1
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])

        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        monkeypatch.setattr(execution, "market_closed_block", lambda: "market closed test")
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto"}],
            "signals": [{"id": "s1", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["aborted"] == "market_closed"
        assert calls == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field,code", [
        ("max_trades_daily", "daily_limit"),
        ("max_trades_weekly", "weekly_limit"),
    ])
    async def test_queue_frequency_limit_aborts_before_execution(
            self, broker, notifier, monkeypatch, field, code):
        calls = 0

        async def allowed_signal(*args, **kwargs):
            nonlocal calls
            calls += 1
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])

        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  field: 0}],
            "signals": [{"id": "s1", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["aborted"] == code
        assert calls == 0

    @pytest.mark.asyncio
    async def test_zero_capacity_still_emits_one_ranking_log(
            self, broker, notifier, caplog):
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 1}],
            "signals": [{"id": "s1", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
            "paper_trades": [{"id": "p1", "asset": "GBPUSD", "status": "open"}],
        })
        with caplog.at_level("INFO", logger="app.workers.auto_trader"):
            out = await auto_trader.trade_once(db, broker, notifier)
        assert out["aborted"] == "no_capacity"
        ranked = [r.message for r in caplog.records
                  if r.message.startswith("signal_queue_ranked")]
        assert len(ranked) == 1
        assert "candidates=1" in ranked[0]
        events = [row for (_table, row) in db.inserted
                  if row.get("event") == "order_blocked"]
        assert len(events) == 1
        assert "no_capacity" in events[0]["reason"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ttl", [0, -5])
    async def test_invalid_ttl_aborts_cycle_without_expiring_signals(
            self, broker, notifier, ttl):
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "signal_ttl_min": ttl}],
            "signals": [{"id": "s1", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["aborted"] == "invalid_signal_ttl"
        assert out["fired"] == 0
        assert db.rows["signals"][0]["approval"] == "pending"
        assert broker.orders == []

    @pytest.mark.asyncio
    async def test_signal_below_score_floor_is_expired_with_audit(self, broker, notifier):
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "signal_ttl_min": 30}],
            "signals": [{"id": "low", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 9.99, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 0
        assert out["expired"] == 1
        assert db.rows["signals"][0]["approval"] == "expired"
        events = [row for (_table, row) in db.inserted
                  if row.get("event") == "expired"]
        assert len(events) == 1
        assert "queue_score_below_floor" in events[0]["reason"]
        assert broker.orders == []

    @pytest.mark.asyncio
    async def test_invalid_timestamp_rows_are_cleaned_with_audit(self, broker, notifier):
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "signal_ttl_min": 30}],
            "signals": [{"id": "bad-time", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": "not-a-date"}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 0
        assert out["expired"] == 1
        assert db.rows["signals"][0]["approval"] == "expired"
        events = [row for (_table, row) in db.inserted
                  if row.get("event") == "expired"]
        assert len(events) == 1
        assert "queue_invalid_timestamp" in events[0]["reason"]

    @pytest.mark.asyncio
    async def test_non_whitelisted_rows_are_cleaned_with_audit(self, broker, notifier):
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "allowed_assets": ["GBPUSD"], "signal_ttl_min": 30}],
            "signals": [{"id": "not-allowed", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 0
        assert out["expired"] == 1
        assert db.rows["signals"][0]["approval"] == "expired"
        events = [row for (_table, row) in db.inserted
                  if row.get("event") == "expired"]
        assert len(events) == 1
        assert "queue_asset_not_allowed" in events[0]["reason"]
        assert broker.orders == []

    @pytest.mark.asyncio
    async def test_signal_at_score_floor_is_eligible(self, broker, notifier, monkeypatch):
        async def allowed_signal(*args, **kwargs):
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])
        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        fixed_now = datetime.now(timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

        monkeypatch.setattr(auto_trader, "datetime", FixedDateTime)
        now = fixed_now.isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "signal_ttl_min": 30}],
            "signals": [{"id": "floor", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 10, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 1
        assert db.rows["signals"][0]["approval"] == "approved"

    @pytest.mark.asyncio
    async def test_invalid_opportunity_uses_confidence_for_execution(
            self, broker, notifier, monkeypatch):
        seen: list[float] = []

        async def allowed_signal(*args, **kwargs):
            seen.append(kwargs["opportunity"])
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])

        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto"}],
            "signals": [{"id": "s1", "asset": "EURUSD", "direction": "buy",
                         "confidence": 80, "opportunity_score": "bad", "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 1
        assert seen == [80]

    @pytest.mark.asyncio
    async def test_invalid_confidence_is_normalized_for_execution(
            self, broker, notifier, monkeypatch):
        seen: list[float] = []

        async def allowed_signal(*args, **kwargs):
            seen.append(kwargs["confidence"])
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])

        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto"}],
            "signals": [{"id": "s1", "asset": "EURUSD", "direction": "buy",
                         "confidence": "bad", "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 1
        assert seen == [0]

    @pytest.mark.asyncio
    async def test_increasing_max_open_uses_new_capacity_next_cycle(
            self, broker, notifier, monkeypatch):
        async def allowed_signal(*args, **kwargs):
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])
        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        now = datetime.now(timezone.utc).isoformat()
        signals = [
            {"id": "eur", "asset": "EURUSD", "direction": "buy", "confidence": 90,
             "opportunity_score": 90, "entry": 1.1, "stop_loss": 1.09,
             "take_profit": 1.12, "approval": "pending", "created_at": now},
            {"id": "gbp", "asset": "GBPUSD", "direction": "buy", "confidence": 80,
             "opportunity_score": 80, "entry": 1.25, "stop_loss": 1.23,
             "take_profit": 1.28, "approval": "pending", "created_at": now},
        ]
        open_rows = [{"id": f"p{i}", "asset": asset, "status": "open"}
                     for i, asset in enumerate(("AUDCAD", "AUDCHF", "AUDNZD", "CHFJPY"))]
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 4, "signal_ttl_min": 120}],
            "signals": signals,
            "paper_trades": open_rows,
        })
        first = await auto_trader.trade_once(db, broker, notifier)
        assert first["fired"] == 0
        assert first["queue_capacity"] == 0
        db.rows["trading_settings"][0]["max_open_positions"] = 6
        second = await auto_trader.trade_once(db, broker, notifier)
        assert second["fired"] == 2
        assert second["queue_capacity"] == 2

    @pytest.mark.asyncio
    async def test_decreasing_max_open_blocks_without_closing(self, broker, notifier):
        now = datetime.now(timezone.utc).isoformat()
        open_rows = [{"id": f"p{i}", "asset": asset, "status": "open"}
                     for i, asset in enumerate(("AUDCAD", "AUDCHF", "AUDNZD", "CHFJPY"))]
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 2, "signal_ttl_min": 120}],
            "signals": [{"id": "eur", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
            "paper_trades": open_rows,
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 0
        assert out["queue_capacity"] == 0
        assert out["aborted"] == "no_capacity"
        assert broker.orders == []
        assert [row["status"] for row in db.rows["paper_trades"]] == ["open"] * 4
        assert db.rows["signals"][0]["approval"] == "pending"

    @pytest.mark.asyncio
    async def test_ttl_change_recomputes_scores_next_cycle(
            self, broker, notifier, monkeypatch):
        attempted: list[str] = []

        async def blocked_signal(*args, **kwargs):
            attempted.append(kwargs["signal_id"])
            return SimpleNamespace(allowed=False, size_lots=0.0, rejects=["blocked"])

        monkeypatch.setattr(execution, "execute_signal", blocked_signal)
        now = datetime.now(timezone.utc)
        signals = [
            {"id": "old", "asset": "EURUSD", "direction": "buy", "confidence": 70,
             "opportunity_score": 70, "entry": 1.1, "stop_loss": 1.09,
             "take_profit": 1.12, "approval": "pending",
             "created_at": (now - timedelta(minutes=10)).isoformat()},
            {"id": "new", "asset": "GBPUSD", "direction": "buy", "confidence": 68,
             "opportunity_score": 68, "entry": 1.25, "stop_loss": 1.23,
             "take_profit": 1.28, "approval": "pending",
             "created_at": (now - timedelta(minutes=5)).isoformat()},
        ]
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 1, "signal_ttl_min": 120}],
            "signals": signals,
        })
        await auto_trader.trade_once(db, broker, notifier)
        assert attempted[0] == "old"
        attempted.clear()
        db.rows["trading_settings"][0]["signal_ttl_min"] = 30
        await auto_trader.trade_once(db, broker, notifier)
        assert attempted[0] == "new"

    @pytest.mark.asyncio
    async def test_malformed_entry_skips_candidate_and_fires_valid(
            self, broker, notifier, monkeypatch):
        async def allowed_signal(*args, **kwargs):
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])
        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 1, "signal_ttl_min": 30}],
            "signals": [
                {"id": "bad", "asset": "EURUSD", "direction": "buy",
                 "confidence": 99, "opportunity_score": 99, "entry": "bad",
                 "stop_loss": 1.09, "take_profit": 1.12,
                 "approval": "pending", "created_at": now},
                {"id": "valid", "asset": "GBPUSD", "direction": "buy",
                 "confidence": 90, "opportunity_score": 90, "entry": 1.25,
                 "stop_loss": 1.23, "take_profit": 1.28,
                 "approval": "pending", "created_at": now},
            ],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 1
        assert out["blocked"] == 1
        assert next(s for s in db.rows["signals"] if s["id"] == "valid")["approval"] == "approved"
        assert next(s for s in db.rows["signals"] if s["id"] == "bad")["approval"] == "pending"

    @pytest.mark.asyncio
    async def test_frequency_state_unavailable_aborts_even_without_shared_state(
            self, broker, notifier, monkeypatch):
        calls = 0

        async def allowed_signal(*args, **kwargs):
            nonlocal calls
            calls += 1
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])

        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        monkeypatch.setattr(execution, "build_shared_cycle_state", lambda *args: None)
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_trades_daily": 0}],
            "signals": [{"id": "s1", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["aborted"] == "daily_limit"
        assert calls == 0

    @pytest.mark.asyncio
    async def test_strict_frequency_read_failure_aborts_with_audit(
            self, broker, notifier, monkeypatch):
        def broken_counts(_db):
            raise RuntimeError("frequency read failed")

        monkeypatch.setattr(auto_trader, "_load_strict_frequency_counts", broken_counts)
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto"}],
            "signals": [{"id": "s1", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["aborted"] == "frequency_state_unreadable"
        events = [row for (_table, row) in db.inserted
                  if row.get("event") == "order_blocked"]
        assert len(events) == 1
        assert "frequency_state_unreadable" in events[0]["reason"]

    @pytest.mark.asyncio
    async def test_incumbent_failure_refreshes_selection_log_metadata(
            self, broker, notifier, monkeypatch, caplog):
        async def gate_signal(*args, **kwargs):
            allowed = kwargs.get("signal_id") != "old"
            return SimpleNamespace(allowed=allowed, size_lots=0.01,
                                   rejects=[] if allowed else ["blocked"])
        monkeypatch.setattr(execution, "execute_signal", gate_signal)
        now = datetime.now(timezone.utc)
        signals = [
            {"id": "old", "asset": "EURUSD", "direction": "buy", "confidence": 70,
             "opportunity_score": 70, "entry": 1.1, "stop_loss": 1.09,
             "take_profit": 1.12, "approval": "pending",
             "created_at": (now - timedelta(minutes=10)).isoformat()},
            {"id": "new", "asset": "GBPUSD", "direction": "buy", "confidence": 60,
             "opportunity_score": 60, "entry": 1.25, "stop_loss": 1.23,
             "take_profit": 1.28, "approval": "pending",
             "created_at": (now - timedelta(minutes=5)).isoformat()},
        ]
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto",
                                  "max_open_positions": 1, "signal_ttl_min": 30}],
            "signals": signals,
        })
        with caplog.at_level("INFO", logger="app.workers.auto_trader"):
            out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 1
        selected = [r.message for r in caplog.records
                    if r.message.startswith("signal_queue_selected")]
        assert len(selected) == 2
        assert "reason=incumbent signal_id=new" in selected[1]
        assert "incumbent_id=new" in selected[1]
        assert "margin=0.0000" in selected[1]

    @pytest.mark.asyncio
    async def test_execution_requires_pending_claim(self, broker, notifier, monkeypatch):
        observed: list[str] = []

        async def allowed_signal(*args, **kwargs):
            observed.append(db.rows["signals"][0]["approval"])
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])

        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto"}],
            "signals": [{"id": "s1", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 1
        assert observed == ["approved"]

    @pytest.mark.asyncio
    async def test_concurrent_rejection_prevents_execution(self, broker, notifier, monkeypatch):
        class ConcurrentRejectDB(FakeDatabase):
            def update_if(self, table, row_id, changes, expected):
                if table == "signals" and changes.get("approval") == "approved":
                    self.rows["signals"][0]["approval"] = "rejected"
                    return False
                return super().update_if(table, row_id, changes, expected)

        calls = 0

        async def allowed_signal(*args, **kwargs):
            nonlocal calls
            calls += 1
            return SimpleNamespace(allowed=True, size_lots=0.01, rejects=[])

        monkeypatch.setattr(execution, "execute_signal", allowed_signal)
        now = datetime.now(timezone.utc).isoformat()
        db = ConcurrentRejectDB(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto"}],
            "signals": [{"id": "s1", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 90, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 0
        assert calls == 0
        assert db.rows["signals"][0]["approval"] == "rejected"

    @pytest.mark.asyncio
    async def test_cleanup_does_not_overwrite_concurrent_terminal_state(self, broker, notifier):
        class RacingDB(FakeDatabase):
            def update(self, table, row_id, changes):
                if table == "signals" and changes.get("approval") in {"expired", "rejected"}:
                    self.rows["signals"][0]["approval"] = "approved"
                    return True
                return super().update(table, row_id, changes)

            def update_if(self, table, row_id, changes, expected):
                self.rows["signals"][0]["approval"] = "approved"
                return False

        now = datetime.now(timezone.utc).isoformat()
        db = RacingDB(rows={
            "trading_settings": [{"id": 1, "capital": 1000, "order_mode": "auto"}],
            "signals": [{"id": "low", "asset": "EURUSD", "direction": "buy",
                         "confidence": 90, "opportunity_score": 1, "entry": 1.1,
                         "stop_loss": 1.09, "take_profit": 1.12,
                         "approval": "pending", "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 0
        assert db.rows["signals"][0]["approval"] == "approved"
        assert not [row for (_table, row) in db.inserted
                    if row.get("event") == "expired"]

    @pytest.mark.asyncio
    async def test_blocked_signal_stays_pending(self, broker, notifier):
        db = FakeDatabase(rows={"signals": [
            {"id": "s1", "asset": "XAUUSD", "direction": "buy", "confidence": 50.0,
             "entry": 2400.0, "stop_loss": 2350.0, "take_profit": 2500.0,
             "approval": "pending",
             "created_at": datetime.now(timezone.utc).isoformat()}]})
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 0 and out["blocked"] == 1
        assert broker.orders == []
        assert db.rows["signals"][0]["approval"] == "pending"

    @pytest.mark.asyncio
    async def test_open_position_blocks_duplicate_fire(self, broker, notifier):
        """Regression (2026-09-04): the auto-trader fired every pending signal
        with no check for an existing open position on the same asset — the
        account stacked 14 positions (EURUSD×5, AUDUSD×5, XAUUSD×4) in ~10
        minutes. A pending signal for an asset with an open position must be
        skipped, not fired, and must stay pending."""
        db = FakeDatabase(rows={
            "signals": [
                {"id": "s1", "asset": "XAUUSD", "direction": "buy",
                 "confidence": 90.0, "entry": 2400.0, "stop_loss": 2350.0,
                 "take_profit": 2500.0, "approval": "pending",
                 "created_at": datetime.now(timezone.utc).isoformat()}],
            "paper_trades": [
                {"id": "p1", "asset": "XAUUSD", "status": "open"}]})
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 0 and out["skipped"] == 1
        assert broker.orders == []
        assert db.rows["signals"][0]["approval"] == "pending"

    @pytest.mark.asyncio
    async def test_db_read_failure_fails_closed(self, broker, notifier):
        """Regression (prod 2026-09-06 21:25 UTC): a transient Supabase read
        failure made db.select() return [] silently, so the duplicate-position
        gate saw NO open positions and fired duplicate AUDUSD/XAUUSD orders on
        top of live ones (the misleading 4:58 'expired' log came later, from
        fresh signals that had nowhere to go). The gate must fail closed:
        no readable open-positions table → no orders at all, signals stay
        pending, and an order_blocked event explains why."""
        class BoomDB(FakeDatabase):
            def select_ex(self, *a, **kw):
                raise RuntimeError("supabase read failed (transient)")

        db = BoomDB(rows={"signals": [
            {"id": "s1", "asset": "XAUUSD", "direction": "buy",
             "confidence": 90.0, "entry": 2400.0, "stop_loss": 2350.0,
             "take_profit": 2500.0, "approval": "pending",
             "created_at": datetime.now(timezone.utc).isoformat()}]})
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 0 and out["blocked"] == 0 and out["skipped"] == 0
        assert out["aborted"] == "open_positions_unreadable"
        assert broker.orders == []                       # nothing fired
        assert db.rows["signals"][0]["approval"] == "pending"
        blocks = [r for (_t, r) in db.inserted
                  if r.get("event") == "order_blocked"]
        assert len(blocks) == 1
        assert "อ่านสถานะไม้เปิดไม่สำเร็จ" in blocks[0].get("reason", "")

    @pytest.mark.asyncio
    async def test_open_positions_unreadable_surfaces_db_error(self, broker, notifier):
        class BoomDB(FakeDatabase):
            def select_ex(self, *a, **kw):
                raise RuntimeError("boom")

        db = BoomDB(rows={"signals": [
            {"id": "s1", "asset": "XAUUSD", "direction": "buy",
             "confidence": 90.0, "entry": 2400.0, "stop_loss": 2350.0,
             "take_profit": 2500.0, "approval": "pending",
             "created_at": datetime.now(timezone.utc).isoformat()}]})
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["aborted"] == "open_positions_unreadable"
        assert "boom" in out["detail"]
        blocks = [r for (_t, r) in db.inserted
                  if r.get("event") == "order_blocked"]
        assert len(blocks) == 1
        assert "boom" in blocks[0].get("reason", "")

    @pytest.mark.asyncio
    async def test_settings_unreadable_aborts_cycle(self, broker, notifier, monkeypatch):
        """Fail-closed (prod 2026-09-24): unreadable settings aborts the
        cycle — sizing/gates on guessed limits is how sub-floor stops fired
        while the floor was active."""
        import app.workers.auto_trader as auto_trader_mod
        monkeypatch.setattr(auto_trader_mod, "try_load_settings",
                            lambda _db: None)
        db = FakeDatabase(rows={"signals": [
            {"id": "s1", "asset": "XAUUSD", "direction": "buy",
             "confidence": 90.0, "entry": 2400.0, "stop_loss": 2350.0,
             "take_profit": 2500.0, "approval": "pending",
             "created_at": datetime.now(timezone.utc).isoformat()}]})
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 0
        assert out["aborted"] == "settings_unreadable"
        assert broker.orders == []
        assert db.rows["signals"][0]["approval"] == "pending"

    @pytest.mark.asyncio
    async def test_broker_book_blocks_even_without_db_rows(self, broker):
        """Second line of defense: the broker's own position book (kept in
        memory, rehydrated from the broker at startup) must block a duplicate
        even if the paper_trades table read returned no rows."""
        class BookedBroker(FakeBroker):
            async def all_positions(self):
                return [SimpleNamespace(asset="XAUUSD", ticket="T1")]

        db = FakeDatabase(rows={"signals": [          # paper_trades EMPTY on db
            {"id": "s1", "asset": "XAUUSD", "direction": "buy",
             "confidence": 90.0, "entry": 2400.0, "stop_loss": 2350.0,
             "take_profit": 2500.0, "approval": "pending",
             "created_at": datetime.now(timezone.utc).isoformat()}]})
        out = await auto_trader.trade_once(db, BookedBroker(), notifier)
        assert out["fired"] == 0 and out["skipped"] == 1
        assert db.rows["signals"][0]["approval"] == "pending"

    @pytest.mark.asyncio
    async def test_broker_book_failure_is_tolerated(self, broker, notifier):
        """If only the broker book read fails (DB layer fine), the cycle must
        still run — the DB layer is the primary guard, broker merge is best-
        effort defense-in-depth."""
        class BadBookBroker(FakeBroker):
            async def all_positions(self):
                raise RuntimeError("broker book unavailable")

        db = FakeDatabase(rows={"signals": [
            {"id": "s1", "asset": "XAUUSD", "direction": "buy",
             "confidence": 90.0, "entry": 2400.0, "stop_loss": 2350.0,
             "take_profit": 2500.0, "approval": "pending",
             "created_at": datetime.now(timezone.utc).isoformat()}]})
        out = await auto_trader.trade_once(db, BadBookBroker(), notifier)
        assert out["fired"] == 1 and out["blocked"] == 0 and out["skipped"] == 0

    @pytest.mark.asyncio
    async def test_stale_signal_skipped(self, broker, notifier):
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        db = FakeDatabase(rows={"signals": [
            {"id": "s1", "asset": "XAUUSD", "direction": "buy", "confidence": 90.0,
             "entry": 2400.0, "stop_loss": 2350.0, "take_profit": 2500.0,
             "approval": "pending", "created_at": old}]})
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 0
        assert out["expired"] == 1
        assert broker.orders == []
        # stale rows leave the pending queue — marked expired (009 migration)
        assert db.rows["signals"][0]["approval"] == "expired"


class TestPrefetchOpenBookLegs:
    """Prod 2026-10-21: cards READY but no orders.

    The card converts the open CHFJPY leg (its rates map carries the USDJPY
    leg) while execute_signal's per-signal fetch_pnl_rates([candidate]) has
    no open-book legs โ€” heat/exposure read ยฅ1,594 as $1,594 and block.
    trade_once must prefetch ONE shared quote batch (spots + rates +
    snapshots, open-book legs included) and hand it down, instead of each
    signal firing its own 3 sequential network batches (which also trips
    the 50 s watchdog on slow feeds).
    """

    @pytest.fixture(autouse=True)
    def _counting_quotes(self, monkeypatch):
        calls = {"trusted": 0, "spot": 0, "snaps": 0}
        table = {"CHFJPY": 191.0, "EURCHF": 0.925, "AUDUSD": 0.70,
                 "USDJPY": 158.0}

        async def fake_trusted(assets, **_kw):
            calls["trusted"] += 1
            return ({a: table[a] for a in (assets or []) if a in table}, {})

        async def fake_spot(assets, **_kw):
            calls["spot"] += 1
            return ({a: table[a] for a in (assets or []) if a in table}, {})

        async def fake_snaps(assets, **_kw):
            calls["snaps"] += 1
            return {a: _neutral_thesis_snapshot(a) for a in (assets or [])}

        monkeypatch.setattr(execution.quotes, "fetch_trusted_spot",
                            fake_trusted)
        monkeypatch.setattr(execution.quotes, "fetch_spot_prices", fake_spot)
        monkeypatch.setattr(execution.quotes, "fetch_all_snapshots",
                            fake_snaps)
        # Task 6: gold orders require a trusted quote — stub the store so
        # the offline XAUUSD path reads like a fresh Biquote tick.
        monkeypatch.setattr(
            execution.quotes, "trusted_quote",
            lambda asset: quotes_mod.TrustedQuote(
                price=2400.0, bid=2399.85, ask=2400.15, spread=0.30,
                source="biquote", timestamp=0.0, age_seconds=0.0)
            if str(asset or "").upper() == "XAUUSD" else None)
        return calls

    def _db(self):
        now = datetime.now(timezone.utc).isoformat()
        # Plain FakeDatabase: its _client reads db.rows, so the settings row
        # below is what try_load_settings actually loads (db_with_client
        # replaces _client with an empty store โ€” settings would be defaults).
        return FakeDatabase(rows={
            "trading_settings": [{
                "id": 1, "capital": 500.0, "risk_per_trade_pct": 2.0,
                "kill_daily_loss_pct": 60.0, "order_mode": "auto",
                "max_currency_exposure_pct": 40.0,
                "allowed_assets": ["EURCHF", "AUDUSD"]}],
            "signals": [
                {"id": "s1", "asset": "EURCHF", "direction": "buy",
                 "confidence": 89.0, "entry": 0.9252, "stop_loss": 0.91695,
                 "take_profit": 0.93758, "approval": "pending",
                 "created_at": now},
                {"id": "s2", "asset": "AUDUSD", "direction": "sell",
                 "confidence": 78.0, "entry": 0.7029, "stop_loss": 0.7106,
                 "take_profit": 0.69135, "approval": "pending",
                 "created_at": now}],
            "paper_trades": [
                {"id": "p1", "asset": "CHFJPY", "status": "open",
                 "direction": "SELL", "volume": 0.01,
                 "entry_price": 191.672, "stop_loss": 193.26688}],
        })

    @pytest.mark.asyncio
    async def test_open_book_converts_and_quotes_batch_once(
            self, broker, notifier, _counting_quotes):
        db = self._db()
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 2, f"blocked/skipped: {out}"
        assert len(broker.orders) == 2
        # ONE shared batch per feed for the whole cycle, not per signal.
        assert _counting_quotes["trusted"] == 1
        assert _counting_quotes["spot"] == 1
        assert _counting_quotes["snaps"] == 1

    @pytest.mark.asyncio
    async def test_prefetch_branches_run_concurrently(
            self, broker, notifier, monkeypatch):
        """Three sequential 0.2 s batches would cost ~0.6 s; gathered they
        cost ~0.2 s. A slow feed must not serialize the cycle past the
        50 s watchdog one batch at a time."""
        import asyncio as _asyncio
        import time as _time

        async def _slow(assets, **_kw):
            await _asyncio.sleep(0.2)
            return ({"EURCHF": 0.9252}, {})

        async def _slow_snaps(assets, **_kw):
            await _asyncio.sleep(0.2)
            return {a: {"asset": a, "price": 0.9252} for a in (assets or [])}

        async def _slow_rates(assets):
            await _asyncio.sleep(0.2)
            return {"EURCHF": 0.9252}

        monkeypatch.setattr(execution.quotes, "fetch_trusted_spot",
                            _slow)
        monkeypatch.setattr(execution, "fetch_pnl_rates", _slow_rates)
        monkeypatch.setattr(execution.quotes, "fetch_all_snapshots",
                            _slow_snaps)
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{
                "id": 1, "capital": 500.0, "risk_per_trade_pct": 2.0,
                "kill_daily_loss_pct": 60.0, "order_mode": "auto",
                "max_currency_exposure_pct": 40.0,
                "allowed_assets": ["EURCHF", "AUDUSD"]}],
            "signals": [
                {"id": "s1", "asset": "EURCHF", "direction": "buy",
                 "confidence": 10.0, "entry": 0.9252, "stop_loss": 0.91695,
                 "take_profit": 0.93758, "approval": "pending",
                 "created_at": now}],
            "paper_trades": [],
        })
        t0 = _time.monotonic()
        out = await auto_trader.trade_once(db, broker, notifier)
        elapsed = _time.monotonic() - t0
        assert elapsed < 0.5, f"prefetch ran sequentially: {elapsed:.2f}s"
        assert out["picked"] == 1

    @pytest.mark.asyncio
    async def test_prefetch_one_branch_failure_does_not_poison_others(
            self, broker, notifier, monkeypatch):
        """Spots feed raises a BaseException the inner `except Exception`
        cannot catch: gather must still resolve with defaults for that
        branch and fire both signals on the surviving rates + snapshots."""
        import asyncio as _asyncio

        _spot_calls = {"n": 0}

        class _FeedBlowup(BaseException):
            """Bypasses `except Exception` on purpose: only gather's
            return_exceptions + isinstance normalization can contain it."""

        async def _boom_spots(assets, **_kw):
            # Fail ONLY the shared prefetch batch: per-signal fallback
            # keeps working, proving the cycle survives a dead branch.
            _spot_calls["n"] += 1
            if _spot_calls["n"] == 1:
                raise _FeedBlowup("simulated feed crash")
            return {}, {}

        async def _ok_snaps(assets, **_kw):
            return {a: _neutral_thesis_snapshot(a) for a in (assets or [])}

        async def _ok_rates(assets):
            return {"USDJPY": 158.0, "EURCHF": 0.925, "AUDUSD": 0.70}

        monkeypatch.setattr(execution.quotes, "fetch_trusted_spot",
                            _boom_spots)
        monkeypatch.setattr(execution, "fetch_pnl_rates", _ok_rates)
        monkeypatch.setattr(execution.quotes, "fetch_all_snapshots",
                            _ok_snaps)
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{
                "id": 1, "capital": 500.0, "risk_per_trade_pct": 2.0,
                "kill_daily_loss_pct": 60.0, "order_mode": "auto",
                "max_currency_exposure_pct": 40.0,
                "allowed_assets": ["EURCHF", "AUDUSD"]}],
            "signals": [
                {"id": "s1", "asset": "EURCHF", "direction": "buy",
                 "confidence": 89.0, "entry": 0.9252, "stop_loss": 0.91695,
                 "take_profit": 0.93758, "approval": "pending",
                 "created_at": now},
                {"id": "s2", "asset": "AUDUSD", "direction": "sell",
                 "confidence": 78.0, "entry": 0.7029, "stop_loss": 0.7106,
                 "take_profit": 0.69135, "approval": "pending",
                 "created_at": now}],
            "paper_trades": [
                {"id": "p1", "asset": "CHFJPY", "status": "open",
                 "direction": "SELL", "volume": 0.01,
                 "entry_price": 191.672, "stop_loss": 193.26688}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["fired"] == 2, f"dead spot feed killed the cycle: {out}"
        assert len(broker.orders) == 2

    @pytest.mark.asyncio
    async def test_second_signal_sees_first_fire_in_shared_counts(
            self, broker, notifier, monkeypatch):
        """Task 2: max_open_positions=1 — the first pending fires, the
        second must block on max-open (not fire). Both gates must judge
        off the SAME one-per-cycle SharedCycleState (no per-signal
        analytic re-reads), and the first fire must be accounted in it."""
        seen: list = []
        _orig_gate = execution._gate_blocked

        def _spy(db, s, *a, **k):
            seen.append(k.get("shared"))
            return _orig_gate(db, s, *a, **k)

        monkeypatch.setattr(execution, "_gate_blocked", _spy)
        now = datetime.now(timezone.utc).isoformat()
        db = FakeDatabase(rows={
            "trading_settings": [{"id": 1, "max_open_positions": 2,
                                  "max_trades_daily": 1}],
            "signals": [
                {"id": "s1", "asset": "XAUUSD", "direction": "buy",
                 "confidence": 90.0, "entry": 2400.0, "stop_loss": 2350.0,
                 "take_profit": 2500.0, "approval": "pending",
                 "created_at": now},
                {"id": "s2", "asset": "EURUSD", "direction": "buy",
                 "confidence": 90.0, "entry": 1.1, "stop_loss": 1.09,
                 "take_profit": 1.12, "approval": "pending",
                 "created_at": now}],
        })
        out = await auto_trader.trade_once(db, broker, notifier)
        assert out["picked"] == 2, out
        assert out["fired"] == 1, out
        assert out["blocked"] == 1, out
        assert len(broker.orders) == 1
        # One shared build for the whole cycle: every gate judged off the
        # same object (not per-signal rebuilds, not legacy None reads).
        assert len(seen) == 2, seen
        assert all(x is not None for x in seen), seen
        assert seen[0] is seen[1], "each signal rebuilt the shared state"
        # The first fire was accounted intra-cycle: the shared book now
        # carries the synthetic open row for the fired order.
        assert any(str(r.get("asset") or "").upper() == "XAUUSD"
                   for r in seen[0].open_rows), seen[0].open_rows


# ---------------------------------------------------------------------------
# 3. Position guard (SL/TP enforcement)
# ---------------------------------------------------------------------------
def make_pos(direction="BUY", entry=100.0, sl=95.0, tp=110.0, price=100.0,
             asset="XAUUSD"):
    return SimpleNamespace(
        ticket="PAPER-000001", user_id="demo", asset=asset,
        direction=direction, volume=1.0, entry_price=entry,
        stop_loss=sl, take_profit=tp, current_price=price)


@pytest.fixture(autouse=True)
def _fake_live_marks(monkeypatch):
    """Pin the live spot feed so guard tests never touch the network.

    The guard now prefers live marks (that's the TP-not-closing fix); tests
    inject exactly the price the scenario needs via this registry.

    Snapshots are stubbed to {} for the same reason: Smart Exit reads them,
    and a live snapshot makes the suite depend on what XAUUSD is doing on
    the day it runs (prod 2026-11: bearish gold fired `reversal` and closed
    positions these tests assert stay open). {} is the guard's own
    documented blind-HOLD path — SL/TP/time-stop still fire on marks.
    """
    registry: dict[str, float] = {}

    async def fake_fetch(assets):
        return ({a: registry[a] for a in assets if a in registry}, {})

    async def fake_no_snaps(assets, **_kw):
        return {}

    monkeypatch.setattr(position_guard.quotes, "fetch_spot_prices", fake_fetch)
    monkeypatch.setattr(position_guard.quotes, "fetch_all_snapshots",
                        fake_no_snaps)
    return registry


@pytest.fixture(autouse=True)
def _no_live_spread(monkeypatch):
    """Pin the live-spread leg offline for this module.

    Exit-cost / fill assertions here are written against the override /
    builtin spreads, and ``effective_spread`` now reads the global trusted
    quote store first — without this pin a quote stored by another test
    module would leak its spread into this module's PnL math. Task 6 covers
    the live-first precedence in its own dedicated test (which re-patches
    this leg explicitly)."""
    monkeypatch.setattr(execution.quotes, "live_spread", lambda asset: None)


class GuardBroker(FakeBroker):
    """Fake broker carrying open positions with injected prices."""

    def __init__(self, positions):
        super().__init__()
        self._positions = {p.ticket: p for p in positions}  # the book
        self._pos = self._positions  # same dict (alias)
        self._seq = 0
        self.closed: list[str] = []

    async def all_positions(self):
        return list(self._pos.values())

    async def mark_price(self, ticket):
        return self._pos[ticket].current_price

    async def close_position(self, ticket):
        self.closed.append(ticket)
        return SimpleNamespace(ok=True, broker_order_id=ticket, message="closed")


class TestPositionGuard:
    @pytest.mark.asyncio
    async def test_stop_loss_closes_buy(self, notifier, _fake_live_marks):
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "pt1", "ticket": "PAPER-000001", "asset": "XAUUSD",
             "direction": "BUY", "volume": 1.0, "entry_price": 100.0,
             "status": "open", "source": "auto"}]})
        broker = GuardBroker([make_pos(direction="BUY", price=94.0)])
        _fake_live_marks["XAUUSD"] = 94.0  # below SL 95 → SL hit
        out = await position_guard.guard_once(db, broker, notifier)
        assert out["closed"] == 1
        assert broker.closed == ["PAPER-000001"]
        row = db.rows["paper_trades"][0]
        assert row["status"] == "closed" and row["close_reason"] == "sl"
        # -600 gross (1 lot XAUUSD = 100 oz × 6.00) − 22.00 exit-side cost
        # (0.5 × 0.30 spread × 1 lot × 100 oz = 15 + 3.5 × 2 commission)
        assert row["pnl"] == pytest.approx(-622.0, abs=0.01)
        assert notifier.sent and notifier.sent[0][0] == "stop_loss"
        # never-moved stop → the log keeps the plain loss wording
        closed = [r for _, r in db.inserted
                  if r.get("event") == "closed"][0]
        assert closed["reason"].startswith("ตัดขาดทุน (SL) ที่")

    @pytest.mark.asyncio
    async def test_take_profit_closes_sell(self, notifier, _fake_live_marks):
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "pt1", "ticket": "PAPER-000001", "asset": "XAUUSD",
             "direction": "SELL", "volume": 1.0, "entry_price": 100.0,
             "status": "open", "source": "auto"}]})
        broker = GuardBroker([make_pos(direction="SELL", entry=100.0,
                                       sl=105.0, tp=90.0, price=89.0)])
        _fake_live_marks["XAUUSD"] = 89.0  # below TP 90 on a SELL → TP hit
        out = await position_guard.guard_once(db, broker, notifier)
        assert out["closed"] == 1
        row = db.rows["paper_trades"][0]
        assert row["close_reason"] == "tp"
        # 1100 gross − 22.00 round-trip exit cost (see test_stop_loss_closes_buy)
        assert row["pnl"] == pytest.approx(1078.0, abs=0.01)
        assert notifier.sent[0][0] == "trade_closed"

    @pytest.mark.asyncio
    async def test_price_between_sl_tp_leaves_position_open(self, notifier, _fake_live_marks):
        db = FakeDatabase()
        broker = GuardBroker([make_pos(price=100.0)])
        _fake_live_marks["XAUUSD"] = 100.0  # between SL 95 and TP 110
        out = await position_guard.guard_once(db, broker, notifier)
        assert out["closed"] == 0
        assert broker.closed == []

    @pytest.mark.asyncio
    async def test_no_sl_tp_never_closes(self, notifier, _fake_live_marks):
        db = FakeDatabase()
        broker = GuardBroker([make_pos(sl=None, tp=None, price=50.0)])
        _fake_live_marks["XAUUSD"] = 50.0
        out = await position_guard.guard_once(db, broker, notifier)
        assert out["closed"] == 0

    @pytest.mark.asyncio
    async def test_trailed_stop_that_books_a_win_is_labelled_a_win(
            self, notifier, _fake_live_marks):
        """Prod GBPCHF booked +10.5 through reason "sl" while the log said
        ตัดขาดทุน (SL) — the row contradicting its own PnL. The label must
        follow the journal's sl_move_reason."""
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "pt1", "ticket": "PAPER-000001", "asset": "XAUUSD",
             "direction": "BUY", "volume": 0.01, "entry_price": 100.0,
             "stop_loss": 101.0, "initial_stop_loss": 95.0,
             "sl_moved_at": "2026-09-11T00:00:00+00:00",
             "sl_move_reason": "trailing", "status": "open", "source": "auto"}]})
        # stop trailed ABOVE entry; price trades back down into it
        broker = GuardBroker([make_pos(direction="BUY", entry=100.0,
                                       sl=101.0, tp=120.0, price=100.5)])
        _fake_live_marks["XAUUSD"] = 100.5
        out = await position_guard.guard_once(db, broker, notifier)
        assert out["closed"] == 1
        row = db.rows["paper_trades"][0]
        assert row["close_reason"] == "sl"      # badge stays SL
        assert row["pnl"] > 0                   # …but the trade WON
        closed = [r for _, r in db.inserted if r.get("event") == "closed"][0]
        assert closed["reason"].startswith("ปิดทำกำไรที่จุดกันทุน (trailing SL) ที่")

    @pytest.mark.asyncio
    async def test_breakeven_stop_out_is_not_called_a_loss(
            self, notifier, _fake_live_marks):
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "pt1", "ticket": "PAPER-000001", "asset": "XAUUSD",
             "direction": "BUY", "volume": 0.01, "entry_price": 100.0,
             "stop_loss": 100.0, "initial_stop_loss": 95.0,
             "sl_moved_at": "2026-09-11T00:00:00+00:00",
             "sl_move_reason": "breakeven", "status": "open", "source": "auto"}]})
        broker = GuardBroker([make_pos(direction="BUY", entry=100.0,
                                       sl=100.0, tp=120.0, price=99.9)])
        _fake_live_marks["XAUUSD"] = 99.9
        out = await position_guard.guard_once(db, broker, notifier)
        assert out["closed"] == 1
        closed = [r for _, r in db.inserted if r.get("event") == "closed"][0]
        assert closed["reason"].startswith("ปิดเสมอตัวที่จุดกันทุน (breakeven) ที่")

    @pytest.mark.asyncio
    async def test_sl_move_kind_falls_back_to_initial_stop_loss(self):
        """Rows written before sl_move_reason existed still label correctly."""
        row = {"id": "pt1", "ticket": "PAPER-000001", "asset": "XAUUSD",
               "direction": "BUY", "volume": 0.01, "entry_price": 100.0,
               "stop_loss": 101.0, "initial_stop_loss": 95.0,
               "status": "open", "source": "auto"}
        db = FakeDatabase(rows={"paper_trades": [dict(row)]})
        pos = make_pos(direction="BUY", entry=100.0, sl=101.0)
        assert position_guard._sl_move_kind(pos, db) == "trailing"
        # never moved → empty string (caller falls back to plain SL wording)
        db2 = FakeDatabase(rows={"paper_trades": [
            {**row, "stop_loss": 95.0, "initial_stop_loss": 95.0}]})
        assert position_guard._sl_move_kind(make_pos(sl=95.0), db2) == ""
        # no row / no db / no ticket must never raise
        assert position_guard._sl_move_kind(pos, FakeDatabase()) == ""
        assert position_guard._sl_move_kind(pos, None) == ""
        assert position_guard._sl_move_kind(
            SimpleNamespace(ticket="", stop_loss=1.0), db) == ""

    @pytest.mark.asyncio
    async def test_stale_mark_but_live_tp_breach_closes(self, notifier, _fake_live_marks):
        """Regression: GBPUSD TP was breached live but the paper book never
        ticks, so mark_price() returned the entry forever and the position
        sat open. The guard must prefer the live mark over the stale one."""
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "pt1", "ticket": "PAPER-000001", "asset": "GBPUSD",
             "direction": "BUY", "volume": 0.01, "entry_price": 1.26797,
             "status": "open", "source": "auto"}]})
        # current_price pinned at entry (1.26797) — below TP 1.31286
        broker = GuardBroker([make_pos(asset="GBPUSD", entry=1.26797, sl=1.24553,
                                       tp=1.31286, price=1.26797)])
        _fake_live_marks["GBPUSD"] = 1.3536  # live price past TP
        out = await position_guard.guard_once(db, broker, notifier)
        assert out["closed"] == 1
        row = db.rows["paper_trades"][0]
        assert row["close_reason"] == "tp"

    @pytest.mark.asyncio
    async def test_rehydrate_restores_guard_enforcement_after_restart(self, notifier,
                                                                     _fake_live_marks):
        """Regression: the PaperBroker book is in-memory, so a Render restart
        wiped it — the DB still said "open" (visible on the monitor) but
        guard_once saw an empty book and stopped enforcing SL/TP forever.
        rehydrate_book() must rebuild the book from DB rows on startup."""
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "pt1", "ticket": "PAPER-000001", "user_id": "demo",
             "asset": "GBPUSD", "direction": "BUY", "volume": 0.01,
             "entry_price": 1.26797, "stop_loss": 1.24553,
             "take_profit": 1.31286, "status": "open", "source": "auto"}]})
        broker = GuardBroker([])  # post-restart: book wiped
        restored = await position_guard.rehydrate_book(db, broker)
        assert restored == 1
        _fake_live_marks["GBPUSD"] = 1.3536  # live price past TP
        out = await position_guard.guard_once(db, broker, notifier)
        assert out["closed"] == 1
        assert broker.closed == ["PAPER-000001"]
        row = db.rows["paper_trades"][0]
        assert row["close_reason"] == "tp"

    @pytest.mark.asyncio
    async def test_rehydrate_skips_tickets_already_in_book(self, notifier):
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "pt1", "ticket": "PAPER-000001", "user_id": "demo",
             "asset": "GBPUSD", "direction": "BUY", "volume": 0.01,
             "entry_price": 1.26797, "status": "open", "source": "auto"}]})
        existing = SimpleNamespace(ticket="PAPER-000001")
        broker = GuardBroker([])
        broker._pos = {}
        broker._positions = {"PAPER-000001": existing}  # already live in book
        restored = await position_guard.rehydrate_book(db, broker)
        assert restored == 0
        assert broker._positions["PAPER-000001"] is existing

    @pytest.mark.asyncio
    async def test_rehydrate_tolerates_bad_rows(self, notifier):
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "bad", "ticket": "", "status": "open"},      # no ticket
            {"id": "pt2", "ticket": "PAPER-000002", "user_id": "demo",
             "asset": "XAUUSD", "direction": "BUY", "volume": "not-a-number",
             "entry_price": None, "status": "open"},            # bad numeric
        ]})
        broker = GuardBroker([])
        restored = await position_guard.rehydrate_book(db, broker)
        assert restored <= 1  # only the valid row (or none on parse error)

    @pytest.mark.asyncio
    async def test_rehydrate_reissues_duplicate_tickets(self, notifier, _fake_live_marks):
        """Regression (prod 2026-09-03): the broker's order sequence restarts
        at 1 on every deploy, so a NEW trade re-issued a ticket identical to a
        pre-restart row still open in the DB (old GBPUSD PAPER-000001 vs new
        AUDUSD PAPER-000001) — marks and closes then hit the wrong row.
        rehydrate must re-ticket the second row and advance _seq."""
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "row-aud", "ticket": "PAPER-000001", "user_id": "demo",
             "asset": "AUDUSD", "direction": "BUY", "volume": 0.01,
             "entry_price": 0.71933, "stop_loss": 0.71566,
             "take_profit": 0.72667, "status": "open", "source": "auto"},
            {"id": "row-gbp", "ticket": "PAPER-000001", "user_id": "demo",
             "asset": "GBPUSD", "direction": "BUY", "volume": 0.01,
             "entry_price": 1.26797, "stop_loss": 1.24553,
             "take_profit": 1.31286, "status": "open", "source": "auto"},
        ]})
        broker = GuardBroker([])
        restored = await position_guard.rehydrate_book(db, broker)
        assert restored == 2
        # GBPUSD row got a fresh unique ticket in both book and DB
        gbp_row = next(r for r in db.rows["paper_trades"] if r["id"] == "row-gbp")
        assert gbp_row["ticket"] == "PAPER-000002"
        assert "PAPER-000002" in broker._positions
        assert broker._positions["PAPER-000002"].asset == "GBPUSD"
        # order sequence moved past restored tickets → no future collisions
        assert broker._seq == 2

        # and the re-issued position is enforced: live price past TP → closes,
        # and close_trade_rows updates the re-issued GBPUSD row only
        _fake_live_marks["GBPUSD"] = 1.3536
        _fake_live_marks["AUDUSD"] = 0.72  # between SL and TP → stays open
        out = await position_guard.guard_once(db, broker, notifier)
        assert out["closed"] == 1
        assert broker.closed == ["PAPER-000002"]
        assert gbp_row["status"] == "closed" and gbp_row["close_reason"] == "tp"
        aud_row = next(r for r in db.rows["paper_trades"] if r["id"] == "row-aud")
        assert aud_row["status"] == "open"


# ---------------------------------------------------------------------------
# 4. Pause state round-trip (shared by API + LINE)
# ---------------------------------------------------------------------------
class TestPauseState:
    def test_set_then_get(self):
        db = db_with_client()
        execution.set_pause(db, True, "line /pause")
        st = execution.get_pause(db)
        assert st.paused is True and st.reason == "line /pause"
        execution.set_pause(db, False, "")
        assert execution.get_pause(db).paused is False

    def test_missing_table_means_not_paused(self):
        assert execution.get_pause(FakeDatabase()).paused is False
        assert execution.get_pause(None).paused is False


# ---------------------------------------------------------------------------
# Task 6: gold execution parity — disabled / untrusted / ATR / ADX / spread
# ---------------------------------------------------------------------------
def _trusted_gold(spread: float = 0.30,
                  price: float = 3518.0585) -> quotes_mod.TrustedQuote:
    return quotes_mod.TrustedQuote(
        price=price, bid=price - spread / 2.0, ask=price + spread / 2.0,
        spread=spread, source="biquote", timestamp=0.0, age_seconds=0.0)


def _gold_row(direction: str, **over) -> dict:
    base = {
        "id": "sig-gold", "asset": "XAUUSD", "direction": direction,
        "entry": 3518.0585, "stop_loss": 3500.0, "take_profit": 3560.0,
        "confidence": 90.0,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "baseline_supertrend_dir": 1 if direction == "BUY" else -1,
        "baseline_macd_hist": 0.1 if direction == "BUY" else -0.1,
    }
    base.update(over)
    return base


def _gold_snap(direction: str, **over) -> dict:
    buy = direction == "BUY"
    base = {
        "asset": "XAUUSD", "price": 3518.0585,
        "ema_fast": 3520.0 if buy else 3510.0,
        "ema_slow": 3510.0 if buy else 3520.0,
        "adx": 30.0,
        "supertrend_dir": 1 if buy else -1,
        "rsi": 55.0,
        "macd_hist": 0.1 if buy else -0.1,
        "price_change_pct_20": 1.0,
        "atr_pct": 1.0,
        "volatility_index": 8.0,
        "news_sentiment": 0.0,
        "high_impact_event": False,
        "breakout_state": 2 if buy else 0,
        "breakout_level": 3500.0 if buy else 0.0,
    }
    base.update(over)
    return base


class TestGoldExecutionGates:
    @pytest.fixture(autouse=True)
    def _no_network_gold(self, monkeypatch):
        async def fake_spot(assets, **_kw):
            return {}, {}
        monkeypatch.setattr(execution.quotes, "fetch_spot_prices", fake_spot)
        async def fake_snaps(assets, **_kw):
            return {a: _neutral_thesis_snapshot(a) for a in (assets or [])}
        monkeypatch.setattr(execution.quotes, "fetch_all_snapshots", fake_snaps)
        monkeypatch.setattr(execution.quotes, "trusted_quote",
                            lambda asset: _trusted_gold())

    @pytest.mark.asyncio
    async def test_execute_signal_blocks_disabled_or_untrusted_gold(
            self, notifier, monkeypatch):
        # threshold=0 blocks even with a trusted quote present.
        broker = FakeBroker()
        report = await execution.execute_signal(
            FakeDatabase(), broker, notifier, clean_settings(gold_max_atr_pct=0),
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=3518.0585, stop_loss=3500.0, take_profit=3560.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-g0",
            source="auto")
        assert not report.allowed
        assert any("gold_trading_disabled" in r for r in report.rejects)
        assert broker.orders == []
        # missing trusted_quote blocks even with a normal threshold.
        monkeypatch.setattr(execution.quotes, "trusted_quote",
                            lambda asset: None)
        broker2 = FakeBroker()
        report2 = await execution.execute_signal(
            FakeDatabase(), broker2, notifier, clean_settings(),
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=3518.0585, stop_loss=3500.0, take_profit=3560.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-g0b",
            source="auto")
        assert not report2.allowed
        assert any("gold_quote_unavailable" in r for r in report2.rejects)
        assert broker2.orders == []

    @pytest.mark.asyncio
    async def test_execute_signal_maps_gold_atr_breach(self, notifier):
        broker = FakeBroker()
        report = await execution.execute_signal(
            FakeDatabase(), broker, notifier, clean_settings(),
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=3518.0585, stop_loss=3500.0, take_profit=3560.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-gatr",
            source="auto", signal_row=_gold_row("BUY"),
            snapshot=_gold_snap("BUY", atr_pct=3.6),
            live_price=3518.0585)
        assert not report.allowed
        assert any("gold_atr_exceeded" in r for r in report.rejects)
        assert broker.orders == []

    @pytest.mark.asyncio
    async def test_execute_signal_blocks_gold_sell_weak_adx(self, notifier):
        broker = FakeBroker()
        report = await execution.execute_signal(
            FakeDatabase(), broker, notifier, clean_settings(),
            user_id="demo", asset="XAUUSD", direction="SELL",
            entry=3518.0585, stop_loss=3535.0, take_profit=3490.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-gadx",
            source="auto", signal_row=_gold_row("SELL"),
            snapshot=_gold_snap("SELL", adx=24.0),
            live_price=3518.0585)
        assert not report.allowed
        assert any("gold_trend_strength_lost" in r
                   for r in report.rejects + [report.thesis_error or ""])
        assert broker.orders == []

    @pytest.mark.asyncio
    async def test_execute_and_preview_block_gold_degraded_ohlc_despite_trusted_tick(
            self, notifier):
        """C1: a present trusted tick never proves the OHLC the thesis
        snapshot was built from. Biquote/TD down → fetch_all_snapshots
        returns a yahoo_degraded / short-history snapshot (trusted False,
        ema_slow None): execute_signal AND preview_order_blocked must both
        block with the Task 2 gold code and place zero broker orders."""
        from app.integrations import quotes as _q
        # Reset gold caches so full-suite order (Task 9 bleed) cannot leak a
        # trusted quote/snapshot into this offline test.
        _q._quote_cache.clear()
        _q._trusted_quotes.clear()
        _q._gold_price_source.clear()
        degraded = _gold_snap(
            "BUY", trusted=False, ohlc_source="yahoo_degraded",
            feed_source="yahoo_degraded", ema_slow=None, atr_pct=None,
            bar_count=50)
        broker = FakeBroker()
        report = await execution.execute_signal(
            FakeDatabase(), broker, notifier, clean_settings(),
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=3518.0585, stop_loss=3500.0, take_profit=3560.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-gdeg",
            source="auto", signal_row=_gold_row("BUY"),
            snapshot=degraded, live_price=3518.0585)
        assert not report.allowed, report.rejects
        assert any("gold_feed_degraded" in r
                   for r in report.rejects + [report.thesis_error or ""])
        assert broker.orders == []
        preview = execution.preview_order_blocked(
            FakeDatabase(), clean_settings(), asset="XAUUSD",
            direction="BUY", entry=3518.0585, stop_loss=3500.0,
            take_profit=3560.0, confidence=90.0,
            signal_row=_gold_row("BUY"), snapshot=dict(degraded))
        assert "gold_feed_degraded" in preview

    @pytest.mark.asyncio
    async def test_execute_and_preview_block_gold_short_history_despite_trusted_tick(
            self, notifier):
        """C1 mirror: a snapshot with unverifiable (None) gold indicators /
        sub-200-bar history blocks both paths as gold_insufficient_history —
        the _num(None)->0 skip must never read as VALID."""
        from app.integrations import quotes as _q
        _q._quote_cache.clear()
        _q._trusted_quotes.clear()
        _q._gold_price_source.clear()
        short = _gold_snap("SELL", ema_slow=None, atr_pct=None,
                           bar_count=50)
        short.pop("trusted", None)  # no provenance key: Nones must still fail closed
        broker = FakeBroker()
        report = await execution.execute_signal(
            FakeDatabase(), broker, notifier, clean_settings(),
            user_id="demo", asset="XAUUSD", direction="SELL",
            entry=3518.0585, stop_loss=3535.0, take_profit=3490.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-gshort",
            source="auto", signal_row=_gold_row("SELL"),
            snapshot=short, live_price=3518.0585)
        assert not report.allowed, report.rejects
        assert any("gold_insufficient_history" in r
                   for r in report.rejects + [report.thesis_error or ""])
        assert broker.orders == []
        preview = execution.preview_order_blocked(
            FakeDatabase(), clean_settings(), asset="XAUUSD",
            direction="SELL", entry=3518.0585, stop_loss=3535.0,
            take_profit=3490.0, confidence=90.0,
            signal_row=_gold_row("SELL"), snapshot=dict(short))
        assert "gold_insufficient_history" in preview

    @pytest.mark.asyncio
    async def test_gold_fill_uses_live_biquote_spread(self, notifier,
                                                      monkeypatch):
        # live spread 0.155, BUY mid 3518.0585 -> fill 3518.136; SELL -> 3517.981.
        monkeypatch.setattr(execution.quotes, "live_spread",
                            lambda asset: 0.155
                            if str(asset or "").upper() == "XAUUSD" else None)
        s = clean_settings(spread_overrides={"XAUUSD": 0.50})
        broker = FakeBroker()
        report = await execution.execute_signal(
            FakeDatabase(), broker, notifier, s,
            user_id="demo", asset="XAUUSD", direction="BUY",
            entry=3518.0585, stop_loss=3500.0, take_profit=3560.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-gbuy",
            source="auto", live_price=3518.0585)
        assert report.allowed, report.rejects
        assert broker.orders[0].entry_price == pytest.approx(3518.136,
                                                             abs=1e-9)
        broker2 = FakeBroker()
        report2 = await execution.execute_signal(
            FakeDatabase(), broker2, notifier, s,
            user_id="demo", asset="XAUUSD", direction="SELL",
            entry=3518.0585, stop_loss=3535.0, take_profit=3490.0,
            confidence=90.0, opportunity=90.0, signal_id="sig-gsell",
            source="auto", live_price=3518.0585)
        assert report2.allowed, report2.rejects
        assert broker2.orders[0].entry_price == pytest.approx(3517.981,
                                                              abs=1e-9)
