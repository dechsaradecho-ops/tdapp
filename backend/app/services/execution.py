"""Execution layer — the ONE gate pipeline every order must pass.

Used by both the semi-auto /approve endpoint and the AutoTrader worker, so
the two paths can never drift apart:

    pause → kill switch → frequency → news → correlation → risk officer
    → position sizing (risk_to_lot) → broker.place_order → journal row

No order fires without a GateReport.allowed verdict. The gate defaults to
BLOCKING on engine errors (fail-safe): if a check cannot run, the trade is
refused, not waved through.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from app.api.routes.settings import get_app_settings, try_load_settings
from app.integrations.brokers import OrderRequest
from app.integrations import quotes
from app.models.schemas import (
    AppSettings,
    EconomicCalendarEngine,
    EconomicEvent,
    FrequencyEngine,
    G,
    GateReport,
    KillSwitchEngine,
    KillSwitchStatus,
    MonitorSnapshot,
    NewsRiskStatus,
    PauseStatus,
    PnlBreakdownAmounts,
    RiskOfficer,
    RiskProfile,
    S,
    SPREAD_SL_FLOOR_MULT,
    SessionEngine,
    TradeLimits,
    contract_value_for,
    convert_pnl_to_account,
    effective_min_confidence,
    effective_min_lot,
    effective_sl_tp,
    effective_spread,
    is_market_closed,
    market_closed_days_between,
    market_open_days_between,
    next_market_open,
    base_currency,
    pnl_conversion_asset,
    quote_currency,
    risk_to_lot,
    risk_to_lot_for,
    risk_usd_of_distance,
    sl_cap_below_spread,
    spread_sl_floor,
)

from app.services import signal_log
from app.core import config_validation, thesis_validation

log = logging.getLogger(__name__)

# Fixed demo user until multi-user auth lands (same id /approve already used).
DEFAULT_USER = "demo"


def settings_or_none(db) -> Optional[AppSettings]:
    """Strict settings read for SAFETY paths: None when the read FAILED.

    Safety callers (the kill switch) must be able to tell "the owner's row
    says 15%" apart from "I could not read the row at all". ``get_app_settings``
    collapses both into schema defaults (drawdown 10%), which is how the guard
    emergency-closed 6 positions at 13.25% against a 10% default on
    2026-09-22. Returns the AppSettings when a row was read (or legitimately
    absent → schema defaults), and None only on a genuine read failure.
    """
    return try_load_settings(db)

# Pending signals older than this leave the queue (marked 'expired') no matter
# which order_mode the platform is in — otherwise the signals page shows
# yesterday's entry prices forever in semi_auto/manual modes.
# Legacy alias — canonical value is AppSettings.signal_ttl_min (Settings page).
# Settings-aware paths resolve the LIVE value via G(settings, "signal_ttl_min").
SIGNAL_TTL_MIN = S("signal_ttl_min")


def expire_stale_pending_signals(db, ttl_min: Optional[float] = None) -> int:
    """Mark pending signals older than the signal TTL as expired.

    ``ttl_min`` overrides; otherwise the LIVE Settings value
    (``signal_ttl_min``) is read — never a literal here.
    Safe to call on every /signals/latest request — updates only rows that
    are actually stale, and degrades to 'rejected' when the DB lacks the
    009 migration's 'expired' enum value. Returns the number expired.
    """
    if ttl_min is None:
        try:
            ttl_min = float(G(try_load_settings(db), "signal_ttl_min"))
        except Exception:
            ttl_min = float(S("signal_ttl_min"))
    if not db or not getattr(db, "available", False) \
            or not callable(getattr(db, "select", None)):
        return 0
    now = datetime.now(timezone.utc)
    expired = 0
    try:
        pending = db.select("signals", filters={"approval": "pending"}, limit=200)
    except Exception:
        return 0
    for sig in pending:
        created = str(sig.get("created_at") or "")
        if not created:
            continue
        dt = _parse_dt(created)
        if dt is None:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if (now - dt).total_seconds() / 60 > ttl_min:
            update_if = getattr(db, "update_if", None)
            if callable(update_if):
                changed = update_if(
                    "signals", sig["id"], {"approval": "expired"},
                    {"approval": "pending"})
                if not changed:
                    changed = update_if(
                        "signals", sig["id"], {"approval": "rejected"},
                        {"approval": "pending"})
            else:
                changed = db.update("signals", sig["id"], {"approval": "expired"})
                if not changed:
                    changed = db.update(
                        "signals", sig["id"], {"approval": "rejected"})
            if not changed:
                continue
            expired += 1
            # Lifecycle log: pending past the TTL → never became an order.
            signal_log.log_event(
                db=db, event="expired", signal_id=str(sig.get("id") or ""),
                asset=str(sig.get("asset") or ""),
                direction=str(sig.get("direction") or ""),
                confidence=sig.get("confidence"), entry=sig.get("entry"),
                source="scanner",
                reason=(f"สัญญาณนี้ pending เกิน {ttl_min:g} นาที — "
                        "หมดอายุ ไม่ได้ใช้เปิดออเดอร์"))
    return expired


def is_stale(row: dict, max_age_min: Optional[float] = None) -> bool:
    """True when the row has a parseable created_at older than max_age_min.

    None → canonical AppSettings.signal_ttl_min.
    Rows without a parseable created_at (legacy/test data) are never stale —
    callers keep showing them rather than silently dropping history.
    """
    if max_age_min is None:
        max_age_min = S("signal_ttl_min")
    dt = _parse_dt(str(row.get("created_at") or ""))
    if dt is None:
        return False
    return (datetime.now(timezone.utc) - dt).total_seconds() / 60 > max_age_min


def expire_unbaselined_pending_signals(db) -> int:
    """One-shot deploy cleanup: expire pending signals with NO P0-5 baseline.

    Migration 045 added ``signals.baseline_*`` so the thesis gate can tell a
    Supertrend conflict (opposed from the start) from a flip (agreed, then
    flipped). Signals created BEFORE 045 carry NULL baselines; rather than let
    them be judged without that context, we expire them on deploy — they are
    short-lived anyway (SIGNAL_TTL_MIN = 30). Returns the number expired.
    """
    if not db or not getattr(db, "available", False) \
            or not callable(getattr(db, "select", None)):
        return 0
    try:
        pending = db.select("signals", filters={"approval": "pending"}, limit=200)
    except Exception:
        return 0
    expired = 0
    for sig in pending or []:
        if sig.get("baseline_supertrend_dir") is not None:
            continue  # already has a baseline (post-045 or backfilled)
        if not db.update("signals", sig["id"], {"approval": "expired"}):
            db.update("signals", sig["id"], {"approval": "rejected"})
        expired += 1
        signal_log.log_event(
            db=db, event="expired", signal_id=str(sig.get("id") or ""),
            asset=str(sig.get("asset") or ""),
            direction=str(sig.get("direction") or ""),
            confidence=sig.get("confidence"), entry=sig.get("entry"),
            source="scanner",
            reason=("สัญญาณก่อน migration 045 ไม่มีค่า baseline ของ thesis — "
                    "หมดอายุตอน deploy เพื่อให้ gate ตัดสินด้วยข้อมูลครบถ้วน"))
    return expired


def now_iso() -> str:
    """UTC timestamp for *_at stamps (signals.approved_at etc.)."""
    return datetime.now(timezone.utc).isoformat()


JOURNAL_INSERT = {
    "asset": "XAUUSD",  # sentinel replaced per trade; keeps insert contract explicit
}


# ---------------------------------------------------------------------------
# Trading-pause state (real kill switch)
# ---------------------------------------------------------------------------
def get_pause(db) -> PauseStatus:
    """Read the single trading_pause row (missing table/row → not paused)."""
    if not db or not getattr(db, "available", False) or not hasattr(db, "_client"):
        return PauseStatus()
    try:
        resp = db._client.table("trading_pause").select("*").eq("id", 1).limit(1).execute()
        rows = list(resp.data or [])
        if not rows:
            return PauseStatus()
        r = rows[0]
        return PauseStatus(
            paused=bool(r.get("paused")), reason=str(r.get("reason") or ""),
            paused_at=r.get("paused_at"),
        )
    except Exception as exc:
        log.error("get_pause failed: %s", exc)
        return PauseStatus()


def set_pause(db, paused: bool, reason: str = "") -> PauseStatus:
    """Upsert the trading_pause row (LINE /pause, /resume, API + UI)."""
    now = datetime.now(timezone.utc).isoformat()
    if db and getattr(db, "available", False) and hasattr(db, "_client"):
        try:
            db._client.table("trading_pause").upsert({
                "id": 1, "paused": paused, "reason": reason,
                "paused_at": now if paused else None, "updated_at": now,
            }).execute()
        except Exception as exc:
            log.error("set_pause failed: %s", exc)
    return PauseStatus(paused=paused, reason=reason,
                       paused_at=now if paused else None)


# ---------------------------------------------------------------------------
# Paper trade journal
# ---------------------------------------------------------------------------
# paper_trades.source CHECK (migration 007) only allowed 'auto' / 'approved'
# until migration 031 widened it to include 'extended'. When the widened check
# is not deployed yet, retry with the schema-safe label so an Extended order is
# NEVER lost from the journal (signal_logs keeps source='extended' for audit).
_JOURNAL_SOURCE_FALLBACK = {"extended": "approved"}


def record_trade(db, trade: dict[str, Any]) -> Optional[str]:
    """Insert one execution row into paper_trades. Returns the error (None = ok).

    WHY it returns the error: `Database.insert` swallows everything into a log
    line, so a rejected journal write used to be invisible — the order existed
    in the broker book + signal_logs + LINE, but NOT in paper_trades, and the
    /monitor page (which builds itself from paper_trades) never showed it.
    Prod 2026-09-11: `source='extended'` violated paper_trades_source_check
    (23514) so ticket PAPER-000041 (AUDCHF) never appeared on the monitor.
    """
    # Snapshot the levels the position was OPENED with — the monitor page
    # compares current SL/TP against these to badge moved levels (migration
    # 021). Missing keys (legacy callers/tests) just stay None.
    trade.setdefault("initial_stop_loss", trade.get("stop_loss"))
    trade.setdefault("initial_take_profit", trade.get("take_profit"))
    # Snapshot the ORIGINAL size (migration 048). `volume` becomes the
    # REMAINING size after a partial close, so without this the monitor
    # cannot show "closed / original" (0.01/0.02) on a scaled-out position.
    trade.setdefault("initial_volume", trade.get("volume"))

    raw = getattr(db, "insert_raw", None)
    if not callable(raw):  # very old fakes: no raw-error surface
        try:
            db.insert("paper_trades", trade)
        except Exception as exc:  # pragma: no cover
            log.error("record_trade failed: %s", exc)
            return str(exc)
        return None

    _row, err = raw("paper_trades", trade)
    if err and "paper_trades_source_check" in err:
        alt = _JOURNAL_SOURCE_FALLBACK.get(str(trade.get("source") or ""))
        if alt:
            log.warning(
                "paper_trades.source CHECK rejected '%s' — journaling as '%s' "
                "instead (run migration 031 to keep the exact label)",
                trade.get("source"), alt)
            _row, err = raw("paper_trades", {**trade, "source": alt})
    if err:
        log.error("record_trade FAILED for ticket %s — the position exists on "
                  "the broker but NOT in the journal (monitor will miss it): %s",
                  trade.get("ticket"), err)
    return err


def persist_sl_move(db, ticket: str, new_sl: float, reason: str) -> None:
    """Write a guard SL move back to the open paper_trades row.

    The guard moves the SL on the broker book (breakeven → trailing), but
    without this write the journal kept the ORIGINAL stop_loss — the monitor
    showed a stale SL and there was no way to badge "SL ถูกขยับ" (migration
    021). Never raises: a failed write only costs the badge, never the trade.
    """
    try:
        rows = db.select("paper_trades",
                         filters={"ticket": str(ticket or ""), "status": "open"},
                         limit=1)
        if rows:
            db.update("paper_trades", rows[0]["id"], {
                "stop_loss": round(float(new_sl), 5),
                "sl_moved_at": now_iso(),
                "sl_move_reason": str(reason or "")[:200],
            })
    except Exception as exc:
        log.error("persist_sl_move failed for %s: %s", ticket, exc)


def persist_tp_move(db, ticket: str, new_tp: float, reason: str) -> None:
    """Write a TP move back to the open paper_trades row (same as SL)."""
    try:
        rows = db.select("paper_trades",
                         filters={"ticket": str(ticket or ""), "status": "open"},
                         limit=1)
        if rows:
            db.update("paper_trades", rows[0]["id"], {
                "take_profit": round(float(new_tp), 5),
                "tp_moved_at": now_iso(),
                "tp_move_reason": str(reason or "")[:200],
            })
    except Exception as exc:
        log.error("persist_tp_move failed for %s: %s", ticket, exc)


def close_trade_rows(db, ticket: str, exit_price: float, pnl: float,
                     reason: str, asset: str = "", direction: str = "") -> None:
    """Mark the matching open paper_trades row closed after SL/TP/manual exit.

    `asset` / `direction` (optional, usually from the broker book) make the
    match STRICTER: ticket numbers are reused across restarts (`PaperBroker._seq`
    is in-memory), so a book holding a recycled ticket must never close the
    journal row of a DIFFERENT symbol — that would leave the real position open
    in the book while the monitor shows it closed (prod 2026-09-14: an open
    AUDCHF carrying the ticket an AUDNZD trade had closed with an hour earlier).

    A constraint only counts when BOTH sides carry a value (case-insensitive),
    so a row written before migration-era casing can still match. When the
    constraints are supplied and no open row satisfies them, this logs a
    WARNING and does nothing — fail-safe over closing the wrong trade.
    """
    want_asset = str(asset or "").strip().upper()
    want_dir = str(direction or "").strip().upper()
    try:
        # limit>1: a duplicate ticket (pre-038 history) must not hide the row
        # that actually matches the book.
        rows = db.select("paper_trades",
                         filters={"ticket": ticket, "status": "open"}, limit=5)
        row = None
        for cand in rows:
            if want_asset and str(cand.get("asset") or "").strip().upper() \
                    not in ("", want_asset):
                continue
            if want_dir and str(cand.get("direction") or "").strip().upper() \
                    not in ("", want_dir):
                continue
            row = cand
            break
        if row is None:
            if rows and (want_asset or want_dir):
                log.warning(
                    "close_trade_rows %s: book %s %s does not match the open "
                    "row(s) %s — refusing to close the wrong trade",
                    ticket, want_asset or "?", want_dir or "?",
                    [(r.get("asset"), r.get("direction")) for r in rows])
            return
        # Whole-trade totals (migration 055): a position closed in slices
        # banked part of its PnL at each partial (row.realized_pnl). The
        # journal row must carry the TOTAL — realized + this final slice —
        # and the CLOSED size back to the initial size, so a fully-closed
        # position reads N/N (prod 2026-09-29 PAPER-000120 showed 0.01/0.02
        # with pnl 1.62 while +3.05 sat only in signal_logs). Rows that never
        # partial-closed keep realized_pnl = 0 and behave as before.
        try:
            banked = float(row.get("realized_pnl") or 0)
        except (TypeError, ValueError):
            banked = 0.0
        init_vol = row.get("initial_volume") or row.get("volume")
        try:
            total_pnl = round(banked + float(pnl), 2) if pnl is not None \
                else (round(banked, 2) if banked else row.get("pnl"))
        except (TypeError, ValueError):
            log.error("close_trade_rows %s: bad pnl %r (banked %r)",
                      ticket, pnl, banked)
            return
        patch: dict = {
            "status": "closed", "exit_price": exit_price,
            "pnl": total_pnl, "close_reason": reason,
            "closed_at": datetime.now(timezone.utc).isoformat(),
        }
        if banked and init_vol:
            patch["volume"] = init_vol
        db.update("paper_trades", row["id"], patch)
    except Exception as exc:
        log.error("close_trade_rows failed: %s", exc)


def paper_cost_components(settings, asset: str, volume: float) -> tuple[float, float]:
    """(spread_cost, commission_cost) in the asset's QUOTE currency, >= 0.

    Split out of ``paper_exit_cost`` so the caller can show the gross move,
    the spread and the commission separately (requirement 7) and convert
    each into USD with the same rate. The spread term is a price quantity
    (quote currency per unit); the commission term is configured in USD per
    lot and is therefore already USD — the caller converts only the spread.
    Unknown settings / broken values → (0.0, 0.0). Never raises.
    """
    if settings is None:
        return 0.0, 0.0
    try:
        vol = abs(float(volume or 0.0))
    except (TypeError, ValueError):
        return 0.0, 0.0
    if vol <= 0:
        return 0.0, 0.0
    asset_u = str(asset or "").upper()
    try:
        exit_mult = float(getattr(settings, "paper_exit_spread_mult", 0.0) or 0.0)
    except (TypeError, ValueError):
        exit_mult = 0.0
    try:
        commission = float(getattr(settings, "paper_commission_per_lot", 0.0) or 0.0)
    except (TypeError, ValueError):
        commission = 0.0
    spread_cost = 0.0
    if exit_mult > 0:
        contract = PaperBrokerPnl.CONTRACT_SIZES.get(asset_u, 100_000.0)
        spread_cost = exit_mult * effective_spread(settings, asset_u) * vol * contract
    commission_cost = 2.0 * commission * vol if commission > 0 else 0.0
    return spread_cost, commission_cost


def paper_exit_cost(settings, asset: str, volume: float) -> float:
    """USD cost a real account pays on top of the paper gross PnL (>= 0).

    The entry side is ALREADY simulated: execute_signal fills at
    `apply_spread(entry, direction, effective_spread)` — the BUY pays half
    the spread, the SELL gives it up. Two costs were still missing, and
    without them paper PnL is optimistic (the audit found the two losers of
    the 7 closed prod trades lost less than a quarter of one spread):

      1. the EXIT half-spread — `paper_exit_spread_mult` scales it
         (0.5 completes the round trip at one full spread, >0.5 adds the
         slippage a stop-out suffers in a fast market, 0 disables it).
      2. commission — `paper_commission_per_lot` per side per standard lot
         (round turn = 2x).

    Deducted from the REALIZED number without touching the recorded exit
    price, so the journal stays comparable with the chart the user sees.
    Unknown settings / broken values -> 0.0. Never raises.

    NOTE (2026-09-22): this returns the sum in the asset's QUOTE currency —
    for USDJPY that is yen, not dollars. Prefer ``pnl_breakdown`` below,
    which converts everything into the account currency (USD).
    """
    spread_cost, commission_cost = paper_cost_components(settings, asset, volume)
    return spread_cost + commission_cost


def _finite_positive(value) -> float | None:
    """value → float when finite and > 0, else None (fail-closed helper)."""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not (v > 0) or v != v or v in (float("inf"), float("-inf")):
        return None
    return v


def pnl_conversion_rate(asset: str, rates: dict | None) -> float | None:
    """USD per 1 unit of ``asset``'s QUOTE currency, from a spot-rate map.

    ``rates`` is the trusted spot map ({SYMBOL: price}). For an XXXUSD pair
    (incl. XAUUSD) the answer is 1.0 — no lookup needed. For USDXXX / crosses
    the function needs ``<quote>USD`` and crosses it through USD when the
    direct symbol is absent:

        USDJPY → needs JPYUSD (= 1/USDJPY)
        GBPJPY → needs JPYUSD; if only GBPUSD and GBPJPY are known then
                 JPYUSD = GBPUSD / GBPJPY (GBP cancels)

    Returns None when no trustworthy rate can be derived (requirement 6:
    fail closed — never guess).
    """
    q = quote_currency(asset)
    if q is None:
        return None
    if q == "USD":
        return 1.0
    asset_u = str(asset or "").upper()
    r = _finite_positive((rates or {}).get(f"{q}USD"))
    if r is not None:
        return r
    # (c) invert the USD-quoted counterpart: CHFUSD = 1/USDCHF. Always a
    #     valid identity, and it rescues quotes whose ``<quote>USD`` leg is
    #     only published as a DAILY rate (CHFUSD, JPYUSD) while ``USD<quote>``
    #     is a live spot tick (USDCHF, USDJPY). Without this, CHF-quoted
    #     crosses (EURCHF/AUDCHF/CADCHF) showed no PnL at all.
    inv = _finite_positive((rates or {}).get(f"USD{q}"))
    if inv is not None:
        return 1.0 / inv
    base = asset_u[:3]
    # (a) invert the asset's OWN price — ONLY valid when the base is USD,
    #     because 1/USDXXX = XXX per USD = <quote>USD exactly. For a cross
    #     (e.g. GBPJPY) 1/GBPJPY is GBP-per-JPY, NOT a USD rate — never use it.
    if base == "USD":
        self_rate = _finite_positive((rates or {}).get(asset_u))
        if self_rate is not None:
            return 1.0 / self_rate
    # (b) cross through the base: JPYUSD = GBPUSD / GBPJPY (GBP cancels)
    if base and base != "USD":
        base_usd = _finite_positive((rates or {}).get(f"{base}USD"))
        self_rate = _finite_positive((rates or {}).get(asset_u))
        if base_usd is not None and self_rate is not None:
            return base_usd / self_rate
    return None


def pnl_breakdown(asset: str, direction: str, entry: float, mark: float,
                  volume: float, settings=None,
                  rates: dict | None = None) -> PnlBreakdownAmounts:
    """Gross / spread / commission / net PnL of one trade, ALL in USD.

    ``rates`` = trusted spot map used for the quote→USD conversion. When the
    rate cannot be established every field is None and
    ``conversion_unavailable`` is True, so the caller shows "—" instead of a
    fabricated dollar figure (fail-closed, requirement 6).
    """
    asset_u = str(asset or "").upper()
    try:
        vol = float(volume or 0.0)
    except (TypeError, ValueError):
        vol = 0.0
    contract = contract_value_for(asset_u)
    sign = 1.0 if str(direction or "").upper() == "BUY" else -1.0
    raw_gross = sign * (float(mark or 0.0) - float(entry or 0.0)) * vol * contract
    rate = pnl_conversion_rate(asset_u, rates)
    gross = convert_pnl_to_account(raw_gross, asset_u, rate)
    if gross is None:
        return PnlBreakdownAmounts(
            quote_currency=quote_currency(asset_u),
            conversion_rate=rate,
            conversion_unavailable=True)
    spread_raw, commission_raw = paper_cost_components(settings, asset_u, vol)
    # commission is configured USD/lot → already the account currency
    spread_usd = convert_pnl_to_account(abs(spread_raw), asset_u, rate) or 0.0
    commission_usd = abs(float(commission_raw or 0.0))
    return PnlBreakdownAmounts(
        gross=round(gross, 4),
        spread=round(spread_usd, 4),
        commission=round(commission_usd, 4),
        net=round(gross - spread_usd - commission_usd, 4),
        quote_currency=quote_currency(asset_u),
        conversion_rate=rate,
    )


# Conversion-leg cache (prod 2026-09-24): <quote>USD legs (CHFUSD, …)
# are slow-moving ratios used for PnL DISPLAY math, but the guard fetched
# them every 1-min cycle and burned the whole exchangerate-api.com monthly
# quota (HTTP 429 on every key). Legs now price from Yahoo-inverse first
# (see quotes._yahoo_inverse_symbol) and reuse here for 10 minutes —
# strictly better than n/a, and fail-closed is preserved (absent on miss).
_CONV_RATES_TTL = 600.0  # seconds
_conv_rates_cache: dict[str, tuple[float, float]] = {}  # leg → (mono_ts, price)


async def fetch_pnl_rates(assets, seed: dict | None = None) -> dict[str, float]:
    """Trusted spot map (asset + its ``<quote>USD`` leg) for PnL conversion.

    Centralises the one-shot fetch every caller would otherwise duplicate:
    ``sign × price_diff × lots × contract`` is in the QUOTE currency, so
    USDJPY closes need JPYUSD, GBPJPY needs GBPUSD (or the inverse of the
    asset itself for USD-quote legs). ``seed`` supplies prices already in
    hand (e.g. the monitor's marks) so only the missing legs are fetched.
    DAILY fallback rates are refused — they must never price a journal entry.
    Fail-soft: returns whatever is known, missing legs simply stay absent
    (the caller then computes None rather than a guessed dollar figure).
    """
    from app.integrations import quotes as _quotes
    out: dict[str, float] = {}
    for a, p in (seed or {}).items():
        try:
            pv = float(p or 0)
        except (TypeError, ValueError):
            continue
        if pv > 0:
            out[str(a).upper()] = pv
    assets_u = sorted({str(a or "").upper() for a in (assets or []) if a})
    need = {a for a in assets_u if a not in out}
    need_legs: set[str] = set()
    for a in assets_u:
        leg = pnl_conversion_asset(a)
        if leg and leg not in out:
            need.add(leg)
            need_legs.add(leg)
        # Also request the legs the cross-through fallbacks in
        # ``pnl_conversion_rate`` need, so a quote whose ``<quote>USD`` leg is
        # daily-only (CHFUSD, JPYUSD) can still be derived:
        #   • USD<quote>  → CHFUSD = 1/USDCHF          (inverse identity)
        #   • <base>USD   → CHFUSD = EURUSD / EURCHF   (cross through base)
        q = quote_currency(a)
        base = base_currency(a)
        if q and q != "USD":
            inv = f"USD{q}"
            if inv not in out:
                need.add(inv)
                need_legs.add(inv)
        if base and base != "USD":
            base_usd = f"{base}USD"
            if base_usd not in out:
                need.add(base_usd)
                need_legs.add(base_usd)
    # Conversion legs reuse the 10-min cache (slow ratios, display math) —
    # trade assets in `need` always fetch fresh (30 s spot cache inside).
    now = time.monotonic()
    for leg in list(need_legs):
        hit = _conv_rates_cache.get(leg)
        if hit is not None and now - hit[0] < _CONV_RATES_TTL:
            out[leg] = hit[1]
            need.discard(leg)
    if not need:
        return out
    try:
        prices, _fails = await _quotes.fetch_spot_prices(sorted(need))
    except Exception as exc:
        log.warning("fetch_pnl_rates: spot feed unavailable: %s", exc)
        return out
    for a, p in (prices or {}).items():
        if _quotes.spot_source(a) == "daily":
            continue  # a daily rate must never price a journal PnL
        try:
            pv = float(p or 0)
        except (TypeError, ValueError):
            continue
        if pv > 0:
            au = str(a).upper()
            out[au] = pv
            if au in need_legs:
                _conv_rates_cache[au] = (now, pv)
    return out


class PaperBrokerPnl:
    """PnL helper shared with the position guard (mirrors PaperBroker math).

    Volume is in lots: FX standard lot = 100,000 units, XAUUSD = 100 oz.
    Without the contract multiplier a 0.01-lot FX move of 100 pips would
    report PnL 0.10 instead of 100.00 — the monitor page showed PnL stuck
    at 0.00 because of this.

    CURRENCY (2026-09-22): ``sign × price_diff × lots × contract`` yields the
    QUOTE currency, NOT dollars. USDJPY 0.02 lots over 157.024→157.013 is ¥22
    and was stored as "$22". ``compute`` therefore converts to the account
    currency (USD) using ``rates`` (a trusted spot map) and returns **None**
    when no trustworthy rate exists — callers must show "no PnL" rather than
    a guessed number. Pass ``rates`` on every path that can price the
    position; legacy callers that omit it keep the old (unconverted) number
    only for XXXUSD assets, which need no conversion.

    `settings` (optional) deducts the paper execution costs described in
    `paper_exit_cost` above. Callers that only need a rough display number
    (unrealized equity, goal projection) may omit it; every REALIZED number
    that lands in the journal must pass it.
    """

    CONTRACT_SIZES = {"XAUUSD": 100.0}  # everything else defaults to FX 100k

    @staticmethod
    def gross_compute(pos, asset: str | None = None) -> float:
        """Raw gross PnL in the asset's QUOTE currency (no conversion)."""
        sign = 1 if pos.direction == "BUY" else -1
        asset_u = str(asset or getattr(pos, "asset", "") or "").upper()
        contract = PaperBrokerPnl.CONTRACT_SIZES.get(asset_u, 100_000.0)
        return sign * (pos.current_price - pos.entry_price) * pos.volume * contract

    @staticmethod
    def compute(pos, settings=None, asset: str | None = None,
                rates: dict | None = None) -> float | None:
        """Net PnL in the ACCOUNT currency (USD); None when unconvertible.

        ``rates`` (trusted spot map) drives the quote→USD conversion. When it
        is omitted the legacy behaviour is kept for XXXUSD assets (which need
        no conversion) but a non-USD-quote asset returns None rather than a
        wrong dollar figure — the caller must handle None.
        """
        return PaperBrokerPnl.breakdown(pos, settings=settings, asset=asset,
                                       rates=rates).net

    @staticmethod
    def breakdown(pos, settings=None, asset: str | None = None,
                  rates: dict | None = None) -> PnlBreakdownAmounts:
        """Gross / spread / commission / net, ALL in USD (None if unconvertible)."""
        asset_u = str(asset or getattr(pos, "asset", "") or "").upper()
        return pnl_breakdown(
            asset_u, str(getattr(pos, "direction", "") or ""),
            float(getattr(pos, "entry_price", 0.0) or 0.0),
            float(getattr(pos, "current_price", 0.0) or 0.0),
            float(getattr(pos, "volume", 0.0) or 0.0),
            settings=settings, rates=rates)


# ---------------------------------------------------------------------------
# News gate (calendar rows → NewsRiskStatus)
# ---------------------------------------------------------------------------
def _news_risk(db, s: AppSettings, rows: list[dict] | None = None) -> NewsRiskStatus:
    """Calendar rows → NewsRiskStatus. Pass pre-fetched rows to skip the read
    (shared per-cycle build); None reads as before."""
    try:
        if rows is None:
            rows = db.select("economic_calendar", limit=50)
    except Exception:
        rows = []
    now = datetime.now(timezone.utc)
    events: list[EconomicEvent] = []
    for r in rows:
        t = r.get("event_time")
        if isinstance(t, str):
            try:
                t = datetime.fromisoformat(t.replace("Z", "+00:00"))
            except ValueError:
                t = None
        if isinstance(t, datetime) and t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        events.append(EconomicEvent(
            event=r["event"], currency=r.get("currency", "USD"),
            time_utc=t, impact=r.get("impact", "high")))
    return EconomicCalendarEngine(block_minutes=s.news_block_minutes).news_risk(events, now)


# ---------------------------------------------------------------------------
# Loss percentages for the kill switch (from paper_trades journal)
# ---------------------------------------------------------------------------
def _loss_pcts(db, capital: float) -> tuple[float, float, float]:
    """(daily, weekly, monthly) loss % — positive number = losing money."""
    try:
        rows = db.select("paper_trades", filters={"status": "closed"}, limit=500)
    except Exception:
        rows = []
    now = datetime.now(timezone.utc)
    cutoff_day = now - timedelta(days=1)
    cutoff_week = now - timedelta(days=7)
    cutoff_month = now - timedelta(days=30)

    def pnl_since(cut: datetime) -> float:
        total = 0.0
        for r in rows:
            raw = r.get("closed_at") or r.get("created_at")
            if not raw:
                continue
            try:
                dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt >= cut:
                total += float(r.get("pnl") or 0)
        return total

    if capital <= 0:
        return 0.0, 0.0, 0.0
    daily, weekly, monthly = (pnl_since(c) for c in (cutoff_day, cutoff_week, cutoff_month))
    return (max(0.0, -daily / capital * 100),
            max(0.0, -weekly / capital * 100),
            max(0.0, -monthly / capital * 100))


# ---------------------------------------------------------------------------
# Equity curve — daily snapshots power the REAL drawdown (kill switch)
# ---------------------------------------------------------------------------
def equity_drawdown_pct(db, capital: float) -> float:
    """Peak-to-current drawdown % from equity_snapshots (0.0 without data).

    The kill switch used to hardcode drawdown_pct=0.0 because there was no
    equity history; with daily snapshots (portfolio_monitor writes one per
    cycle) the drawdown gate finally works. Falls back to 0.0 when the table
    is missing/empty so old DBs keep behaving as before.

    Ordering is by snapshot_date (NOT created_at — the monitor rewrites
    today's row in place so created_at order can put a stale row first).
    Stale peaks from an older capital regime are clamped: snapshots above
    3x current capital are ignored so a 10k→100 capital change can't read
    99% drawdown forever (prod 2026-09-09: peak 10k vs equity ~100).
    """
    if not db or not getattr(db, "available", False) or capital <= 0:
        return 0.0
    try:
        rows = db.select("equity_snapshots", order="snapshot_date", desc=True,
                         limit=400)
    except Exception:
        return 0.0
    if not rows:
        return 0.0
    equities = [float(r.get("equity") or 0) for r in rows
                if r.get("equity") is not None]
    if not equities:
        return 0.0
    current = equities[0]  # rows are newest-first by snapshot_date
    if current <= 0:
        return 0.0
    # Ignore stale peaks from a previous capital regime (reseed/reset leaves
    # one row at the new capital; older 10k-era rows would fake 99% DD).
    sane = [v for v in equities if v <= current * S("equity_stale_peak_mult")] or [current]
    peak = max(sane)
    if peak <= 0:
        return 0.0
    return max(0.0, (peak - current) / peak * 100.0)


# ---------------------------------------------------------------------------
# Avg hold — SINGLE shared definition (guard Smart Exit + monitor share this)
# ---------------------------------------------------------------------------
# Sample hygiene (2026-09-11). WHY it exists: this average is multiplied by
# no_behind_hold_mult to build the NO-POSITION-LEFT-BEHIND threshold, so a
# tiny or degenerate sample does not just skew a display — it mass-closes
# live positions. Prod incident: only 2 trades had ever closed, one of them
# held 60 SECONDS (a stats-reset artifact), so the average came out 0.43
# days → floored to 0.5 → threshold 2.5 days → the three 2.8-day-old
# positions were all closed in ONE guard cycle. Dropping that 60s row gives
# 0.87 → threshold 4.35 days → none of them would have closed.
# Legacy aliases — canonical values are the AppSettings fields
# avg_hold_min_span_days / avg_hold_min_sample / avg_hold_fallback_days.
_AVG_HOLD_MIN_SPAN_DAYS = S("avg_hold_min_span_days")   # ~72 min — shorter = artifact, not a hold
_AVG_HOLD_MIN_SAMPLE = S("avg_hold_min_sample")         # fewer usable rows than this = not a sample
_AVG_HOLD_FALLBACK_DAYS = S("avg_hold_fallback_days")    # neutral default while the sample is thin


def avg_hold_days(db, closed_rows: list[dict] | None = None) -> float:
    """Mean open→close span in TRADING days from closed paper_trades (4.0
    fallback).

    SINGLE shared definition — guard and monitor MUST call this (guard with
    no args, monitor with its already-fetched closed_rows) so the
    left_behind threshold can never drift apart. Rows without a realized
    pnl are ignored on every path: the monitor pre-filters them and the
    guard's own query cannot express IS NOT NULL, so the filter lives here.

    Spans below _AVG_HOLD_MIN_SPAN_DAYS are dropped and fewer than
    _AVG_HOLD_MIN_SAMPLE usable rows returns the neutral fallback, so a
    thin/degenerate sample can never shrink the left_behind threshold.
    Never raises.

    WHY trading days (2026-09-19): the span feeds left_behind_days, which is
    an age threshold — "how long has the market been open to this trade".
    Counting the weekend inflated every span by ~2 days, which pushed the
    average up and dragged the threshold up with it, so the rule drifted
    further from the time stop it is capped by. Weekend closure is now
    subtracted via the shared schemas.market_open_days_between.
    """
    try:
        rows = closed_rows
        if rows is None:
            try:
                rows = db.select("paper_trades", filters={"status": "closed"},
                                 limit=500)
            except Exception:
                rows = []
        spans: list[float] = []
        for r in rows or []:
            if r.get("pnl") is None:
                continue
            c = _parse_dt(r.get("created_at"))
            x = _parse_dt(r.get("closed_at"))
            if c and x:
                span = max(0.0, market_open_days_between(c, x))
                if span >= _AVG_HOLD_MIN_SPAN_DAYS:
                    spans.append(span)
        if len(spans) >= _AVG_HOLD_MIN_SAMPLE:
            return round(sum(spans) / len(spans), 2)
    except Exception:
        pass
    return _AVG_HOLD_FALLBACK_DAYS


def partial_realized_pnl(db, ticket: str) -> float | None:
    """Sum the realized PnL of a ticket's PARTIAL closes (signal-logs).

    WHY (2026-09-23): a position that was scaled out and then closed by the
    guard (or force-closed) can end up with `paper_trades.pnl = NULL` — the
    realized money lives only in the `closed` signal-log rows of each slice.
    The monitor's closed-trades table then showed "-" for a trade that really
    made money (prod AUDNZD PAPER-000080: 4 slices, one logged +2.98).

    Returns the summed slice PnL, or None when there is nothing to sum (no
    logs, or no slice carried a pnl). Never raises.
    """
    try:
        if not ticket:
            return None
        logs = db.select("signal_logs",
                         filters={"ticket": str(ticket), "event": "closed"},
                         order="created_at", limit=100)
        vals = [float(l["pnl"]) for l in (logs or [])
                if l.get("pnl") is not None]
        return round(sum(vals), 2) if vals else None
    except Exception as exc:
        log.debug("partial_realized_pnl(%s) failed: %s", ticket, exc)
        return None


# ---------------------------------------------------------------------------
# Realized stats — SINGLE shared definition (monitor + stats-reset share this)
# ---------------------------------------------------------------------------
def realized_stats(rows: list[dict],
                   closed_rows: list[dict] | None = None) -> dict:
    """MonitorStats fields describing REALIZED performance, in one place.
    WHY (2026-09-11): these used to be computed from `created_at` — the day a
    trade was OPENED — in two hand-kept copies (execution.monitor_snapshot and
    trading._fresh_stats). A position closed today but opened last week landed
    in no window at all, so the monitor showed "PnL วันนี้ $0.00" right after
    three trades realized −6.26 USD. Now every window is measured at
    `closed_at`, which is what the labels promise:
      เทรดวันนี้   = trades CLOSED today      PnL วันนี้ = realized today
      เทรด 7 วัน   = trades closed in 7 days   PnL 7 วัน  = realized in 7 days
      PnL รวม      = realized over all closed rows
    The panel sits next to "ไม้ที่ปิดแล้ว" + Win Rate (both realized), so the
    whole card now shares one basis.

    NOTE: the frequency gate's own `trades_today` (max_trades_daily) is a
    different counter and still counts trades OPENED today — do not unify it
    with this one.

    `closed_rows` may be passed pre-filtered (monitor already has it); rows
    without a realized pnl are always excluded so wins/win-rate stay honest.
    Never raises.
    """
    closed = [r for r in (closed_rows if closed_rows is not None else rows)
              if r.get("status") == "closed" and r.get("pnl") is not None]
    try:
        now = datetime.now(timezone.utc)
        today = now.date()
        week_ago = now - timedelta(days=7)

        def closed_at(r: dict) -> Optional[datetime]:
            return _parse_dt(r.get("closed_at"))

        today_rows = [r for r in closed
                      if (c := closed_at(r)) and c.date() == today]
        week_rows = [r for r in closed
                     if (c := closed_at(r)) and c >= week_ago]
        wins = [r for r in closed if float(r.get("pnl") or 0) > 0]

        def pnl(items: list[dict]) -> float:
            return round(sum(float(r.get("pnl") or 0) for r in items), 2)

        return {
            "trades_today": len(today_rows),
            "trades_week": len(week_rows),
            "closed_count": len(closed),
            "win_rate": (round(len(wins) / len(closed) * 100, 1)
                         if closed else 0.0),
            "pnl_today": pnl(today_rows),
            "pnl_week": pnl(week_rows),
            "pnl_total": pnl(closed),
        }
    except Exception as exc:
        log.error("realized_stats failed: %s", exc)
        return {"trades_today": 0, "trades_week": 0, "closed_count": 0,
                "win_rate": 0.0, "pnl_today": 0.0, "pnl_week": 0.0,
                "pnl_total": 0.0}


# ---------------------------------------------------------------------------
# Peak equity — SINGLE shared definition (monitor / chat / kill share this)
# ---------------------------------------------------------------------------
def peak_equity(db, capital: float, equity: float) -> float:
    """Historical peak equity — snapshots peak, never just max(capital, equity).

    The old max(capital, equity) zeroed drawdown after a profitable run
    (e.g. 10k → 12k → 11k showed 0% instead of 8.3% from the 12k peak).
    Falls back to max(capital, equity) when the table is missing/empty.
    Never raises.
    """
    peak = max(capital, equity)
    try:
        if not db or not getattr(db, "available", False):
            return peak
        rows = db.select("equity_snapshots", limit=400)
        base = max(capital, equity)
        for r in rows or []:
            try:
                v = float(r.get("equity") or 0)
                # Same stale-regime clamp as equity_drawdown_pct: ignore
                # snapshots from an older capital era (>equity_stale_peak_mult × base).
                if v > peak and v <= base * S("equity_stale_peak_mult"):
                    peak = v
            except Exception:
                continue
    except Exception:
        pass
    return peak


# ---------------------------------------------------------------------------
# Kill-switch — SINGLE shared evaluation (gate / guard / monitor share this)
# ---------------------------------------------------------------------------
def kill_metrics(db, capital: float) -> tuple[float, float, float, float]:
    """(daily, weekly, monthly, drawdown) loss % — ONE definition.

    Used by evaluate_kill AND by the owner-confirmed limit expansion flow
    (app/services/limit_expand.py). A LINE prompt that quotes a drawdown the
    kill switch disagrees with would be worse than no prompt at all, so both
    read the numbers from here.
    """
    daily, weekly, monthly = _loss_pcts(db, capital)
    return daily, weekly, monthly, equity_drawdown_pct(db, capital)


def evaluate_kill(db, s: AppSettings,
                  broker_connected: bool = True,
                  market_data_ok: bool = True,
                  ai_provider_ok: bool = True,
                  execution_ok: bool = True,
                  settings_confirmed: bool = True) -> KillSwitchStatus:
    """One kill-switch path for the whole platform (fail-safe engaged).

    Wraps _loss_pcts + equity_drawdown_pct + KillSwitchEngine.evaluate so the
    execution gate, the position-guard emergency exit, the monitor banner,
    the /kill-switch endpoint and the goal assessment can never drift apart.
    Never raises — on any error returns engaged
    (fail-safe: halt trading when safety data is unreadable).

    Infra flags default True (gate/guard/monitor have no live health probe);
    the /kill-switch endpoint passes the real broker_connected state.

    ``settings_confirmed`` (prod 2026-09-22): pass False when the caller could
    NOT actually read the owner's settings row and is therefore holding a
    schema-defaults object. Comparing a real drawdown against the *default*
    10% limit (instead of the owner's configured 15%) is exactly how the
    Emergency Exit closed 6 positions with no prompt. When False we refuse to
    QUOTE a breach — the result is not engaged-by-numbers but a fail-safe
    error status so the guard DEFERS instead of closing on a guessed limit.
    """
    try:
        if not settings_confirmed:
            return KillSwitchStatus(
                engaged=True,
                triggers=["kill-switch settings unreadable — cannot confirm "
                          "the configured limits"],
                message="kill switch cannot confirm limits (settings "
                        "unreadable) — deferring, not closing")
        capital = float(getattr(s, "capital", 0) or 0)
        daily, weekly, monthly, dd = kill_metrics(db, capital)
        return KillSwitchEngine(
            daily_loss_limit=float(G(s, "kill_daily_loss_pct")),
            weekly_loss_limit=float(G(s, "kill_weekly_loss_pct")),
            monthly_loss_limit=float(G(s, "kill_monthly_loss_pct")),
            drawdown_limit=float(G(s, "max_drawdown_pct")),
        ).evaluate(
            daily_loss_pct=daily, weekly_loss_pct=weekly,
            monthly_loss_pct=monthly, drawdown_pct=dd,
            broker_connected=broker_connected, market_data_ok=market_data_ok,
            ai_provider_ok=ai_provider_ok, execution_ok=execution_ok,
        )
    except Exception as exc:
        return KillSwitchStatus(
            engaged=True, triggers=[f"kill-switch eval error: {exc}"],
            message="kill switch unavailable — fail-safe engaged")


# ---------------------------------------------------------------------------
# Re-entry cooldown — SINGLE shared check (gate + signal card share this)
# ---------------------------------------------------------------------------
def reentry_cooldown_block(db, s: AppSettings, asset: str,
                           now: Optional[datetime] = None) -> str:
    """Thai block reason when SAME-asset re-entry is still cooling down, else "".

    Measures from the latest paper_trades.closed_at for `asset`. Stops the
    1-minute close→reopen loop: the guard closes on SL/TP/time-stop and the
    auto-trader would otherwise re-fire the still-pending signal next cycle.
    0 / missing cooldown disables. Fail-open ("" ) when history is unreadable
    so one broken read can never halt all trading — the other gates still
    protect. The execution gate AND the signal-card preview MUST both call
    this so the card explains the block before it happens (no drift).
    """
    try:
        cooldown = int(getattr(s, "reentry_cooldown_min", 0) or 0)
    except (TypeError, ValueError):
        return ""
    if cooldown <= 0:
        return ""
    asset_u = str(asset or "").upper()
    if not asset_u:
        return ""
    try:
        rows = db.select("paper_trades", filters={"status": "closed"},
                         limit=200)
    except Exception:
        return ""
    latest: Optional[datetime] = None
    try:
        for r in rows or []:
            try:
                if str(r.get("asset") or "").upper() != asset_u:
                    continue
                dt = _parse_dt(r.get("closed_at"))
                if dt is None:
                    continue
                if latest is None or dt > latest:
                    latest = dt
            except Exception:
                continue
    except Exception:
        return ""
    if latest is None:
        return ""
    try:
        at = now or datetime.now(timezone.utc)
        elapsed = (at - latest).total_seconds() / 60.0
        if elapsed < 0:
            elapsed = 0.0
        if elapsed >= cooldown:
            return ""
        left = cooldown - elapsed
        return (f"เพิ่งปิด {asset_u} ไป {elapsed:.1f} นาที — "
                f"รอ cooldown {cooldown:g} นาที กันเปิดซ้ำทันที "
                f"(เหลืออีก {left:.1f} นาที)")
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Meta-filter take/skip gate (trade-profitability Task 3, owner 2026-10-12)
# ---------------------------------------------------------------------------
# Offline-trained logistic take/skip gate on entry-time features (see
# app/engine/meta_filter.py + scripts/train_meta_filter.py). The model trains
# offline and lands as backend/artifacts/meta-filter-<run>.json; this gate
# only JUDGES — it never trains, never refits, never touches settings.
#
# Fail-open everywhere: a missing / unreadable / collapsed / stale artifact,
# or a snapshot that cannot supply every artifact feature, returns "" (take).
# A model that cannot prove edge must never halt trading — the evidence-first
# rule from the plan. A block returns a reason containing "meta_filter".
META_FILTER_ARTIFACTS_DIR = (
    Path(__file__).resolve().parents[2] / "artifacts")
META_FILTER_GLOB = "meta-filter-*.json"
META_FILTER_STALE_DAYS = 90


@dataclass(frozen=True)
class MetaFilterVerdict:
    """Structured take/skip verdict from the offline-trained meta-filter.

    Post-run diagnostic carrier: ``meta_filter_block`` maps this to ``""``
    (take / unavailable) or the block reason (skip), and the sandbox
    optimizer tallies one verdict per best-entry validation trade after the
    run. Never affects ranking, eligibility, or live trading.
    """

    status: str  # "take" | "skip" | "unavailable"
    probability: Optional[float]
    threshold: Optional[float]
    reason: str  # "" unless status == "skip"
    artifact_run_id: Optional[str]
    trained_at: Optional[str]


def evaluate_meta_filter(settings, asset: str, direction: str,
                         snapshot_dict: Optional[dict]) -> MetaFilterVerdict:
    """Take/skip/unavailable verdict from the offline-trained meta-filter.

    This holds the production math ``meta_filter_block`` used to inline:
    artifact loading/validation, feature derivation, train-stat
    standardization, and the sigmoid-vs-threshold comparison. Missing,
    stale, collapsed, or underivable inputs yield ``unavailable`` (fail
    open) — a model that cannot prove edge must never halt trading.
    Never raises.
    """
    try:
        asset_u = str(asset or "").upper()
        artifact = _load_meta_filter_artifact()
        if not artifact:
            return MetaFilterVerdict("unavailable", None, None, "", None,
                                     None)
        run_id = str(artifact.get("run_id") or "") or None
        trained_raw = str(artifact.get("trained_at") or "") or None
        evaluation = artifact.get("evaluation") or {}
        if evaluation.get("holds_out") is not True:
            log.info("meta_filter pass-open %s: newest artifact holds_out=%r",
                     asset_u, evaluation.get("holds_out"))
            return MetaFilterVerdict("unavailable", None, None, "", run_id,
                                     trained_raw)
        picked = evaluation.get("picked") or {}
        try:
            artifact_threshold = float(picked.get("threshold"))
        except (TypeError, ValueError):
            log.info("meta_filter pass-open %s: artifact has no threshold",
                     asset_u)
            return MetaFilterVerdict("unavailable", None, None, "", run_id,
                                     trained_raw)
        try:
            thr_setting = float(G(settings, "meta_filter_threshold",
                                   zero_as_missing=False) or 0)
        except (TypeError, ValueError):
            thr_setting = 0.0
        threshold = thr_setting if thr_setting > 0 else artifact_threshold
        if thr_setting > 0:
            log.info("meta_filter threshold override %.2f (artifact %.2f)",
                     threshold, artifact_threshold)
        trained_at = _parse_dt_for_meta(artifact.get("trained_at"))
        if trained_at is None:
            log.info("meta_filter pass-open %s: unparseable trained_at",
                     asset_u)
            return MetaFilterVerdict("unavailable", None, threshold, "",
                                     run_id, trained_raw)
        age_days = (datetime.now(timezone.utc) - trained_at).total_seconds() \
            / 86400.0
        if age_days > META_FILTER_STALE_DAYS:
            log.info("meta_filter pass-open %s: artifact %.0f days old "
                     "(> %d)", asset_u, age_days, META_FILTER_STALE_DAYS)
            return MetaFilterVerdict("unavailable", None, threshold, "",
                                     run_id, trained_raw)
        features = artifact.get("features") or []
        stats = artifact.get("stats") or {}
        model = artifact.get("model") or {}
        weights = model.get("weights")
        if not features or not isinstance(weights, list) \
                or len(weights) != len(features):
            log.info("meta_filter pass-open %s: feature/weight mismatch",
                     asset_u)
            return MetaFilterVerdict("unavailable", None, threshold, "",
                                     run_id, trained_raw)
        try:
            bias = float(model.get("bias") or 0.0)
        except (TypeError, ValueError):
            bias = 0.0
        derived = _meta_filter_features(snapshot_dict or {}, direction)
        if derived is None:
            log.info("meta_filter pass-open %s: snapshot lacks model inputs",
                     asset_u)
            return MetaFilterVerdict("unavailable", None, threshold, "",
                                     run_id, trained_raw)
        xs: list[float] = []
        for name in features:
            if name not in derived:
                log.info("meta_filter pass-open %s: feature %s not derivable",
                         asset_u, name)
                return MetaFilterVerdict("unavailable", None, threshold, "",
                                         run_id, trained_raw)
            entry = stats.get(name) or {}
            try:
                mean = float(entry["mean"])
                std = float(entry["std"])
            except (TypeError, ValueError, KeyError):
                log.info("meta_filter pass-open %s: no train stats for %s",
                         asset_u, name)
                return MetaFilterVerdict("unavailable", None, threshold, "",
                                         run_id, trained_raw)
            if not std > 0:
                log.info("meta_filter pass-open %s: non-positive train std "
                         "for %s", asset_u, name)
                return MetaFilterVerdict("unavailable", None, threshold, "",
                                         run_id, trained_raw)
            value = derived[name]
            if not isinstance(value, (int, float)) or value != value \
                    or value in (float("inf"), float("-inf")):
                log.info("meta_filter pass-open %s: non-finite live value "
                         "for %s", asset_u, name)
                return MetaFilterVerdict("unavailable", None, threshold, "",
                                         run_id, trained_raw)
            # Standardize with TRAIN stats — never refit on live data.
            xs.append((float(value) - mean) / std)
        proba = _meta_sigmoid(
            sum(w * x for w, x in zip(weights, xs)) + bias)
        if proba < threshold:
            run = str(artifact.get("run_id") or "")[:8]
            try:
                test_r_s = (f"{float((evaluation.get('picked') or {}).get('test_mean_r')):+.2f}R")
            except (TypeError, ValueError):
                test_r_s = "n/a"
            return MetaFilterVerdict(
                "skip", proba, threshold,
                (f"meta_filter skip: P(profitable) {proba:.2f} < take "
                 f"{threshold:.2f} for {asset_u} {direction} "
                 f"(artifact {run}, test {test_r_s}) — "
                 f"setup นี้มีแนวโน้มไปไม่ถึงเป้า ไม่เปิดออเดอร์"),
                run_id, trained_raw)
        return MetaFilterVerdict("take", proba, threshold, "", run_id,
                                 trained_raw)
    except Exception as exc:
        log.warning("meta_filter pass-open on error: %s", exc)
        return MetaFilterVerdict("unavailable", None, None, "", None, None)


def _load_meta_filter_artifact() -> Optional[dict]:
    """Newest parseable meta-filter artifact by trained_at, else None.

    Newest = latest `trained_at` string (ISO Z, lexicographically ordered);
    ties break by file mtime. Unparseable files are skipped, never fatal.
    Never raises.
    """
    try:
        paths = list(META_FILTER_ARTIFACTS_DIR.glob(META_FILTER_GLOB))
    except Exception:
        return None
    best: Optional[dict] = None
    best_key: Optional[tuple] = None
    for path in paths:
        try:
            artifact = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(artifact, dict):
                continue
            key = (str(artifact.get("trained_at") or ""),
                   path.stat().st_mtime)
            if best_key is None or key > best_key:
                best, best_key = artifact, key
        except Exception:
            continue
    return best


def _meta_filter_features(snapshot: dict, direction: str) -> Optional[dict]:
    """Indicator snapshot -> model feature dict. None when underivable.

    The SAME math as strategy_replay.event_features (duplicated field-by-field
    instead of imported: the replay module walks history and the gate must
    never inherit that machinery — one dict in, one feature dict out). Any
    missing / non-numeric raw input yields None so the caller fails open.
    Never raises.
    """
    try:
        if not isinstance(snapshot, dict) or not snapshot:
            return None

        def _num(key: str) -> Optional[float]:
            try:
                value = float(snapshot.get(key))
            except (TypeError, ValueError):
                return None
            if value != value or value in (float("inf"), float("-inf")):
                return None
            return value

        raw_keys = ("price", "ema_fast", "ema_slow", "adx", "rsi",
                    "macd_hist", "price_change_pct_20", "atr_pct",
                    "volatility_index")
        vals = {k: _num(k) for k in raw_keys}
        if any(v is None for v in vals.values()):
            return None
        try:
            st_raw = snapshot.get("supertrend_dir")
            st_dir = int(float(st_raw)) if st_raw is not None else None
        except (TypeError, ValueError):
            return None
        if st_dir is None:
            return None
        price = vals["price"]
        atr_pct = vals["atr_pct"]
        ema_slow = vals["ema_slow"]
        atr_price = (price or 0) * (atr_pct or 0) / 100.0
        gap_atr = round((price - ema_slow) / atr_price, 3) \
            if atr_price > 0 and ema_slow else 0.0
        want = 1 if str(direction or "").upper() == "BUY" else -1
        return {
            "adx": vals["adx"],
            "rsi": vals["rsi"],
            "macd_hist": vals["macd_hist"],
            "atr_pct": atr_pct,
            "volatility_index": vals["volatility_index"],
            "chg20": vals["price_change_pct_20"],
            "ema_gap_atr": gap_atr,
            "st_agree": 1.0 if st_dir == want else -1.0,
            "ema_agree": 1.0 if ((vals["ema_fast"] > ema_slow)
                                 == (want > 0)) else -1.0,
            "macd_agree": 1.0 if (((vals["macd_hist"] or 0) > 0)
                                  == (want > 0)) else -1.0,
        }
    except Exception:
        return None


def _meta_sigmoid(z: float) -> float:
    if z >= 0:
        e = math.exp(-z)
        return 1.0 / (1.0 + e)
    e = math.exp(z)
    return e / (1.0 + e)


def meta_filter_block(db, settings, asset: str, direction: str,
                      snapshot_dict: Optional[dict]) -> str:
    """Take/skip verdict from the offline-trained meta-filter.

    Thin wrapper over :func:`evaluate_meta_filter`: "" for take or
    fail-open, or a block reason containing "meta_filter" for skip. `db` /
    `settings` are accepted for seam symmetry with the other gates (future
    audit logging); the verdict itself needs neither. Never raises.
    """
    try:
        verdict = evaluate_meta_filter(settings, asset, direction,
                                       snapshot_dict)
    except Exception as exc:
        log.warning("meta_filter pass-open on error: %s", exc)
        return ""
    return verdict.reason if verdict.status == "skip" else ""


def _parse_dt_for_meta(raw: Any) -> Optional[datetime]:
    """Parse artifact trained_at ("2026-10-12T03:54:34Z"). None when bad."""
    dt = _parse_dt(raw)
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# ---------------------------------------------------------------------------
# The gate pipeline
# ---------------------------------------------------------------------------
def currency_exposure_block(db, s: AppSettings, asset: str,
                            entry: Optional[float] = None,
                            stop_loss: Optional[float] = None,
                            volume: Optional[float] = None,
                            direction: str = "",
                            rates: dict | None = None,
                            open_rows: list | None = None) -> str:
    """Thai block reason when the new order over-concentrates one currency.

    Gate 4b — the correlation cap (Gate 4) averages pairwise correlation, so
    AUDNZD + AUDCHF (0.55 prior) can sit under the cap while the account is
    really ONE AUD bet. This sums the risk-at-stop per currency/direction over
    the OPEN book PLUS the candidate order and blocks when the largest bucket
    exceeds `max_currency_exposure_pct` of capital.

    The candidate's own risk is sized with the SAME helper the order will use
    (size_position → min_lot floor), so the gate judges the trade that would
    actually open. ``rates`` (a trusted spot map) converts JPY-cross legs to
    USD in both the candidate sizing and the bucket math; None keeps the
    exact legacy behaviour. ``open_rows`` (a pre-fetched open book, or
    None) skips the read; None reads as before. 0 / missing cap
    disables. Fail-open ("") when
    the book is unreadable — the other gates still protect. The execution
    gate AND the signal-card preview MUST both call this (no drift).
    """
    try:
        cap = float(getattr(s, "max_currency_exposure_pct", 0.0) or 0.0)
    except (TypeError, ValueError):
        return ""
    if cap <= 0:
        return ""
    asset_u = str(asset or "").upper()
    if not asset_u:
        return ""
    if open_rows is not None:
        rows = open_rows
    else:
        try:
            rows = db.select("paper_trades", filters={"status": "open"}, limit=100)
        except Exception:
            return ""
    positions: list[dict] = []
    for r in rows or []:
        try:
            positions.append({
                "asset": str(r.get("asset") or "").upper(),
                "direction": str(r.get("direction") or "").upper(),
                "volume": float(r.get("volume") or 0),
                "entry_price": float(r.get("entry_price") or 0),
                "stop_loss": float(r.get("stop_loss") or 0),
            })
        except Exception:
            continue
    # Add the candidate order (sized exactly like the real order would be).
    if entry and stop_loss:
        try:
            lots = (round(float(volume), 2) if volume and float(volume) > 0
                    else size_position(s, float(entry), float(stop_loss),
                                       asset=asset_u, rates=rates))
            if lots > 0:
                positions.append({
                    "asset": asset_u,
                    "direction": str(direction or "").upper(),
                    "volume": lots,
                    "entry_price": float(entry),
                    "stop_loss": float(stop_loss),
                })
        except Exception:
            pass
    try:
        from app.models.schemas import ExposureEngine
        res = ExposureEngine.currency_risk(
            positions, float(getattr(s, "capital", 0) or 0), cap,
            rates=rates)
    except Exception:
        return ""
    if not res.get("over_cap"):
        return ""
    ccy = res.get("currency") or "?"
    side = "LONG" if res.get("direction") == "long" else "SHORT"
    return (f"สกุล {ccy} เอียง {side} เกินเพดาน {cap:g}% ของทุน "
            f"(เสี่ยงรวม {res.get('pct', 0):.1f}% = ${res.get('risk_usd', 0):,.2f}) "
            f"— ไม้เปิดทับสกุลเดียวกัน รอปิดไม้เดิมก่อน")


def market_closed_block() -> str:
    """Thai block reason when the FX/gold market is closed, else "".

    HARD RULE (owner 2026-09-19): "เวลาตลาดปิด ห้ามมีการซื้อขาย หรือเปิด
    order" — this is NOT a user setting. It is checked BEFORE every other
    gate and is deliberately NOT behind `session_filter_enabled`, because
    that switch also governs the low-liquidity session rule (a preference).
    The weekend close is a fact of the market: no order may be opened while
    it is closed, whatever the risk profile says.

    Fail-CLOSED on an unreadable clock: if we cannot prove the market is
    open, we do not open an order. (Contrast with the other guards, which
    fail open — a wrong "closed" only delays a trade, a wrong "open" opens
    one into a gap.)
    """
    try:
        if is_market_closed():
            return ("ตลาดปิด (weekend) — ห้ามเปิดออเดอร์ใหม่ "
                    "กัน gap วันจันทร์")
    except Exception as exc:
        log.warning("market_closed_block: clock unreadable (%s) — blocking", exc)
        return "ตรวจสอบเวลาตลาดไม่ได้ — งดเปิดออเดอร์ใหม่ (fail-safe)"
    return ""


def market_closed_close_block() -> str:
    """Thai block reason when the market is closed and a CLOSE was requested.

    HARD RULE (owner 2026-09-19): "ตอนตลาดปิด ห้ามปิดไม้ด้วย" — while the
    market is closed there is no live price to settle at, so a manual close
    would book a PnL against a stale/absent mark (the exit mark falls back to
    the entry price → a fake flat result, or to a Friday close that no longer
    exists). Closing is therefore blocked for the same window as opening.

    NOTE: this guards the MANUAL close endpoints only. The position guard's
    SL/TP/emergency exits are deliberately NOT blocked — a stop that cannot
    fire is a risk the owner never agreed to, and those paths only run on a
    live mark anyway.

    Fail-CLOSED on an unreadable clock, matching `market_closed_block`.
    """
    try:
        if is_market_closed():
            return ("ตลาดปิด (weekend) — ปิดไม้ไม่ได้ " 
                    "ไม่มีราคาจริงให้คิดกำไร/ขาดทุน รอตลาดเปิดก่อน")
    except Exception as exc:
        log.warning("market_closed_close_block: clock unreadable (%s) — blocking", exc)
        return "ตรวจสอบเวลาตลาดไม่ได้ — งดปิดไม้ (fail-safe)"
    return ""


def market_closed_discretionary_close_block() -> str:
    """Thai block reason for ANY close while the market is closed.

    HARD RULE (owner 2026-09-19, final): "ห้ามปิดด้วยเพราะว่าในแอพจริงปิด
    ไม่ได้เช่นกัน และจะไม่เกิดตอนตลาดปิดเพราะราคาจะนิ่ง" — the real broker
    cannot close while the market is shut, and the price is frozen anyway, so
    NOTHING may close: not Smart Exit, not the time stop, not TP1, and not
    even SL/TP or the Emergency Exit. A frozen mark cannot legitimately
    trigger a stop, so a "hit" while closed is an artefact of a stale price,
    not a real market event.

    This is the SINGLE gate for every close path in the position guard. It
    replaced the earlier split (which kept SL/TP, emergency and trailing SL
    moves live) because those paths cannot execute at a real broker either.

    Fail-CLOSED on an unreadable clock, matching `market_closed_block`.
    """
    try:
        if is_market_closed():
            return ("ตลาดปิด (weekend) — ปิดไม้ไม่ได้ทุกกรณี "
                    "(รวม SL/TP และ Emergency Exit) เพราะราคานิ่ง "
                    "ไม่มีราคาจริงให้คิดกำไร/ขาดทุน รอตลาดเปิดก่อน")
    except Exception as exc:
        log.warning(
            "market_closed_discretionary_close_block: clock unreadable (%s) "
            "— blocking", exc)
        return "ตรวจสอบเวลาตลาดไม่ได้ — งดปิดไม้ทุกกรณี (fail-safe)"
    return ""


def session_filter_block(s: AppSettings) -> str:
    """Thai block reason from the session filter (Gate 3b #3), else "".

    This is the only pre-open guard that is PORTFOLIO-wide — it blocks every
    new order regardless of symbol, so it needs no `asset`/candidate. Split
    out of `pre_open_block` so the dashboard's gate preview can ask the exact
    same question without having to invent a symbol to pass in (no drift).
    Fail-open ("") when the session clock is unreadable.

    NOTE: the weekend close is NOT decided here any more — it moved to
    `market_closed_block`, which runs unconditionally (Gate 0b) so the
    "ห้ามเทรดตอนตลาดปิด" rule can never be switched off from Settings.
    """
    if not bool(getattr(s, "session_filter_enabled", False)):
        return ""
    try:
        sess = SessionEngine.active()
        if not sess.overlapping and sess.volatility_hint == "low":
            names = ", ".join(sess.active_sessions) or "ไม่มี"
            return (f"ช่วงสภาพคล่องต่ำ ({names}) — งดเปิดไม้ใหม่ "
                    "รอ London/New York เปิด")
    except Exception:
        pass
    return ""


def pre_open_block(db, s: AppSettings, asset: str,
                   entry: Optional[float] = None,
                   stop_loss: Optional[float] = None,
                   news: Optional[NewsRiskStatus] = None) -> str:
    """Thai block reason from the pre-open guards (Gate 3b), else "".

    Three independent checks, each disabled by its own 0/False setting:
      1. spread guard — the symbol's spread as a % of the SL distance; a wide
         spread on a tight stop means the edge is gone before entry.
      2. pre-news flatten — a high-impact event for one of the pair's
         currencies inside `pre_news_flatten_min` minutes.
      3. session filter — only a low-liquidity session open (Sydney-only
         hours). The weekend close is NOT here: it is the unconditional
         Gate 0b (`market_closed_block`), which no setting can disable.

    Fail-open ("") on any read error — the news/session gates still protect.
    Shared with the signal-card preview so the card explains the block first.
    ``news`` (a precomputed NewsRiskStatus, or None) skips the calendar
    read; None reads as before.
    """
    asset_u = str(asset or "").upper()
    if not asset_u:
        return ""
    # ---- 1. spread guard --------------------------------------------------
    try:
        cap = float(getattr(s, "spread_guard_max_pct", 0.0) or 0.0)
    except (TypeError, ValueError):
        cap = 0.0
    if cap > 0 and entry and stop_loss:
        try:
            dist = abs(float(entry) - float(stop_loss))
            spread = effective_spread(s, asset_u)
            floor = spread_sl_floor(s, asset_u)
            # A stop that already clears the spread floor stands down: the
            # floor (P0-6) is the binding sanity bound — execution opens at
            # >= floor — so measuring the RAW signal SL against the cap
            # deadlocks every JPY stop sitting on the floor (floor-implied
            # 33% always exceeds a 25% cap). Sub-floor stops are still
            # measured on the distance execution will actually use.
            if dist > 0 and spread > 0 and not (floor > 0 and dist >= floor):
                if floor > 0:
                    dist = max(dist, floor)
                pct = spread / dist * 100.0
                if pct > cap:
                    return (f"สเปรด {spread:g} กินระยะ SL {pct:.0f}% "
                            f"(เกินเพดาน {cap:g}%) — edge หายก่อนเปิดไม้")
        except Exception:
            pass
    # ---- 2. pre-news flatten ---------------------------------------------
    try:
        pre_min = int(getattr(s, "pre_news_flatten_min", 0) or 0)
    except (TypeError, ValueError):
        pre_min = 0
    if pre_min > 0:
        try:
            _news = news if news is not None else _news_risk(db, s)
            nxt = _news.next_high_impact
            mins = _news.minutes_to_next
            if nxt is not None and mins is not None and mins <= pre_min:
                # Only block when the event's currency is in this pair.
                from app.models.schemas import ExposureEngine
                base, quote = ExposureEngine._base_quote(asset_u)
                pair_ccy = {base, quote}
                ev_ccy = str(getattr(nxt, "currency", "") or "").upper()
                if ev_ccy and ev_ccy in pair_ccy:
                    return (f"ข่าว {nxt.event} ({ev_ccy}) อีก {mins:.0f} นาที "
                            f"— งดเปิดไม้ใหม่ก่อนข่าว (เพดาน {pre_min} นาที)")
        except Exception:
            pass
    # ---- 3. session filter ------------------------------------------------
    session_block = session_filter_block(s)
    if session_block:
        return session_block
    return ""


@dataclass
class SharedCycleState:
    """One batched read of the analytic gate inputs, shared across every
    signal judged in a cycle/request.

    WHY: each gate call used to re-select the same tables (all-journal 500,
    open book 100, calendar 50) per signal — ~7 roundtrips × N signals per
    1-min cycle. The builder reads them ONCE; every caller in the cycle
    judges off the same snapshot.

    Deliberately NOT included (stay fresh per signal): pause switch, kill
    switch, re-entry cooldown. A mid-cycle engage/close must act within the
    same cycle, not at the next one — staleness there would open wrongly,
    while a stale analytic snapshot only ever blocks (fail-safe direction).
    Pass None (default) anywhere to get the exact legacy per-call reads.
    """
    today_count: int = 0
    week_count: int = 0
    open_rows: list = field(default_factory=list)
    calendar_rows: list = field(default_factory=list)
    news: Optional[NewsRiskStatus] = None


def _split_trade_counts(rows: list[dict], today_str: str,
                        week_str: str) -> tuple[int, int]:
    """(today, week) open+closed trade counts from journal rows.

    SINGLE definition for the Gate 2 math: the legacy inline path and the
    shared-cycle builder both call this, so the two can never drift apart.
    """
    today_count = len([r for r in rows or []
                       if str(r.get("created_at", ""))[:10] == today_str
                       and r.get("status") != "rejected"])
    week_count = len([r for r in rows or []
                      if str(r.get("created_at", "")) >= week_str
                      and r.get("status") != "rejected"])
    return today_count, week_count


def build_shared_cycle_state(db, s: AppSettings) -> SharedCycleState | None:
    """Read the analytic gate inputs ONCE for a whole cycle/request.

    Returns None when ANY read fails — callers then fall back to the exact
    legacy per-signal reads (including their fail-closed/fail-open
    behaviour), never to guessed limits.
    """
    try:
        todays = db.select("paper_trades", limit=500)
        open_rows = db.select("paper_trades", filters={"status": "open"},
                              limit=100)
        calendar_rows = db.select("economic_calendar", limit=50)
    except Exception as exc:
        log.warning("shared gate state unreadable (%s) — per-signal "
                    "fallback", exc)
        return None
    try:
        today_str = datetime.now(timezone.utc).date().isoformat()
        week_str = (datetime.now(timezone.utc)
                    - timedelta(days=7)).isoformat()[:10]
        today_count, week_count = _split_trade_counts(
            todays, today_str, week_str)
        news = _news_risk(db, s, rows=calendar_rows)
    except Exception as exc:
        log.warning("shared gate state eval failed (%s) — per-signal "
                    "fallback", exc)
        return None
    return SharedCycleState(
        today_count=today_count, week_count=week_count,
        open_rows=list(open_rows or []),
        calendar_rows=list(calendar_rows or []), news=news)


def _gate_blocked(db, s: AppSettings, user_id: str, asset: str,
                  confidence: float, opportunity: float,
                  entry: Optional[float] = None,
                  stop_loss: Optional[float] = None,
                  direction: str = "",
                  volume: Optional[float] = None,
                  meta_snapshot: Optional[dict] = None,
                  rates: dict | None = None,
                  shared: Optional[SharedCycleState] = None) -> GateReport:
    """Run every safety gate. Returns GateReport with allowed=False on any block.

    size_lots is computed here too, so callers never place an un-sized order.
    entry/stop_loss feed Gate 6 (portfolio heat) with the FINAL order levels.
    meta_snapshot (an indicator snapshot in the quotes.fetch_all_snapshots
    shape, or None) feeds Gate 7 (meta-filter); None fails open.
    ``rates`` (a trusted spot map, never fetched in here — the gate stays
    sync) converts JPY-cross legs to USD in the heat loop, the exposure
    candidate sizing and the exposure buckets; None keeps byte-identical
    legacy behaviour.
    ``shared`` (a per-cycle/request SharedCycleState, or None) supplies
    the analytic reads — journal counts, open book, calendar rows,
    news verdict — so N signals share 3 reads instead of repeating
    them per signal. Pause, kill switch and re-entry cooldown always
    read fresh (see SharedCycleState).
    """
    rejects: list[str] = []
    checks: list[str] = []

    # ---- Gate 0b: market closed (HARD, not a setting) ---------------------
    # Owner rule 2026-09-19: "เวลาตลาดปิด ห้ามมีการซื้อขาย หรือเปิด order".
    # Runs FIRST so the reason reported is always the market clock, never a
    # downstream quota/news message that would hide it. Deliberately NOT
    # behind `session_filter_enabled` — see `market_closed_block`.
    _closed = market_closed_block()
    if _closed:
        rejects.append(_closed)
    checks.append(f"market={'CLOSED' if _closed else 'open'}")

    # ---- Gate 0: manual pause switch -------------------------------------
    pause = get_pause(db)
    if pause.paused:
        rejects.append(f"Trading paused: {pause.reason or 'manual pause'}")
    checks.append(f"pause={'ENGAGED' if pause.paused else 'clear'}")

    # ---- Gate 1: kill switch (single shared path — see evaluate_kill) ----
    ks: KillSwitchStatus = evaluate_kill(db, s)
    if ks.engaged:
        rejects.append(ks.message)
    checks.append(f"kill_switch={'ENGAGED' if ks.engaged else 'clear'}")

    # ---- Gate 2: frequency (today/week/open counts) -----------------------
    freq_allowed, freq_reason = True, ""
    try:
        if shared is not None:
            # Shared analytic reads (see build_shared_cycle_state). The
            # caller mutates these after each fired order (trade_once),
            # so intra-cycle limits still see earlier fires.
            today_count = shared.today_count
            week_count = shared.week_count
            open_rows = list(shared.open_rows)
            open_count = len(open_rows)
        else:
            today = datetime.now(timezone.utc).date().isoformat()
            week_ago = datetime.now(timezone.utc) - timedelta(days=7)
            todays = db.select("paper_trades", limit=500)
            today_count, week_count = _split_trade_counts(
                todays, today, week_ago.isoformat()[:10])
            open_rows = db.select("paper_trades", filters={"status": "open"}, limit=100)
            open_count = len(open_rows)
        freq = FrequencyEngine(
            s.risk_profile,
            limits_override=TradeLimits(
                max_trades_daily=s.max_trades_daily,
                max_trades_weekly=s.max_trades_weekly,
                max_open_positions=s.max_open_positions,
                risk_per_trade_pct=s.risk_per_trade_pct,
            ),
            min_confidence=effective_min_confidence(s, asset),
            drawdown_throttle_pct=s.drawdown_throttle_pct,
        ).evaluate(
            confidence=confidence,
            trades_today=today_count,
            trades_this_week=week_count,
            open_positions=open_count,
            regime="bull_trend",  # regime gating belongs to the scanner, not the executor
            volatility_index=0.0,
        )
        freq_allowed, freq_reason = freq.allowed, freq.reason
    except Exception as exc:
        freq_allowed, freq_reason = False, f"frequency eval error: {exc}"
    if not freq_allowed:
        rejects.append(freq_reason)
    checks.append(f"frequency={'ok' if freq_allowed else freq_reason}")

    # ---- Gate 2b: re-entry cooldown (SAME asset, closed_at recency) --------
    # Stops the 1-minute close→reopen loop: guard closes on SL/TP/time-stop,
    # auto-trader would otherwise re-fire the still-pending signal next cycle
    # (30-min TTL). Shared helper with the signal-card preview (no drift).
    try:
        _cool = reentry_cooldown_block(db, s, asset)
    except Exception as exc:
        _cool = ""
        checks.append(f"cooldown=error {exc}")
    else:
        checks.append(f"cooldown={'cooling' if _cool else 'clear'}")
    if _cool:
        rejects.append(_cool)

    # ---- Gate 3: news block ----------------------------------------------
    news: NewsRiskStatus
    try:
        news = (shared.news if shared is not None and shared.news is not None
                else _news_risk(db, s))
    except Exception as exc:
        news = NewsRiskStatus(status="DANGER", reason=f"news eval error: {exc}")
    if news.status == "DANGER":
        rejects.append(f"News gate: {news.reason}")
    checks.append(f"news={news.status}")

    # ---- Gate 3b: pre-open guards (spread / pre-news / session) -----------
    # Runs AFTER the news gate so a DANGER block is reported first, and BEFORE
    # correlation/exposure so the cheapest-to-explain reason wins. Shared
    # helper with the signal-card preview (no drift).
    try:
        _pre = pre_open_block(db, s, asset, entry=entry, stop_loss=stop_loss,
                              news=(shared.news if shared is not None else None))
    except Exception as exc:
        _pre = ""
        checks.append(f"pre_open=error {exc}")
    else:
        checks.append(f"pre_open={'blocked' if _pre else 'clear'}")
    if _pre:
        rejects.append(_pre)

    # ---- Gate 4: correlation cap -----------------------------------------
    corr_score, corr_reject = 0.0, ""
    try:
        open_rows = (list(shared.open_rows) if shared is not None
                     else db.select("paper_trades", filters={"status": "open"}, limit=100))
        assets = sorted({r["asset"] for r in open_rows} | {asset})
        from app.models.schemas import CorrelationEngine
        corr_score = CorrelationEngine().portfolio_correlation(assets)
        if corr_score > s.correlation_cap:
            corr_reject = (f"portfolio correlation {corr_score:.0f} > cap "
                           f"{s.correlation_cap:.0f}")
    except Exception as exc:
        corr_reject = f"correlation eval error: {exc}"
    if corr_reject:
        rejects.append(f"Correlation gate: {corr_reject}")
    checks.append(f"correlation={corr_score:.0f}/cap {s.correlation_cap:.0f}")

    # ---- Gate 4b: currency exposure cap -----------------------------------
    # Correlation averages pairwise priors, so two AUD-long pairs can pass
    # Gate 4 while the book is one AUD bet. This sums risk-at-stop per
    # currency/direction (open book + this order) vs the cap.
    try:
        _exp = currency_exposure_block(
            db, s, asset, entry=entry, stop_loss=stop_loss, volume=volume,
            direction=direction, rates=rates,
            open_rows=(shared.open_rows if shared is not None else None))
    except Exception as exc:
        _exp = ""
        checks.append(f"exposure=error {exc}")
    else:
        checks.append(f"exposure={'over' if _exp else 'ok'}")
    if _exp:
        rejects.append(_exp)

    # ---- Gate 5: risk officer (final veto) --------------------------------
    officer = RiskOfficer().review_trade(
        confidence=confidence,
        opportunity_score=opportunity,
        frequency=type("F", (), {"allowed": freq_allowed, "reason": freq_reason})(),
        news_risk=news,
        kill_switch=ks,
        correlation_score=corr_score,
        correlation_cap=s.correlation_cap,
        # Quality bar follows the user's Settings page (incl. gold override),
        # same source the scanner used to create the signal — no drift.
        min_confidence=effective_min_confidence(s, asset),
        min_opportunity=s.min_opportunity,
    )
    if officer.verdict == "REJECTED":
        rejects.extend(officer.rejects)
    checks.append(f"risk_officer={officer.verdict}")

    # ---- Gate 6: portfolio heat (open risk + new trade vs daily budget) ---
    # Prod showed 5 open FX positions risking $52 (55% of a $100 account)
    # while the gate kept firing — kill uses REALIZED losses only, so open
    # heat never blocked. Same $ math as the monitor card (fail-safe block).
    heat_open_pct, heat_new_pct = 0.0, 0.0
    try:
        _open = (list(shared.open_rows) if shared is not None
                 else db.select("paper_trades", filters={"status": "open"},
                               limit=100))
        _open_risk = 0.0
        for _t in _open or []:
            try:
                _t_asset = str(_t.get("asset") or "")
                _t_entry = float(_t.get("entry_price") or 0)
                if _t.get("stop_loss") and _t_entry:
                    _t_dist = abs(_t_entry - float(_t["stop_loss"]))
                    _t_lots = float(_t.get("volume") or 0)
                    # Convert the quote-currency product to USD (USDJPY: the
                    # nominal figure is in yen, so without this an open USDJPY
                    # leg reads as ~157× its real dollar risk and wrongly blows
                    # the heat budget — the same class as the 2026-09-22 cap).
                    _t_risk = risk_usd_of_distance(_t_dist, _t_lots, _t_asset,
                                                   _t_entry, rates=rates)
                    if _t_risk is None:
                        _t_risk = (_t_dist * _t_lots
                                   * contract_value_for(_t_asset))
                    _open_risk += _t_risk
            except Exception:
                continue
        _cap = float(getattr(s, "capital", 0) or 0)
        if _cap > 0:
            heat_open_pct = _open_risk / _cap * 100.0
            if entry and stop_loss:
                try:
                    _lots = size_position(s, float(entry), float(stop_loss),
                                          asset=asset, rates=rates)
                    _dist = abs(float(entry) - float(stop_loss))
                    _new_risk = risk_usd_of_distance(_dist, _lots, asset,
                                                     float(entry),
                                                     rates=rates)
                    if _new_risk is None:
                        _new_risk = (_dist * _lots
                                     * contract_value_for(asset))
                    heat_new_pct = _new_risk / _cap * 100.0
                except Exception:
                    heat_new_pct = 0.0
            _limit = float(G(s, "kill_daily_loss_pct"))
            if heat_open_pct + heat_new_pct > _limit:
                rejects.append(
                    f"Portfolio heat เต็ม: ไม้เปิดเสี่ยง "
                    f"{heat_open_pct:.2f}% (${_open_risk:,.2f}) + "
                    f"ไม้ใหม่ ~{heat_new_pct:.2f}% "
                    f"เกินงบ daily {_limit:g}% \u2014 "
                    f"รอปิดไม้เดิมก่อน")
        checks.append(f"heat=open {heat_open_pct:.2f}%+new ~{heat_new_pct:.2f}%")
    except Exception as exc:
        rejects.append(f"heat eval error: {exc}")
        checks.append("heat=error")

    # ---- Gate 7: meta-filter take/skip (offline-trained, fail-open) ----
    # The model predicts P(this setup ends profitable) from entry-time
    # features; below the TRAIN-picked threshold the order is skipped. Runs
    # LAST so every safety reason outranks a profitability skip, and fails OPEN:
    # no/old/collapsed artifact or an underivable snapshot never blocks.
    try:
        _meta_reason = meta_filter_block(db, s, asset, direction,
                                         meta_snapshot)
    except Exception as exc:
        _meta_reason = ""
        checks.append(f"meta_filter=error {exc}")
    else:
        checks.append(f"meta_filter={'skip' if _meta_reason else 'take'}")
    if _meta_reason:
        rejects.append(_meta_reason)

    # ---- Position sizing: risk_to_lot replaces the hardcoded 0.01 ---------
    return GateReport(allowed=not rejects, rejects=rejects, checks=checks,
                      pause=pause)


def preview_order_blocked(db, s: AppSettings, *, asset: str, direction: str,
                          entry: float, stop_loss: Optional[float],
                          take_profit: Optional[float] = None,
                          confidence: float = 0.0,
                          opportunity: Optional[float] = None,
                          signal_row: Optional[dict] = None,
                          snapshot: Optional[dict] = None,
                          open_assets: Optional[set[str]] = None,
                          rates: dict | None = None,
                          shared: Optional[SharedCycleState] = None) -> str:
    """Card preview verdict — the SAME pipeline the real order runs.

    WHY (prod 2026-10-15): the /signals/latest preview hand-maintained a
    SUBSET of the execution gates, so ~7 cards showed no order_blocked
    ("พร้อมยิง") while execute_signal blocked every one (meta_filter /
    thesis / kill / min-lot budget ...). This runs the full deterministic
    pipeline in execution order and returns "" only when the order would
    actually be allowed to proceed to the broker:

      duplicate-position → config → Gates 0b,0,1,2,2b,3,3b,4,4b,5,6,7
      → sizing → min-lot budget → spread floor → thesis

    `opportunity` falls back to `confidence` exactly like the auto-trader
    (a row without opportunity_score is judged on its confidence).
    `snapshot` feeds Gate 7 (meta, fail-open on None) and the thesis
    re-validation; None skips the thesis (the preview cannot judge what it
    cannot fetch — execution re-checks at fire time).

    Accepted parity exceptions (documented, not drift): (1) a missing
    snapshot skips the thesis while execution fail-closes on it; (2) the
    live-price re-anchor (execute_signal shifts entry/SL/TP to the trusted
    spot before gating) is execution-only — the preview judges the stored
    effective levels. Both resolve at fire time in execution's favour
    (block), never by opening.
    ``rates`` (a trusted spot map from the caller — the card builds it from
    the live prices + snapshot prices it already holds, no new feed calls)
    converts JPY-cross legs to USD in the gates, the sizing, the budget
    breach and the spread-floor inputs; None keeps byte-identical legacy
    behaviour.
    ``shared`` (the caller's one-per-request SharedCycleState, or None)
    supplies the analytic reads so N cards share 3 reads; None keeps
    the exact legacy per-card reads.
    Never raises:
    an unreadable gate layer returns a fail-safe reason, never "".
    """
    asset_u = str(asset or "").upper()
    if not asset_u:
        return ""
    # ---- duplicate-position (auto-trader gate, outside _gate_blocked) ----
    if open_assets is None:
        try:
            open_assets = {
                str(r.get("asset") or "").upper()
                for r in db.select("paper_trades", filters={"status": "open"},
                                   limit=100)
            }
        except Exception:
            open_assets = set()
    if asset_u in open_assets:
        return (f"ไม่ได้เปิดออเดอร์ใหม่เพราะ {asset_u} "
                f"มีไม้เปิดอยู่แล้ว — รอปิดไม้เดิมก่อน")
    # ---- P0-4 configuration validation (fail-closed, same as execute) ----
    try:
        _cfg = config_validation.validate_settings(s)
    except Exception as exc:
        return (f"ไม่ได้เปิดออเดอร์นี้เพราะ configuration_error: {exc}")
    if not _cfg.ok:
        _cfg_reason = _cfg.reason or "settings_unavailable"
        return (f"ไม่ได้เปิดออเดอร์นี้เพราะ configuration_error: "
                f"{_cfg_reason}")
    # ---- Task 6: gold policy pre-gates (preview == execution) -------------
    # Disabled (threshold 0) and untrusted-quote blocks run even when the
    # snapshot is missing (the thesis is skipped then, but these are not).
    _gold_thr_prev: Optional[float] = None
    if asset_u == "XAUUSD":
        try:
            _gold_thr_prev = float(G(s, "gold_max_atr_pct",
                                     zero_as_missing=False))
        except (TypeError, ValueError):
            _gold_thr_prev = 3.5
        if _gold_thr_prev == 0:
            return ("ไม่ได้เปิดออเดอร์นี้เพราะ gold_trading_disabled: "
                    "ปิดการเทรดทอง (gold_max_atr_pct=0)")
        try:
            _tq_prev = quotes.trusted_quote("XAUUSD")
        except Exception:
            _tq_prev = None
        if _tq_prev is None:
            return ("ไม่ได้เปิดออเดอร์นี้เพราะ gold_quote_unavailable: "
                    "ไม่มีราคา trusted สำหรับ XAUUSD")
    opp = opportunity
    if not opp:
        opp = confidence or 0.0
    # ---- full gate pipeline (Gates 0b,0,1,2,2b,3,3b,4,4b,5,6,7) ----
    try:
        report = _gate_blocked(db, s, DEFAULT_USER, asset_u, confidence, opp,
                               entry=entry, stop_loss=stop_loss,
                               direction=direction, meta_snapshot=snapshot,
                               rates=rates, shared=shared)
    except Exception as exc:
        return ("ไม่ได้เปิดออเดอร์นี้เพราะ ตรวจสอบเงื่อนไขเปิดออเดอร์ไม่ได้ "
                f"— งดประมาณการ (fail-safe): {exc}")
    if not report.allowed:
        first = (report.rejects or ["gate blocked"])[0]
        # Preserve the card's Thai limit phrasing for Gate 2 (same verdict,
        # friendlier message — and the asserted "limit" contract).
        freq_check = next(
            (c for c in report.checks if c.startswith("frequency=")), "")
        if freq_check not in ("", "frequency=ok") and first == freq_check.split(
                "=", 1)[1]:
            return f"ไม่ได้เปิดออเดอร์นี้เพราะถึง limit แล้ว ({first})"
        return f"ไม่ได้เปิดออเดอร์นี้เพราะ {first}"
    # ---- sizing (same math as execute_signal) ----
    try:
        lots = size_position(s, entry, stop_loss, asset=asset_u, rates=rates)
    except Exception:
        lots = 0.0
    if lots <= 0:
        return ("ไม่ได้เปิดออเดอร์นี้เพราะ "
                "Position sizing returned 0 lots (bad entry/SL)")
    # ---- P0-2 min-lot risk-budget guard (blocks, never forces a trade) ----
    try:
        _breach = min_lot_budget_breach(s, entry, stop_loss, asset=asset_u,
                                          rates=rates)
    except Exception:
        _breach = None
    if _breach:
        return (
            "ไม่ได้เปิดออเดอร์นี้เพราะ ไม้เล็กสุดเสี่ยงเกินงบต่อไม้ "
            f"({_breach['minimum_lot_risk_pct']:.2f}% > "
            f"{float(getattr(s, 'risk_per_trade_pct', 0) or 0):g}%)")
    # ---- P0-6 stop-inside-the-spread guard ----
    try:
        _spread_floor = spread_sl_floor(s, asset_u)
        _dist_now = abs(float(entry) - float(stop_loss or 0))
        _too_tight = (
            sl_cap_below_spread(s, asset_u, price=entry, rates=rates)
            or (_spread_floor > 0 and _dist_now < _spread_floor - 1e-12))
        _spread = effective_spread(s, asset_u)
    except Exception:
        _too_tight, _spread, _dist_now = False, 0.0, 0.0
    if _too_tight:
        return (f"ไม่ได้เปิดออเดอร์นี้เพราะ ระยะ SL {_dist_now:g} แคบกว่า "
                f"สเปรดจริง ({_spread:g}) — SL อยู่ในสเปรด")
    # ---- P0-5 thesis re-validation (snapshot gates only when fetchable) ---
    if signal_row is not None and snapshot:
        # C1: tick-trust (checked above) never proves the OHLC the snapshot
        # was built from — a yahoo_degraded / short-history gold snapshot
        # must block the card here, not just at fire time.
        if asset_u == "XAUUSD":
            _gold_ohlc_prev = _gold_ohlc_block(s, asset_u, direction,
                                               snapshot)
            if _gold_ohlc_prev:
                return (f"ไม่ได้เปิดออเดอร์นี้เพราะ {_gold_ohlc_prev}: "
                        "ข้อมูลทองเสื่อม/ไม่พอ — งดเปิดออเดอร์ทอง (fail-closed)")
        try:
            if asset_u == "XAUUSD" and _gold_thr_prev:
                _thesis = thesis_validation.validate_thesis(
                    signal_row, snapshot,
                    max_age_min=G(s, "signal_ttl_min"),
                    max_atr_pct=_gold_thr_prev,
                    gold_breakout_only=bool(G(s, "gold_breakout_only")),
                    require_adx=str(direction or "").upper() == "SELL")
            else:
                _thesis = thesis_validation.validate_thesis(
                    signal_row, snapshot,
                    max_age_min=G(s, "signal_ttl_min"))
        except Exception as exc:
            return (f"ไม่ได้เปิดออเดอร์นี้เพราะ thesis_error: "
                    f"ตรวจ thesis ไม่ได้ ({exc})")
        if not _thesis.ok:
            _thesis_human = (_thesis.user_message
                             or _thesis.reason or "signal_thesis_invalidated")
            try:
                _snap_atr_prev = float((snapshot or {}).get("atr_pct") or 0)
            except (TypeError, ValueError):
                _snap_atr_prev = 0.0
            if (asset_u == "XAUUSD" and _gold_thr_prev
                    and _snap_atr_prev > _gold_thr_prev
                    and "regime_blocked" in _thesis.error_codes):
                return (f"ไม่ได้เปิดออเดอร์นี้เพราะ {_thesis_human} "
                        f"[gold_atr_exceeded: ATR {_snap_atr_prev:g}% เกินเพดาน "
                        f"{_gold_thr_prev:g}%]")
            return f"ไม่ได้เปิดออเดอร์นี้เพราะ {_thesis_human}"
    return ""


def size_position(s: AppSettings, entry: float, stop_loss: Optional[float],
                  asset: Optional[str] = None, rates: dict | None = None) -> float:
    """risk_per_trade_pct of settings.capital → lots (risk_to_lot).

    The result is floored at the effective min_lot (Settings page, default
    0.01) so tiny accounts still open a visible size — gold (XAUUSD) can use
    its own Min Lot (gold) override, every other asset uses the base min_lot.
    Sizing uses the per-asset contract value (gold = 100 oz/lot, FX = 100k
    units/lot) so the risk budget converts to a realistic volume.

    P0-2: this function is a PURE sizer — it never decides whether the size is
    ALLOWED. When the risk-based lot is BELOW the min lot, the floor can push
    the real risk ABOVE the per-trade budget; that case must BLOCK the order,
    not silently open an over-risk one. Callers use ``min_lot_budget_breach``
    to detect it (see ``execute_signal``). Kept returning the floored lot so
    the value still matches what the (blocked) order would have been.
    """
    if not entry or not stop_loss:
        return 0.0
    stop_distance = abs(entry - stop_loss)
    # ``price=entry`` converts the raw quote-currency risk into USD (USDJPY:
    # the product is in yen, so without this the size is ~157× too small and
    # the min-lot floor silently opens an over-risk trade).
    lots = risk_to_lot_for(s.capital, s.risk_per_trade_pct, stop_distance,
                           asset or "", price=entry, rates=rates)
    return max(lots, effective_min_lot(s, asset))


def min_lot_budget_breach(s: AppSettings, entry: float,
                          stop_loss: Optional[float],
                          asset: Optional[str] = None,
                          rates: dict | None = None) -> Optional[dict]:
    """Details when the MIN LOT alone risks more than the per-trade budget.

    P0-2 root cause: ``size_position`` floors at ``effective_min_lot``, so a
    stop too wide for the risk budget (prod AUDNZD: 0.00676 × 0.02 × 100k =
    $13.52 = 6.76% vs a 4% budget) silently opened an order risking more than
    ``risk_per_trade_pct``. Correct behaviour = the smallest order the account
    MAY place already exceeds the budget ⇒ there is no valid size ⇒ BLOCK with
    a machine-readable reason instead of forcing a trade.

    Returns None when there is no breach (or the inputs are unusable — the
    normal sizing/validation paths handle those), else a dict with the numbers
    a caller needs to explain the block:
      ``required_lot`` (= the risk-based lot, below the floor),
      ``min_lot``, ``intended_stop_distance``, ``risk_budget``,
      ``minimum_lot_risk``, ``minimum_lot_risk_pct``.
    """
    try:
        if not entry or not stop_loss:
            return None
        stop_distance = abs(float(entry) - float(stop_loss))
        if stop_distance <= 0:
            return None
        capital = float(getattr(s, "capital", 0) or 0)
        risk_pct = float(getattr(s, "risk_per_trade_pct", 0) or 0)
        if capital <= 0 or risk_pct <= 0:
            return None
        min_lot = effective_min_lot(s, asset)
        contract = contract_value_for(str(asset or ""))
        if min_lot <= 0 or contract <= 0:
            return None
        risk_budget = capital * risk_pct / 100.0
        required_lot = risk_to_lot_for(capital, risk_pct, stop_distance,
                                       asset or "", price=entry, rates=rates)
        # Risk of the min-lot order in USD — the raw product is in the pair's
        # QUOTE currency, so convert through the asset's own price (USDJPY:
        # ¥13.52 is NOT $13.52; the breach test must see the converted figure).
        min_lot_risk = risk_usd_of_distance(stop_distance, min_lot,
                                            asset or "", entry,
                                            rates=rates)
        if min_lot_risk is None:
            min_lot_risk = stop_distance * min_lot * contract
        # A tiny tolerance keeps a lot that is ALREADY at the floor (or the
        # risk-based lot equal to the floor) from being flagged by rounding.
        if required_lot >= min_lot - 1e-9:
            return None
        if min_lot_risk <= risk_budget + 1e-9:
            return None
        return {
            "required_lot": round(required_lot, 4),
            "min_lot": round(min_lot, 4),
            "intended_stop_distance": round(stop_distance, 5),
            "risk_budget": round(risk_budget, 2),
            "minimum_lot_risk": round(min_lot_risk, 2),
            "minimum_lot_risk_pct": round(min_lot_risk / capital * 100.0, 2),
        }
    except Exception:
        # Never let a sizing probe block on its own bug — the caller's other
        # gates still protect; a None here means "let the normal path decide".
        return None


def apply_spread(entry: float, direction: str, spread: float) -> float:
    """Paper-fill price with a simulated spread (realism for paper PnL).

    BUYs fill at entry + spread/2 (pay the ask), SELLs at entry − spread/2
    (pay the bid). spread=0 → fill exactly at the mid price (old behaviour).
    """
    if not spread or spread <= 0:
        return entry
    half = spread / 2.0
    return round(entry + half, 5) if str(direction).upper() == "BUY" \
        else round(entry - half, 5)


# ---------------------------------------------------------------------------
# Entry points — used by /approve AND the auto trader
# ---------------------------------------------------------------------------
async def _fresh_thesis_snapshot(db, asset: str) -> Optional[dict]:
    """Best-effort fresh indicator snapshot for P0-5 thesis re-validation.

    Reuses the scanner's own quote pipeline (``fetch_all_snapshots``) so the
    thesis is judged against the SAME indicators the signal was built from —
    not a second, divergent feed. Returns None on ANY failure (the caller
    treats None as FAIL-CLOSED and blocks the order). The 60 s cache inside
    ``fetch_all_snapshots`` keeps this cheap even when many signals fire.
    """
    try:
        snaps = await quotes.fetch_all_snapshots([asset])
    except Exception as exc:
        log.warning("thesis snapshot fetch failed for %s: %s", asset, exc)
        return None
    if not snaps:
        return None
    return snaps.get(asset) if isinstance(snaps, dict) else None


def _gold_ohlc_block(_settings, asset: str, direction: str,
                     snapshot: Optional[dict]) -> str:
    """XAUUSD OHLC-trust pre-check — "" when the thesis snapshot is usable.

    The tick-trust gate (``trusted_quote``) runs earlier on both paths, but a
    present tick says nothing about the OHLC the thesis snapshot was built
    from: with Biquote/Twelve Data down, ``fetch_all_snapshots`` returns a
    yahoo_degraded / short-history snapshot (``trusted`` False, ``ema_slow``
    None) that the thesis math would otherwise read as VALID ("Yahoo never
    fills gold").

    This enforces the trust/history SUBSET explicitly (trusted flag, OHLC
    source, None indicators, sub-200-bar history) rather than calling the
    full ``gold_entry_block_reason`` policy: the trend/ATR/ADX judgments
    belong to the thesis below, and a zero-indicator snapshot (offline
    neutral fakes, and any feed that computed nothing) must keep the
    thesis's skip-zero semantics instead of reading 0==0 as a trend flip.
    Legacy snapshots that carry no provenance keys at all AND complete
    indicators are not blocked — only an explicit degraded signal or
    unverifiable (None/malformed) gold indicators fail closed. Non-gold
    assets always return "". Never raises — an unreadable snapshot blocks
    (``gold_insufficient_history``).
    """
    if str(asset or "").upper() != "XAUUSD":
        return ""
    snap = snapshot if isinstance(snapshot, dict) else {}
    try:
        if snap.get("trusted") is False:
            return "gold_feed_degraded"
        if "yahoo_degraded" in {str(snap.get(k) or "") for k in
                                ("ohlc_source", "feed_source",
                                 "price_source")}:
            return "gold_feed_degraded"
        for key in ("ema_fast", "ema_slow", "adx", "atr_pct",
                    "breakout_state"):
            if snap.get(key) is None:
                return "gold_insufficient_history"
            try:
                val = float(snap.get(key))
            except (TypeError, ValueError):
                return "gold_insufficient_history"
            if val != val or val in (float("inf"), float("-inf")):
                return "gold_insufficient_history"
        bars = snap.get("bar_count")
        if bars is not None:
            try:
                if float(bars) < 200:
                    return "gold_insufficient_history"
            except (TypeError, ValueError):
                return "gold_insufficient_history"
    except Exception:
        return "gold_insufficient_history"
    return ""


async def execute_signal(db, broker, notifier, s: AppSettings, *,
                         user_id: str, asset: str, direction: str,
                         entry: float, stop_loss: Optional[float],
                         take_profit: Optional[float], confidence: float,
                         opportunity: float, signal_id: Optional[str],
                         source: str,
                         volume: Optional[float] = None,
                         signal_row: Optional[dict] = None,
                         rates: dict | None = None,
                         live_price: float | None = None,
                         snapshot: dict | None = None,
                         shared: Optional[SharedCycleState] = None) -> GateReport:
    """Gate → size → place order → journal → notify. The single execution path.

    volume: caller-supplied lot that OVERRIDES risk sizing. Used by
    /trading/extended-open, which forwards the lot of the plan leg the user
    reviewed and confirmed — the order must never open bigger than the plan
    showed (prod 2026-09-11: plan leg #1 said 0.01, the trade opened 0.04
    because the size was recomputed for the FULL risk budget instead of
    leg#1's 50% share at a tighter SL). Auto-trader / approve pass nothing
    and keep the risk_to_lot sizing + min_lot floor.

    rates / live_price / snapshot: cycle-shared prefetches the auto-trader
    hands down (ONE batch per cycle, open-book legs included).
    None (default) keeps the legacy per-signal fetch — manual /approve and
    prefetch misses behave exactly as before.
    shared: the auto-trader's one-per-cycle SharedCycleState (or None).
    Forwarded to _gate_blocked so N signals share 3 analytic reads;
    None keeps the exact legacy per-signal reads.
    """
    # ---- P0-4: configuration validation (fail-closed) ---------------------
    # The settings row is the single source of truth for every risk limit. A
    # self-contradictory row (e.g. per-trade risk 3% > daily loss budget 2%)
    # can blow the daily budget with ONE trade before the circuit breaker
    # sees it. Validate BEFORE any gate: an INVALID config BLOCKS the order
    # (never crashes the worker) and surfaces a machine-readable
    # ``configuration_error``. A settings row that could not be read at all
    # (UNKNOWN) also blocks — a safety limit must never be guessed (extension
    # of the 2026-09-22 settings-read fix).
    _cfg = config_validation.validate_settings(s)
    if not _cfg.ok:
        _cfg_reason = _cfg.reason or "settings_unavailable"
        log.warning("Execution blocked %s %s: %s", direction, asset,
                    _cfg.summary())
        signal_log.log_event(
            db=db, event="order_blocked", signal_id=str(signal_id or ""),
            asset=asset, direction=direction, confidence=confidence, entry=entry,
            source=source,
            reason=f"configuration_error: {_cfg_reason}")
        return GateReport(
            allowed=False, size_lots=0.0,
            rejects=[f"configuration_error: {_cfg_reason}",
                     _cfg.summary()],
            pause=get_pause(db), checks=[_cfg.summary()],
            configuration_error=_cfg_reason)

    # ---- Task 6: gold policy pre-gates (disabled + trusted quote) -----------
    # Order: (1) gold_max_atr_pct==0 blocks EVERYTHING gold; (2) no trusted
    # quote blocks (never fill gold from a degraded/stale/demo source).
    # Both run BEFORE the live-price re-anchor so a degraded quote can never
    # move entry/SL/TP. Non-gold assets skip this entirely.
    _asset_u = str(asset or "").upper()
    _gold_thr: Optional[float] = None
    if _asset_u == "XAUUSD":
        try:
            _gold_thr = float(G(s, "gold_max_atr_pct",
                                zero_as_missing=False))
        except (TypeError, ValueError):
            _gold_thr = 3.5
        if _gold_thr == 0:
            _reason = ("gold_trading_disabled: ปิดการเทรดทอง "
                       "(gold_max_atr_pct=0) — งดเปิดออเดอร์ XAUUSD ทุกกรณี")
            log.warning("Execution blocked %s %s: %s", direction, asset,
                        _reason)
            signal_log.log_event(
                db=db, event="order_blocked", signal_id=str(signal_id or ""),
                asset=asset, direction=direction, confidence=confidence,
                entry=entry, source=source, reason=_reason)
            return GateReport(
                allowed=False, size_lots=0.0, rejects=[_reason],
                pause=get_pause(db), checks=["gold_trading_disabled"])
        try:
            _gold_tq = quotes.trusted_quote("XAUUSD")
        except Exception:
            _gold_tq = None
        if _gold_tq is None:
            _reason = ("gold_quote_unavailable: ไม่มีราคา trusted สำหรับ "
                       "XAUUSD (Biquote/Twelve Data ใช้ไม่ได้) — "
                       "งดเปิดออเดอร์ทองจากแหล่งเสื่อม")
            log.warning("Execution blocked %s %s: %s", direction, asset,
                        _reason)
            signal_log.log_event(
                db=db, event="order_blocked", signal_id=str(signal_id or ""),
                asset=asset, direction=direction, confidence=confidence,
                entry=entry, source=source, reason=_reason)
            return GateReport(
                allowed=False, size_lots=0.0, rejects=[_reason],
                pause=get_pause(db), checks=["gold_quote_unavailable"])

    # ---- Live-price re-anchor (2026-09-08) --------------------------------
    # The stored signal row can be up to SIGNAL_TTL_MIN (30 min) old, so its
    # entry price may no longer be the market price when the order actually
    # fires. Fetch the intraday spot (Yahoo, same feed the scanner uses to
    # re-anchor cards) and shift entry/SL/TP proportionally so the REAL order
    # starts from the CURRENT price — not the price on the card. Fail-safe:
    # any feed error keeps the signal prices (old behaviour) rather than
    # blocking the trade.
    #
    # fetch_trusted_spot (NOT fetch_spot_prices): this writes entry/SL/TP onto
    # a REAL order, so a daily fallback rate must never be the anchor. Prod
    # 2026-09-14: a stale NZDUSD daily rate re-anchored a whole position onto a
    # price the market never printed — the trade then opened, trailed and
    # "closed" on that number. A rejected asset keeps the signal's own prices.
    reanchor_note = ""
    if entry and entry > 0:
        if live_price is None:
            # No prefetched price (manual /approve or prefetch miss) —
            # legacy per-signal fetch.
            try:
                spot, _spot_fail = await quotes.fetch_trusted_spot([asset])
                live_price = float(spot.get(asset) or 0)
            except Exception as exc:
                log.warning("live re-anchor failed for %s: %s", asset, exc)
                live_price = 0.0
        if live_price > 0 and abs(live_price - entry) > 1e-9:
            shift = live_price / entry
            stop_loss = round(stop_loss * shift, 5) if stop_loss else stop_loss
            take_profit = (round(take_profit * shift, 5)
                           if take_profit else take_profit)
            reanchor_note = (f"re-anchor ราคาจริง {entry:g} → {live_price:g} "
                             f"(SL/TP ขยับตามสัดส่วน)")
            log.info("execute_signal re-anchor %s %s: %.5f → %.5f",
                     direction, asset, entry, live_price)
            entry = live_price

    # Converted-USD risk (FX risk conversion): ONE PnL-rate fetch per order
    # attempt — the legs the heat / exposure / sizing / breach / spread
    # gates need to price a JPY-cross leg in USD. Reuses the existing
    # fetch_pnl_rates helper (no new feed); fail-soft None keeps the exact
    # legacy behaviour when the feed is down. The auto-trader hands down its
    # cycle-shared map (open-book legs included); per-signal fetch covers
    # manual /approve and prefetch misses.
    if rates is None:
        try:
            rates = await fetch_pnl_rates([asset])
        except Exception as exc:
            log.warning("rates fetch failed for %s: %s", asset, exc)
            rates = None

    # Effective SL/TP (single shared math with the signal card): stored
    # rows carry กลาง (×1.5) prices — re-derive for sl_distance_mode, then
    # tighten to the risk-budget cap. Skipped for extended-open (explicit
    # plan-leg volume the user reviewed — SL/TP belong to the plan).
    # Sizing then runs on the effective SL, so the floor + heat gate see
    # honest risk and the card preview (same helper) matches.
    cap_note = ""
    if entry > 0 and stop_loss:
        try:
            _eff_sl, _eff_tp, _eff_dist, _tiered, _capped = effective_sl_tp(
                s, entry, float(stop_loss), float(take_profit or 0),
                asset, direction,
                apply_cap=not (volume and float(volume) > 0),
                rates=rates)
            if _tiered:
                log.info("sl_distance_mode=%s → %s %s SL %.5f",
                         s.sl_distance_mode, direction, asset, _eff_sl)
            # Commit the effective SL whenever the helper actually CHANGED it —
            # not just when the tier/cap flags fired. The spread floor (step 3)
            # can raise the distance with BOTH flags False (prod 2026-09-22:
            # USDJPY SELL stored at the 0.005 price cap while the floor wanted
            # 0.045); testing only ``_tiered or _capped`` threw that widening
            # away, so the order opened with the sub-spread stop and TP filled
            # in 43s. ``_eff_dist`` is the authority on the final distance.
            _old_dist = abs(float(entry) - float(stop_loss))
            if _tiered or _capped or abs(_eff_dist - _old_dist) > 1e-12:
                stop_loss = _eff_sl
                if take_profit:
                    take_profit = _eff_tp
            if _capped:
                cap_note = (f"SL เกินงบ → รัด {float(stop_loss):g} "
                            f"(เสี่ยงเท่างบ {float(s.risk_per_trade_pct or 0):g}%)")
                log.info("sl_cap %s %s: capped SL → %.5f (%s)",
                         direction, asset, stop_loss, cap_note)
        except Exception as exc:
            log.warning("effective_sl_tp failed for %s: %s", asset, exc)
    # Fresh indicator snapshot, fetched ONCE and shared by the meta-filter
    # (Gate 7 inside _gate_blocked) and the thesis re-validation below, so
    # both gates judge the SAME market picture. Only when the caller passes
    # the signal row (manual approve / auto-trader); extended-open passes no
    # row, so both gates stand down (meta fails open, thesis is skipped).
    # The auto-trader hands down its cycle-shared snapshot; per-signal
    # fetch covers manual /approve and prefetch misses.
    _meta_snapshot: Optional[dict] = None
    if signal_row:
        _meta_snapshot = (snapshot if snapshot is not None
                          else await _fresh_thesis_snapshot(db, asset))
    report = _gate_blocked(db, s, user_id, asset, confidence, opportunity,
                           entry=entry, stop_loss=stop_loss,
                           direction=direction, volume=volume,
                           meta_snapshot=_meta_snapshot, rates=rates,
                           shared=shared)
    if not report.allowed:
        log.info("Execution blocked for %s %s: %s", direction, asset, report.rejects)
        # Lifecycle log: the gate said NO (pause/limits/news/correlation/...).
        signal_log.log_event(
            db=db, event="order_blocked", signal_id=str(signal_id or ""),
            asset=asset, direction=direction, confidence=confidence, entry=entry,
            source=source, reason="; ".join(report.rejects[:2]) or "gate blocked")
        return report

    lots = (round(float(volume), 2) if volume and float(volume) > 0
            else size_position(s, entry, stop_loss, asset=asset, rates=rates))
    if lots <= 0:
        report.allowed = False
        report.rejects.append("Position sizing returned 0 lots (bad entry/SL)")
        signal_log.log_event(
            db=db, event="order_blocked", signal_id=str(signal_id or ""),
            asset=asset, direction=direction, confidence=confidence, entry=entry,
            source=source, reason=report.rejects[-1])
        return report

    # ---- P0-2: min-lot risk-budget guard (blocks, never forces a trade) ----
    # When NO caller volume is supplied the size comes from risk sizing, which
    # floors at the effective min_lot. If that floor risks MORE than the
    # per-trade budget (stop too wide), the correct action is to BLOCK — not
    # to open an over-risk order (old ``max(lots, min_lot)`` behaviour) nor to
    # shrink the (structural) stop to force a min-lot fill. A caller-supplied
    # volume is a plan leg the user reviewed and confirmed, so it is exempt.
    if not (volume and float(volume) > 0):
        _breach = min_lot_budget_breach(s, entry, stop_loss, asset=asset,
                                          rates=rates)
        if _breach:
            report.allowed = False
            report.rejects.append(
                "minimum_lot_exceeds_risk_budget: "
                f"ไม้เล็กสุดที่เปิดได้ ({_breach['min_lot']:g} lot) เสี่ยง "
                f"${_breach['minimum_lot_risk']:,.2f} "
                f"({_breach['minimum_lot_risk_pct']:.2f}%) เกินงบต่อไม้ "
                f"${_breach['risk_budget']:,.2f} — ระยะ SL "
                f"{_breach['intended_stop_distance']:g} กว้างเกินไปสำหรับทุนนี้ "
                "(ไม่เปิดออเดอร์เสี่ยงเกินงบ)")
            report.size_lots = 0.0
            log.warning("Execution blocked %s %s: min-lot risk budget breach %s",
                        direction, asset, _breach)
            signal_log.log_event(
                db=db, event="order_blocked", signal_id=str(signal_id or ""),
                asset=asset, direction=direction, confidence=confidence,
                entry=entry, source=source,
                reason=("ไม้เล็กสุดเสี่ยงเกินงบต่อไม้ "
                        f"({_breach['minimum_lot_risk_pct']:.2f}% > "
                        f"{float(getattr(s, 'risk_per_trade_pct', 0) or 0):g}%)"))
            return report

    report.size_lots = lots

    # ---- P0-6: stop-inside-the-spread guard (blocks, never opens) ---------
    # The risk-budget cap (sl_cap_distance) is derived from min_lot × contract,
    # so on a tight account it can squeeze the stop to a few price units. On a
    # wide-spread symbol that stop lands INSIDE the bid-ask spread and the very
    # next tick takes it out (prod 2026-09-22 PAPER-000083: USDJPY SELL, SL
    # 0.005 units ≈ 0.5 pip vs a ~1.5 pip real spread → TP filled 43s after
    # entry and booked a fake +$22). effective_sl_tp already raises the SL to
    # k × spread; if the risk BUDGET cannot even fund that k × spread stop at
    # the min lot there is no valid size, so BLOCK with a machine-readable
    # reason instead of opening a trade the market kills instantly. A
    # caller-supplied volume is a reviewed plan leg and is exempt.
    if not (volume and float(volume) > 0) and stop_loss and entry:
        _spread_floor = spread_sl_floor(s, asset)
        _dist_now = abs(float(entry) - float(stop_loss))
        if sl_cap_below_spread(s, asset, price=entry, rates=rates) or (
                _spread_floor > 0 and _dist_now < _spread_floor - 1e-12):
            _spread = effective_spread(s, asset)
            report.allowed = False
            report.rejects.append(
                "sl_narrower_than_spread: "
                f"ระยะ SL {_dist_now:g} แคบกว่าพื้นกันสเปรด "
                f"({SPREAD_SL_FLOOR_MULT:g}× spread = {_spread_floor:g}, "
                f"spread {asset} = {_spread:g}) — ทุน "
                f"${float(getattr(s, 'capital', 0) or 0):,.0f} × ความเสี่ยง "
                f"{float(getattr(s, 'risk_per_trade_pct', 0) or 0):g}% กับ "
                f"lot เล็กสุด {effective_min_lot(s, asset):g} จ่ายค่า stop "
                "ที่กว้างกว่าสเปรดจริงไม่ไหว (ไม่เปิดออเดอร์ที่ตลาดกินทันที)")
            report.size_lots = 0.0
            log.warning("Execution blocked %s %s: SL inside spread "
                        "(dist=%s floor=%s spread=%s)", direction, asset,
                        _dist_now, _spread_floor, _spread)
            signal_log.log_event(
                db=db, event="order_blocked", signal_id=str(signal_id or ""),
                asset=asset, direction=direction, confidence=confidence,
                entry=entry, source=source,
                reason=(f"ระยะ SL {_dist_now:g} แคบกว่าสเปรดจริง "
                        f"({_spread:g}) — SL อยู่ในสเปรด ปิดไม้อัตโนมัติทันที"))
            return report

    # ---- P0-5: final thesis validation (fail-closed) ----------------------
    # Everything above re-checks the ENTRY PRICE and the RISK budget, but not
    # the REASON the signal existed. A signal is up to SIGNAL_TTL_MIN (30) min
    # old by the time it fires; the trend, the Supertrend, the XAU breakout
    # structure and the news state can all have inverted in between. Fetch a
    # FRESH indicator snapshot and refuse to fire when the stored thesis no
    # longer holds. A snapshot that cannot be produced BLOCKS (fail-closed) —
    # an unverifiable thesis must never be assumed valid. The check only runs
    # when the caller passes the signal row (manual approve / auto-trader);
    # extended-open has its own reviewed plan and passes no row.
    if signal_row:
        # Reuses the snapshot fetched above (same picture the meta-filter
        # judged) instead of refetching — one feed read per order attempt.
        _thesis_snapshot = _meta_snapshot
        if _asset_u == "XAUUSD" and _thesis_snapshot is not None:
            # C1: tick-trust (checked at the top) never proves the OHLC the
            # thesis snapshot was built from — a yahoo_degraded /
            # short-history gold snapshot must block here with the Task 2
            # gold code. A missing snapshot falls through to validate_thesis,
            # which fail-closes with latest_snapshot_unavailable as before.
            _gold_ohlc = _gold_ohlc_block(s, asset, direction,
                                          _thesis_snapshot)
            if _gold_ohlc:
                _gold_human = (
                    "ฟีดทองเสื่อม (OHLC ที่ไม่ใช่ Biquote/Twelve Data) — "
                    "งดเปิดออเดอร์ทองจากข้อมูลเสื่อม"
                    if _gold_ohlc == "gold_feed_degraded"
                    else "ข้อมูลทองไม่พอ/ตรวจไม่ได้ (ประวัติสั้นหรือ "
                         "อินดิเคเตอร์ขาด) — งดเปิดออเดอร์ทอง")
                report.allowed = False
                report.thesis_error = _gold_ohlc
                report.rejects.append(
                    f"thesis_error: {_gold_ohlc}: {_gold_human}")
                log.warning("Execution blocked %s %s: %s", direction, asset,
                            _gold_ohlc)
                signal_log.log_event(
                    db=db, event="order_blocked",
                    signal_id=str(signal_id or ""),
                    asset=asset, direction=direction, confidence=confidence,
                    entry=entry, source=source, reason=_gold_human)
                return report
        if _asset_u == "XAUUSD" and _gold_thr:
            # Task 6 parity: the gold threshold, breakout flag and (SELL)
            # ADX requirement travel into the thesis so execution judges the
            # same policy the scanner gated on.
            _thesis = thesis_validation.validate_thesis(
                signal_row, _thesis_snapshot,
                max_age_min=G(s, "signal_ttl_min"),
                max_atr_pct=_gold_thr,
                gold_breakout_only=bool(G(s, "gold_breakout_only")),
                require_adx=str(direction or "").upper() == "SELL")
        else:
            _thesis = thesis_validation.validate_thesis(
                signal_row, _thesis_snapshot,
                max_age_min=G(s, "signal_ttl_min"))
        # Non-blocking confirmations (Supertrend-only conflict/flip — P0-5
        # refinement: EMA is the primary thesis, Supertrend is CONFIRMATION).
        # Log them so the conflict is auditable but DO NOT stop the order.
        for _warn in _thesis.issues:
            if _warn.severity == "warning":
                log.info("Thesis warning %s %s: %s", direction, asset,
                         _warn.message)
        if not _thesis.ok:
            _thesis_reason = _thesis.reason or "signal_thesis_invalidated"
            _thesis_human = _thesis.user_message or _thesis_reason
            report.allowed = False
            report.thesis_error = _thesis_reason
            report.rejects.append(f"thesis_error: {_thesis.summary()}")
            # Task 6 alias: an ATR breach on gold surfaces the execution
            # code gold_atr_exceeded alongside the kept thesis reason, so
            # routers/monitors can match the gold policy directly.
            try:
                _snap_atr = float((_thesis_snapshot or {}).get("atr_pct")
                                  or 0)
            except (TypeError, ValueError):
                _snap_atr = 0.0
            if (_asset_u == "XAUUSD" and _gold_thr
                    and _snap_atr > _gold_thr
                    and "regime_blocked" in _thesis.error_codes):
                report.rejects.append(
                    f"gold_atr_exceeded: ATR {_snap_atr:g}% เกินเพดาน "
                    f"{_gold_thr:g}% — งดเปิดออเดอร์ทองช่วงผันผวนสูง")
            log.warning("Execution blocked %s %s: %s", direction, asset,
                        _thesis.summary())
            signal_log.log_event(
                db=db, event="order_blocked", signal_id=str(signal_id or ""),
                asset=asset, direction=direction, confidence=confidence,
                entry=entry, source=source,
                reason=_thesis_human)
            return report

    # Paper realism: fill at entry ± spread/2. Spread resolves per symbol:
    # user override (spread_overrides) → built-in DEFAULT_SPREADS (realistic
    # typical spread, e.g. gold 0.30 vs EURUSD 0.00010) → legacy global
    # paper_spread. SL/TP stay anchored to the mid-based levels the signal
    # card showed; only the fill price moves, so the position starts with the
    # spread cost baked in exactly like a real account.
    fill_price = apply_spread(entry, direction, effective_spread(s, asset))

    result = await broker.place_order(OrderRequest(
        user_id=user_id, asset=asset, direction=direction, volume=lots,
        entry_price=fill_price, stop_loss=stop_loss, take_profit=take_profit,
    ))
    if not result.ok:
        report.allowed = False
        report.rejects.append(f"Broker rejected order: {result.message}")
        signal_log.log_event(
            db=db, event="order_blocked", signal_id=str(signal_id or ""),
            asset=asset, direction=direction, confidence=confidence, entry=entry,
            source=source, reason=report.rejects[-1])
        return report

    journal_err = record_trade(db, {
        "user_id": user_id, "signal_id": signal_id, "asset": asset,
        "direction": direction, "volume": lots, "entry_price": fill_price,
        "stop_loss": stop_loss, "take_profit": take_profit,
        "status": "open", "source": source, "ticket": result.broker_order_id,
    })
    if journal_err:
        # The order IS on the broker; only the journal row failed. Surface it
        # instead of letting the position vanish from /monitor silently.
        report.warnings.append(
            "เปิดออเดอร์แล้วแต่บันทึก paper_trades ไม่สำเร็จ — position อาจไม่ "
            f"ขึ้นหน้า monitor: {str(journal_err)[:160]}")
    # Lifecycle log: the order actually opened (ticket + volume recorded).
    signal_log.log_event(
        db=db, event="order_opened", signal_id=str(signal_id or ""),
        asset=asset, direction=direction, confidence=confidence, entry=entry,
        stop_loss=stop_loss, take_profit=take_profit, source=source,
        ticket=str(result.broker_order_id or ""), volume=lots,
        reason=f"เปิดออเดอร์ {direction} {lots:g} lots @ {fill_price:g} (" + (
            "auto" if source == "auto" else "อนุมัติเอง") + ")" + (
            f" — {reanchor_note}" if reanchor_note else "") + (
            f" — {cap_note}" if cap_note else ""))
    if notifier is not None:
        try:
            await notifier.notify(
                user_id, "trade_opened",
                f"🤖 {'AUTO' if source == 'auto' else 'APPROVED'} Trade Opened\n"
                f"Asset: {asset}\nDirection: {direction}\nVolume: {lots:.2f} lots"
                f"\nEntry: {fill_price:g}\nSL: {stop_loss if stop_loss is not None else '-'}"
                f"\nTP: {take_profit if take_profit is not None else '-'}"
                f"\nTicket: {result.broker_order_id}",
            )
        except Exception as exc:
            log.error("trade_opened notify failed: %s", exc)
    return report


# ---------------------------------------------------------------------------
# Monitor dashboard — one snapshot for the /monitor page
# ---------------------------------------------------------------------------
def _parse_dt(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def monitor_snapshot(db, broker, s: AppSettings) -> "MonitorSnapshot":
    """Aggregate paper_trades + live broker marks + pause/kill state.

    All reads are fail-safe: a broken broker or missing rows degrade the
    dashboard, never raise.
    """
    from app.models.schemas import (
        MonitorExitRules, MonitorOpenPosition, MonitorSnapshot, MonitorStats,
        MonitorTrade,
    )

    # ---- journal rows ----------------------------------------------------
    # Supabase reads block the event loop — offload to a worker thread so
    # one slow query cannot stall /health, /auth/status and every poll.
    try:
        rows = await asyncio.to_thread(db.select, "paper_trades", limit=500)
    except Exception:
        rows = []
    open_rows = [r for r in rows if r.get("status") == "open"]

    # Partial slices for closed rows whose own pnl is NULL (the old path did
    # these N+1 Supabase reads sequentially) — fanned out with a bounded
    # semaphore so the stages overlap instead of stacking.
    _partial_cache: dict[str, float | None] = {}
    _missing_tickets = [str(r.get("ticket") or "") for r in rows
                        if r.get("status") == "closed"
                        and r.get("pnl") is None
                        and r.get("ticket")]
    if _missing_tickets:
        _partial_sem = asyncio.Semaphore(5)

        async def _one_partial(ticket: str):
            async with _partial_sem:
                return await asyncio.to_thread(
                    partial_realized_pnl, db, ticket)

        _partial_vals = await asyncio.gather(
            *(_one_partial(t) for t in _missing_tickets),
            return_exceptions=True)
        # One ticket's read failing must not 500 the whole monitor: failed
        # lookups degrade to None (row excluded from realized stats, same as
        # "no slices found").
        _partial_cache = {
            t: (None if isinstance(v, Exception) else v)
            for t, v in zip(_missing_tickets, _partial_vals)}

    def _realized_pnl(r: dict) -> float | None:
        """Realized PnL of a journal row, falling back to the sum of its
        partial-close slices when the row itself carries none.

        A scaled-out position closed by the guard can have `pnl = NULL` while
        its `closed` signal-logs hold the real money (prod AUDNZD
        PAPER-000080). Without this the history row showed "-" for a trade
        that actually realized a profit.
        """
        if r.get("pnl") is not None:
            return float(r["pnl"])
        if r.get("status") != "closed":
            return None
        ticket = str(r.get("ticket") or "")
        if ticket in _partial_cache:
            return _partial_cache[ticket]
        return partial_realized_pnl(db, ticket)

    # A closed row counts as realized when EITHER it carries a pnl OR its
    # partial slices do — otherwise a scaled-out trade vanished from the
    # stats (and from the closed-trades table's PnL column).
    closed_rows = []
    for r in rows:
        if r.get("status") != "closed":
            continue
        pnl = _realized_pnl(r)
        if pnl is None:
            continue
        closed_rows.append({**r, "pnl": pnl})

    # ---- independent DB-heavy reads, overlapped --------------------------
    # evaluate_kill (its own paper_trades + equity reads), _loss_pcts, the
    # news-calendar read and the drawdown read are mutually independent —
    # one gather instead of sequential Supabase round-trips. avg_hold_days
    # runs on the already-fetched closed_rows (pure CPU, no read). Fail-safe
    # per key: one failure degrades its own field, never the snapshot.
    smart_on = bool(getattr(s, "smart_exit_enabled", True))
    _need_exit_ctx = bool(smart_on and open_rows)
    _db_keys = ["kill", "avg_hold", "loss_pcts"]
    _db_calls = [
        asyncio.to_thread(evaluate_kill, db, s),
        asyncio.to_thread(avg_hold_days, db, closed_rows),
        asyncio.to_thread(_loss_pcts, db, float(s.capital or 0)),
    ]
    if _need_exit_ctx:
        _db_keys += ["news", "drawdown"]
        _db_calls += [
            asyncio.to_thread(_news_risk, db, s),
            asyncio.to_thread(equity_drawdown_pct,
                              db, float(getattr(s, "capital", 0) or 0)),
        ]
    _db_ctx = dict(zip(
        _db_keys, await asyncio.gather(*_db_calls, return_exceptions=True)))

    _kill_cached = _db_ctx["kill"]
    if isinstance(_kill_cached, Exception):
        _kill_cached = KillSwitchStatus(
            engaged=True,
            triggers=["kill-switch read failed — fail-safe engaged"],
            message="kill switch unavailable — fail-safe engaged")
    _loss_triple = _db_ctx["loss_pcts"]
    if isinstance(_loss_triple, Exception):
        _loss_triple = (0.0, 0.0, 0.0)
    exit_avg_hold = _db_ctx["avg_hold"]
    if isinstance(exit_avg_hold, Exception):
        exit_avg_hold = _AVG_HOLD_FALLBACK_DAYS
    _news_cached = _db_ctx.get("news")
    _drawdown_cached = _db_ctx.get("drawdown", 0.0)
    if isinstance(_drawdown_cached, Exception):
        _drawdown_cached = 0.0

    # ---- live marks ------------------------------------------------------
    # 1) broker-native marks for open tickets (fail-safe)
    marks: dict[str, float] = {}
    try:
        if hasattr(broker, "all_positions"):
            positions = broker.all_positions()
            if inspect.iscoroutine(positions):
                positions = await positions
            else:
                positions = list(positions)
        else:
            positions = []
        for pos in positions:
            price = getattr(pos, "current_price", None)
            if not price and hasattr(broker, "mark_price"):
                try:
                    price = broker.mark_price(pos.ticket)
                    if inspect.iscoroutine(price):
                        price = await price
                except Exception:
                    price = None
            if price:
                marks[str(pos.ticket)] = float(price)
                marks.setdefault("asset:" + str(getattr(pos, "asset", "")).upper(),
                                 float(price))
    except Exception as exc:
        log.warning("monitor: broker marks unavailable: %s", exc)

    # 2) live feed marks per asset (PaperBroker's internal book is a random
    # walk, NOT the market — the old code fell back to entry price which
    # pinned current_price == entry and showed PnL 0.00 forever).
    # Primary source is the intraday spot feed (Yahoo): Frankfurter publishes
    # only ONE close per business day, so intraday FX positions opened at
    # today's close would look "pinned" until tomorrow. Failures are NOT
    # silent: they land in feed_status so the UI can warn the user.
    feed_status: Optional["QuoteFeedStatus"] = None
    # Indicator snapshots fetched ONCE per cycle — the same dict tops up
    # live marks below AND feeds the Smart Exit block, so the monitor makes
    # exactly 1 display batch + 1 snapshot batch (caches keep both cheap).
    feed_snaps: dict[str, dict] = {}
    # Which assets got a live spot mark vs a daily-close fallback — the card
    # shows WHERE each price came from (spot / daily / broker / entry).
    spot_assets: set[str] = set()
    daily_assets: set[str] = set()
    # Closed market + cold in-process caches: last printed price per asset,
    # read from the persistent quote log (see quotes.fetch_last_close_prices).
    last_close_assets: set[str] = set()
    _last_close_prices: dict[str, float] = {}
    _daily_ref: dict[str, float] = {}
    # Display freshness metadata (age/state per asset) — filled by ONE
    # fetch_display_prices batch inside the open-rows block below.
    from app.integrations.quotes import DisplayQuote as _DisplayQuote
    display_meta: dict[str, "_DisplayQuote"] = {}
    _d_prices: dict[str, float] = {}
    _d_meta: dict = {}
    _conv_legs: set[str] = set()
    _trade_assets: list[str] = []
    if open_rows:
        from app.models.schemas import QuoteFeedStatus
        from app.integrations import quotes as quotes_mod
        _trade_assets = sorted({str(r["asset"]).upper() for r in open_rows
                                if r.get("asset")})
        # Conversion legs the PnL helper needs (<quote>USD et al.) ride in
        # the SAME display batch (bounded: a few extra symbols, no
        # per-position loop) so fetch_pnl_rates below is fully seeded and
        # never fires its own spot batch.
        for _a in _trade_assets:
            _leg = pnl_conversion_asset(_a)
            if _leg:
                _conv_legs.add(str(_leg).upper())
            _q = quote_currency(_a)
            _b = base_currency(_a)
            if _q and _q != "USD":
                _conv_legs.add(f"USD{_q}")
            if _b and _b != "USD":
                _conv_legs.add(f"{_b}USD")
        try:
            _d_prices, _d_meta, _d_failures = (
                await quotes_mod.fetch_display_prices(
                    sorted(set(_trade_assets) | _conv_legs)))
            prices, failures = {}, {}
            for asset, price in _d_prices.items():
                if asset in _trade_assets and price and float(price) > 0:
                    marks["asset:" + asset] = float(price)
                    prices[asset] = float(price)
                    # DisplayQuote source → legacy mark vocabulary: only a
                    # DAILY rate badges "daily" (one value per day — the card
                    # must never imply a live intraday tick); every live leg
                    # (biquote / yahoo / yahoo_fallback / gold legs) badges
                    # "spot". Closed/stale ticks still mark — market_state
                    # from meta carries the caveat, and the monitor never
                    # trades on this.
                    _src = getattr(_d_meta.get(asset), "source", "") or ""
                    if _src == "daily":
                        daily_assets.add(asset)
                    else:
                        spot_assets.add(asset)
            failures = {a: _d_failures[a]
                        for a in _trade_assets if a in _d_failures}
            # NOTE: price_source on the position keeps its legacy
            # mark-provenance vocabulary ("spot"/"daily"/"broker"/"entry");
            # the display tick source lives only in DisplayQuote.source,
            # not on the position.
            if isinstance(_d_meta, dict):
                display_meta = {str(k).upper(): v
                                for k, v in _d_meta.items()}
        except Exception as exc:  # whole-feed failure (shouldn't happen —
            # fetch_display_prices isolates per-asset errors, but stay safe)
            prices, failures = {}, {a: str(exc) for a in _trade_assets}
            _d_prices, _d_meta = {}, {}
            log.warning("monitor: display feed unavailable: %s", exc)

        # Daily-close snapshots still top up assets the display batch
        # missed (better than entry price, and works when Yahoo is down).
        # Only truly missing assets are fetched — never a second full batch.
        if failures or not prices:
            try:
                feed_snaps = await quotes_mod.fetch_all_snapshots(
                    [a for a in _trade_assets if a not in prices])
                for asset, snap in feed_snaps.items():
                    price = float((snap or {}).get("price") or 0)
                    if price > 0:
                        marks["asset:" + asset] = price
                        daily_assets.add(asset)
            except Exception as exc:
                log.warning("monitor: daily-close fallback failed: %s", exc)
                feed_snaps = {}

        # Closed market: the display/snapshot caches above are in-process and
        # empty after a restart (Render free tier sleeps), so the old path
        # fell through to entry and showed PnL 0.00. Mark at the last real
        # print before the close instead — display-only, never used to trade.
        if quotes_mod.price_fetch_mode() != "live":
            _last_close_prices = quotes_mod.fetch_last_close_prices(
                db, sorted(set(_trade_assets) | _conv_legs))
            for _asset, _price in _last_close_prices.items():
                # Fresh display marks always win — a logged print only tops
                # up assets the feed could not price at all.
                if (_asset in _trade_assets and _asset not in prices
                        and _price > 0):
                    marks["asset:" + _asset] = float(_price)
                    last_close_assets.add(_asset)
            # Conv legs (and any trade asset the intraday log missed) get a
            # trusted DAILY reference rate from Frankfurter instead of a
            # possibly mis-scaled intraday log row, so PnL stays convertible.
            _daily_ref = await quotes_mod.fetch_daily_reference_prices(
                sorted(_conv_legs | {a for a in _trade_assets
                                     if a not in prices
                                     and a not in last_close_assets}))
            _daily_ref_assets = set(_daily_ref)
            for _asset, _price in _daily_ref.items():
                if _asset in _trade_assets and _asset not in prices \
                        and _asset not in last_close_assets and _price > 0:
                    marks["asset:" + _asset] = float(_price)
                    last_close_assets.add(_asset)

        now_utc = datetime.now(timezone.utc)
        feed_status = QuoteFeedStatus(
            state="ok" if not failures else "error",
            source="biquote+yahoo",
            fetched_at=now_utc,
            failed_assets=sorted(failures),
            message="; ".join(failures[a] for a in sorted(failures))[:300],
        )

    def mark_for(row: dict) -> tuple[float, str]:
        """Resolve the best mark + WHERE it came from.

        Returns (price, source) with source in
        "spot" | "daily" | "broker" | "entry" so the UI can badge every
        mark instead of showing a bare number. Priority: live spot feed
        wins; daily-close snapshots top up what spot missed; broker book
        covers the rest; entry means "no feed, flat PnL".
        """
        ticket = str(row.get("ticket") or "")
        asset_u = str(row.get("asset") or "").upper()
        asset = "asset:" + asset_u
        if asset_u in spot_assets and asset in marks:
            return marks[asset], "spot"
        if asset_u in daily_assets and asset in marks:
            return marks[asset], "daily"
        if asset_u in last_close_assets and asset in marks:
            return marks[asset], "daily"
        if asset in marks:
            return marks[asset], "broker"
        if ticket and ticket in marks:
            return marks[ticket], "broker"
        return float(row.get("entry_price") or 0), "entry"  # unknown → flat, no guess

    def _pos_age_s(row: dict) -> float | None:
        """Display-tick age for one position (None when the batch had none)."""
        try:
            dq = display_meta.get(str(row.get("asset") or "").upper())
            return float(dq.age_seconds) if dq is not None else None
        except (TypeError, ValueError, AttributeError):
            return None

    def _pos_market_state(row: dict) -> str:
        """Display-tick market state for one position ("open" fallback)."""
        try:
            dq = display_meta.get(str(row.get("asset") or "").upper())
            if dq is not None and dq.market_state:
                return str(dq.market_state)
        except AttributeError:
            pass
        return "open"

    # ---- Smart Exit analysis (per-position exit_info) --------------------
    # Read-only evaluation so the monitor shows the same score/quality/
    # recommendation the guard acts on. Fail-safe: disabled → None for all;
    # no indicator snapshot → None (blind HOLD, same rule as the guard).
    exit_snaps: dict[str, dict] = {}
    exit_news_status, exit_news_event = "SAFE", ""
    # exit_avg_hold arrived via the overlapped DB gather above (module
    # fallback when its read failed) — never recomputed here.
    exit_drawdown = 0.0
    if smart_on and open_rows:
        # Reuse feed_snaps from the live-marks block above — only fetch the
        # assets the display batch already covered (no second full batch).
        exit_snaps = dict(feed_snaps or {})
        try:
            from app.integrations import quotes as _quotes_exit
            _exit_assets = sorted({str(r["asset"]).upper() for r in open_rows
                                   if r.get("asset")})
            _missing = [a for a in _exit_assets if a not in exit_snaps]
            if _missing:
                _fresh = await _quotes_exit.fetch_all_snapshots(_missing)
                for _a, _snap in (_fresh or {}).items():
                    exit_snaps[_a] = _snap
        except Exception:
            pass
        # News/drawdown arrived via the overlapped DB gather above — the
        # same calls the old sequential path made, just not re-queried here.
        try:
            _nr = _news_cached
            if isinstance(_nr, Exception):
                raise _nr
            exit_news_status = str(getattr(_nr, "status", "SAFE") or "SAFE").upper()
            _nxt = getattr(_nr, "next_high_impact", None)
            exit_news_event = str(getattr(_nxt, "event", "") or "") if _nxt else ""
        except Exception:
            exit_news_status, exit_news_event = "SAFE", ""
        try:
            exit_drawdown = float(_drawdown_cached or 0.0)
        except Exception:
            exit_drawdown = 0.0

    def exit_info_for(row: dict, mark: float):
        """Build SmartExitInfo for one open row (None when unevaluated)."""
        if not smart_on:
            return None
        try:
            from app.engine import smart_exit as _se
            from app.models.schemas import SmartExitInfo as _SEInfo
            asset_u = str(row.get("asset") or "").upper()
            snap = dict(exit_snaps.get(asset_u) or {})
            if not snap:
                return None
            entry = float(row.get("entry_price") or 0)
            sl = float(row["stop_loss"]) if row.get("stop_loss") is not None else None
            created_dt = _parse_dt(row.get("created_at"))
            age = (market_open_days_between(created_dt, datetime.now(timezone.utc))
                   if created_dt else 0.0)
            age = max(0.0, age)
            d = _se.evaluate_exit(
                asset=asset_u,
                direction=str(row.get("direction") or "").upper(),
                entry_price=entry, price=float(mark),
                stop_loss=sl, age_days=age, settings=s,
                snapshot=snap, news_status=exit_news_status,
                news_event=exit_news_event,
                avg_hold_days=exit_avg_hold,
                drawdown_pct=exit_drawdown)
            return _SEInfo(
                position_age_days=d.position_age_days,
                r_multiple=d.r_multiple,
                exit_score=d.exit_score, quality=d.quality,
                factors={
                    "trend_strength": d.factors.trend_strength,
                    "momentum": d.factors.momentum,
                    "volume_proxy": d.factors.volume_proxy,
                    "market_regime": d.factors.market_regime,
                    "news_risk": d.factors.news_risk,
                    "holding_time": d.factors.holding_time,
                    "volatility": d.factors.volatility,
                    "opportunity_score": d.factors.opportunity_score,
                    "risk_exposure": d.factors.risk_exposure,
                },
                signals={
                    "tp_hit": d.signals.tp_hit, "sl_hit": d.signals.sl_hit,
                    "trailing": d.signals.trailing,
                    "reversal": d.signals.reversal,
                    "news": d.signals.news,
                    "time_stop": d.signals.time_stop,
                },
                recommendation=d.recommendation, final=d.final,
                reasoning=list(d.reasoning or []), trigger=d.trigger,
                behind_days=float(getattr(d, "behind_days", 0.0) or 0.0),
            )
        except Exception:
            return None

    # Quote→USD rate map for unrealized PnL below. Seed ONLY live-spot
    # trade marks (a in spot_assets) PLUS the conversion legs already priced
    # by the single display batch above, so the helper fires no spot batch
    # of its own. Daily-fallback and broker-book marks are DISPLAY marks,
    # not PnL inputs: fetch_pnl_rates trusts seeds unconditionally, so a
    # seeded daily USDJPY would price uPnL via 1/daily (fail-closed-on-daily
    # violated). Legs whose display source is DAILY are likewise NOT seeded
    # (a daily rate must never price a journal entry — same rule the helper
    # enforces on its own fetches); those stay absent and the helper
    # fail-closes as before. Missing rate → None (fail-closed); never a
    # wrong-currency dollar figure.
    _seed = {a: float(marks["asset:" + a])
             for a in _trade_assets
             if (a in spot_assets or a in last_close_assets)
             and marks.get("asset:" + a)}
    for _leg in _conv_legs:
        if _leg in _seed:
            continue
        _ldq = (_d_meta or {}).get(_leg)
        _lpx = (_d_prices or {}).get(_leg)
        if (_lpx and _ldq is not None
                and (getattr(_ldq, "source", "") or "") != "daily"):
            _seed[_leg] = float(_lpx)
            continue
        # Trusted daily reference rate (Frankfurter close) for this leg.
        _dr = _daily_ref.get(_leg)
        if _dr and _dr > 0:
            _seed[_leg] = float(_dr)
            continue
        # Conv legs are otherwise NEVER seeded from the last-close log: those
        # rows are intraday prints that may be mis-scaled (e.g. a JPYUSD row
        # carrying the USDJPY price), which would inflate PnL ~100x.
        # Conversion keeps the existing fail-closed behaviour otherwise.
    pnl_rates = await fetch_pnl_rates(
        [str(r["asset"]) for r in open_rows if r.get("asset")], seed=_seed)

    open_positions = []
    for r in open_rows:
        mark, price_source = mark_for(r)
        entry = float(r.get("entry_price") or 0)
        # asset ต้องส่งเข้าไปด้วย — ไม่งั้น PaperBrokerPnl ใช้ FX contract
        # 100,000 กับ XAUUSD (ควรเป็น 100 oz) → uPnL ผิด 1,000 เท่า
        # และต้องแปลง quote→USD ไม่งั้น USDJPY คืนค่าเป็นเยน (ไม่ใช่ USD)
        _u = PaperBrokerPnl.compute(SimpleNamespace(
            direction=str(r["direction"]).upper(),
            current_price=mark,
            entry_price=entry,
            volume=float(r.get("volume") or 0),
            asset=str(r.get("asset") or "")), rates=pnl_rates)
        unrealized = round(_u, 2) if _u is not None else None
        # --- Explainability: R / $risk / source / step-by-step notes ---
        # Every number on the monitor table gets its derivation so the UI
        # shows math instead of bare values. Fail-safe: any error → zeros.
        r_multiple = 0.0
        risk_amount = 0.0
        _risk_unconverted = False  # True → $risk unknown (fail-closed note)
        calc_notes: list[str] = []
        exit_info = exit_info_for(r, mark)
        try:
            asset_u = str(r.get("asset") or "").upper()
            direction_u = str(r.get("direction") or "").upper()
            sign = 1.0 if direction_u == "BUY" else -1.0
            vol = float(r.get("volume") or 0)
            sl_v = float(r["stop_loss"]) if r.get("stop_loss") is not None else None
            tp_v = float(r["take_profit"]) if r.get("take_profit") is not None else None
            contract = contract_value_for(asset_u)
            sl_dist = abs(entry - sl_v) if (sl_v is not None and entry) else 0.0
            if sl_dist > 0:
                r_multiple = round(sign * (mark - entry) / sl_dist, 2)
                # $ at risk if stopped = (dist × lots × contract) converted
                # from the QUOTE currency to USD (USDJPY → yen → USD; the
                # nominal figure would read ~157× too large). pnl_rates
                # prices the cross legs (JPYUSD, GBPUSD, ...) — calling
                # WITHOUT it booked raw quote currency as USD on every
                # non-USD-quoted cross (prod GBPJPY $4209.44 vs $26.43).
                _r_usd = risk_usd_of_distance(
                    sl_dist, vol, asset_u, entry, rates=pnl_rates)
                if _r_usd is None:
                    # Fail-closed: quote→USD leg underivable — keep $0
                    # plus an honest note, never a wrong-currency figure.
                    risk_amount = 0.0
                    _risk_unconverted = True
                else:
                    risk_amount = round(_r_usd, 2)
                    _risk_unconverted = False
            src_label = {"spot": "spot สด (intraday, Yahoo-first)",
                         "daily": "daily close (สำรองตอน spot ล่ม)",
                         "broker": "broker book (สำรอง)",
                         "entry": "entry (ไม่มี feed — PnL นิ่ง)"}.get(
                             price_source, price_source or "?")
            calc_notes.append(
                f"ราคาปัจจุบัน {mark:g} มาจาก {src_label}")
            calc_notes.append(
                f"uPnL = {'+' if sign > 0 else '−'}(mark−entry) × {vol:g} lots "
                f"× contract {contract:g} → " + (
                    f"${unrealized:,.2f}" if unrealized is not None
                    else "— (แปลงสกุลเงินไม่สำเร็จ)"))
            if sl_dist > 0:
                calc_notes.append(
                    f"R = {direction_u}×({mark:g}−{entry:g}) ÷ SLระยะ {sl_dist:g} "
                    f"→ {r_multiple:+.2f}R")
                if _risk_unconverted:
                    _q = quote_currency(asset_u) or asset_u[-3:]
                    calc_notes.append(
                        f"ถ้าโดน SL: แปลงสกุลเงินไม่สำเร็จ ({_q}→USD "
                        f"ไม่มีเรท) — $risk แสดง $0.00 ชั่วคราว")
                else:
                    calc_notes.append(
                        f"ถ้าโดน SL เสีย ${risk_amount:,.2f} "
                        f"({sl_dist:g} × {vol:g} × {contract:g})")
            if tp_v is not None and sl_dist > 0:
                tp_r = abs(tp_v - entry) / sl_dist
                calc_notes.append(f"TP อยู่ที่ {tp_r:.2f}R (TP {tp_v:g})")
            be_r = float(getattr(s, "breakeven_trigger_r", 0) or 0)
            if be_r > 0 and sl_dist > 0:
                be_price = entry + sign * be_r * sl_dist
                calc_notes.append(
                    f"Breakeven ที่ +{be_r:g}R → ราคา {be_price:g} "
                    f"(ถึงแล้ว SL ย้ายมาทุน)")
            pt_r = float(getattr(s, "partial_trigger_r", 0) or 0)
            pt_pct = float(getattr(s, "partial_close_pct", 0) or 0)
            if pt_r > 0 and pt_pct > 0 and sl_dist > 0:
                pt_price = entry + sign * pt_r * sl_dist
                calc_notes.append(
                    f"แบ่งปิด {pt_pct:g}% ที่ +{pt_r:g}R → ราคา {pt_price:g}")
            isl = r.get("initial_stop_loss")
            if (isl is not None and sl_v is not None
                    and abs(float(isl) - sl_v) > 1e-9):
                calc_notes.append(
                    f"SL ขยับ {float(isl):g} → {sl_v:g} "
                    f"({str(r.get('sl_move_reason') or '') or 'guard'})")
            if exit_info is not None:
                calc_notes.append(
                    f"Smart Exit {exit_info.exit_score:.0f}/100 "
                    f"({exit_info.quality}) → {exit_info.final}")
        except Exception:
            pass
        open_positions.append(MonitorOpenPosition(
            id=str(r.get("id")), ticket=str(r.get("ticket") or ""),
            asset=r["asset"], direction=str(r["direction"]).upper(),
            volume=float(r.get("volume") or 0),
            initial_volume=(float(r["initial_volume"])
                            if r.get("initial_volume") is not None else None),
            entry_price=entry,
            stop_loss=float(r["stop_loss"]) if r.get("stop_loss") is not None else None,
            take_profit=float(r["take_profit"]) if r.get("take_profit") is not None else None,
            current_price=mark,
            unrealized_pnl=unrealized,
            source=r.get("source", "auto"),
            created_at=_parse_dt(r.get("created_at")),
            # SL/TP move tracking (migration 021) — the UI badges cells whose
            # value differs from the level the position opened with.
            initial_stop_loss=float(r["initial_stop_loss"]) if r.get("initial_stop_loss") is not None else None,
            initial_take_profit=float(r["initial_take_profit"]) if r.get("initial_take_profit") is not None else None,
            sl_moved_at=_parse_dt(r.get("sl_moved_at")),
            sl_move_reason=str(r.get("sl_move_reason") or ""),
            tp_moved_at=_parse_dt(r.get("tp_moved_at")),
            tp_move_reason=str(r.get("tp_move_reason") or ""),
            exit_info=exit_info,
            r_multiple=r_multiple,
            risk_amount=risk_amount,
            price_source=price_source,
            # Freshness of the mark from the display batch above (looked
            # up, never fetched per position). Absent → None/"open".
            price_age_s=_pos_age_s(r),
            market_state=_pos_market_state(r),
            calc_notes=calc_notes,
        ))

    def _holding_days(r: dict) -> float | None:
        """Realized created_at → closed_at span in TRADING days; None when
        not closeable.

        Weekend closure is subtracted (shared schemas.market_open_days_between)
        so the badge shows the SAME age the guard acted on — otherwise a trade
        held over a weekend would read 6.9 days in the popup while the guard
        measured 4.9.
        """
        c = _parse_dt(r.get("created_at"))
        x = _parse_dt(r.get("closed_at"))
        if c is None or x is None:
            return None
        return round(max(0.0, market_open_days_between(c, x)), 2)

    recent = [MonitorTrade(
        id=str(r.get("id")), asset=r["asset"],
        direction=str(r["direction"]).upper(),
        volume=float(r.get("volume") or 0),
        initial_volume=(float(r["initial_volume"])
                        if r.get("initial_volume") is not None else None),
        entry_price=float(r.get("entry_price") or 0),
        exit_price=float(r["exit_price"]) if r.get("exit_price") is not None else None,
        pnl=_realized_pnl(r),
        status=r.get("status", "open"), source=r.get("source", "auto"),
        ticket=r.get("ticket"), close_reason=r.get("close_reason"),
        closed_at=_parse_dt(r.get("closed_at")),
        created_at=_parse_dt(r.get("created_at")),
        holding_days=_holding_days(r),
        stop_loss=float(r["stop_loss"]) if r.get("stop_loss") is not None else None,
        initial_stop_loss=(float(r["initial_stop_loss"])
                           if r.get("initial_stop_loss") is not None else None),
    ) for r in sorted(
        rows, key=lambda r: str(r.get("created_at") or ""), reverse=True)[:50]]

    # ---- stats (realized basis — see realized_stats) ----------------------
    now = datetime.now(timezone.utc)
    st = realized_stats(rows, closed_rows)
    stats = MonitorStats(
        open_positions=len(open_rows), **st,
    )

    # ---- live exit rules (close-reason popup explainability) -------------
    # Same derivation the workers use (smart_exit.left_behind_days), so the
    # popup can say "ถือ 4.2 วัน เกินเกณฑ์ 4.2 วัน" without storing prose.
    try:
        from app.engine import smart_exit as _se_rules
        # Reuse the overlapped gather above — same derivation, no second read.
        _avg_hold = exit_avg_hold
        exit_rules = MonitorExitRules(
            smart_exit_enabled=bool(getattr(s, "smart_exit_enabled", True)),
            max_hold_days=int(getattr(s, "max_hold_days", 0) or 0),
            avg_hold_days=round(float(_avg_hold or 0.0), 2),
            left_behind_days=round(_se_rules.left_behind_days(
                settings=s, avg_hold_days=_avg_hold), 2),
            no_behind_hold_mult=float(getattr(s, "no_behind_hold_mult", 0) or 0),
            no_behind_min_r=float(getattr(s, "no_behind_min_r", 0) or 0),
            no_behind_min_days=float(getattr(s, "no_behind_min_days", 0) or 0),
            time_stop_min_r=float(getattr(s, "time_stop_min_r", 0) or 0),
            exit_score_close=float(getattr(s, "exit_score_close", 0) or 0),
        )
    except Exception as exc:
        log.warning("exit_rules build failed: %s", exc)
        exit_rules = None

    # ---- live portfolio value (home page Current Equity / Current PnL) ----
    # PnL = realized (closed rows) + unrealized (live marks) — computed from
    # the DB so every page shares one truth and stats-reset zeroes it.
    unrealized_total = round(sum(p.unrealized_pnl or 0.0 for p in open_positions), 2)
    live_pnl = round(stats.pnl_total + unrealized_total, 2)
    live_equity = round(s.capital + live_pnl, 2)

    # ---- kill switch (single shared path — see evaluate_kill) ------------
    # Evaluated in the overlapped DB gather above; same status object the
    # sequential path returned.
    kill = _kill_cached

    # ---- real Risk Engine status (plan A 2026-09-09) ----------------------
    # Same inputs the portfolio_monitor worker uses: open risk in account
    # currency (|entry-SL| x lots x contract), live equity, realized PnL
    # windows and snapshot peak — so the monitor card can never disagree
    # with the worker's pause verdict again. The raw product is in the QUOTE
    # currency, so convert it to USD (a USDJPY leg would otherwise read as
    # ~157× its real risk and fabricate a pause — same class as the heat
    # gate). Fail-safe: any error degrades to None (the card shows "no data",
    # never a fake "low").
    risk_status = None
    try:
        from app.engine.risk_engine import (
            PortfolioSnapshot as _RiskSnap,
            risk_engine_for_settings as _engine_for,
        )
        _open_risk = 0.0
        for _t in open_rows:
            if _t.get("stop_loss") and _t.get("entry_price"):
                try:
                    _t_asset = str(_t.get("asset") or "")
                    _t_entry = float(_t["entry_price"])
                    _t_dist = abs(_t_entry - float(_t["stop_loss"]))
                    # Zero volume = zero risk. `volume or 1` booked a phantom
                    # FULL lot on a fully-closed row that still read as open
                    # (prod 2026-09-23: +437 USD phantom risk → false pause).
                    _t_lots = float(_t.get("volume") or 0)
                    if _t_lots <= 0:
                        continue
                    # Converted open risk (FX risk conversion I2): reuse the
                    # pnl_rates map fetched above for unrealized PnL — no new
                    # feed calls on this path. None/absent leg keeps the exact
                    # legacy raw fallback below.
                    _t_r = risk_usd_of_distance(_t_dist, _t_lots, _t_asset,
                                                _t_entry, rates=pnl_rates)
                    if _t_r is None:
                        _t_r = _t_dist * _t_lots * contract_value_for(_t_asset)
                    _open_risk += _t_r
                except Exception:
                    continue
        # Reuse the overlapped gather above — same windows, no second read.
        _daily, _weekly, _monthly = _loss_triple
        _peak = await asyncio.to_thread(
            peak_equity, db, float(s.capital or 0), live_equity)
        _risk_snap = _RiskSnap(
            starting_capital=float(s.capital or 0),
            peak_equity=_peak,
            current_equity=live_equity,
            realized_pnl_today=-_daily / 100.0 * float(s.capital or 0),
            realized_pnl_week=-_weekly / 100.0 * float(s.capital or 0),
            realized_pnl_month=-_monthly / 100.0 * float(s.capital or 0),
            open_risk=_open_risk,
            open_positions=len(open_rows),
        )
        risk_status = _engine_for(s).check(_risk_snap)
    except Exception as exc:
        log.warning("monitor: risk eval failed: %s", exc)
        risk_status = None

    # Market clock for the home-page banner — same shared helper the hard
    # Gate 0b uses, so the banner and the gate can never disagree.
    try:
        _mkt_closed = bool(is_market_closed())
        _mkt_next = next_market_open() if _mkt_closed else None
    except Exception:
        _mkt_closed, _mkt_next = False, None

    # Pause read off the event loop like every other monitor DB read.
    pause = await asyncio.to_thread(get_pause, db)

    return MonitorSnapshot(
        pause=pause, order_mode=s.effective_entry_mode(),
        capital=s.capital,
        kill=kill, risk=risk_status, stats=stats, open_positions=open_positions, recent=recent,
        generated_at=now,
        feed_status=feed_status,
        equity=live_equity, pnl=live_pnl,
        exit_rules=exit_rules,
        market_closed=_mkt_closed, next_open_utc=_mkt_next,
    )
