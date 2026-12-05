"""Closed market: monitor must mark open positions at the last price before
the close (persisted in quote_api_logs) instead of falling back to entry —
otherwise unrealized PnL collapses to 0.00 while the market is shut.
"""
from __future__ import annotations

import pytest

from app.integrations import quotes
from app.models.schemas import AppSettings
from app.services import execution as execution_mod
from tests.test_workers import FakeDatabase


@pytest.fixture(autouse=True)
def _clear_price_caches():
    """Feed caches are module-level; each test must start cold."""
    quotes._last_close_cache.clear()
    quotes._display_cache.clear()
    quotes._quote_cache.clear()
    execution_mod._conv_rates_cache.clear()


class _Broker:
    async def all_positions(self):
        return []


def test_last_close_prices_pick_newest_success_per_asset() -> None:
    """Only successful, finite, positive rows count; newest per asset wins."""
    quotes._last_close_cache.clear()
    db = FakeDatabase(rows={"quote_api_logs": [
        {"asset": "EURUSD", "status": "success", "price": 1.0800,
         "created_at": "2026-11-20T10:00:00+00:00"},
        {"asset": "EURUSD", "status": "success", "price": 1.0900,
         "created_at": "2026-11-28T16:55:00+00:00"},
        {"asset": "EURUSD", "status": "error", "price": 1.2000,
         "created_at": "2026-11-28T16:59:00+00:00"},
        {"asset": "GBPUSD", "status": "success", "price": -1.0,
         "created_at": "2026-11-28T16:59:00+00:00"},
        {"asset": "USDJPY", "status": "success", "price": 159.5,
         "created_at": "2026-11-28T16:58:00+00:00"},
    ]})

    got = quotes.fetch_last_close_prices(db, ["EURUSD", "GBPUSD", "USDJPY"])

    assert got == {"EURUSD": 1.0900, "USDJPY": 159.5}


def _rows(now: str = "2026-11-28T12:00:00+00:00") -> dict:
    return {
        "paper_trades": [{
            "id": "o1", "ticket": "PAPER-EURUSD", "asset": "EURUSD",
            "direction": "BUY", "volume": 0.01, "entry_price": 1.0800,
            "stop_loss": 1.0750, "take_profit": None,
            "status": "open", "source": "auto", "created_at": now,
        }],
        # Last print before the Friday close = 1.0900 (newest row wins).
        "quote_api_logs": [
            {"asset": "EURUSD", "status": "success", "price": 1.0850,
             "created_at": "2026-11-27T15:00:00+00:00"},
            {"asset": "EURUSD", "status": "success", "price": 1.0900,
             "created_at": "2026-11-28T16:55:00+00:00"},
            {"asset": "GBPUSD", "status": "success", "price": 1.3000,
             "created_at": "2026-11-28T16:59:00+00:00"},
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["closed", "preopen"])
async def test_monitor_closed_market_uses_last_logged_price(
        monkeypatch, mode) -> None:
    """Cold feed caches + shut market → last logged print marks the position."""
    async def no_display(assets, **_kw):
        # Closed market, service restarted: no in-memory display cache.
        return {}, {}, {str(a).upper(): "market closed — no cached quote"
                        for a in assets}

    async def no_snapshots(assets, **_kw):
        return {}

    async def no_spot(*_a, **_kw):
        raise AssertionError("no network price fetch while market closed")

    monkeypatch.setattr(execution_mod.quotes, "fetch_display_prices", no_display)
    monkeypatch.setattr(execution_mod.quotes, "fetch_all_snapshots", no_snapshots)
    monkeypatch.setattr(execution_mod.quotes, "fetch_spot_prices", no_spot)
    monkeypatch.setattr(execution_mod.quotes, "price_fetch_mode",
                        lambda now=None: mode)

    db = FakeDatabase(rows=_rows())
    snap = await execution_mod.monitor_snapshot(db, _Broker(), AppSettings())

    assert len(snap.open_positions) == 1
    pos = snap.open_positions[0]
    assert pos.current_price == pytest.approx(1.0900)
    # 0.01 lot × (1.0900 - 1.0800) × 100 000 = +$10.00
    assert pos.unrealized_pnl == pytest.approx(10.00)


@pytest.mark.asyncio
async def test_last_close_never_overrides_fresh_display_rate(monkeypatch) -> None:
    """A fresh conversion leg from the display batch wins over a logged one."""
    now = "2026-11-28T12:00:00+00:00"
    rows = {
        "paper_trades": [{
            "id": "o1", "ticket": "PAPER-USDJPY", "asset": "USDJPY",
            "direction": "BUY", "volume": 0.01, "entry_price": 159.00,
            "stop_loss": 158.50, "take_profit": None,
            "status": "open", "source": "auto", "created_at": now,
        }],
        "quote_api_logs": [{
            "asset": "JPYUSD", "status": "success", "price": 1 / 159.50,
            "created_at": "2026-11-28T16:55:00+00:00",
        }],
    }

    from app.integrations.quotes import DisplayQuote

    async def fresh_display(assets, **_kw):
        spots = {"USDJPY": 160.00, "JPYUSD": 1 / 160.00}
        prices, meta, failures = {}, {}, {}
        for a in assets:
            key = str(a).upper()
            if key not in spots:
                failures[key] = f"{key}: no feed"
                continue
            prices[key] = spots[key]
            meta[key] = DisplayQuote(price=spots[key], source="yahoo",
                                     age_seconds=1.0, market_state="open",
                                     stale=False)
        return prices, meta, failures

    async def no_snapshots(assets, **_kw):
        return {}

    monkeypatch.setattr(execution_mod.quotes, "fetch_display_prices", fresh_display)
    monkeypatch.setattr(execution_mod.quotes, "fetch_all_snapshots", no_snapshots)
    monkeypatch.setattr(execution_mod.quotes, "price_fetch_mode",
                        lambda now=None: "closed")

    db = FakeDatabase(rows=rows)
    snap = await execution_mod.monitor_snapshot(db, _Broker(), AppSettings())

    pos = snap.open_positions[0]
    assert pos.current_price == pytest.approx(160.00)
    # Raw +¥1000 converted at the FRESH leg: 1000 / 160 = +$6.25.
    # At the logged leg it would be 1000 / 159.50 = +$6.27.
    assert pos.unrealized_pnl == pytest.approx(6.25, abs=0.005)


@pytest.mark.asyncio
async def test_closed_market_never_inflates_pnl_from_mis_scaled_conv_log(
        monkeypatch) -> None:
    """A conv-leg row carrying the raw (un-inverted) price must not be used.

    Regression: prod CHFJPY showed +$279k because a JPYUSD log row carried
    the USDJPY price (160.5) and got seeded as the JPYUSD rate.
    """
    now = "2026-11-28T12:00:00+00:00"
    rows = {
        "paper_trades": [{
            "id": "o1", "ticket": "PAPER-CHFJPY", "asset": "CHFJPY",
            "direction": "SELL", "volume": 0.01, "entry_price": 190.6785,
            "stop_loss": 193.88228, "take_profit": 185.91034,
            "status": "open", "source": "auto", "created_at": now,
        }],
        "quote_api_logs": [
            {"asset": "CHFJPY", "status": "success", "price": 188.9395,
             "created_at": "2026-11-28T16:55:00+00:00"},
            {"asset": "JPYUSD", "status": "success", "price": 160.5,
             "created_at": "2026-11-28T16:55:00+00:00"},
        ],
    }

    async def no_display(assets, **_kw):
        return {}, {}, {str(a).upper(): "market closed - no cached quote"
                        for a in assets}

    async def no_snapshots(assets, **_kw):
        return {}

    async def no_spot(*_a, **_kw):
        raise AssertionError("no network price fetch while market closed")

    async def no_daily_ref(assets):
        return {}

    monkeypatch.setattr(execution_mod.quotes, "fetch_display_prices", no_display)
    monkeypatch.setattr(execution_mod.quotes, "fetch_all_snapshots", no_snapshots)
    monkeypatch.setattr(execution_mod.quotes, "fetch_spot_prices", no_spot)
    monkeypatch.setattr(execution_mod.quotes, "fetch_daily_reference_prices",
                        no_daily_ref)
    monkeypatch.setattr(execution_mod.quotes, "price_fetch_mode",
                        lambda now=None: "closed")

    db = FakeDatabase(rows=rows)
    snap = await execution_mod.monitor_snapshot(db, _Broker(), AppSettings())

    pos = snap.open_positions[0]
    assert pos.current_price == pytest.approx(188.9395)
    # No trusted conversion rate available -> must not fabricate a number.
    assert pos.unrealized_pnl is None


@pytest.mark.asyncio
async def test_closed_market_daily_reference_rate_makes_pnl_visible(
        monkeypatch) -> None:
    """A trusted daily conv rate (Frankfurter close) yields a real PnL."""
    now = "2026-11-28T12:00:00+00:00"
    rows = {
        "paper_trades": [{
            "id": "o1", "ticket": "PAPER-CHFJPY", "asset": "CHFJPY",
            "direction": "SELL", "volume": 0.01, "entry_price": 190.6785,
            "stop_loss": 193.88228, "take_profit": 185.91034,
            "status": "open", "source": "auto", "created_at": now,
        }],
        "quote_api_logs": [
            {"asset": "CHFJPY", "status": "success", "price": 188.9395,
             "created_at": "2026-11-28T16:55:00+00:00"},
        ],
    }

    async def no_display(assets, **_kw):
        return {}, {}, {str(a).upper(): "market closed - no cached quote"
                        for a in assets}

    async def no_snapshots(assets, **_kw):
        return {}

    async def no_spot(*_a, **_kw):
        raise AssertionError("no network price fetch while market closed")

    async def daily_ref(assets):
        return {"JPYUSD": 0.0062}

    monkeypatch.setattr(execution_mod.quotes, "fetch_display_prices", no_display)
    monkeypatch.setattr(execution_mod.quotes, "fetch_all_snapshots", no_snapshots)
    monkeypatch.setattr(execution_mod.quotes, "fetch_spot_prices", no_spot)
    monkeypatch.setattr(execution_mod.quotes, "fetch_daily_reference_prices",
                        daily_ref)
    monkeypatch.setattr(execution_mod.quotes, "price_fetch_mode",
                        lambda now=None: "closed")

    db = FakeDatabase(rows=rows)
    snap = await execution_mod.monitor_snapshot(db, _Broker(), AppSettings())

    pos = snap.open_positions[0]
    assert pos.current_price == pytest.approx(188.9395)
    # Raw +1739 JPY x 0.0062 = ~$10.8 (not $279k).
    assert pos.unrealized_pnl is not None
    assert abs(pos.unrealized_pnl) < 100
