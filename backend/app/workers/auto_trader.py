"""Worker #5 — AutoTrader (every 1 min).

Reads entry_mode from trading_settings (P1-2; falls back to the legacy
order_mode when entry_mode is unset — see AppSettings.effective_entry_mode):
    auto      → pick up pending signals, run the full execution gate, fire orders
    confirm   → do nothing (signals wait for a human /approve; legacy semi_auto)
    advisory  → do nothing at all (signals are informational; legacy manual)

All orders go through app.services.execution.execute_signal — the same path as
/approve — so the pause switch, kill switch, frequency limits, news block,
correlation cap and risk officer apply identically to both paths.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import math
from datetime import datetime, timedelta, timezone

from app.api.routes.settings import try_load_settings
from app.services import execution, signal_log, signal_queue
from app.services.execution import expire_stale_pending_signals, now_iso

log = logging.getLogger(__name__)

QUEUE_PAGE_SIZE = 200
QUEUE_SCAN_MAX = 1000


def _queue_ttl(settings) -> float:
    try:
        ttl = float(settings.signal_ttl_min)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("signal_ttl_min must be a finite number > 0") from exc
    if not math.isfinite(ttl) or ttl <= 0:
        raise ValueError("signal_ttl_min must be a finite number > 0")
    return ttl


def _load_pending_signal_queue(db, settings) -> tuple[list[dict], bool]:
    """Read pending signals oldest-first with a bounded strict scan."""
    rows: list[dict] = []
    offset = 0
    while len(rows) < QUEUE_SCAN_MAX:
        page_size = min(QUEUE_PAGE_SIZE, QUEUE_SCAN_MAX - len(rows))
        page = db.select_ex(
            "signals", filters={"approval": "pending"},
            order="created_at", desc=False, limit=page_size, offset=offset,
        )
        if not page:
            break
        rows.extend(page)
        if len(page) < page_size:
            break
        offset += len(page)
    return rows, len(rows) >= QUEUE_SCAN_MAX


def _queue_capacity(settings, open_count: int) -> int:
    try:
        max_open = int(settings.max_open_positions)
        batch_limit = int(settings.auto_trader_batch_limit)
    except (TypeError, ValueError):
        return 0
    return max(0, min(max_open - int(open_count), batch_limit))


def _expire_queue_row(db, signal: dict, reason: str) -> bool:
    expected = {"approval": "pending"}
    changed = db.update_if(
        "signals", signal.get("id"), {"approval": "expired"}, expected)
    if not changed:
        changed = db.update_if(
            "signals", signal.get("id"), {"approval": "rejected"}, expected)
    if not changed:
        return False
    signal_log.log_event(
        db=db, event="expired", signal_id=str(signal.get("id") or ""),
        asset=str(signal.get("asset") or ""),
        direction=str(signal.get("direction") or ""),
        confidence=signal.get("confidence"), entry=signal.get("entry"),
        source="auto", reason=reason,
    )
    return True


def _log_queue_block(db, candidates: list[dict], reason: str, limit: int) -> None:
    for candidate in candidates[:max(1, limit)]:
        signal = candidate["signal"]
        signal_log.log_event(
            db=db, event="order_blocked", signal_id=str(signal.get("id") or ""),
            asset=str(signal.get("asset") or ""),
            direction=str(signal.get("direction") or ""),
            confidence=signal.get("confidence"), entry=signal.get("entry"),
            source="auto", reason=reason,
        )


def _load_strict_frequency_counts(db) -> tuple[int, int]:
    rows = db.select_ex("paper_trades", limit=500)
    now = datetime.now(timezone.utc)
    return execution._split_trade_counts(
        rows, now.date().isoformat(), (now - timedelta(days=7)).isoformat()[:10])


def _global_queue_block(db, settings, shared) -> tuple[str, str] | None:
    """Cycle-wide gates that must stop every candidate before execution."""
    closed = execution.market_closed_block()
    if closed:
        return "market_closed", closed
    pause = execution.get_pause(db)
    if pause.paused:
        return "trading_paused", f"Trading paused: {pause.reason or 'manual pause'}"
    kill = execution.evaluate_kill(db, settings)
    if kill.engaged:
        return "kill_switch", kill.message
    if shared is not None:
        if shared.today_count >= int(settings.max_trades_daily):
            return ("daily_limit",
                    f"Daily limit reached ({shared.today_count}/{settings.max_trades_daily})")
        if shared.week_count >= int(settings.max_trades_weekly):
            return ("weekly_limit",
                    f"Weekly limit reached ({shared.week_count}/{settings.max_trades_weekly})")
    return None


def _clean_pending_queue(
    db, signals: list[dict], settings, *, now: datetime, ttl_min: float,
) -> tuple[list[dict], int]:
    """Remove poison/low-value rows from this cycle with an audit trail."""
    allowed_assets = {str(asset).upper() for asset in settings.effective_assets()}
    eligible: list[dict] = []
    cleaned = 0
    for signal in signals:
        if str(signal.get("approval") or "pending") != "pending":
            continue
        asset = str(signal.get("asset") or "").upper()
        if asset not in allowed_assets:
            reason = (f"queue_asset_not_allowed: {asset or '(missing)'} "
                      f"not in live allowed_assets")
            if _expire_queue_row(db, signal, reason):
                cleaned += 1
            continue
        breakdown = signal_queue.score_breakdown(signal, now, ttl_min)
        if breakdown is None:
            if _expire_queue_row(
                    db, signal, "queue_invalid_timestamp: created_at missing/invalid"):
                cleaned += 1
            continue
        if breakdown["effective_score"] < signal_queue.MIN_EFFECTIVE_SCORE:
            reason = (
                "queue_score_below_floor: "
                f"effective_score={breakdown['effective_score']:.4f} < "
                f"minimum={signal_queue.MIN_EFFECTIVE_SCORE:g}"
            )
            if _expire_queue_row(db, signal, reason):
                cleaned += 1
            continue
        eligible.append(signal)
    return eligible, cleaned


async def trade_once(db, broker, notifier) -> dict:
    """One auto-trader cycle. Returns a small summary for logs/tests."""
    # STRICT read (fail-closed, prod 2026-09-24): an unreadable settings row
    # aborts the cycle — sizing/gates on guessed limits is how sub-floor
    # stops fired while the floor was active. Expiry still runs (harmless
    # cleanup with its own canonical fallback).
    s = try_load_settings(db)
    if s is None:
        log.error("auto-trader: settings unreadable — aborting cycle "
                  "(fail-closed, no guessed limits)")
        expired = expire_stale_pending_signals(db)
        return {"mode": "unknown", "picked": 0, "fired": 0,
                "expired": expired, "aborted": "settings_unreadable"}
    try:
        ttl_min = _queue_ttl(s)
    except ValueError as exc:
        log.error("auto-trader: invalid signal_ttl_min — aborting cycle: %s", exc)
        return {"mode": s.effective_entry_mode(), "picked": 0, "fired": 0,
                "expired": 0, "aborted": "invalid_signal_ttl", "detail": str(exc)}
    if not s.entry_is_auto():
        # Still expire stale pending signals so the signals page never shows
        # dead entries — expiry is not an auto-mode-only concern.
        expired = expire_stale_pending_signals(db, ttl_min=ttl_min)
        return {"mode": s.effective_entry_mode(), "picked": 0, "fired": 0,
                "expired": expired}

    expired = expire_stale_pending_signals(db, ttl_min=ttl_min)
    # Fail-soft preview is used only to explain an open-book read failure. The
    # authoritative queue read below is strict and fail-closed.
    pending = db.select("signals", filters={"approval": "pending"},
                        limit=QUEUE_PAGE_SIZE)
    # Defense-in-depth for the duplicate-position loop (2026-09-04): never
    # stack a second position on an asset that already has one open. The
    # scanner now dedups too, but this gate is the last line before an order
    # leaves the platform.
    #
    # FAIL-CLOSED (2026-09-07): the old read used db.select, which swallows
    # errors and returns [] — a transient Supabase hiccup (prod 2026-09-06
    # 21:25 UTC) made this gate see NO open positions and fired duplicate
    # AUDUSD/XAUUSD orders on top of live ones. Now: (1) a read error aborts
    # the whole cycle — never trade when the safety data is unavailable;
    # (2) the broker's own book (DB-independent, rehydrated at startup) is
    # merged in as a second source of truth.
    try:
        open_rows = db.select_ex("paper_trades", filters={"status": "open"},
                                 limit=200)
        open_assets = {
            str(r.get("asset") or "").upper() for r in open_rows}
    except Exception as exc:
        short = f"{type(exc).__name__}: {exc}"[:200]
        log.error("auto-trader: cannot read open positions (%s) — aborting "
                  "cycle, %d pending signal(s) untouched", exc, len(pending))
        for sig in pending:
            signal_log.log_event(
                db=db, event="order_blocked", signal_id=str(sig.get("id") or ""),
                asset=str(sig.get("asset") or ""),
                direction=str(sig.get("direction") or ""),
                confidence=sig.get("confidence"), entry=sig.get("entry"),
                source="auto",
                reason="อ่านสถานะไม้เปิดไม่สำเร็จ — งดเทรดรอบนี้ (fail-safe กันเปิดซ้ำ)"
                f" (สาเหตุ: {short})")
        return {"mode": "auto", "picked": len(pending), "fired": 0,
                "blocked": 0, "skipped": 0, "expired": expired,
                "aborted": "open_positions_unreadable", "detail": short}
    broker_assets: set[str] = set()
    broker_positions: list = []
    try:
        if broker is not None and hasattr(broker, "all_positions"):
            positions = broker.all_positions()
            if inspect.iscoroutine(positions):
                positions = await positions
            broker_positions = list(positions or [])
            broker_assets = {
                str(getattr(p, "asset", "") or "").upper()
                for p in broker_positions}
    except Exception as exc:
        log.warning("auto-trader: broker book read failed (%s) — the DB "
                    "layer still guards the gate", exc)
    open_assets |= broker_assets

    try:
        pending, scan_truncated = _load_pending_signal_queue(db, s)
    except Exception as exc:
        short = f"{type(exc).__name__}: {exc}"[:200]
        log.error("auto-trader: cannot read pending signal queue (%s) — "
                  "aborting cycle", exc)
        return {"mode": "auto", "picked": 0, "fired": 0,
                "blocked": 0, "skipped": 0, "expired": expired,
                "aborted": "pending_signals_unreadable", "detail": short}
    picked = len(pending)
    cycle_now = datetime.now(timezone.utc)
    pending, cleaned = _clean_pending_queue(
        db, pending, s, now=cycle_now, ttl_min=ttl_min,
    )
    expired += cleaned
    skipped = 0
    eligible_pending: list[dict] = []
    for sig in pending:
        asset = str(sig.get("asset") or "").upper()
        if asset in open_assets:
            skipped += 1
            signal_log.log_event(
                db=db, event="order_blocked", signal_id=str(sig.get("id") or ""),
                asset=asset, direction=str(sig.get("direction") or ""),
                confidence=sig.get("confidence"), entry=sig.get("entry"),
                source="auto",
                reason=f"{asset} มีไม้เปิดอยู่แล้ว — รอปิดไม้เดิมก่อน")
        else:
            eligible_pending.append(sig)

    open_count = max(len(open_rows), len(broker_positions))
    capacity = _queue_capacity(s, open_count)
    try:
        audit_limit = max(1, int(s.auto_trader_batch_limit))
    except (TypeError, ValueError):
        audit_limit = 1

    try:
        ranked = signal_queue.rank_pending_signals(
            eligible_pending, now=cycle_now,
            ttl_min=ttl_min, open_assets=open_assets,
        )
    except (TypeError, ValueError) as exc:
        log.error("auto-trader: invalid signal_ttl_min — aborting cycle: %s", exc)
        return {"mode": "auto", "picked": picked, "fired": 0,
                "blocked": 0, "skipped": skipped, "expired": expired,
                "aborted": "invalid_signal_ttl", "detail": str(exc)}
    pending = [row["signal"] for row in ranked]
    if scan_truncated:
        log.warning("auto-trader: pending queue scan reached %d-row cap",
                    QUEUE_SCAN_MAX)
    incumbent_row = next((row for row in ranked if row["is_incumbent"]), None)
    top_scores = ";".join(
        f"{row['signal'].get('id')}:raw_score={row['score']['raw_score']:.4f}"
        f":effective_score={row['effective_score']:.4f}"
        f":age_minutes={row['score']['age_minutes']:.4f}"
        f":ttl_minutes={row['score']['ttl_minutes']:.4f}"
        f":remaining_factor={row['score']['remaining_factor']:.4f}"
        f":margin={row['margin']:.4f}"
        for row in ranked[:10]
    )
    log.info(
        "signal_queue_ranked candidates=%d capacity=%d scan_cap=%d "
        "truncated=%s incumbent_id=%s policy_version=%d evaluated_at=%s top10=%s",
        len(ranked), capacity, QUEUE_SCAN_MAX, scan_truncated,
        incumbent_row["signal"].get("id") if incumbent_row else None,
        signal_queue.POLICY_VERSION, cycle_now.isoformat().replace("+00:00", "Z"),
        top_scores,
    )
    if capacity <= 0:
        _log_queue_block(
            db, ranked, "queue_no_capacity: no open slot remains", audit_limit)
        return {"mode": "auto", "picked": picked, "fired": 0,
                "blocked": 0, "skipped": skipped, "expired": expired,
                "queue_capacity": 0, "queue_candidates": len(ranked),
                "queue_scan_truncated": scan_truncated,
                "aborted": "no_capacity"}
    # Frequency counts come from a strict read; a fail-soft shared-builder
    # failure must never turn "unreadable" into zero trades. If the broader
    # analytic snapshot is unavailable, keep the strict counts/open book and
    # let the remaining per-signal checks use their legacy fallback.
    # Pause/kill/cooldown stay fresh per signal inside the gate. Mutated below
    # after each fired order so intra-cycle limits see earlier fires.
    try:
        today_count, week_count = _load_strict_frequency_counts(db)
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"[:300]
        log.error("auto-trader: frequency state unreadable — aborting: %s", reason)
        _log_queue_block(
            db, ranked, f"queue_frequency_state_unreadable: {reason}", audit_limit)
        return {"mode": "auto", "picked": picked, "fired": 0,
                "blocked": 0, "skipped": skipped, "expired": expired,
                "queue_capacity": capacity, "queue_candidates": len(ranked),
                "queue_scan_truncated": scan_truncated,
                "aborted": "frequency_state_unreadable", "detail": reason}
    shared = execution.build_shared_cycle_state(db, s)
    if shared is None:
        shared = execution.SharedCycleState(
            today_count=today_count, week_count=week_count,
            open_rows=list(open_rows))
    else:
        shared.today_count = today_count
        shared.week_count = week_count
        shared.open_rows = list(open_rows)
    global_block = _global_queue_block(db, s, shared)
    if global_block is not None:
        code, reason = global_block
        log.warning("auto-trader: queue aborted by global gate %s: %s", code, reason)
        _log_queue_block(
            db, ranked, f"queue_global_block {code}: {reason}", audit_limit)
        return {"mode": "auto", "picked": picked, "fired": 0,
                "blocked": 0, "skipped": skipped, "expired": expired,
                "queue_capacity": capacity, "queue_candidates": len(ranked),
                "queue_scan_truncated": scan_truncated,
                "aborted": code, "detail": reason}
    # ONE shared quote batch per cycle (prod 2026-10-21: per-signal
    # fetch_trusted_spot + fetch_pnl_rates + fetch_all_snapshots = 3
    # sequential network batches × N signals blew the 50 s watchdog, AND
    # the per-signal rates map carried no OPEN-book legs so heat/exposure
    # read the open JPY leg at ¥-as-$ while the card converted it).
    # Prefetch once for pending + open assets; per-signal misses fall back
    # to the legacy per-signal fetch inside execute_signal.
    _prefetch_assets = sorted(
        {str(sig.get("asset") or "").upper() for sig in pending
         if str(sig.get("asset") or "").strip()}
        | {str(a or "").upper() for a in open_assets if str(a or "")})
    _pref_spots: dict = {}
    _pref_rates: dict | None = None
    _pref_snaps: dict = {}
    if _prefetch_assets:
        # The three branches are independent — run them concurrently so a
        # slow feed costs max(branch), not sum(branch), against the watchdog.
        # Each branch keeps its own fail-soft default (return_exceptions +
        # normalize below), so one failing feed never cancels the others.
        async def _prefetch_spots() -> dict:
            try:
                _spots, _spot_fail = await execution.quotes.fetch_trusted_spot(
                    _prefetch_assets)
                return dict(_spots or {})
            except Exception as exc:
                log.warning("auto-trader: shared spot prefetch failed (%s) — "
                            "per-signal fallback", exc)
                return {}

        async def _prefetch_rates() -> dict | None:
            try:
                return await execution.fetch_pnl_rates(_prefetch_assets)
            except Exception as exc:
                log.warning("auto-trader: shared rates prefetch failed (%s) — "
                            "per-signal fallback", exc)
                return None

        async def _prefetch_snaps() -> dict:
            try:
                return await execution.quotes.fetch_all_snapshots(
                    sorted({str(sig.get("asset") or "").upper()
                            for sig in pending
                            if str(sig.get("asset") or "").strip()})) or {}
            except Exception as exc:
                log.warning("auto-trader: shared snapshot prefetch failed (%s) "
                            "— per-signal fallback", exc)
                return {}

        _r = await asyncio.gather(
            _prefetch_spots(), _prefetch_rates(), _prefetch_snaps(),
            return_exceptions=True)
        _pref_spots = _r[0] if isinstance(_r[0], dict) else {}
        _pref_rates = _r[1] if isinstance(_r[1], dict) else None
        _pref_snaps = _r[2] if isinstance(_r[2], dict) else {}
    fired, blocked = 0, 0
    remaining = list(ranked)
    while remaining and fired < capacity:
        # Re-annotate survivors after every attempt so incumbent/margin logs
        # describe the actual fallback decision, not the initial ranking.
        remaining = signal_queue.rank_pending_signals(
            [row["signal"] for row in remaining], now=cycle_now,
            ttl_min=ttl_min, open_assets=open_assets,
        )
        candidate, selection_reason = signal_queue.select_next_signal(remaining)
        if candidate is None:
            break
        score = candidate["score"]
        log.info(
            "signal_queue_selected reason=%s signal_id=%s asset=%s "
            "raw_score=%.4f effective_score=%.4f incumbent_id=%s "
            "incumbent_effective_score=%.4f age_minutes=%.4f "
            "ttl_minutes=%.4f remaining_factor=%.4f margin=%.4f policy_version=%d",
            selection_reason, candidate["signal"].get("id"),
            candidate["asset"], score["raw_score"], candidate["effective_score"],
            candidate["incumbent_id"], candidate["incumbent_effective_score"],
            score["age_minutes"], score["ttl_minutes"],
            score["remaining_factor"], candidate["margin"],
            signal_queue.POLICY_VERSION,
        )
        remaining.remove(candidate)
        sig = candidate["signal"]
        try:
            entry = float(sig.get("entry") or 0)
        except (TypeError, ValueError, OverflowError):
            entry = 0.0
        if not math.isfinite(entry) or entry <= 0:
            blocked += 1
            signal_log.log_event(
                db=db, event="order_blocked", signal_id=str(sig.get("id") or ""),
                asset=str(sig.get("asset") or ""),
                direction=str(sig.get("direction") or ""),
                confidence=sig.get("confidence"), entry=sig.get("entry"),
                source="auto", reason="entry ไม่ถูกต้อง — ไม่เปิดออเดอร์")
            continue
        if str(sig.get("asset") or "").upper() in open_assets:
            skipped += 1
            log.info("AutoTrader skipped %s %s: position already open",
                     sig["direction"], sig["asset"])
            signal_log.log_event(
                db=db, event="order_blocked", signal_id=str(sig.get("id") or ""),
                asset=str(sig.get("asset") or ""),
                direction=str(sig.get("direction") or ""),
                confidence=sig.get("confidence"), entry=sig.get("entry"),
                source="auto",
                reason=f"{sig.get('asset')} มีไม้เปิดอยู่แล้ว — รอปิดไม้เดิมก่อน")
            continue
        # Claim the pending row atomically after quote prefetch. A concurrent
        # human reject/approve therefore cannot be followed by an auto order.
        claimed = db.update_if(
            "signals", sig.get("id"), {"approval": "approved"},
            {"approval": "pending"})
        if not claimed:
            skipped += 1
            log.info("AutoTrader skipped %s %s: status changed before execution",
                     sig["direction"], sig["asset"])
            signal_log.log_event(
                db=db, event="order_blocked", signal_id=str(sig.get("id") or ""),
                asset=str(sig.get("asset") or ""),
                direction=str(sig.get("direction") or ""),
                confidence=sig.get("confidence"), entry=sig.get("entry"),
                source="auto", reason="สถานะสัญญาณเปลี่ยนก่อน execute — ยกเลิกการยิง")
            continue
        _sig_asset = str(sig.get("asset") or "").upper()
        try:
            report = await execution.execute_signal(
                db, broker, notifier, s,
                user_id=sig.get("user_id", execution.DEFAULT_USER),
                asset=sig["asset"], direction=str(sig["direction"]).upper(),
                entry=entry, stop_loss=sig.get("stop_loss"),
                take_profit=sig.get("take_profit"),
                confidence=signal_queue.raw_quality(
                    {"confidence": sig.get("confidence")}),
                opportunity=signal_queue.raw_quality(sig),
                signal_id=sig.get("id"), source="auto",
                signal_row=sig,
                rates=_pref_rates,
                shared=shared,
                live_price=(float(_pref_spots[_sig_asset])
                            if _sig_asset in _pref_spots else None),
                snapshot=_pref_snaps.get(_sig_asset),
            )
        except Exception as exc:
            db.update_if(
                "signals", sig.get("id"), {"approval": "pending"},
                {"approval": "approved"})
            blocked += 1
            reason = f"execution error: {type(exc).__name__}: {exc}"[:300]
            signal_log.log_event(
                db=db, event="order_blocked", signal_id=str(sig.get("id") or ""),
                asset=str(sig.get("asset") or ""),
                direction=str(sig.get("direction") or ""),
                confidence=sig.get("confidence"), entry=sig.get("entry"),
                source="auto", reason=reason)
            log.exception("AutoTrader execution failed for %s %s",
                          sig["direction"], sig["asset"])
            continue
        if report.allowed:
            # Account the fire intra-cycle: later signals in THIS cycle
            # must see it (the DB journal lands too, but the shared
            # snapshot is what their gates actually judge off). Signal-
            # level entry/SL is the documented approximation — the
            # re-anchored fill price lives inside execute_signal only.
            if shared is not None:
                shared.today_count += 1
                shared.week_count += 1
                shared.open_rows.append({
                    "asset": str(sig.get("asset") or "").upper(),
                    "direction": str(sig.get("direction") or "").upper(),
                    "volume": report.size_lots,
                    "entry_price": entry,
                    "stop_loss": sig.get("stop_loss"),
                })
            # Separate call — tolerates a DB without the 010 approved_at column.
            db.update("signals", sig["id"], {"approved_at": now_iso()})
            fired += 1
            open_assets.add(_sig_asset)
        else:
            db.update_if(
                "signals", sig.get("id"), {"approval": "pending"},
                {"approval": "approved"})
            blocked += 1
            log.info("AutoTrader blocked %s %s: %s",
                     sig["direction"], sig["asset"], report.rejects[:1])

    return {"mode": "auto", "picked": picked, "fired": fired,
            "blocked": blocked, "skipped": skipped, "expired": expired,
            "queue_capacity": capacity, "queue_candidates": len(ranked),
            "queue_scan_truncated": scan_truncated}
