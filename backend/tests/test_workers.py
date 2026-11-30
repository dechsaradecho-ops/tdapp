"""Worker tests with a FakeDatabase — catches the 'silent insert failure' class.

The production bug this suite guards against: Database.insert() swallows all
errors (logs only), so a wrong env/RLS/schema failure makes workers look
healthy while writing NOTHING. These tests use a recording fake and assert
rows would actually be persisted.

Run from backend/: C:/Python314/python.exe -m pytest tests/test_workers.py -v
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

from types import SimpleNamespace

import pytest

from app.models.schemas import AppSettings
from app.workers import (calendar_sync, daily_digest, market_scanner,
                         news_analysis, position_guard, portfolio_monitor)


# ---------------------------------------------------------------------------
# FakeDatabase — records inserts, selectable rows
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Settings KV stub — lets try_load_settings (strict loader) work against the
# fake: no trading_settings row = legitimate first-run (defaults), while a
# broken _client = read failure (None). Mirrors FakeKVClient in
# test_auto_trader.py but reads the list-backed db.rows.
# ---------------------------------------------------------------------------
class _FakeSettingsQuery:
    def __init__(self, rows: list[dict]):
        self._rows = rows

    def select(self, *_a):
        return self

    def eq(self, col, val):
        self._rows = [r for r in self._rows if r.get(col) == val]
        return self

    def limit(self, _n):
        return self

    def execute(self):
        from types import SimpleNamespace
        return SimpleNamespace(data=list(self._rows))


class _FakeKVClient:
    def __init__(self, db):
        self._db = db

    def table(self, name: str):
        return _FakeSettingsQuery(list(self._db.rows.get(name, [])))


class FakeDatabase:
    """In-memory stand-in with the same insert/select/update surface."""

    def __init__(self, rows: dict[str, list[dict]] | None = None,
                 fail_tables: set[str] | None = None):
        self.rows = rows or {}
        self.fail_tables = fail_tables or set()
        self.inserted: list[tuple[str, dict]] = []
        self._client = _FakeKVClient(self)  # strict settings loader reads this

    def insert(self, table: str, row: dict | list[dict]) -> dict | list | None:
        if table in self.fail_tables:
            return None  # mimics Database.insert swallowing the error
        if isinstance(row, list):
            # Bulk path mirrors Database.insert(list): one call, one list
            # back, each row stored with its own id.
            stored: list[dict] = []
            for single in row:
                self.inserted.append((table, dict(single)))
                rec = {**single, "id": f"fake-{len(self.inserted)}"}
                self.rows.setdefault(table, []).insert(0, rec)
                stored.append(rec)
            return stored
        self.inserted.append((table, dict(row)))
        self.rows.setdefault(table, []).insert(0, {**row, "id": f"fake-{len(self.inserted)}"})
        return row

    def select(self, table: str, filters: dict | None = None,
               order: str = "created_at", desc: bool = True, limit: int = 50,
               offset: int = 0, columns: str = "*") -> list[dict]:
        rows = list(self.rows.get(table, []))
        for col, val in (filters or {}).items():
            rows = [r for r in rows if r.get(col) == val]
        # offset-aware like the real Database.select (server paging relies
        # on it; returning rows[:limit] would repeat page 1 forever)
        return rows[offset:offset + limit]

    def count(self, table: str, filters: dict | None = None,
              created_after: str | None = None,
              like: dict | None = None,
              not_like: dict | None = None) -> int | None:
        """Same contract as Database.count — in-memory exact count.

        Supports the samecreated_after/like/not_like surface the server
        paging path exercises: ISO-prefix created_at comparison (all test
        rows use UTC ISO strings) + SQL LIKE `*sub*` substring semantics.
        """
        import re
        rows = list(self.rows.get(table, []))
        for col, val in (filters or {}).items():
            rows = [r for r in rows if r.get(col) == val]
        if created_after:
            rows = [r for r in rows
                    if str(r.get("created_at") or "") >= created_after]
        for col, pat in (like or {}).items():
            sub = str(pat).replace("*", "")
            rows = [r for r in rows if sub in str(r.get(col) or "")]
        for col, pat in (not_like or {}).items():
            sub = str(pat).replace("*", "")
            rows = [r for r in rows if sub not in str(r.get(col) or "")]
        return len(rows)

    def select_paged(self, table: str, filters: dict | None = None,
                     order: str = "created_at", desc: bool = True,
                     page_size: int = 1000, max_rows: int = 20000) -> list[dict]:
        """Same contract as Database.select_paged — in-memory: return all."""
        rows = list(self.rows.get(table, []))
        for col, val in (filters or {}).items():
            rows = [r for r in rows if r.get(col) == val]
        return rows

    def select_ex(self, *args, **kwargs) -> list[dict]:
        """Same contract as Database.select_ex — errors propagate instead of
        being swallowed. In-memory: identical to select (never raises)."""
        return self.select(*args, **kwargs)

    def update(self, table: str, row_id: str, changes: dict) -> bool:
        for r in self.rows.get(table, []):
            if r.get("id") == row_id:
                r.update(changes)
                return True
        return False

    def update_if(self, table: str, row_id: str, changes: dict,
                  expected: dict) -> bool:
        for row in self.rows.get(table, []):
            if row.get("id") != row_id:
                continue
            if any(row.get(column) != value for column, value in expected.items()):
                return False
            row.update(changes)
            return True
        return False

    def insert_raw(self, table: str, row: dict) -> tuple[dict | None, str | None]:
        """Same contract as Database.insert_raw (raw error, no swallow).

        Returns the row **as PostgREST does** (with the generated `id`), not the
        dict we passed in — probe helpers (limit_expand.probe_audit) delete the
        probe row by that id, so returning the input would hide a real bug.
        """
        if table in self.fail_tables:
            return None, "fake: new row violates row-level security policy"
        self.insert(table, row)
        return dict(self.rows[table][0]), None

    def delete(self, table: str, filters: dict) -> bool:
        rows = self.rows.get(table, [])
        kept = [r for r in rows
                if not all(r.get(c) == v for c, v in filters.items())]
        self.rows[table] = kept
        return len(kept) < len(rows)

    @property
    def available(self) -> bool:
        return True

    init_error: str | None = None


# ---------------------------------------------------------------------------
# Market scanner
# ---------------------------------------------------------------------------
def strong_snapshot(asset: str, news_sentiment: float = 0.0):
    from app.engine.strategy_engine import IndicatorSnapshot
    # breakout context (strategy D): strong setups carry an active breakout
    # above the broken 99.0 level so the gold gate lets them through.
    # Task 5 provenance: trusted biquote-like OHLC with 300 closed bars so
    # the gold entry policy (trust + 200-bar minimum) lets them through.
    return IndicatorSnapshot(
        asset=asset, price=100.0, ema_fast=105.0, ema_slow=95.0,
        adx=40.0, supertrend_dir=1, rsi=62.0, macd_hist=2.0,
        atr_pct=0.8, volatility_index=12.0, news_sentiment=news_sentiment,
        high_impact_event=False, source="live",
        breakout_state=2.0, breakout_level=99.0,
        trusted=True, ohlc_source="biquote", feed_source="biquote",
        price_source="biquote", bar_count=300)


def choppy_snapshot(asset: str, news_sentiment: float = 0.0):
    from app.engine.strategy_engine import IndicatorSnapshot
    return IndicatorSnapshot(
        asset=asset, price=100.0, ema_fast=100.4, ema_slow=99.6,
        adx=12.0, supertrend_dir=0, rsi=50.0, macd_hist=0.1,
        atr_pct=0.5, volatility_index=8.0, news_sentiment=news_sentiment,
        high_impact_event=False, source="live",
        breakout_state=2.0, breakout_level=99.0,
        trusted=True, ohlc_source="biquote", feed_source="biquote",
        price_source="biquote", bar_count=300)


class TestMarketScanner:
    @pytest.fixture(autouse=True)
    def _no_network_spot(self, monkeypatch):
        """The emit block re-anchors entries at the live spot price — patch
        the feed so tests stay offline and deterministic.

        The scanner re-anchors through ``fetch_trusted_spot`` (a daily rate
        must never become a stored entry/SL/TP), so the fake patches THAT —
        patching ``fetch_spot_prices`` would leave the real trusted filter
        (daily rejection + XAUUSD trusted_quote drop) in the path and the
        re-anchor would never fire."""
        async def fake_trusted(assets, **_kw):
            return {a: 101.0 for a in assets}, {}
        monkeypatch.setattr(market_scanner.quotes, "fetch_trusted_spot",
                            fake_trusted)

    @pytest.fixture(autouse=True)
    def _market_open(self, monkeypatch):
        """Tests run on any weekday — force the market OPEN so the weekend
        close guard doesn't suppress the emit block (the closed-market
        behaviour has its own dedicated tests below)."""
        monkeypatch.setattr(market_scanner, "_market_closed",
                            lambda now=None: False)

    @pytest.mark.asyncio
    async def test_scan_persists_market_analysis_for_all_assets(self, monkeypatch):
        """The legacy 5 pairs must ALWAYS have analysis rows — the full
        universe (superset) is asserted by test_scan_analyses_full_supported_universe."""
        db = FakeDatabase()
        await market_scanner.scan_once(db)
        assets = {row["asset"] for table, row in db.inserted
                  if table == "market_analysis"}
        assert set(market_scanner.SCAN_ASSETS) <= assets

    @pytest.mark.asyncio
    async def test_scan_analyses_full_supported_universe(self, monkeypatch):
        """User request (2026-09-07): Confidence % for ALL priceable symbols —
        market_analysis must cover every SUPPORTED_ASSETS pair, not just the
        allowed_assets whitelist."""
        from app.integrations import quotes as quotes_mod
        db = FakeDatabase()
        await market_scanner.scan_once(db)
        assets = {row["asset"] for table, row in db.inserted
                  if table == "market_analysis"}
        assert assets == set(quotes_mod.SUPPORTED_ASSETS)

    @pytest.mark.asyncio
    async def test_scan_skips_cycle_when_settings_unreadable(self, monkeypatch):
        """Fail-closed (prod 2026-09-24): an unreadable settings row must
        SKIP the cycle — never emit cards on guessed limits (sub-floor
        stops fired while the floor was active)."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: None)
        out = await market_scanner.scan_once(db)
        assert out == []
        assert [t for t, _ in db.inserted if t == "signals"] == []

    @pytest.mark.asyncio
    async def test_subfloor_row_logs_tripwire(self, monkeypatch, caplog):
        """Tripwire (prod 2026-09-24): if a created row sits below the active
        floor (settings mid-save / stale read), the cycle logs the full
        context — asset, distances, ATR, invalidation, cycle settings."""
        import logging

        from app.engine.strategy_engine import StrategyEngine
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings(
                                allowed_assets=["EURUSD"],
                                sl_distance_min_pct=0.5))
        real = StrategyEngine.build_proposal

        def thin(self, ind, opp, **kw):
            p = real(self, ind, opp, **{**kw, "sl_min_pct": 0.0,
                                        "sl_max_pct": 0.0})
            return p.model_copy(update={"stop_loss": round(p.entry * 0.999, 5)})

        monkeypatch.setattr(StrategyEngine, "build_proposal", thin)
        with caplog.at_level(logging.ERROR):
            await market_scanner.scan_once(db)
        assert any("SUB-FLOOR ROW EURUSD" in r.message
                   for r in caplog.records), (
            "a 0.1% row under an active 0.5% floor must trip the wire")

    @pytest.mark.asyncio
    async def test_signals_only_for_allowed_assets(self, monkeypatch):
        """allowed_assets stays the TRADING whitelist: pairs outside it get
        analysis rows (Confidence % display) but NEVER signal rows."""
        from app.integrations import quotes as quotes_mod
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings(allowed_assets=["EURUSD"]))
        await market_scanner.scan_once(db)
        analysis = {row["asset"] for table, row in db.inserted
                    if table == "market_analysis"}
        signals = {row["asset"] for table, row in db.inserted
                   if table == "signals"}
        assert analysis == set(quotes_mod.SUPPORTED_ASSETS)
        assert signals == {"EURUSD"}, (
            "strong setups outside allowed_assets must not emit signals")

    @pytest.mark.asyncio
    async def test_scan_follows_allowed_assets_from_settings(self, monkeypatch):
        """allowed_assets (Settings page) drives the TRADING universe: only
        the configured pairs emit signals; unknown pairs are dropped by
        effective_assets(). Analysis still covers the full universe."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings(
                                allowed_assets=["EURUSD", "GBPJPY", "FAKEUSD"]))
        await market_scanner.scan_once(db)
        signals = {row["asset"] for table, row in db.inserted
                   if table == "signals"}
        assert signals == {"EURUSD", "GBPJPY"}  # FAKEUSD dropped by whitelist

    @pytest.mark.asyncio
    async def test_scan_falls_back_when_settings_empty(self, monkeypatch):
        """Empty allowed_assets → scanner keeps the default 5-asset TRADING
        universe (analysis still covers the full SUPPORTED_ASSETS)."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings(allowed_assets=[]))
        await market_scanner.scan_once(db)
        signals = {row["asset"] for table, row in db.inserted
                   if table == "signals"}
        assert signals == set(market_scanner.SCAN_ASSETS)

    @pytest.mark.asyncio
    async def test_scan_rows_have_required_columns(self, monkeypatch):
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        await market_scanner.scan_once(db)
        for table, row in db.inserted:
            if table == "market_analysis":
                assert {"asset", "regime", "sentiment", "confidence",
                        "explanation"} <= set(row)
            if table == "signals":
                assert {"asset", "direction", "confidence", "opportunity_score",
                        "entry", "stop_loss", "take_profit", "expected_rr",
                        "approval", "explanation"} <= set(row)
                assert row["approval"] == "pending"

    @pytest.mark.asyncio
    async def test_strong_setup_writes_signal(self, monkeypatch):
        """Force one asset to score >= 70 → a signals row must be inserted."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        await market_scanner.scan_once(db)
        signal_rows = [row for table, row in db.inserted if table == "signals"]
        assert signal_rows, "score>=70 setup must persist a signal row"
        assert all(r["confidence"] >= 70 for r in signal_rows)

    # ---- Strategy D: gold breakout-retest gate -----------------------------
    @staticmethod
    def _gold_breakout_snapshot(asset: str, state: float, news_sentiment: float = 0.0):
        """Strong XAUUSD snapshot with breakout context (broken level 99.0)."""
        ind = strong_snapshot(asset, news_sentiment)
        ind.breakout_state = state
        ind.breakout_level = 99.0 if state else 0.0
        return ind

    @pytest.mark.asyncio
    async def test_gold_blocked_without_breakout(self, monkeypatch):
        """Strategy D: strong XAUUSD score but breakout_state=0 → NO signal,
        while EURUSD (same strength) still emits."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            if asset == "XAUUSD":
                return self._gold_breakout_snapshot(asset, 0.0, news_sentiment)
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings())
        await market_scanner.scan_once(db)
        signals = {row["asset"] for table, row in db.inserted
                   if table == "signals"}
        assert "XAUUSD" not in signals
        assert "EURUSD" in signals

    @pytest.mark.asyncio
    async def test_gold_passes_on_breakout_and_retest(self, monkeypatch):
        """breakout_state 2 (breakout) or 1 (retest) → XAUUSD emits, and the
        persisted SL is anchored at the broken level (invalidation SL)."""
        from app.services import execution
        for state in (2.0, 1.0):
            db = FakeDatabase()

            async def snap(asset, news_sentiment=0.0, _state=state):
                return self._gold_breakout_snapshot(asset, _state, news_sentiment)

            monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
            monkeypatch.setattr(market_scanner, "try_load_settings",
                                lambda _db: AppSettings())
            await market_scanner.scan_once(db)
            gold = [row for table, row in db.inserted
                    if table == "signals" and row["asset"] == "XAUUSD"]
            assert gold, f"breakout_state={state} must emit a gold signal"
            # SL anchored at the broken level 99 − 0.5×ATR buffer: snapshot
            # price 100, ATR 0.8 → SL 98.6; the spot re-anchor (×101/100)
            # shifts it to ≈99.586 — below the re-anchored level (99.99).
            assert abs(gold[0]["stop_loss"] - 99.586) < 0.05
            assert gold[0]["stop_loss"] < 99.99

    @staticmethod
    def _gold_trusted_snapshot(asset: str, *, bearish: bool = False,
                               breakout: float = 2.0,
                               ohlc_source: str = "biquote",
                               trusted: bool = True,
                               news_sentiment: float = 0.0):
        """Biquote-like XAUUSD snapshot with full Task 4 provenance metadata."""
        from app.engine.strategy_engine import IndicatorSnapshot
        if bearish:
            # EMA50 < EMA200, ADX 36, ATR 2.47 — trend SELL, no breakout.
            return IndicatorSnapshot(
                asset=asset, price=2400.0, ema_fast=2380.0, ema_slow=2420.0,
                adx=36.0, supertrend_dir=-1, rsi=55.0, macd_hist=-2.0,
                atr_pct=2.47, volatility_index=19.8,
                news_sentiment=news_sentiment, high_impact_event=False,
                source="live", breakout_state=breakout, breakout_level=0.0,
                trusted=trusted, ohlc_source=ohlc_source,
                feed_source=ohlc_source, price_source=ohlc_source,
                bar_count=300)
        ind = strong_snapshot(asset, news_sentiment)
        ind.breakout_state = breakout
        ind.breakout_level = 99.0 if breakout else 0.0
        ind.trusted = trusted
        ind.ohlc_source = ohlc_source
        ind.feed_source = ohlc_source
        ind.price_source = ohlc_source
        ind.bar_count = 300
        return ind

    @pytest.mark.asyncio
    async def test_bearish_gold_emits_sell_without_breakout(self, monkeypatch):
        """Task 5: bearish gold (EMA50<EMA200, ADX 36, ATR 2.47, breakout 0)
        emits one pending XAUUSD SELL — SELL needs no breakout."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            if asset == "XAUUSD":
                return self._gold_trusted_snapshot(
                    asset, bearish=True, breakout=0.0,
                    news_sentiment=news_sentiment)
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings())
        out = await market_scanner.scan_once(db)
        gold = [row for table, row in db.inserted
                if table == "signals" and row["asset"] == "XAUUSD"]
        assert len(gold) == 1, (
            "bearish trusted gold within ATR must emit one SELL without breakout")
        assert gold[0]["direction"] == "sell"
        xau = next(r for r in out if r["asset"] == "XAUUSD")
        assert "gold_policy_skipped" not in xau

    @pytest.mark.asyncio
    async def test_bullish_gold_buy_without_breakout_is_blocked(self, monkeypatch):
        """Task 5: bullish gold BUY without breakout stays blocked under
        gold_breakout_only=True."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            if asset == "XAUUSD":
                return self._gold_trusted_snapshot(
                    asset, breakout=0.0, news_sentiment=news_sentiment)
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings())
        out = await market_scanner.scan_once(db)
        signals = {row["asset"] for table, row in db.inserted
                   if table == "signals"}
        assert "XAUUSD" not in signals
        xau = next(r for r in out if r["asset"] == "XAUUSD")
        assert xau.get("gold_policy_skipped") or xau.get("breakout_gate_skipped"), (
            "blocked gold must record the skip reason")

    @pytest.mark.asyncio
    async def test_gold_disabled_or_untrusted_emits_no_signal(self, monkeypatch):
        """Task 5: gold_max_atr_pct=0 emits no XAUUSD; nor does a
        yahoo_degraded (untrusted) feed — even for breakout BUY setups."""
        # Case A: trading disabled via threshold 0.
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            if asset == "XAUUSD":
                return self._gold_trusted_snapshot(
                    asset, breakout=2.0, news_sentiment=news_sentiment)
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings(gold_max_atr_pct=0.0))
        await market_scanner.scan_once(db)
        assert "XAUUSD" not in {row["asset"] for table, row in db.inserted
                                if table == "signals"}, (
            "gold_max_atr_pct=0 must emit no XAUUSD signal")
        # Case B: degraded Yahoo feed (untrusted OHLC).
        db2 = FakeDatabase()

        async def snap2(asset, news_sentiment=0.0):
            if asset == "XAUUSD":
                return self._gold_trusted_snapshot(
                    asset, breakout=2.0, ohlc_source="yahoo_degraded",
                    trusted=False, news_sentiment=news_sentiment)
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap2)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings())
        await market_scanner.scan_once(db2)
        assert "XAUUSD" not in {row["asset"] for table, row in db2.inserted
                                if table == "signals"}, (
            "yahoo_degraded gold must emit no XAUUSD signal")

    @pytest.mark.asyncio
    async def test_gold_gate_disabled_by_setting(self, monkeypatch):
        """gold_breakout_only=False → old behaviour (gold emits without
        breakout context)."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return self._gold_breakout_snapshot(asset, 0.0, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings(gold_breakout_only=False))
        await market_scanner.scan_once(db)
        signals = {row["asset"] for table, row in db.inserted
                   if table == "signals"}
        assert "XAUUSD" in signals

    @pytest.mark.asyncio
    async def test_sl_clamp_equalizes_distance_across_assets(self, monkeypatch):
        """SL distance clamp (Settings): two assets with very different ATR
        must end up with the SAME SL distance when min=max — the user's fix
        for 'SL/TP ของแต่ละสัญลักษณ์ไม่เท่ากัน'."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            ind = strong_snapshot(asset, news_sentiment)
            ind.atr_pct = 0.3 if asset == "EURUSD" else 1.5  # 4× volatility gap
            return ind

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings(sl_distance_min_pct=0.8,
                                                    sl_distance_max_pct=0.8))
        await market_scanner.scan_once(db)
        rows = [row for table, row in db.inserted if table == "signals"]
        by_asset = {r["asset"]: r for r in rows}
        assert {"EURUSD", "GBPUSD"} <= set(by_asset)
        for r in rows:
            if r["asset"] == "XAUUSD":
                continue  # strategy-D invalidation stop is exempt from the clamp
            dist_pct = abs(r["entry"] - r["stop_loss"]) / r["entry"] * 100
            # spot re-anchor ×101/100 shifts the % slightly — allow tolerance
            assert dist_pct == pytest.approx(0.8, abs=0.05), (
                f"{r['asset']} SL distance {dist_pct:.2f}% outside the 0.8% band")
        # without the clamp the two distances would differ ~5× (0.36% vs 1.8%)
        # gold keeps its structural breakout stop (exempt — level anchor wins)
        gold_dist = abs(by_asset["XAUUSD"]["entry"]
                        - by_asset["XAUUSD"]["stop_loss"]) / by_asset["XAUUSD"]["entry"] * 100
        assert gold_dist > 0.8  # structural stop (99 − 0.5×ATR ≈ 1.75%), unclamped

    @pytest.mark.asyncio
    async def test_sl_clamp_off_by_default(self, monkeypatch):
        """Default settings (0/0) → ATR stops untouched."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings())
        await market_scanner.scan_once(db)
        rows = [row for table, row in db.inserted if table == "signals"]
        assert rows
        for r in rows:
            if r["asset"] == "XAUUSD":
                continue  # gold uses the strategy-D structural stop (1.4%), not ATR
            dist_pct = abs(r["entry"] - r["stop_loss"]) / r["entry"] * 100
            # strong_snapshot: price 100, ATR 0.8% × 1.5 = 1.2% (re-anchored ≈1.2%)
            assert dist_pct == pytest.approx(1.2, abs=0.05)

    @pytest.mark.asyncio
    async def test_frequency_limits_come_from_user_settings(self, monkeypatch):
        """Regression (2026-09-04): the scanner hardcoded FrequencyEngine(moderate)
        (max 6/day) and ignored the user's saved settings — raising max_trades_daily
        to 20 on the Settings page had no effect and strong setups were silently
        throttled. With settings wired, 6 signals today + limit 20 → still emits."""
        from datetime import datetime, timezone

        from app.models.schemas import AppSettings

        db = FakeDatabase()
        today = datetime.now(timezone.utc).date().isoformat()
        for i in range(6):  # 6 signals already emitted today (>= moderate's 6 cap)
            db.insert("signals", {"asset": "EURUSD", "direction": "buy",
                                  "confidence": 75.0,
                                  "created_at": f"{today}T0{i}:00:00Z",
                                  "approval": "approved"})

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings(max_trades_daily=20))

        await market_scanner.scan_once(db)
        # scanner-emitted rows carry no created_at (the 6 seeded ones do)
        emitted = [row for table, row in db.inserted
                   if table == "signals" and "created_at" not in row]
        assert len(emitted) == len(market_scanner.SCAN_ASSETS), (
            "user's max_trades_daily=20 must allow all 5 strong setups "
            "despite 6 signals already emitted today")

    @pytest.mark.asyncio
    async def test_no_duplicate_signal_while_pending_exists(self, monkeypatch):
        """Regression (2026-09-04): the scanner re-emitted the same strong setup
        every cycle (~4 min) because a strong regime persists for hours. The
        auto-trader fired each duplicate and the account stacked 14 open
        positions on 3 assets. A pending signal for the asset must suppress a
        second one until it is approved/expired."""
        db = FakeDatabase()
        db.insert("signals", {"asset": "EURUSD", "direction": "buy",
                              "confidence": 75.0, "approval": "pending"})

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        await market_scanner.scan_once(db)
        # the seed is the ONLY EURUSD signal row — the scan added none
        eurusd = [r for r in db.rows["signals"] if r["asset"] == "EURUSD"]
        assert len(eurusd) == 1, "pending signal for EURUSD must suppress a duplicate"

    @pytest.mark.asyncio
    async def test_open_position_does_not_stop_signal_generation(self, monkeypatch):
        """Regression (2026-09-04, user request): the first dedup fix also
        suppressed signals for assets with an OPEN position — the page went
        silent because all 3 main assets had open positions. Signals must keep
        generating all day; the auto-trader's open-position gate is what
        prevents duplicate orders, not the scanner."""
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "p1", "asset": "EURUSD", "status": "open"}]})

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        await market_scanner.scan_once(db)
        emitted = [row for table, row in db.inserted
                   if table == "signals" and row["asset"] == "EURUSD"]
        assert emitted, "open position must NOT stop signal generation"

    @pytest.mark.asyncio
    async def test_limit_hit_still_emits_signal(self, monkeypatch):
        """Regression (2026-09-04, user request): hitting the daily limit must
        NOT stop signal generation — limits gate ORDER EXECUTION only. The
        card carries the block reason instead ("ไม่ได้เปิดออเดอร์เพราะถึง
        limit แล้ว")."""
        from datetime import datetime, timezone

        from app.models.schemas import AppSettings

        db = FakeDatabase()
        today = datetime.now(timezone.utc).date().isoformat()
        for i in range(3):  # 3 signals today, limit = 3 → limit hit
            db.insert("signals", {"asset": "GBPUSD", "direction": "buy",
                                  "confidence": 75.0,
                                  "created_at": f"{today}T0{i}:00:00Z",
                                  "approval": "approved"})

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings(max_trades_daily=3))
        await market_scanner.scan_once(db)
        emitted = [row for table, row in db.inserted
                   if table == "signals" and "created_at" not in row]
        assert len(emitted) == len(market_scanner.SCAN_ASSETS), (
            "daily limit reached must not stop signal generation")

    @pytest.mark.asyncio
    async def test_gold_min_confidence_gates_signal_generation(self, monkeypatch):
        """Min Confidence (gold) applies to signal generation: with the gold
        threshold at 90, an XAUUSD setup whose EVIDENCE-confidence is 75 must
        NOT emit a signal while the same setup on EURUSD (base 70) still does.

        NOTE (P1-3): confidence is now an independent axis from opportunity
        score (agreement across indicators, not a copy of the score). The
        fixture therefore pins BOTH axes explicitly so the test exercises the
        documented meaning of Min Confidence (gold) = the evidence-confidence
        threshold — not the pre-P1-3 coincidence that conf == score."""
        from app.models.schemas import AppSettings
        from app.engine.strategy_engine import AssetOpportunity, StrategyEngine
        from app.models.schemas import OpportunityBand

        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        # score 80 (passes every min_opportunity), confidence 75 (passes base
        # 70, blocked by gold 90).
        monkeypatch.setattr(StrategyEngine, "opportunity_score",
                            lambda self, ind, direction=None: AssetOpportunity(
                                asset=ind.asset, direction=direction or "BUY",
                                score=80.0, band=OpportunityBand.high,
                                confidence=75.0, reasons=["t"]))
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings(min_confidence=70.0,
                                                    min_confidence_gold=90.0))
        await market_scanner.scan_once(db)
        emitted = [row for table, row in db.inserted
                   if table == "signals" and "created_at" not in row]
        assets = {row["asset"] for row in emitted}
        assert "XAUUSD" not in assets, (
            "gold setup with confidence 75 must be blocked by Min Confidence "
            "(gold)=90")
        assert "EURUSD" in assets, (
            "same-confidence EURUSD setup must still pass the base threshold 70")

    @pytest.mark.asyncio
    async def test_gold_min_confidence_lower_emits_gold_signal(self, monkeypatch):
        """A LOWER gold threshold must let weak-confidence gold setups through
        while the base threshold still blocks the same setup on FX pairs."""
        from app.models.schemas import AppSettings
        from app.engine.strategy_engine import AssetOpportunity, StrategyEngine
        from app.models.schemas import OpportunityBand

        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return choppy_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        # score 60 / confidence 50: passes base 30 (gold) but blocked by base 70.
        monkeypatch.setattr(StrategyEngine, "opportunity_score",
                            lambda self, ind, direction=None: AssetOpportunity(
                                asset=ind.asset, direction=direction or "BUY",
                                score=60.0, band=OpportunityBand.medium,
                                confidence=50.0, reasons=["t"]))
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings(min_confidence=70.0,
                                                    min_confidence_gold=30.0))
        await market_scanner.scan_once(db)
        emitted = [row for table, row in db.inserted
                   if table == "signals" and "created_at" not in row]
        assets = {row["asset"] for row in emitted}
        assert "XAUUSD" in assets, (
            "confidence-50 gold setup must emit when Min Confidence (gold)=30")
        assert "EURUSD" not in assets, (
            "same setup on EURUSD must stay blocked by base threshold 70")

    @pytest.mark.asyncio
    async def test_gold_min_confidence_unset_uses_base(self, monkeypatch):
        """No gold override → behaviour identical to before the feature."""
        from app.models.schemas import AppSettings

        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner, "try_load_settings",
                            lambda _db: AppSettings(min_confidence=70.0))
        await market_scanner.scan_once(db)
        emitted = [row for table, row in db.inserted
                   if table == "signals" and "created_at" not in row]
        assets = {row["asset"] for row in emitted}
        assert assets == set(market_scanner.SCAN_ASSETS), (
            "without a gold override every strong setup emits as before")

    @pytest.mark.asyncio
    async def test_market_closed_generates_no_signals(self, monkeypatch):
        """Weekend (Sat, or Sun before 21:00 UTC, or Fri after 21:00 UTC) →
        no signals: entries would pin Friday's close all weekend (the
        "ราคาเก่า" complaint)."""
        from datetime import datetime, timezone

        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        # Saturday 2026-09-05 12:00 UTC
        monkeypatch.setattr(market_scanner, "_market_closed",
                            lambda now=None: True)
        await market_scanner.scan_once(db)
        assert not [row for table, row in db.inserted if table == "signals"]
        assert [row for table, row in db.inserted if table == "market_analysis"]

    def test_market_closed_boundaries(self):
        """Unit-check the weekend window: Fri 21:00 UTC → Sun 21:00 UTC.

        Calls the SHARED helper directly — the scanner's _market_closed is
        monkeypatched to False by the autouse _market_open fixture, and the
        conftest _force_market_open fixture patches the module attribute, so
        we use the original stashed as `_real_is_market_closed`.
        """
        from app.models import schemas as _schemas
        from datetime import datetime, timezone
        real = _schemas._real_is_market_closed
        # Fri 2026-09-04 20:59 UTC → open; 21:00 UTC → closed
        assert real(
            datetime(2026, 9, 4, 20, 59, tzinfo=timezone.utc)) is False
        assert real(
            datetime(2026, 9, 4, 21, 0, tzinfo=timezone.utc)) is True
        # Sat any hour → closed
        assert real(
            datetime(2026, 9, 5, 12, 0, tzinfo=timezone.utc)) is True
        # Sun 20:59 UTC → closed; 21:00 UTC → open again
        assert real(
            datetime(2026, 9, 6, 20, 59, tzinfo=timezone.utc)) is True
        assert real(
            datetime(2026, 9, 6, 21, 0, tzinfo=timezone.utc)) is False

    @pytest.mark.asyncio
    async def test_signal_entry_anchored_to_live_spot(self, monkeypatch):
        """Regression (2026-09-04, "ราคาเก่า" on signals): ind.price comes from
        fetch_all_snapshots (Frankfurter daily ECB closes + TwelveData gold) —
        ONE close per business day — so every card created that day carried the
        same stale price. The scanner must re-anchor entry/SL/TP at the live
        intraday spot price before persisting."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)  # price=100.0

        async def live_trusted(assets, **_kw):
            return {a: 102.5 for a in assets}, {}

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner.quotes, "fetch_trusted_spot",
                            live_trusted)
        await market_scanner.scan_once(db)
        emitted = [row for table, row in db.inserted
                   if table == "signals" and "created_at" not in row]
        assert emitted, "strong setup must emit"
        for row in emitted:
            assert row["entry"] == 102.5, (
                "entry must be re-anchored at the live spot price, not the "
                "daily-close snapshot price")
            # SL/TP shift proportionally with the entry (same distances)
            assert row["stop_loss"] < row["entry"] < row["take_profit"]

    @pytest.mark.asyncio
    async def test_signal_card_ignores_a_daily_fallback_rate(self, monkeypatch):
        """A daily fallback rate may be DISPLAYED elsewhere but must never
        become the entry/SL/TP of a tradeable card (prod 2026-09-14: the
        NZDUSD daily rate 0.5812 was the price that "hit TP")."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)  # price=100.0

        async def daily_trusted(assets, **_kw):
            # The trusted filter refuses daily fallback rates, so the
            # scanner sees no live price (the real fetch_trusted_spot drops
            # them via spot_source == "daily" — simulated here directly).
            return {}, {a: f"{a}: daily fallback refused" for a in assets}

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner.quotes, "fetch_trusted_spot",
                            daily_trusted)
        await market_scanner.scan_once(db)
        emitted = [row for table, row in db.inserted
                   if table == "signals" and "created_at" not in row]
        assert emitted, "strong setup must still emit"
        for row in emitted:
            assert row["entry"] == 100.0, (
                "a daily rate must never anchor a tradeable card — the card "
                "keeps the snapshot price instead")

    @pytest.mark.asyncio
    async def test_signal_entry_keeps_snapshot_price_when_spot_fails(self, monkeypatch):
        """Spot feed failure must NOT zero/garbage the entry — fall back to the
        snapshot price (better than nothing) and still emit."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)  # price=100.0

        async def dead_spot(assets, **_kw):
            raise RuntimeError("feed down")

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        monkeypatch.setattr(market_scanner.quotes, "fetch_trusted_spot",
                            dead_spot)
        await market_scanner.scan_once(db)
        emitted = [row for table, row in db.inserted
                   if table == "signals" and "created_at" not in row]
        assert emitted
        for row in emitted:
            assert row["entry"] == 100.0, (
                "spot failure must keep the snapshot price as entry")

    @pytest.mark.asyncio
    async def test_weak_setup_writes_no_signal(self, monkeypatch):
        """Choppy market (weak OPPORTUNITY) → no signal rows, but
        market_analysis still written.

        NOTE (P1-3): confidence and opportunity are independent axes. A choppy
        market often has HIGH evidence-confidence (many indicators agree it is
        choppy) but LOW opportunity. The generator gate therefore keys on the
        OPPORTUNITY axis; this test pins score below min_opportunity to prove
        the weak-setup block."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return choppy_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        from app.engine.strategy_engine import AssetOpportunity, StrategyEngine
        from app.models.schemas import OpportunityBand
        monkeypatch.setattr(StrategyEngine, "opportunity_score",
                            lambda self, ind, direction=None: AssetOpportunity(
                                asset=ind.asset, direction=direction or "BUY",
                                score=40.0, band=OpportunityBand.medium,
                                confidence=96.2, reasons=["t"]))
        await market_scanner.scan_once(db)
        assert not [row for table, row in db.inserted if table == "signals"]
        assert [row for table, row in db.inserted if table == "market_analysis"]

    @pytest.mark.asyncio
    async def test_silent_insert_failure_is_detectable(self, monkeypatch):
        """The regression test: when inserts fail (bad env/RLS), the scan still
        'completes' — so callers must verify persistence separately (that is
        exactly what scripts/check_live.py does in production)."""
        db = FakeDatabase(fail_tables={"market_analysis", "signals"})

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        from app.integrations import quotes as quotes_mod
        results = await market_scanner.scan_once(db)
        assert len(results) == len(quotes_mod.SUPPORTED_ASSETS)  # full universe
        # nothing persisted except the lifecycle log rows (signal_log logs
        # the 'created' attempt even when the signals insert silently fails)
        assert [row for table, row in db.inserted if table != "signal_logs"] == []

    @pytest.mark.asyncio
    async def test_news_sentiment_reaches_snapshot(self, monkeypatch):
        """news_analysis rows in DB must flow into the scanner input."""
        db = FakeDatabase(rows={"news_analysis": [
            {"event": "CPI", "sentiment": 0.8, "affected_assets": ["XAUUSD", "EURUSD"]},
        ]})
        captured: dict[str, float] = {}

        async def snap(asset, news_sentiment=0.0):
            captured[asset] = news_sentiment
            return choppy_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        await market_scanner.scan_once(db)
        assert captured["XAUUSD"] == 0.8
        assert captured["EURUSD"] == 0.8
        assert captured["GBPUSD"] == 0.0  # unaffected asset

    @pytest.mark.asyncio
    async def test_regime_enum_valid_for_db(self, monkeypatch):
        """regime value must be a Postgres enum member, else the insert fails
        silently even though the code 'works'."""
        db = FakeDatabase()

        async def snap(asset, news_sentiment=0.0):
            return strong_snapshot(asset, news_sentiment)

        monkeypatch.setattr(market_scanner, "_snapshot_for", snap)
        await market_scanner.scan_once(db)
        valid = {"strong_bull_trend", "bull_trend", "sideway", "high_volatility",
                 "bear_trend", "strong_bear_trend", "news_driven_market"}
        regimes = [row["regime"] for table, row in db.inserted
                   if table == "market_analysis"]
        assert regimes, "scanner must produce market_analysis rows"
        assert all(r in valid for r in regimes)


# ---------------------------------------------------------------------------
# News analysis worker
# ---------------------------------------------------------------------------
class SimpleProvider:
    """Minimal AI provider double for worker tests."""

    def __init__(self, name: str, chat_raw: str = ""):
        self.name = name
        self._raw = chat_raw

    async def chat(self, messages) -> str:
        if self.name == "stub":
            raise RuntimeError("stub has no AI")
        return self._raw


async def empty_headline(event: str) -> tuple[str, str]:
    return "", ""


async def real_headline(event: str) -> tuple[str, str]:
    return "Fed signals rate cut as inflation cools", "Tue, 02 Sep 2026"


class TestNewsAnalysis:
    @pytest.mark.asyncio
    async def test_heuristic_fallback_persists_row(self, monkeypatch):
        """No headline + stub AI → labelled heuristic row still persisted."""
        db = FakeDatabase()
        monkeypatch.setattr(news_analysis, "_latest_headline", empty_headline)
        monkeypatch.setattr(news_analysis, "get_ai_provider",
                            lambda: SimpleProvider("stub"))
        await news_analysis.analyze_once(db)
        rows = db.select("news_analysis", limit=10)
        assert len(rows) == 1
        assert rows[0]["event"] in news_analysis.EVENT_TYPES
        assert -1 <= float(rows[0]["sentiment"]) <= 1
        assert 0 <= float(rows[0]["confidence"]) <= 100
        assert "heuristic" in rows[0]["analysis"]

    @pytest.mark.asyncio
    async def test_real_headline_with_ai_is_persisted(self, monkeypatch):
        headline = "Fed signals rate cut as inflation cools"
        db = FakeDatabase()
        monkeypatch.setattr(news_analysis, "_latest_headline", real_headline)
        monkeypatch.setattr(news_analysis, "get_ai_provider",
                            lambda: SimpleProvider("glm", chat_raw=json.dumps({
                                "sentiment": 0.7, "confidence": 82,
                                "analysis": "ดี ต่อทองคำและสกุลยูโร"})))
        await news_analysis.analyze_once(db)
        rows = db.select("news_analysis", limit=10)
        assert len(rows) == 1
        assert headline[:30] in rows[0]["analysis"]
        assert abs(float(rows[0]["sentiment"]) - 0.7) < 1e-6
        assert float(rows[0]["confidence"]) == 82.0
        assert "heuristic" not in rows[0]["analysis"]

    @pytest.mark.asyncio
    async def test_ai_garbage_falls_back_to_heuristic(self, monkeypatch):
        db = FakeDatabase()
        monkeypatch.setattr(news_analysis, "_latest_headline", real_headline)
        monkeypatch.setattr(news_analysis, "get_ai_provider",
                            lambda: SimpleProvider("glm", chat_raw="not json at all"))
        await news_analysis.analyze_once(db)
        rows = db.select("news_analysis", limit=10)
        assert len(rows) == 1
        assert "heuristic" in rows[0]["analysis"]

    @pytest.mark.asyncio
    async def test_affected_assets_match_event(self, monkeypatch):
        db = FakeDatabase()
        monkeypatch.setattr(news_analysis, "_latest_headline", empty_headline)
        monkeypatch.setattr(news_analysis, "get_ai_provider",
                            lambda: SimpleProvider("stub"))
        await news_analysis.analyze_once(db)
        row = db.select("news_analysis", limit=1)[0]
        assert row["affected_assets"] == news_analysis.AFFECTED[row["event"]]

    @pytest.mark.asyncio
    async def test_insert_failure_does_not_crash_worker(self, monkeypatch):
        """Table missing in prod → worker must complete, not raise."""
        db = FakeDatabase(fail_tables={"news_analysis"})
        monkeypatch.setattr(news_analysis, "_latest_headline", empty_headline)
        monkeypatch.setattr(news_analysis, "get_ai_provider",
                            lambda: SimpleProvider("stub"))
        result = await news_analysis.analyze_once(db)  # must not raise
        assert result["event"] in news_analysis.EVENT_TYPES


class TestNewsLogsEndpoint:
    """Server paging for GET /api/system/news-logs — the Logs news tab."""

    def _news_row(self, event: str, idx: int) -> dict:
        from datetime import datetime, timezone
        return {"id": f"n-{idx}", "created_at":
                datetime.now(timezone.utc).isoformat(),
                "event": event, "sentiment": 0.3,
                "affected_assets": ["XAUUSD"],
                "analysis": f"row {idx} (heuristic)",
                "confidence": 70.0}

    @pytest.mark.asyncio
    async def test_news_logs_paging_and_event_filter(self):
        from app.main import app
        from tests.test_api_routes import call, set_state

        rows = [self._news_row("CPI" if i % 2 else "FOMC", i)
                for i in range(7)]
        db = FakeDatabase(rows={"news_analysis": rows})
        set_state(db)
        page1 = (await call("GET", "/api/system/news-logs?limit=5&offset=0")).json()
        assert page1["verdict"] == "ok"
        assert len(page1["logs"]) == 5
        assert page1["total"] == 7
        assert page1["has_more"] is True
        page2 = (await call("GET", "/api/system/news-logs?limit=5&offset=5")).json()
        assert len(page2["logs"]) == 2
        assert page2["has_more"] is False
        ids1 = {r["id"] for r in page1["logs"]}
        ids2 = {r["id"] for r in page2["logs"]}
        assert not ids1 & ids2, "pages must not repeat rows"
        cpi = (await call("GET", "/api/system/news-logs?limit=500&event=CPI")).json()
        assert cpi["total"] == 3
        assert all(r["event"] == "CPI" for r in cpi["logs"])


# ---------------------------------------------------------------------------
# Position guard — live marks beat the (possibly frozen) broker book
# ---------------------------------------------------------------------------
class _AsyncList:
    """Awaitable list — mirrors the async Broker.all_positions contract."""

    def __init__(self, items):
        self._items = items

    def __await__(self):
        async def _coro():
            return self._items
        return _coro().__await__()


class _AsyncFloat:
    """Awaitable float — mirrors the async Broker.mark_price/quote contract."""

    def __init__(self, value):
        self._value = value

    def __await__(self):
        async def _coro():
            return self._value
        return _coro().__await__()


class _AsyncClosed:
    ok = True
    message = "closed"

    def __await__(self):
        async def _coro():
            return self
        return _coro().__await__()


class _AsyncClosedWith:
    """Awaitable close result that records the ticket (close spy)."""

    def __init__(self, sink: list, ticket: str):
        self._sink, self._ticket = sink, ticket

    def __await__(self):
        async def _coro():
            self._sink.append(self._ticket)
            return _AsyncClosed()
        return _coro().__await__()


class TestPositionGuard:
    @pytest.fixture(autouse=True)
    def _no_network_spot(self, monkeypatch):
        async def fake_spot(assets, **_kw):
            return {a: 1.2500 for a in assets}, {}
        monkeypatch.setattr(position_guard.quotes, "fetch_spot_prices", fake_spot)

    def _broker_with(self, asset="EURUSD", entry=1.1000, sl=None, tp=None):
        from app.integrations.brokers import Position
        broker = SimpleNamespace()
        broker._positions = {"T1": Position(
            ticket="T1", user_id="u1", asset=asset, direction="BUY",
            volume=0.01, entry_price=entry, stop_loss=sl, take_profit=tp,
            current_price=entry)}  # rehydrate seeds current_price == entry
        broker.all_positions = lambda: _AsyncList(list(broker._positions.values()))
        broker.mark_price = lambda ticket: _AsyncFloat(broker._positions.get(
            ticket, Position(ticket="", user_id="", asset="", direction="BUY",
                             volume=0, entry_price=0)).current_price)
        broker.quote = lambda asset: _AsyncFloat(0.0)
        broker.close_position = lambda ticket: _AsyncClosed()
        return broker

    @pytest.mark.asyncio
    async def test_live_mark_beats_frozen_book(self, monkeypatch):
        """Regression (2026-09-04, "ราคาเก่า" on monitor): after a deploy the
        rehydrated book pins current_price == entry, and the monitor's
        mark_for preferred ticket marks → every position showed uPnL 0.00
        while the feed was healthy. The guard must mark positions at the
        LIVE feed price, not the frozen book value."""
        from app.workers import position_guard

        class Notifier:
            async def notify(self, *a, **k):
                return None

        broker = self._broker_with(entry=1.1000)  # book frozen at entry
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "p1", "ticket": "T1", "asset": "EURUSD", "status": "open",
             "direction": "buy", "volume": 0.01, "entry_price": 1.1000}]})
        summary = await position_guard.guard_once(
            db, broker, Notifier())
        assert summary["checked"] == 1
        # live spot 1.2500 (fixture) must overwrite the frozen book value
        assert broker._positions["T1"].current_price == 1.2500

    @pytest.mark.asyncio
    async def test_tp_breach_closes_at_live_price(self):
        """The original guard bug: TP already breached but the book never
        ticked → position sat open forever. With live marks the TP fires."""
        from app.workers import position_guard

        closed: list[str] = []

        class Notifier:
            async def notify(self, *a, **k):
                return None

        broker = self._broker_with(entry=1.1000, tp=1.2000)
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "p1", "ticket": "T1", "asset": "EURUSD", "status": "open",
             "direction": "buy", "volume": 0.01, "entry_price": 1.1000,
             "take_profit": 1.2000}]})
        summary = await position_guard.guard_once(db, broker, Notifier())
        assert summary["closed"] == 1 and closed == ["T1"]
        # closed_assets ต้องบอกสาเหตุ+ราคาที่ปิด ไม่ใช่แค่ตัวนับ
        assert summary["closed_assets"] == "EURUSD:tp@1.25"

    @pytest.mark.asyncio
    async def test_sl_close_audit_records_reason_and_price(self):
        """ไม้ที่ถูกตัดขาดทุนต้องขึ้นใน closed_assets ว่า "sl" (ไม่ใช่ tp)

        Logs > Guard อ่านคอลัมน์รายละเอียดจากฟิลด์นี้ — ถ้าติดป้ายผิด
        ผู้ใช้จะเข้าใจว่ากำไรทั้งที่โดน SL
        """
        from app.workers import position_guard

        closed: list[str] = []

        class Notifier:
            async def notify(self, *a, **k):
                return None

        # BUY entry 1.1000, SL 1.3000, live 1.2500 → price <= SL → ตัดขาดทุน
        broker = self._broker_with(entry=1.1000, sl=1.3000)
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "p1", "ticket": "T1", "asset": "EURUSD", "status": "open",
             "direction": "buy", "volume": 0.01, "entry_price": 1.1000,
             "stop_loss": 1.3000}]})
        summary = await position_guard.guard_once(db, broker, Notifier())
        assert summary["closed"] == 1 and closed == ["T1"]
        assert summary["closed_assets"] == "EURUSD:sl@1.25"

    @pytest.mark.asyncio
    async def test_rehydrate_seeds_entry_price(self):
        """Rehydrate rebuilds the book from open paper_trades rows with
        current_price == entry (the guard's live marks then take over)."""
        from app.workers import position_guard

        class BookBroker:
            def __init__(self):
                self._positions = {}
                self._seq = 0

        db = FakeDatabase(rows={"paper_trades": [
            {"id": "p1", "ticket": "PAPER-000007", "asset": "EURUSD",
             "status": "open", "direction": "buy", "volume": 0.01,
             "entry_price": 1.1615, "user_id": "u1"}]})
        broker = BookBroker()
        restored = await position_guard.rehydrate_book(db, broker)
        assert restored == 1
        pos = broker._positions["PAPER-000007"]
        assert pos.entry_price == 1.1615
        assert pos.current_price == 1.1615  # seeded at entry; guard ticks it
        assert broker._seq == 7  # sequence walked past restored tickets

    @pytest.mark.asyncio
    async def test_daily_fallback_mark_never_triggers_a_stop(self, monkeypatch):
        """Regression (prod 2026-09-14): NZDUSD was booked "closed TP 0.5812"
        while the market never traded above 0.5767 — the mark came from the
        exchangerate DAILY rate after Yahoo timed out. A daily rate may price
        a position, but it must never fire an intraday SL/TP.
        """
        from app.workers import position_guard

        closed: list[str] = []

        async def daily_spot(assets, **_kw):
            return ({a: 1.2500 for a in assets},
                    {a: "…: fallback rate (rate รายวัน)" for a in assets})

        monkeypatch.setattr(position_guard.quotes, "fetch_spot_prices", daily_spot)
        monkeypatch.setattr(position_guard.quotes, "spot_source",
                            lambda _a: "daily", raising=False)

        class Notifier:
            async def notify(self, *a, **k):
                return None

        # live 1.2500 would clear TP 1.2000 — the daily rate must not be used
        broker = self._broker_with(entry=1.1000, tp=1.2000)
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "p1", "ticket": "T1", "asset": "EURUSD", "status": "open",
             "direction": "buy", "volume": 0.01, "entry_price": 1.1000,
             "take_profit": 1.2000}]})
        summary = await position_guard.guard_once(db, broker, Notifier())
        assert summary["checked"] == 1     # position still seen by the cycle
        assert summary["closed"] == 0 and closed == []
        # ...and the frozen book value (entry) is left as the mark
        assert broker._positions["T1"].current_price == 1.1000

    @pytest.mark.asyncio
    async def test_live_marks_reports_only_intraday_prints(self, monkeypatch):
        """Mixed batch: spot marks pass, daily-rate marks are dropped."""
        from app.workers import position_guard

        async def mixed_spot(assets, **_kw):
            return ({"EURUSD": 1.2500, "NZDUSD": 0.5812},
                    {"NZDUSD": "…: fallback rate (rate รายวัน)"})

        src = {"EURUSD": "spot", "NZDUSD": "daily"}
        monkeypatch.setattr(position_guard.quotes, "fetch_spot_prices", mixed_spot)
        monkeypatch.setattr(position_guard.quotes, "spot_source",
                            lambda a: src.get(a, ""), raising=False)
        marks = await position_guard._live_marks(["EURUSD", "NZDUSD"])
        assert marks == {"EURUSD": 1.2500}


# ---------------------------------------------------------------------------
# Position guard — breakeven / trailing / partial close management
# ---------------------------------------------------------------------------
class _AsyncModifySL:
    """Awaitable modify_stop_loss that records the new SL (spy)."""

    def __init__(self, sink: list, value: float):
        self._sink, self._value = sink, value

    def __await__(self):
        async def _coro():
            self._sink.append(self._value)
            from app.integrations.brokers import OrderResult
            return OrderResult(ok=True, message="SL moved")
        return _coro().__await__()


class _AsyncPartial:
    """Awaitable partial_close that records the volume (spy)."""

    def __init__(self, sink: list, value: float):
        self._sink, self._value = sink, value

    def __await__(self):
        async def _coro():
            self._sink.append(self._value)
            from app.integrations.brokers import OrderResult
            return OrderResult(ok=True, message="closed 0.01, 0.01 remain")
        return _coro().__await__()


class TestPositionGuardManagement:
    """Breakeven / trailing / partial-close behavior of the guard."""

    @pytest.fixture(autouse=True)
    def _no_network_spot(self, monkeypatch):
        """No live market data may reach this class.

        BOTH feeds have to be stubbed. ``fetch_spot_prices`` drives the mark
        price, but ``fetch_all_snapshots`` drives Smart Exit — and leaving it
        live made the suite depend on what EURUSD was doing on the day it
        ran: with Yahoo reachable, ``guard_once`` pulled a real snapshot and
        ``smart_exit`` fired ``reversal`` on it, closing the fixture position
        at a real-world price (1.1222) instead of the test's (1.1000). Twelve
        tests here failed for that reason alone with the code under test
        untouched.

        An EMPTY snapshot dict is the guard's own documented blind-HOLD path
        (``skip_assets: "EURUSD:no_snapshot"``) — the correct default for a
        class that tests breakeven / trailing / partial-close, and the state
        production falls back to whenever the feed is down. Tests that
        actually exercise Smart Exit inject their own snapshot.
        """
        async def fake_spot(assets, **_kw):
            return {a: 1.2500 for a in assets}, {}

        async def fake_snaps(assets, **_kw):
            return {}

        monkeypatch.setattr(position_guard.quotes, "fetch_spot_prices", fake_spot)
        monkeypatch.setattr(position_guard.quotes, "fetch_all_snapshots",
                            fake_snaps)

    def _broker(self, entry=1.1000, sl=1.0900, tp=None, volume=0.02):
        from app.integrations.brokers import Position
        broker = SimpleNamespace()
        broker._positions = {"T1": Position(
            ticket="T1", user_id="u1", asset="EURUSD", direction="BUY",
            volume=volume, entry_price=entry, stop_loss=sl, take_profit=tp,
            current_price=entry)}
        broker.all_positions = lambda: _AsyncList(list(broker._positions.values()))
        broker.mark_price = lambda ticket: _AsyncFloat(broker._positions.get(
            ticket, Position(ticket="", user_id="", asset="", direction="BUY",
                             volume=0, entry_price=0)).current_price)
        broker.quote = lambda asset: _AsyncFloat(0.0)
        broker.close_position = lambda ticket: _AsyncClosed()
        # Default partial_close spy. `partial_close_pct` defaults to 50 (owner
        # enabled TP1 on 2026-09-21), so Smart Exit can fire a PARTIAL on a
        # profitable fixture. Real brokers expose partial_close; without it the
        # SimpleNamespace raised AttributeError and the partial path fell to
        # `not_applied` (silencing the expected time-stop close).
        broker.partial_close = lambda ticket, vol: _AsyncPartial([], vol)
        return broker

    def _db(self, **overrides):
        row = {"id": "p1", "ticket": "T1", "asset": "EURUSD", "status": "open",
               "direction": "buy", "volume": 0.02, "entry_price": 1.1000,
               "stop_loss": 1.0900, "partial_done": False}
        row.update(overrides)
        return FakeDatabase(rows={"paper_trades": [row]})

    def _settings(self, **overrides):
        from app.models.schemas import AppSettings
        s = AppSettings()
        for k, v in overrides.items():
            setattr(s, k, v)
        return s

    @pytest.mark.asyncio
    async def test_breakeven_moves_sl_to_entry(self, monkeypatch):
        """Profit ≥ breakeven_trigger_r × R → SL moves to entry."""
        from app.workers import position_guard
        # R distance = |1.1000-1.0900| = 0.0100; live 1.2500 → 15R profit
        moved: list[float] = []
        broker = self._broker()
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        db = self._db()
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=1.0, trail_atr_mult=0))
        assert summary["moved_sl"] == 1
        assert moved == [pytest.approx(1.1000)]
        # audit item 2: the move is `sl_moved`, NOT `order_opened` — logged as
        # `order_opened` it inflated prod's 7-day ไม้ที่เปิด counter (44 rows
        # where only 27 orders were really filled).
        events = [r.get("event") for _, r in db.inserted if "event" in r]
        assert "sl_moved" in events and "order_opened" not in events
        sl_row = [r for _, r in db.inserted if r.get("event") == "sl_moved"][0]
        assert sl_row["stop_loss"] == pytest.approx(1.1000)
        assert "SL ย้ายไป" in sl_row["reason"]      # monitor page regex
        assert "(breakeven)" in sl_row["reason"]

    @pytest.mark.asyncio
    async def test_trailing_extends_beyond_breakeven(self, monkeypatch):
        """With trail_atr_mult > 0 the SL trails price − mult×ATR (≥ entry)."""
        from app.workers import position_guard
        moved: list[float] = []
        broker = self._broker()
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        db = self._db()
        await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=1.0, trail_atr_mult=2.0))
        # ATR proxy = 0.2 × R distance = 0.002; trail = 1.2500 − 2×0.002 = 1.2460
        assert moved and moved[0] == pytest.approx(1.2460, abs=1e-6)
        assert moved[0] > 1.1000  # strictly better than breakeven

    @pytest.mark.asyncio
    async def test_partial_close_fires_once(self, monkeypatch):
        """partial_close_pct > 0 + profit ≥ partial_trigger_r → one partial."""
        from app.workers import position_guard
        partials: list[float] = []
        broker = self._broker(volume=0.04)
        broker.partial_close = lambda ticket, vol: _AsyncPartial(partials, vol)
        db = self._db(volume=0.04)
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(partial_close_pct=50, partial_trigger_r=1.0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert summary["partial_closed"] == 1
        assert partials == [pytest.approx(0.02)]  # 50% of 0.04
        # journal row marked so it never fires twice
        assert db.rows["paper_trades"][0]["partial_done"] is True
        # remaining volume persisted too — otherwise the monitor keeps showing
        # the ORIGINAL size and the remaining (unrealized) PnL is overstated.
        assert db.rows["paper_trades"][0]["volume"] == pytest.approx(0.02)
        # original size snapshotted (migration 048) so the UI can show
        # "closed / original" (0.01/0.02) instead of a bare remaining size.
        assert db.rows["paper_trades"][0]["initial_volume"] == pytest.approx(0.04)
        # audit list: บอกชื่อคู่เงิน + เหตุผล (หน้า Guard ใช้โชว์ chip)
        assert summary["closed_assets"] == "EURUSD:tp1"

    @pytest.mark.asyncio
    async def test_partial_close_notifies_trade_closed(self, monkeypatch):
        """Partial close ต้องยิงแจ้งเตือน type=trade_closed (critical → push ทันที).

        Prod 2026-09-21: partial_close_pct เพิ่งเปิดใช้ (เดิม 0.0) → ยังไม่เคย
        ยิงจริง. เทสนี้ล็อกสัญญา: broker.partial_close ถูกเรียก + notifier.notify
        ได้ (user_id, "trade_closed", ข้อความที่มี "Partial Close (TP1)").
        """
        from app.workers import position_guard
        partials: list[float] = []
        broker = self._broker(volume=0.04)
        broker.partial_close = lambda ticket, vol: _AsyncPartial(partials, vol)
        db = self._db(volume=0.04)
        notifier = _SilentNotifier(db=db)
        summary = await position_guard.guard_once(
            db, broker, notifier,
            settings=self._settings(partial_close_pct=50, partial_trigger_r=1.0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert summary["partial_closed"] == 1
        # 1) แจ้งเตือนถูกยิงด้วย type ที่เป็น critical
        assert len(notifier.sent) == 1
        user_id, ntype, message = notifier.sent[0]
        assert user_id == "u1"
        assert ntype == "trade_closed"
        assert "Partial Close (TP1)" in message
        assert "EURUSD" in message
        assert "0.02" in message          # ปิด 50% ของ 0.04
        # 2) แถว notifications ถูกเขียนลง DB (คิวส่งจริง)
        notif_rows = [r for _, r in db.inserted if r.get("type") == "trade_closed"]
        assert len(notif_rows) == 1
        assert "Partial Close (TP1)" in notif_rows[0]["message"]

    @pytest.mark.asyncio
    async def test_partial_close_logs_realized_slice_pnl(self, monkeypatch):
        """signal_log ของ partial close ต้องมี PnL ของ "ส่วนที่ปิด" (ไม่ใช่ทั้งไม้).

        Prod 2026-09-23: AUDNZD ปิดบางส่วน 3 รอบ แต่ log ไม่มี pnl → หน้า
        monitor แสดงไทม์ไลน์โดยไม่รู้ว่าปิดไปได้กำไรเท่าไร. เทสนี้ล็อกสัญญา:
        log_event(event="closed") ของ partial ต้องพก pnl ของ slice เท่านั้น
        (entry 1.1000 → mark 1.2500, 0.02 lots, EURUSD = XXXUSD → USD ตรง).
        """
        from app.workers import position_guard
        partials: list[float] = []
        broker = self._broker(volume=0.04)
        broker.partial_close = lambda ticket, vol: _AsyncPartial(partials, vol)
        db = self._db(volume=0.04)
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(partial_close_pct=50, partial_trigger_r=1.0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert summary["partial_closed"] == 1
        closed_logs = [r for _, r in db.inserted
                       if r.get("event") == "closed" and r.get("ticket") == "T1"]
        assert len(closed_logs) == 1
        row = closed_logs[0]
        assert row["volume"] == pytest.approx(0.02)   # slice, not the whole 0.04
        # 0.02 lots × (1.2500−1.1000) × 100,000 = $300 (XXXUSD, no conversion)
        assert row["pnl"] == pytest.approx(300.0, abs=1.0)

    @pytest.mark.asyncio
    async def test_zero_volume_position_is_closed_out(self, monkeypatch):
        """ไม้ที่ volume เหลือ 0 (ปิดบางส่วนจนหมด) ต้องถูก mark closed.

        Prod 2026-09-23: PAPER-000080 ถูก TP1 ยิงซ้ำหลายรอบจน volume ใน DB
        เหลือ 0.0 แต่ status ยัง open → guard ยังวนจัดการไม้ขนาดศูนย์ไม่จบ.
        เทสนี้ล็อกสัญญา: volume <= 0 → update status=closed + ไม่ขยับ SL.
        """
        from app.workers import position_guard
        broker = self._broker(volume=0.0)
        db = self._db(volume=0.0)
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(partial_close_pct=50, partial_trigger_r=1.0,
                                    breakeven_trigger_r=1.0, trail_atr_mult=2.0))
        assert summary["moved_sl"] == 0
        assert summary["partial_closed"] == 0
        assert db.rows["paper_trades"][0]["status"] == "closed"

    @pytest.mark.asyncio
    async def test_partial_close_that_consumes_all_closes_the_position(
            self, monkeypatch):
        """partial_pct=100 → slice == volume → ปิดทั้งไม้ (ไม่ใช่ scale-out).

        Prod 2026-09-23: PAPER-000080 (AUDNZD) ถูกปิดทีละส่วนจน volume เหลือ 0
        แต่แถว journal ยัง status=open + close_reason=None → หน้า monitor
        คอลัมน์ "เหตุผลปิด" ว่างเปล่า. เทสนี้ล็อกสัญญา: เมื่อ slice ที่จะปิด
        ครบขนาด (>= volume) ต้องเรียก broker.close_position + เขียน
        close_reason ลงแถว paper_trades (ไม่ใช่ปล่อยให้ zero-volume guard
        กวาดทีหลังโดยไม่มีเหตุผล).
        """
        from app.workers import position_guard
        closed: list[str] = []
        broker = self._broker(volume=0.02)
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        db = self._db(volume=0.02)
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(partial_close_pct=100, partial_trigger_r=1.0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        # ปิดทั้งไม้ ไม่ใช่ partial
        assert closed == ["T1"]
        assert summary["partial_closed"] == 0
        row = db.rows["paper_trades"][0]
        assert row["status"] == "closed"
        assert row["close_reason"] == "tp"
        assert row["exit_price"] == pytest.approx(1.2500)
        # PnL ของทั้งไม้: 0.02 × (1.2500−1.1000) × 100,000 = $300
        assert row["pnl"] == pytest.approx(300.0, abs=1.0)
        # signal_log เก็บเหตุผลปิดไว้ด้วย
        closed_logs = [r for _, r in db.inserted
                       if r.get("event") == "closed" and r.get("ticket") == "T1"]
        assert closed_logs and "ปิดทั้งไม้" in closed_logs[-1]["reason"]

    @pytest.mark.asyncio
    async def test_partial_close_slice_equal_to_volume_closes_position(
            self, monkeypatch):
        """ไม้ 1 lot + partial_pct=50 → slice 0.5 < 1.0 → ยังเป็น scale-out ปกติ.

        ตรวจว่า guard `slice_vol >= volume` ไม่ยิงมั่วกับไม้ขนาดใหญ่.
        """
        from app.workers import position_guard
        partials: list[float] = []
        closed: list[str] = []
        broker = self._broker(volume=1.0)
        broker.partial_close = lambda ticket, vol: _AsyncPartial(partials, vol)
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        db = self._db(volume=1.0)
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(partial_close_pct=50, partial_trigger_r=1.0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert partials == [pytest.approx(0.5)]
        assert closed == []                      # ไม่ปิดทั้งไม้
        assert summary["partial_closed"] == 1
        assert db.rows["paper_trades"][0]["status"] == "open"
        assert db.rows["paper_trades"][0]["volume"] == pytest.approx(0.5)

    @pytest.mark.asyncio
    async def test_resolve_initial_volume_prefers_row_column(self):
        """`initial_volume` บนแถว paper_trades มาก่อน (migration 048)."""
        from app.workers import position_guard
        from app.integrations.brokers import Position
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "p1", "ticket": "T1", "volume": 0.01, "initial_volume": 0.02}]})
        pos = Position(ticket="T1", user_id="u1", asset="EURUSD",
                       direction="BUY", volume=0.01, entry_price=1.1,
                       stop_loss=1.09, take_profit=None)
        assert position_guard._resolve_initial_volume(db, pos) == pytest.approx(0.02)

    @pytest.mark.asyncio
    async def test_resolve_initial_volume_falls_back_to_order_opened_log(self):
        """แถวเก่า (ไม่มี initial_volume) → อ่าน volume จาก log order_opened."""
        from app.workers import position_guard
        from app.integrations.brokers import Position
        db = FakeDatabase(rows={
            "paper_trades": [{"id": "p1", "ticket": "T1", "volume": 0.01}],
            "signal_logs": [{"ticket": "T1", "event": "order_opened",
                             "volume": 0.02, "created_at": "2026-01-01"}]})
        pos = Position(ticket="T1", user_id="u1", asset="EURUSD",
                       direction="BUY", volume=0.01, entry_price=1.1,
                       stop_loss=1.09, take_profit=None)
        assert position_guard._resolve_initial_volume(db, pos) == pytest.approx(0.02)

    @pytest.mark.asyncio
    async def test_resolve_initial_volume_last_resort_is_current_volume(self):
        """ไม่มีทั้งคอลัมน์และ log → ใช้ volume ปัจจุบัน (ไม้ที่ไม่เคยปิดบางส่วน)."""
        from app.workers import position_guard
        from app.integrations.brokers import Position
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "p1", "ticket": "T1", "volume": 0.03}]})
        pos = Position(ticket="T1", user_id="u1", asset="EURUSD",
                       direction="BUY", volume=0.03, entry_price=1.1,
                       stop_loss=1.09, take_profit=None)
        assert position_guard._resolve_initial_volume(db, pos) == pytest.approx(0.03)

    @pytest.mark.asyncio
    async def test_partial_close_suppressed_when_market_closed(self, monkeypatch):
        """discretionary_block (ตลาดปิด) → ห้าม partial close + ห้ามแจ้งเตือน."""
        from app.workers import position_guard
        from app.services import execution
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: True)
        partials: list[float] = []
        broker = self._broker(volume=0.04)
        broker.partial_close = lambda ticket, vol: _AsyncPartial(partials, vol)
        db = self._db(volume=0.04)
        notifier = _SilentNotifier(db=db)
        summary = await position_guard.guard_once(
            db, broker, notifier,
            settings=self._settings(partial_close_pct=50, partial_trigger_r=1.0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert summary["partial_closed"] == 0
        assert partials == []
        assert notifier.sent == []
        assert db.rows["paper_trades"][0]["partial_done"] is False

    @pytest.mark.asyncio
    async def test_breakeven_audit_names_symbol_and_new_sl(self):
        """"moved_sl=2" ต้องรู้ว่าคู่ไหนถูกขยับ จากราคาไหนไปราคาไหน

        Prod 2026-09-11: monitor บอก "SL 0.93624 → 0.94337" แต่หน้า Guard
        โชว์แค่ตัวนับ → เติม sl_assets ใน summary เพื่อให้อ่านรู้เรื่อง
        รอบ 2: ต้องบอก "ขยับจากเท่าไร" ด้วย → token เป็น ASSET@OLD>NEW
        """
        from app.workers import position_guard
        moved: list[float] = []
        broker = self._broker()
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        summary = await position_guard.guard_once(
            self._db(), broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=1.0, trail_atr_mult=0))
        assert summary["moved_sl"] == 1
        # SL เดิม 1.09 (seed) → ใหม่ = entry 1.1
        assert summary["sl_assets"] == "EURUSD@1.09>1.1"
        # ไม่มีการปิด/ข้ามในรอบนี้ → list ว่าง (หน้าเว็บไม่โชว์ chip)
        assert summary["closed_assets"] == ""
        # The ONLY permitted skip is the guard's documented blind-HOLD when no
        # indicator snapshot is available (see the `_no_network_spot` fixture).
        # Asserting a bare "" here would mean the test depends on Yahoo being
        # up — which is exactly the flake this fixture exists to remove.
        assert [s for s in summary["skip_assets"].split(",") if s
                and s != "EURUSD:no_snapshot"] == []

    @pytest.mark.asyncio
    async def test_trailing_audit_shows_old_and_new_sl(self):
        """trailing: token ต้องมีทั้ง SL เดิมและ SL ใหม่ (ไม่ใช่แค่ปลายทาง)

        หน้า Guard ใช้ตัวเลขนี้คิดส่วนต่างใน popup → ต้องเป็นค่าก่อนขยับจริง
        ไม่ใช่ entry (ค่า R distance ที่ guard ใช้คำนวณ)
        """
        from app.workers import position_guard
        moved: list[float] = []
        broker = self._broker()
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        summary = await position_guard.guard_once(
            self._db(), broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=1.0, trail_atr_mult=2.0))
        # ATR proxy = 0.2 × R = 0.002 → trail = 1.2500 − 0.004 = 1.2460
        assert moved and moved[0] == pytest.approx(1.2460, abs=1e-6)
        old_txt, new_txt = summary["sl_assets"].split("@")[1].split(">")
        assert float(old_txt) == pytest.approx(1.0900)
        assert float(new_txt) == pytest.approx(1.2460, abs=1e-6)
        assert float(new_txt) > float(old_txt)

    @pytest.mark.asyncio
    async def test_partial_close_not_repeated(self, monkeypatch):
        """partial_done=True (seeded by rehydrate after a restart) → no second
        partial close."""
        from app.workers import position_guard
        partials: list[float] = []
        broker = self._broker(volume=0.04)
        broker._positions["T1"].partial_done = True  # what rehydrate seeds
        broker.partial_close = lambda ticket, vol: _AsyncPartial(partials, vol)
        db = self._db(volume=0.04, partial_done=True)
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(partial_close_pct=50, partial_trigger_r=1.0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert summary["partial_closed"] == 0
        assert partials == []

    @pytest.mark.asyncio
    async def test_no_management_when_profit_below_trigger(self, monkeypatch):
        """Profit < trigger → SL untouched, no partial."""
        from app.workers import position_guard
        moved: list[float] = []
        partials: list[float] = []
        broker = self._broker()
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        broker.partial_close = lambda ticket, vol: _AsyncPartial(partials, vol)
        db = self._db()
        # live 1.2500 is 15R in profit — force a small profit instead
        async def small_spot(assets, **_kw):
            return {a: 1.1040 for a in assets}, {}  # 4R... still > 1R
        monkeypatch.setattr(position_guard.quotes, "fetch_spot_prices", small_spot)
        await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=5.0, trail_atr_mult=0,
                                    partial_close_pct=50, partial_trigger_r=5.0))
        assert moved == [] and partials == []

    @pytest.mark.asyncio
    async def test_sl_never_moves_backwards(self, monkeypatch):
        """A second pass must not move the SL back toward the entry."""
        from app.workers import position_guard
        moved: list[float] = []
        broker = self._broker()
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        db = self._db()
        settings = self._settings(breakeven_trigger_r=1.0, trail_atr_mult=2.0)
        await position_guard.guard_once(db, broker, _SilentNotifier(),
                                        settings=settings)
        first = moved[0]
        # second pass: SL already at first — must not move to a worse value
        broker._positions["T1"].stop_loss = first
        await position_guard.guard_once(db, broker, _SilentNotifier(),
                                        settings=settings)
        assert all(m >= first - 1e-9 for m in moved)

    @pytest.mark.asyncio
    async def test_sl_move_persisted_to_journal(self, monkeypatch):
        """A guard SL move must write stop_loss + move metadata back to the
        open paper_trades row (migration 021) — the monitor page reads it to
        badge the moved SL."""
        from app.workers import position_guard
        moved: list[float] = []
        broker = self._broker()
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        db = self._db()
        await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=1.0, trail_atr_mult=0))
        row = db.rows["paper_trades"][0]
        assert row["stop_loss"] == pytest.approx(1.1000)  # breakeven = entry
        assert row["sl_moved_at"]  # timestamp set
        assert row["sl_move_reason"] == "breakeven"

    @pytest.mark.asyncio
    async def test_sl_move_not_persisted_when_modify_fails(self, monkeypatch):
        """Broker rejects the move → journal row must stay untouched."""
        from app.workers import position_guard
        from app.integrations.brokers import OrderResult

        async def reject(ticket, sl):
            return OrderResult(ok=False, message="not supported")

        broker = self._broker()
        broker.modify_stop_loss = reject
        db = self._db()
        await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=1.0, trail_atr_mult=0))
        row = db.rows["paper_trades"][0]
        assert row["stop_loss"] == 1.0900  # original
        assert row.get("sl_moved_at") is None

    # ---- trailing ATR proxy must use the INITIAL stop (ratchet fix) ------
    @pytest.mark.asyncio
    async def test_trailing_atr_uses_initial_stop_not_current(self, monkeypatch):
        """Regression (prod 2026-09-21): the trailing ATR proxy must be sized
        from the ORIGINAL risk distance, never the current stop.

        Bug: `_atr_for` used `abs(entry - stop_loss) × 0.2`. Once breakeven /
        trailing moved the stop toward entry, that distance collapsed, so the
        ATR proxy shrank every cycle and the trail hugged price ever tighter
        (ratchet collapse). Winners were strangled at ~+0.7R while losers ran
        the full −1.0R → negative expectancy at a 57% win rate.

        Fixture: entry 1.1000, initial SL 1.0900 (R = 0.0100), live 1.2500.
        The journal row carries initial_stop_loss = 1.0900 while the CURRENT
        stop has already been trailed up to 1.2000. The ATR proxy must stay
        0.2 × 0.0100 = 0.0020 (trail = 1.2500 − 2×0.0020 = 1.2460), NOT
        0.2 × |1.1000 − 1.2000| = 0.0200 (which would park the stop at 1.2100).
        """
        from app.workers import position_guard
        moved: list[float] = []
        broker = self._broker()
        broker._positions["T1"].stop_loss = 1.2000  # already trailed up
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        db = self._db(stop_loss=1.2000, initial_stop_loss=1.0900)
        await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=1.0, trail_atr_mult=2.0))
        # stable ATR proxy from the INITIAL stop → 1.2460, not 1.2100
        assert moved and moved[0] == pytest.approx(1.2460, abs=1e-6)

    @pytest.mark.asyncio
    async def test_r_multiple_uses_initial_stop_for_ladder(self, monkeypatch):
        """The R-ladder floor must also be measured against the initial risk.

        With the current stop already at 1.2000, `abs(entry - stop_loss)` would
        report a fantasy R and mis-place the ladder. Using initial_stop_loss
        (1.0900) keeps R = 0.0100, so at +15R the ladder floor is entry + 2R.
        """
        from app.workers import position_guard
        moved: list[float] = []
        broker = self._broker()
        broker._positions["T1"].stop_loss = 1.2000
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        db = self._db(stop_loss=1.2000, initial_stop_loss=1.0900)
        await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=1.0, trail_atr_mult=2.0,
                                    trailing_ladder=True))
        # ladder at ≥3R → entry + 2R = 1.1200; trail 1.2460 wins (tighter)
        assert moved and moved[0] == pytest.approx(1.2460, abs=1e-6)

    # ---- Strategy E: time stop (max_hold_days) ---------------------------
    @pytest.mark.asyncio
    async def test_time_stop_closes_aged_position(self, monkeypatch):
        """Position older than max_hold_days → closed with reason "time",
        journaled + signal-logged, even when SL/TP were never touched."""
        from app.workers import position_guard
        closed: list[str] = []
        broker = self._broker()
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        # Position opened 7 days ago (default limit = 5 days)
        broker._positions["T1"].opened_at = datetime.now(timezone.utc) - timedelta(days=7)
        db = self._db(created_at=(datetime.now(timezone.utc) - timedelta(days=7)).isoformat())
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(max_hold_days=5, time_stop_min_r=0.0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert closed == ["T1"]
        assert summary["closed"] == 1
        row = db.rows["paper_trades"][0]
        assert row["status"] == "closed"
        assert row["close_reason"] == "time"

    @pytest.mark.asyncio
    async def test_time_stop_spares_winner_above_min_r(self, monkeypatch):
        """Aged position that is a live winner is NOT cut on age alone.

        Regression (2026-09-11, option ก): the R-blind time stop used to close
        exactly the winners left_behind deliberately spares. Fixture: entry
        1.1000 / SL 1.0900 / live 1.2500 = +15R.
        """
        from app.workers import position_guard
        closed: list[str] = []
        broker = self._broker()
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        broker._positions["T1"].opened_at = datetime.now(timezone.utc) - timedelta(days=9)
        db = self._db(created_at=(datetime.now(timezone.utc) - timedelta(days=9)).isoformat())
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(max_hold_days=5, time_stop_min_r=1.0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert closed == []
        assert summary["closed"] == 0
        assert db.rows["paper_trades"][0]["status"] == "open"

    @pytest.mark.asyncio
    async def test_time_stop_closes_aged_position_below_min_r(self, monkeypatch):
        """Aged position earning < time_stop_min_r is still cut (+0.5R < 1R)."""
        from app.workers import position_guard
        closed: list[str] = []
        # risk = |1.1000 - 0.8000| = 0.3000; live 1.2500 → +0.5R
        broker = self._broker(sl=0.8000)
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        broker._positions["T1"].opened_at = datetime.now(timezone.utc) - timedelta(days=7)
        db = self._db(stop_loss=0.8000,
                      created_at=(datetime.now(timezone.utc) - timedelta(days=7)).isoformat())
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(max_hold_days=5, time_stop_min_r=1.0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert closed == ["T1"]
        assert summary["closed"] == 1

    @pytest.mark.asyncio
    async def test_r_multiple_uses_initial_stop_not_trailed_stop(self):
        """A trailed/breakeven SL must not be the R denominator.

        |entry - stop_loss| collapses to 0 once SL sits at entry, which would
        divide by ~0 and report a fantasy R.
        """
        from app.workers import position_guard
        from app.integrations.brokers import Position
        pos = Position(ticket="T1", user_id="u1", asset="EURUSD",
                       direction="BUY", volume=0.02, entry_price=1.1000,
                       stop_loss=1.1000,  # trailed to breakeven
                       take_profit=None, current_price=1.1005)
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "p1", "ticket": "T1", "status": "open",
             "initial_stop_loss": 1.0900}]})
        # original risk 0.0100 → (1.1005 - 1.1000) / 0.0100 = 0.05
        assert position_guard._r_multiple_at(pos, 1.1005, db) == pytest.approx(0.05)
        # no journal row and no stop at all → unknown, never raises
        cos = Position(ticket="T9", user_id="u1", asset="EURUSD",
                       direction="BUY", volume=0.01, entry_price=1.1000,
                       stop_loss=None, take_profit=None, current_price=1.1100)
        assert position_guard._r_multiple_at(cos, 1.1100, None) == 0.0

    @pytest.mark.asyncio
    async def test_time_stop_spares_fresh_position(self, monkeypatch):
        """Age < max_hold_days → position stays open."""
        from app.workers import position_guard
        closed: list[str] = []
        broker = self._broker()
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        broker._positions["T1"].opened_at = datetime.now(timezone.utc) - timedelta(days=2)
        db = self._db(created_at=(datetime.now(timezone.utc) - timedelta(days=2)).isoformat())
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(max_hold_days=5,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert closed == []
        assert summary["closed"] == 0
        assert db.rows["paper_trades"][0]["status"] == "open"

    @pytest.mark.asyncio
    async def test_time_stop_disabled_at_zero(self, monkeypatch):
        """max_hold_days = 0 → feature off, however old the position is."""
        from app.workers import position_guard
        closed: list[str] = []
        broker = self._broker()
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        broker._positions["T1"].opened_at = datetime.now(timezone.utc) - timedelta(days=30)
        db = self._db(created_at=(datetime.now(timezone.utc) - timedelta(days=30)).isoformat())
        await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(max_hold_days=0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert closed == []
        assert db.rows["paper_trades"][0]["status"] == "open"

    @pytest.mark.asyncio
    async def test_time_stop_hits_aged_position_even_with_sl(self, monkeypatch):
        """Live price never touched SL/TP → previously skipped forever; now the
        time stop still closes it (the stale-chase scenario from production)."""
        from app.workers import position_guard
        closed: list[str] = []
        broker = self._broker(sl=1.0500)  # SL far below live 1.2500
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        # Age is measured in TRADING days (2026-09-19): weekends are subtracted
        # by `market_open_days_between`, so use 10 calendar days to stay ≥ the
        # 5-day stop even with the worst-case 2-day weekend subtraction.
        broker._positions["T1"].opened_at = datetime.now(timezone.utc) - timedelta(days=10)
        db = self._db(created_at=(datetime.now(timezone.utc) - timedelta(days=10)).isoformat())
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(max_hold_days=5, time_stop_min_r=0.0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert closed == ["T1"]
        assert summary["closed"] == 1

    @pytest.mark.asyncio
    async def test_market_closed_blocks_smart_exit_close(self, monkeypatch):
        """Owner rule 2026-09-19: "เวลาตลาดปิดไม่สามารถ close ได้".

        Smart Exit is a judgement call, not a protective stop — while the
        market is closed it must NOT close the position (no live mark to
        settle at). The skip is recorded as `:market_closed` so the Guard tab
        can explain an untouched position.
        """
        from app.workers import position_guard
        from app.services import execution
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: True)
        closed: list[str] = []
        broker = self._broker()
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        db = self._db()
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=0, trail_atr_mult=0))
        assert closed == []
        assert summary["closed"] == 0
        assert summary["smart_closed"] == 0
        assert "EURUSD:market_closed" in summary["skip_assets"]
        assert db.rows["paper_trades"][0]["status"] == "open"

    @pytest.mark.asyncio
    async def test_market_closed_blocks_time_stop(self, monkeypatch):
        """The time stop is also discretionary → it waits for the reopen."""
        from app.workers import position_guard
        from app.services import execution
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: True)
        closed: list[str] = []
        broker = self._broker(sl=1.0500)
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        # TRADING-day age → 10 calendar days so the ONLY reason it stays open
        # is the market-closed gate (not an age below max_hold).
        broker._positions["T1"].opened_at = datetime.now(timezone.utc) - timedelta(days=10)
        db = self._db(created_at=(datetime.now(timezone.utc) - timedelta(days=10)).isoformat())
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(max_hold_days=5, time_stop_min_r=0.0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert closed == []
        assert summary["closed"] == 0
        assert "EURUSD:time_market_closed" in summary["skip_assets"]

    @pytest.mark.asyncio
    async def test_market_closed_blocks_tp1_partial(self, monkeypatch):
        """TP1 realises a PnL → discretionary → blocked while closed."""
        from app.workers import position_guard
        from app.services import execution
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: True)
        partials: list[float] = []
        broker = self._broker(volume=0.04)
        broker.partial_close = lambda ticket, vol: _AsyncPartial(partials, vol)
        db = self._db(volume=0.04)
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(partial_close_pct=50, partial_trigger_r=1.0,
                                    breakeven_trigger_r=0, trail_atr_mult=0))
        assert partials == []
        assert summary["partial_closed"] == 0
        assert db.rows["paper_trades"][0]["partial_done"] is False

    @pytest.mark.asyncio
    async def test_market_closed_blocks_sl_move(self, monkeypatch):
        """Owner rule 2026-09-19 (final): "ห้ามปิดด้วยเพราะว่าในแอพจริงปิด
        ไม่ได้เช่นกัน และจะไม่เกิดตอนตลาดปิดเพราะราคาจะนิ่ง".

        The real broker cannot modify a stop while the market is shut, and the
        frozen mark makes the R-multiple meaningless — so breakeven/trailing
        is deferred too, not just the closes.
        """
        from app.workers import position_guard
        from app.services import execution
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: True)
        moved: list[float] = []
        broker = self._broker()
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        summary = await position_guard.guard_once(
            self._db(), broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=1.0, trail_atr_mult=0))
        assert summary["moved_sl"] == 0
        assert moved == []

    @pytest.mark.asyncio
    async def test_market_closed_blocks_sl_hit(self, monkeypatch):
        """A frozen mark cannot legitimately trigger a stop — and the real
        broker cannot fill the close anyway. SL/TP is deferred to the reopen."""
        from app.workers import position_guard
        from app.services import execution
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: True)
        closed: list[str] = []
        broker = self._broker(sl=1.3000)  # live 1.2500 ≤ SL → would hit
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        summary = await position_guard.guard_once(
            self._db(), broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=0, trail_atr_mult=0))
        assert closed == []
        assert summary["closed"] == 0
        assert "EURUSD:sl_market_closed" in summary["skip_assets"]

    @pytest.mark.asyncio
    async def test_market_closed_blocks_emergency_exit(self, monkeypatch):
        """The kill switch cannot flatten while the market is shut — the real
        broker cannot fill it, so it would only book a fake PnL."""
        from app.workers import position_guard
        from app.services import execution
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: True)
        monkeypatch.setattr(execution, "evaluate_kill",
                            lambda *a, **k: SimpleNamespace(engaged=True,
                                                            triggers=["test"]))
        closed: list[str] = []
        broker = self._broker()
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        summary = await position_guard.guard_once(
            self._db(), broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=0, trail_atr_mult=0))
        assert closed == []
        assert summary["emergency_closed"] == 0
        assert "EURUSD:kill_market_closed" in summary["skip_assets"]

    @pytest.mark.asyncio
    async def test_deferred_sl_hit_fires_on_first_open_cycle(self, monkeypatch):
        """The SL block DEFERS, not cancels — the stop fires on the reopen."""
        from app.workers import position_guard
        from app.services import execution
        closed: list[str] = []
        broker = self._broker(sl=1.3000)
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        settings = self._settings(breakeven_trigger_r=0, trail_atr_mult=0)

        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: True)
        s1 = await position_guard.guard_once(self._db(), broker,
                                             _SilentNotifier(), settings=settings)
        assert closed == []
        assert s1["closed"] == 0

        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: False)
        s2 = await position_guard.guard_once(self._db(), broker,
                                             _SilentNotifier(), settings=settings)
        assert closed == ["T1"]
        assert s2["closed"] == 1

    @pytest.mark.asyncio
    async def test_deferred_time_stop_fires_on_first_open_cycle(self, monkeypatch):
        """Owner rule 2026-09-19: "จะปิดในวันเสาร์แต่ปิดไม่ได้ พอถึงเวลาตลาด
        เปิดต้องปิดทันที".

        The block must DEFER, not CANCEL. Same aged position, same settings —
        only the clock changes. Cycle 1 (closed) → untouched; cycle 2 (open)
        → closed immediately, with no extra condition to satisfy.
        """
        from app.workers import position_guard
        from app.services import execution
        closed: list[str] = []
        broker = self._broker(sl=1.0500)
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        # TRADING-day age (weekends subtracted) → 10 calendar days ≥ 5-day stop.
        broker._positions["T1"].opened_at = datetime.now(timezone.utc) - timedelta(days=10)
        db = self._db(created_at=(datetime.now(timezone.utc) - timedelta(days=10)).isoformat())
        settings = self._settings(max_hold_days=5, time_stop_min_r=0.0,
                                  breakeven_trigger_r=0, trail_atr_mult=0)

        # ---- cycle 1: market CLOSED → deferred ---------------------------
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: True)
        s1 = await position_guard.guard_once(db, broker, _SilentNotifier(),
                                             settings=settings)
        assert closed == []
        assert s1["closed"] == 0
        assert "EURUSD:time_market_closed" in s1["skip_assets"]
        assert db.rows["paper_trades"][0]["status"] == "open"

        # ---- cycle 2: market OPEN → the SAME position closes at once -----
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: False)
        s2 = await position_guard.guard_once(db, broker, _SilentNotifier(),
                                             settings=settings)
        assert closed == ["T1"]
        assert s2["closed"] == 1
        assert db.rows["paper_trades"][0]["status"] == "closed"
        assert db.rows["paper_trades"][0]["close_reason"] == "time"

    @pytest.mark.asyncio
    async def test_deferred_tp1_partial_fires_on_first_open_cycle(self, monkeypatch):
        """TP1 is deferred, not cancelled — it fires on the reopen cycle."""
        from app.workers import position_guard
        from app.services import execution
        partials: list[float] = []
        broker = self._broker(volume=0.04)
        broker.partial_close = lambda ticket, vol: _AsyncPartial(partials, vol)
        db = self._db(volume=0.04)
        settings = self._settings(partial_close_pct=50, partial_trigger_r=1.0,
                                  breakeven_trigger_r=0, trail_atr_mult=0)

        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: True)
        s1 = await position_guard.guard_once(db, broker, _SilentNotifier(),
                                             settings=settings)
        assert partials == []
        assert s1["partial_closed"] == 0
        assert db.rows["paper_trades"][0]["partial_done"] is False

        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: False)
        s2 = await position_guard.guard_once(db, broker, _SilentNotifier(),
                                             settings=settings)
        assert partials == [pytest.approx(0.02)]
        assert s2["partial_closed"] == 1
        assert db.rows["paper_trades"][0]["partial_done"] is True

    @pytest.mark.asyncio
    async def test_tp1_partial_with_mutating_broker_keeps_remainder(self, monkeypatch):
        """Prod 2026-09-25 PAPER-000109: broker.partial_close mutates
        pos.volume in place (0.02 → 0.01) and the guard subtracted the slice
        AGAIN, persisting volume 0.0 while 0.01 lots were still live
        (monitor 0/0.02, PnL 0). Remainder must be 0.01, not 0.0 — for both
        a mutating broker (PaperBroker) and a non-mutating stub."""
        from app.workers import position_guard
        from app.services import execution
        from app.integrations.brokers import PaperBroker
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: False)

        for broker, label in (
            (PaperBroker(), "mutating"),
            (self._broker(volume=0.02), "non-mutating"),
        ):
            if label == "non-mutating":
                broker.partial_close = lambda ticket, vol: _AsyncPartial([], vol)
            else:
                # real PaperBroker: seed the open position in its own book
                from app.integrations.brokers import Position
                broker._positions["T1"] = Position(
                    ticket="T1", user_id="u1", asset="EURUSD", direction="BUY",
                    volume=0.02, entry_price=1.1000, stop_loss=1.0900,
                    take_profit=1.3000, current_price=1.1500)
                broker.all_positions = lambda: _AsyncList(
                    list(broker._positions.values()))
                broker.mark_price = lambda ticket: _AsyncFloat(1.1500)
                broker.quote = lambda asset: _AsyncFloat(0.0)
                broker.close_position = lambda ticket: _AsyncClosed()
                broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL([], sl)
            db = self._db(volume=0.02)
            settings = self._settings(partial_close_pct=50, partial_trigger_r=1.0,
                                      breakeven_trigger_r=0, trail_atr_mult=0)
            summary = await position_guard.guard_once(
                db, broker, _SilentNotifier(), settings=settings)
            assert summary["partial_closed"] == 1, label
            assert db.rows["paper_trades"][0]["volume"] == pytest.approx(0.01), label
            assert db.rows["paper_trades"][0]["status"] == "open", label

    @pytest.mark.asyncio
    async def test_zero_volume_sweep_closes_with_reason_and_event(self, monkeypatch):
        """A zero-volume row left open must be swept closed WITH a reason and
        (prod 2026-09-25 PAPER-000109 showed closed/5.2/None, unauditable)."""
        from app.workers import position_guard
        from app.services import execution
        from app.integrations.brokers import Position
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: False)
        broker = SimpleNamespace()
        broker._positions = {"T1": Position(
            ticket="T1", user_id="u1", asset="EURUSD", direction="BUY",
            volume=0.0, entry_price=1.1000, stop_loss=1.0900,
            take_profit=1.3000, current_price=1.1500)}
        broker.all_positions = lambda: _AsyncList(list(broker._positions.values()))
        broker.mark_price = lambda ticket: _AsyncFloat(1.1500)
        broker.quote = lambda asset: _AsyncFloat(0.0)
        broker.close_position = lambda ticket: _AsyncClosed()
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL([], sl)
        db = self._db(volume=0.0)
        settings = self._settings()
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(), settings=settings)
        assert db.rows["paper_trades"][0]["status"] == "closed"
        assert db.rows["paper_trades"][0]["close_reason"] == "zero_volume_swept"
        assert db.rows["paper_trades"][0]["closed_at"] is not None
        events = [r.get("event") for _, r in db.inserted if "event" in r]
        assert "closed" in events

    @pytest.mark.asyncio
    async def test_partial_then_sl_reports_total_pnl_and_full_size(self, monkeypatch):
        """Prod 2026-09-29 PAPER-000120: TP1 banked +3.05 on 0.01, then the
        remaining 0.01 hit SL for +1.62 — but the journal showed 0.01/0.02
        with pnl 1.62 only. The whole close must report TOTAL closed size
        (0.02/0.02) and TOTAL PnL (slice + final)."""
        from app.workers import position_guard
        from app.services import execution
        from app.integrations.brokers import PaperBroker, Position
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: False)

        prices = {"now": 1.1500}

        async def fake_spot(assets, **kw):
            return {a: prices["now"] for a in assets}, {}

        monkeypatch.setattr(position_guard.quotes, "fetch_spot_prices", fake_spot)
        broker = PaperBroker()
        broker._positions["T1"] = Position(
            ticket="T1", user_id="u1", asset="EURUSD", direction="BUY",
            volume=0.02, entry_price=1.1000, stop_loss=1.0900,
            take_profit=1.3000, current_price=1.1500)
        db = self._db(volume=0.02)
        settings = self._settings(partial_close_pct=50, partial_trigger_r=1.0,
                                  breakeven_trigger_r=0, trail_atr_mult=0,
                                  smart_exit_enabled=False,
                                  paper_exit_spread_mult=0.0,
                                  paper_commission_per_lot=0.0)
        # cycle 1 — TP1 banks half at +5R: slice (1.15-1.10)*0.01*100k = +$50
        s1 = await position_guard.guard_once(
            db, broker, _SilentNotifier(), settings=settings)
        assert s1["partial_closed"] == 1
        assert db.rows["paper_trades"][0]["volume"] == pytest.approx(0.01)
        assert db.rows["paper_trades"][0]["status"] == "open"
        # cycle 2 — remainder hits hard SL at 1.085:
        # final (1.085-1.10)*0.01*100k = -$15 → TOTAL +$35, size 0.02/0.02
        prices["now"] = 1.085
        s2 = await position_guard.guard_once(
            db, broker, _SilentNotifier(), settings=settings)
        assert s2["closed"] == 1
        row = db.rows["paper_trades"][0]
        assert row["status"] == "closed"
        assert row["close_reason"] == "sl"
        assert row["volume"] == pytest.approx(0.02)
        assert row["initial_volume"] == pytest.approx(0.02)
        assert row["pnl"] == pytest.approx(35.0)

    # ---- P1-1: HARD SL/TP outranks every discretionary management step ---
    @pytest.mark.asyncio
    async def test_hard_sl_hit_skips_partial_and_be(self, monkeypatch):
        """P1-1: a cycle that touches the HARD SL must NOT partial-close or
        move the stop first — the position is about to be closed at the SL.

        Before the fix `_manage_position` ran first, so at a big profit a TP1
        partial could realise a PnL and breakeven could move the stop on the
        very same cycle that the SL block then closed the remainder — the
        discretionary steps had already touched a position that a hard stop
        should have ended outright.
        """
        from app.workers import position_guard
        from app.services import execution
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: False)
        # entry 1.1000 / SL 1.0900 · live 1.2500 ≤ SL 1.3000 → HARD SL hit;
        # the same live price is +15R so BE/trail/TP1 would otherwise fire.
        closed: list[str] = []
        moved: list[float] = []
        partials: list[float] = []
        broker = self._broker(sl=1.3000, volume=0.04)
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        broker.partial_close = lambda ticket, vol: _AsyncPartial(partials, vol)
        db = self._db(volume=0.04)
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=1.0, trail_atr_mult=2.0,
                                    trailing_ladder=True, partial_close_pct=50,
                                    partial_trigger_r=1.0))
        assert closed == ["T1"]                  # hard SL closed it
        assert summary["closed"] == 1
        assert moved == []                       # no BE/trail on a going position
        assert partials == []                    # no TP1 partial
        assert summary["moved_sl"] == 0
        assert summary["partial_closed"] == 0
        assert db.rows["paper_trades"][0]["close_reason"] == "sl"

    @pytest.mark.asyncio
    async def test_hard_tp_hit_skips_partial_and_be(self, monkeypatch):
        """P1-1: same rule for the HARD TP."""
        from app.workers import position_guard
        from app.services import execution
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: False)
        # entry 1.1000 / TP 1.2000 · live 1.2500 ≥ TP → HARD TP hit at +15R.
        closed: list[str] = []
        moved: list[float] = []
        partials: list[float] = []
        broker = self._broker(tp=1.2000, volume=0.04)
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        broker.partial_close = lambda ticket, vol: _AsyncPartial(partials, vol)
        db = self._db(volume=0.04)
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=1.0, trail_atr_mult=2.0,
                                    trailing_ladder=True, partial_close_pct=50,
                                    partial_trigger_r=1.0))
        assert closed == ["T1"]
        assert summary["closed"] == 1
        assert moved == []
        assert partials == []
        assert db.rows["paper_trades"][0]["close_reason"] == "tp"

    @pytest.mark.asyncio
    async def test_no_hard_hit_still_runs_management(self, monkeypatch):
        """P1-1 must NOT blunt normal management when nothing was touched —
        the exact same fixture with the SL far away still beats/trails."""
        from app.workers import position_guard
        from app.services import execution
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: False)
        moved: list[float] = []
        broker = self._broker()  # SL 1.0900, live 1.2500 → not touched
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        summary = await position_guard.guard_once(
            self._db(), broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=1.0, trail_atr_mult=2.0))
        assert summary["moved_sl"] == 1
        assert moved  # breakeven/trail still applied

    @pytest.mark.asyncio
    async def test_hard_sl_and_discretionary_trigger_same_cycle(self, monkeypatch):
        """P1-1 ordering rule: when BOTH a hard stop and a discretionary
        trigger fire in the same cycle, the hard stop WINS and the position
        ends exactly once (no duplicate close, no long history)."""
        from app.workers import position_guard
        from app.services import execution
        monkeypatch.setattr(execution, "is_market_closed", lambda *a, **k: False)
        closed: list[str] = []
        broker = self._broker(sl=1.3000, volume=0.04)
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        # A thin partial_close spy that would fire TP1 if management ran.
        class _BoomPartial:
            def __init__(self):
                self.count = 0
            def __call__(self, ticket, vol):
                async def _coro():
                    self.count += 1
                    from app.integrations.brokers import OrderResult
                    return OrderResult(ok=True, message="partial")
                return _coro()
        partial_spy = _BoomPartial()
        broker.partial_close = partial_spy
        db = self._db(volume=0.04)
        summary = await position_guard.guard_once(
            db, broker, _SilentNotifier(),
            settings=self._settings(breakeven_trigger_r=1.0, trail_atr_mult=2.0,
                                    partial_close_pct=50, partial_trigger_r=1.0))
        assert closed == ["T1"] and summary["closed"] == 1
        assert partial_spy.count == 0  # discretionary step never ran
        assert summary["partial_closed"] == 0

    @pytest.mark.asyncio
    async def test_rehydrate_carries_opened_at(self):
        """rehydrate_book must restore opened_at from created_at — otherwise a
        restart resets the time-stop clock and stale trades live forever."""
        from app.workers import position_guard

        class BookBroker:
            def __init__(self):
                self._positions = {}
                self._seq = 0

        old = datetime.now(timezone.utc) - timedelta(days=9)
        db = FakeDatabase(rows={"paper_trades": [
            {"id": "p1", "ticket": "PAPER-000007", "asset": "EURUSD",
             "status": "open", "direction": "buy", "volume": 0.01,
             "entry_price": 1.1615, "user_id": "u1",
             "created_at": old.isoformat()}]})
        broker = BookBroker()
        await position_guard.rehydrate_book(db, broker)
        pos = broker._positions["PAPER-000007"]
        assert pos.opened_at is not None
        assert (datetime.now(timezone.utc) - pos.opened_at).days >= 8


# ---------------------------------------------------------------------------
# Gold Guard — feed-outage safety (Task 8: XAUUSD without a fresh trusted
# quote is skipped for ALL price-based actions, reported as feed_unavailable)
# ---------------------------------------------------------------------------
class TestGoldGuardOutage:
    """Feed-outage safety: no trusted gold quote → no gold exits.

    All gold exits (SL/TP close, breakeven/trailing, partial, Smart Exit,
    emergency) require quotes.trusted_quote("XAUUSD"). Without it the asset
    is skipped for the cycle (skip_assets "XAUUSD:feed_unavailable") and the
    existing risk-warning path fires once per outage. Offline: trusted_quote
    is monkeypatched, never the network.
    """

    @pytest.fixture(autouse=True)
    def _no_network(self, monkeypatch):
        """Live gold mark beyond SL; blind Smart Exit; market OPEN."""
        async def fake_spot(assets, **_kw):
            out = {}
            for a in assets:
                out[a] = 2380.0 if str(a).upper() == "XAUUSD" else 1.2500
            return out, {}

        async def fake_snaps(assets, **_kw):
            return {}

        monkeypatch.setattr(position_guard.quotes, "fetch_spot_prices",
                            fake_spot)
        monkeypatch.setattr(position_guard.quotes, "fetch_all_snapshots",
                            fake_snaps)
        from app.services import execution
        monkeypatch.setattr(execution, "is_market_closed",
                            lambda *a, **k: False)
        warned = getattr(position_guard, "_GOLD_FEED_OUTAGE_WARNED", None)
        if warned is not None:
            warned.clear()
        yield
        warned = getattr(position_guard, "_GOLD_FEED_OUTAGE_WARNED", None)
        if warned is not None:
            warned.clear()

    def _gold_broker(self, **overrides):
        from app.integrations.brokers import Position
        closed: list[str] = []
        moved: list[float] = []
        partials: list[float] = []
        broker = SimpleNamespace()
        broker._positions = {"GX": Position(
            ticket="GX", user_id="u1", asset="XAUUSD", direction="BUY",
            volume=0.02, entry_price=2400.0, stop_loss=2390.0,
            take_profit=2450.0, current_price=2400.0)}
        broker.all_positions = lambda: _AsyncList(list(broker._positions.values()))
        broker.mark_price = lambda ticket: _AsyncFloat(2400.0)
        broker.quote = lambda asset: _AsyncFloat(0.0)
        broker.close_position = lambda ticket: _AsyncClosedWith(closed, ticket)
        broker.modify_stop_loss = lambda ticket, sl: _AsyncModifySL(moved, sl)
        broker.partial_close = lambda ticket, vol: _AsyncPartial(partials, vol)
        broker.calls = {"closed": closed, "moved": moved, "partials": partials}
        return broker

    def _gold_db(self):
        return FakeDatabase(rows={"paper_trades": [
            {"id": "g1", "ticket": "GX", "asset": "XAUUSD", "status": "open",
             "direction": "buy", "volume": 0.02, "entry_price": 2400.0,
             "stop_loss": 2390.0, "take_profit": 2450.0,
             "partial_done": False}]})

    def _settings(self, **overrides):
        from app.models.schemas import AppSettings
        s = AppSettings()
        for k, v in overrides.items():
            setattr(s, k, v)
        return s

    @pytest.mark.asyncio
    async def test_gold_guard_skips_stale_price_actions(self, monkeypatch):
        """Outage (trusted_quote → None), live mark beyond SL → no close,
        no SL move, no partial, no Smart Exit; skip recorded + warned once."""
        from app.workers import position_guard
        monkeypatch.setattr(position_guard.quotes, "trusted_quote",
                            lambda asset: None)
        broker = self._gold_broker()
        db = self._gold_db()
        notifier = _SilentNotifier(db=db)
        settings = self._settings(breakeven_trigger_r=1.0, trail_atr_mult=2.0,
                                  partial_close_pct=50, partial_trigger_r=1.0)
        s1 = await position_guard.guard_once(db, broker, notifier,
                                             settings=settings)
        # live 2380 ≤ SL 2390 would close — the outage must block it
        assert broker.calls["closed"] == []
        assert s1["closed"] == 0
        assert broker.calls["moved"] == []
        assert s1["moved_sl"] == 0
        assert broker.calls["partials"] == []
        assert s1["partial_closed"] == 0
        assert "XAUUSD:feed_unavailable" in s1["skip_assets"]
        assert db.rows["paper_trades"][0]["status"] == "open"
        warned = [m for _, t, m in notifier.sent if t == "risk_warning"]
        assert len(warned) == 1
        # second outage cycle → still blocked, still exactly one warning
        s2 = await position_guard.guard_once(db, broker, notifier,
                                             settings=settings)
        assert broker.calls["closed"] == []
        assert s2["closed"] == 0
        assert "XAUUSD:feed_unavailable" in s2["skip_assets"]
        assert len([m for _, t, m in notifier.sent
                    if t == "risk_warning"]) == 1

    @pytest.mark.asyncio
    async def test_gold_guard_resumes_when_trusted_quote_returns(self, monkeypatch):
        """Fresh quote beyond SL → the normal close fires again."""
        from app.workers import position_guard
        monkeypatch.setattr(position_guard.quotes, "trusted_quote",
                            lambda asset: None)
        broker = self._gold_broker()
        db = self._gold_db()
        notifier = _SilentNotifier(db=db)
        settings = self._settings(breakeven_trigger_r=0, trail_atr_mult=0,
                                  partial_close_pct=0)
        s1 = await position_guard.guard_once(db, broker, notifier,
                                             settings=settings)
        assert s1["closed"] == 0
        assert broker.calls["closed"] == []
        # feed recovers: a fresh trusted quote is available again
        monkeypatch.setattr(
            position_guard.quotes, "trusted_quote",
            lambda asset: SimpleNamespace(price=2380.0, bid=2379.9,
                                          ask=2380.1, spread=0.2,
                                          source="biquote",
                                          timestamp=0.0, age_seconds=1.0))
        s2 = await position_guard.guard_once(db, broker, notifier,
                                             settings=settings)
        assert broker.calls["closed"] == ["GX"]
        assert s2["closed"] == 1
        assert db.rows["paper_trades"][0]["status"] == "closed"
        assert db.rows["paper_trades"][0]["close_reason"] == "sl"


# ---------------------------------------------------------------------------
# Portfolio monitor — breach → pause + notify + equity snapshots
# ---------------------------------------------------------------------------
class _SilentNotifier:
    """Mimics NotificationService.notify: queues a notifications row (the
    daily digest's dedup marker) and records what was sent."""

    def __init__(self, db=None):
        self.db = db
        self.sent: list[tuple[str, str, str]] = []

    async def notify(self, user_id, ntype, message, **_kw):
        self.sent.append((user_id, ntype, message))
        if self.db is not None:
            # created_at mimics the Supabase default now() — the digest dedup
            # reads it back to decide "already sent today"
            self.db.insert("notifications", {
                "user_id": user_id, "channel": "line", "type": ntype,
                "message": message, "status": "pending",
                "created_at": datetime.now(timezone.utc).isoformat(),
            })
        return None


class TestPortfolioMonitor:
    def _db(self, closed_pnl=0.0, open_rows=0):
        rows = []
        if closed_pnl:
            rows.append({"id": "c1", "status": "closed", "pnl": closed_pnl,
                         "closed_at": datetime.now(timezone.utc).isoformat()})
        for i in range(open_rows):
            rows.append({"id": f"o{i}", "status": "open", "pnl": None,
                         "asset": "EURUSD", "direction": "buy", "volume": 0.01,
                         "entry_price": 1.1000, "stop_loss": 1.0900})
        return FakeDatabase(rows={"paper_trades": rows})

    def test_equity_includes_realized_pnl(self):
        from app.workers import portfolio_monitor
        db = self._db(closed_pnl=250.0)
        assert portfolio_monitor._equity(db, 10_000.0) == pytest.approx(10_250.0)

    def test_equity_snapshot_written_once_per_day(self):
        from app.workers import portfolio_monitor
        db = self._db()
        assert portfolio_monitor._write_equity_snapshot(db, "demo", 10_000.0) is True
        assert len(db.rows["equity_snapshots"]) == 1
        # same day again → update, not a second row
        assert portfolio_monitor._write_equity_snapshot(db, "demo", 10_100.0) is False
        assert len(db.rows["equity_snapshots"]) == 1
        assert db.rows["equity_snapshots"][0]["equity"] == pytest.approx(10_100.0)

    @pytest.mark.asyncio
    async def test_breach_pauses_and_notifies(self, monkeypatch):
        """Limit breach → set_pause(True) + risk_warning notify (the dead-code
        bug fix: previously the alert was built but never sent)."""
        from app.workers import portfolio_monitor
        from app.services import execution

        db = self._db(closed_pnl=-950.0)  # -9.5% of 10k → breaches 8% monthly
        called = {}

        def fake_set_pause(_db, paused, reason):
            called["paused"] = paused
            called["reason"] = reason
            return SimpleNamespace(paused=paused, reason=reason)

        monkeypatch.setattr(execution, "set_pause", fake_set_pause)
        notifier = _SilentNotifier()
        # production runs monitor_once via asyncio.to_thread (sync context →
        # the asyncio.run notify path completes before returning)
        out = await asyncio.to_thread(
            portfolio_monitor.monitor_once, db, None, notifier)
        assert out["breach"] is True
        assert called.get("paused") is True
        assert "risk engine" in (called.get("reason") or "")
        assert any(t == "risk_warning" for _, t, _ in notifier.sent)
        # audit trail row written
        assert any(t == "risk_events" for t, _ in db.inserted)

    @pytest.mark.asyncio
    async def test_no_breach_no_pause(self, monkeypatch):
        from app.workers import portfolio_monitor
        from app.services import execution

        db = self._db(closed_pnl=150.0)
        called = {}

        def fake_set_pause(_db, paused, reason):
            called["paused"] = paused
            return SimpleNamespace(paused=paused, reason=reason)

        monkeypatch.setattr(execution, "set_pause", fake_set_pause)
        out = await asyncio.to_thread(
            portfolio_monitor.monitor_once, db, None, _SilentNotifier())
        assert out["breach"] is False
        assert called == {}
        # equity snapshot still written on healthy cycles
        assert any(t == "equity_snapshots" for t, _ in db.inserted)


# ---------------------------------------------------------------------------
# Calendar sync — populates the economic_calendar table for the news gate
# ---------------------------------------------------------------------------
class TestCalendarSync:
    def test_build_upcoming_events_deterministic(self):
        from app.workers import calendar_sync
        # 2026-09-05 is a Saturday → first Friday Sept = 4th (past), next NFP
        # = Oct 2nd; CPI day_13 → Sep 13; FOMC day_18 → Sep 18
        now = datetime(2026, 9, 5, 12, 0, tzinfo=timezone.utc)
        events = calendar_sync.build_upcoming_events(now)
        names = [e["event"] for e in events]
        assert "CPI" in names and "FOMC" in names
        assert all(e["impact"] == "high" for e in events)
        assert all(e["event_time"] > now.isoformat() for e in events)

    def test_sync_inserts_and_dedups(self):
        from app.workers import calendar_sync
        db = FakeDatabase()
        out1 = calendar_sync.sync_once(db)
        assert out1["inserted"] >= 1
        assert any(t == "economic_calendar" for t, _ in db.inserted)
        # second run → nothing new (dedup by event+event_time)
        out2 = calendar_sync.sync_once(db)
        assert out2["inserted"] == 0

    def test_sync_never_raises_on_db_failure(self):
        from app.workers import calendar_sync
        db = FakeDatabase(fail_tables={"economic_calendar"})
        out = calendar_sync.sync_once(db)  # must not raise
        assert "inserted" in out


# ---------------------------------------------------------------------------
# Daily digest — once per UTC day, idempotent
# ---------------------------------------------------------------------------
class TestDailyDigest:
    def _db(self):
        now = datetime.now(timezone.utc)
        return FakeDatabase(rows={"paper_trades": [
            {"id": "c1", "status": "closed", "pnl": 120.0,
             "closed_at": (now - timedelta(days=1)).isoformat()},
            {"id": "c2", "status": "closed", "pnl": -50.0,
             "closed_at": (now - timedelta(days=1)).isoformat()},
            {"id": "o1", "status": "open", "pnl": None, "asset": "EURUSD",
             "direction": "buy", "volume": 0.01, "entry_price": 1.1000},
        ]})

    def test_build_digest_contains_sections(self):
        from app.workers import daily_digest
        db = self._db()
        msg = daily_digest.build_digest(db, 10_070.0, 10_000.0)
        assert "Daily Digest" in msg
        assert "+70.00" in msg  # yesterday PnL 120 - 50
        assert "ไม้เปิดค้าง" in msg

    @pytest.mark.asyncio
    async def test_send_once_dedups_per_day(self):
        from app.workers import daily_digest
        db = self._db()
        notifier = _SilentNotifier(db)
        out1 = await daily_digest.send_digest_once(db, notifier)
        assert out1["sent"] is True
        assert any(t == "daily_digest" for _, t, _ in notifier.sent)
        # the queued notifications row IS the dedup marker
        assert any(t == "notifications" for t, _ in db.inserted)
        # second call same day → skipped (dedup reads the notifications table)
        out2 = await daily_digest.send_digest_once(db, notifier)
        assert out2["sent"] is False
        assert out2["reason"] == "already sent today"

    @pytest.mark.asyncio
    async def test_send_once_db_unavailable(self):
        from app.workers import daily_digest

        class NoDb:
            available = False

            def select(self, *a, **k):
                return []

        out = await daily_digest.send_digest_once(NoDb(), _SilentNotifier())
        assert out["sent"] is False


# ---------------------------------------------------------------------------
# Scheduler watchdog — auto_trader must carry timeout_s=50 (P0 prod unblock)
# ---------------------------------------------------------------------------
class TestSchedulerWatchdog:
    def test_auto_trader_has_watchdog(self):
        """auto_trader registration must carry timeout_s=50 (same as
        position_guard) so an overrunning tick trips the watchdog instead of
        piling up behind max_instances."""
        import re
        from pathlib import Path
        src = (Path(__file__).resolve().parent.parent
               / "app" / "main.py").read_text(encoding="utf-8")
        assert re.search(r'"auto_trader"\s*,\s*timeout_s\s*=\s*50', src), (
            'auto_trader _safe(...) registration must carry timeout_s=50')
