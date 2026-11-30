"""Signal generation + SEMI-AUTO approval endpoints."""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.engine.strategy_engine import StrategyEngine
from app.integrations import quotes
from app.models.schemas import (FinalDecision, G, QuoteFeedStatus, S, SignalProposal,
                                asset_currencies, contract_value_for,
                                effective_min_lot,
                                effective_sl_tp, effective_spread,
                                risk_to_lot_for, risk_usd_of_distance)
from app.core.gold_policy import effective_max_atr_pct
from app.services import execution, signal_queue
from app.services import signal_log
from app.services.execution import (
    expire_stale_pending_signals,
    now_iso,
)
from app.services.notification_service import NotificationService

from app.api.routes.settings import get_app_settings, try_load_settings

router = APIRouter()

QUEUE_PAGE_SIZE = 200
QUEUE_SCAN_MAX = 1000


def _queue_error(code: str, message: str, status_code: int) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"ok": False, "error": code, "detail": message},
    )


def _load_pending_queue(db) -> tuple[list[dict], bool]:
    rows: list[dict] = []
    offset = 0
    while len(rows) < QUEUE_SCAN_MAX:
        page_size = min(QUEUE_PAGE_SIZE, QUEUE_SCAN_MAX - len(rows))
        page = db.select_ex(
            "signals", filters={"approval": "pending"},
            order="created_at", desc=False, limit=page_size, offset=offset,
        )
        page = list(page or [])
        if not page:
            break
        rows.extend(page)
        if len(page) < page_size:
            break
        offset += len(page)
    return rows, len(rows) >= QUEUE_SCAN_MAX


@router.get("/queue")
async def ranked_signal_queue(
    request: Request, limit: int = Query(default=100, ge=1, le=1000),
):
    """Read-only, lightly gated view of the pending signal priority queue."""
    db = request.app.state.db
    settings = try_load_settings(db)
    if settings is None:
        return _queue_error(
            "settings_unreadable", "Cannot read live trading settings", 503)
    try:
        ttl_min = float(settings.signal_ttl_min)
    except (TypeError, ValueError, OverflowError):
        return _queue_error(
            "invalid_signal_ttl", "signal_ttl_min must be a finite number > 0", 400)
    if not math.isfinite(ttl_min) or ttl_min <= 0:
        return _queue_error(
            "invalid_signal_ttl", "signal_ttl_min must be a finite number > 0", 400)

    try:
        pending, scan_truncated = _load_pending_queue(db)
    except Exception as exc:
        return _queue_error(
            "pending_read_failed", f"{type(exc).__name__}: {exc}"[:300], 503)
    try:
        open_rows = db.select_ex(
            "paper_trades", filters={"status": "open"}, limit=200)
    except Exception as exc:
        return _queue_error(
            "open_positions_read_failed", f"{type(exc).__name__}: {exc}"[:300], 503)

    evaluated_at = datetime.now(timezone.utc)
    allowed_assets = {str(asset).upper() for asset in settings.effective_assets()}
    open_assets = {str(row.get("asset") or "").upper() for row in open_rows}
    eligible: list[dict] = []
    excluded_by_reason: dict[str, int] = {}

    def exclude(reason: str) -> None:
        excluded_by_reason[reason] = excluded_by_reason.get(reason, 0) + 1

    for row in pending:
        if str(row.get("approval") or "pending") != "pending":
            exclude("non_pending")
            continue
        asset = str(row.get("asset") or "").upper()
        if asset not in allowed_assets:
            exclude("asset_not_allowed")
            continue
        if asset in open_assets:
            exclude("duplicate_asset")
            continue
        breakdown = signal_queue.score_breakdown(row, evaluated_at, ttl_min)
        if breakdown is None:
            exclude("invalid_timestamp")
            continue
        if breakdown["effective_score"] < signal_queue.MIN_EFFECTIVE_SCORE:
            exclude("below_score_floor")
            continue
        eligible.append(row)

    ranked = signal_queue.rank_pending_signals(
        eligible, now=evaluated_at, ttl_min=ttl_min, open_assets=open_assets)
    selected, selection_reason = signal_queue.select_next_signal(ranked)
    rows: list[dict] = []
    for rank, candidate in enumerate(ranked[:limit], start=1):
        signal = candidate["signal"]
        result = {
            "rank": rank,
            "id": signal.get("id"),
            "signal_id": signal.get("id"),
            "asset": candidate["asset"],
            "direction": str(signal.get("direction") or "").upper(),
            "entry": signal.get("entry"),
            "stop_loss": signal.get("stop_loss"),
            "take_profit": signal.get("take_profit"),
            "confidence": signal_queue.raw_quality(
                {"confidence": signal.get("confidence")}),
            "approval": signal.get("approval") or "pending",
            "is_incumbent": candidate["is_incumbent"],
            "incumbent_id": candidate["incumbent_id"],
            "incumbent_effective_score": candidate["incumbent_effective_score"],
            "margin": candidate["margin"],
            "selected": candidate is selected,
            "selection_reason": selection_reason if candidate is selected else None,
            "basic_eligibility": "basic_eligible",
            "execution_gate_status": "deferred_to_execution",
            "execution_gate_reason": (
                "Quote, spread, sizing, correlation, exposure and other deep "
                "gates are evaluated immediately before execution"),
        }
        result.update(candidate["score"])
        rows.append(result)

    return {
        "ok": True,
        "policy_version": signal_queue.POLICY_VERSION,
        "evaluated_at": evaluated_at.isoformat().replace("+00:00", "Z"),
        "ttl_minutes": ttl_min,
        "rows": rows,
        "total": len(ranked),
        "limit": limit,
        "scan_truncated": scan_truncated,
        "excluded_count": sum(excluded_by_reason.values()),
        "excluded_by_reason": excluded_by_reason,
    }


class ApprovalRequest(BaseModel):
    signal_id: str
    approve: bool


async def _live_prices(
    assets: list[str],
) -> tuple[dict[str, float], dict[str, "quotes.DisplayQuote"],
           QuoteFeedStatus | None]:
    """Display prices + freshness meta + feed health in one batch.

    Uses the display-only fetch_display_prices batch (Biquote-first, 2s TTL):
    the returned meta dict carries the per-asset DisplayQuote (source / age /
    market_state) the cards expose as price_source / price_age_s /
    market_state. One batch per request — never one fetch per card.
    """
    if not assets:
        return {}, {}, None
    try:
        prices, meta, failures = await quotes.fetch_display_prices(assets)
    except Exception as exc:
        prices, meta, failures = {}, {}, {a: str(exc) for a in assets}
    status = QuoteFeedStatus(
        state="ok" if not failures else "error",
        source="biquote+yahoo",
        fetched_at=datetime.now(timezone.utc),
        failed_assets=sorted(failures),
        message="; ".join(failures[a] for a in sorted(failures))[:300],
    )
    return prices, meta, status


@router.get("/latest", response_model=list[SignalProposal])
async def latest_signals(request: Request) -> list[SignalProposal]:
    """Build explainable proposals from the latest opportunity snapshot."""
    db = request.app.state.db
    proposals: list[SignalProposal] = []
    # One settings load per request — risk sizing must follow the user's
    # saved risk_per_trade_pct, not a hardcoded 0.5.
    s = get_app_settings(db)

    # Self-heal: pending signals older than 30 min leave the queue first —
    # otherwise the page pins yesterday's entry prices (e.g. GBPUSD stuck
    # at 1.26797 while the live rate is 1.35) in semi_auto/manual modes
    # where the auto-trader never runs its expiry pass.
    expire_stale_pending_signals(db)

    rows = db.select("signals", limit=20)
    # Only live candidates: pending (semi-auto queue) + approved (auto-fired).
    # 'expired'/'rejected' rows are history — showing them made the page look
    # stuck on yesterday's entries. Rows with no approval value (legacy) count
    # as pending.
    rows = [r for r in rows
            if (r.get("approval") or "pending") in ("pending", "approved")]
    # Feed health probe + live spot prices (shared by every card below) —
    # non-fatal. live_price lets each card show the CURRENT market price
    # next to its entry, so a stale entry is visible at a glance instead of
    # silently looking like a fresh quote.
    # Spot universe = row assets PLUS the USD<quote> conversion legs the
    # rates map needs: quote_usd_rate prices a non-USD quote through the
    # inverse 1/rates["USD<quote>"], so a lone-CHFJPY page that fetches only
    # CHFJPY builds a legless map and falls back to legacy ¥-as-$ (C1).
    # All G10 quotes have USD pairs; an underivable leg degrades to the
    # exact legacy math (no invented precision). One batch, no extra calls.
    pending_asset_set = sorted(
        {str(r.get("asset") or "").upper() for r in rows
         if (r.get("approval") or "pending") == "pending"})
    _leg_assets: set[str] = set()
    for _a in pending_asset_set:
        try:
            _parts = asset_currencies(_a)
        except Exception:
            _parts = None
        if _parts and _parts[1] != "USD":
            _leg_assets.add(f"USD{_parts[1]}")
    live_prices, live_meta, feed = await _live_prices(
        sorted({str(r.get("asset") or "").upper() for r in rows}
               | _leg_assets))
    # Fresh indicator snapshots for the snapshot gates (thesis + meta-filter)
    # in the card verdict below — one batch per request, same feed the
    # scanner and the execution gate read. Fail-soft {}: without a snapshot
    # the preview judges the deterministic gates only (execution re-checks
    # thesis/meta at fire time).
    #
    # Scanner preload first: scan_once already fetched the FULL universe
    # minutes ago and snapshots derive from daily candles, so a fresh
    # preload is the same input a new fetch would return — without paying
    # the whole-batch timeout again on a slow feed. Stale/absent preloads
    # fall through to the fetch below (identical behaviour to before).
    snapshots: dict[str, dict] = {}
    try:
        pending_assets = sorted(
            {str(r.get("asset") or "").upper() for r in rows
             if (r.get("approval") or "pending") == "pending"})
        if pending_assets:
            from app.workers import market_scanner as _scanner
            _age = time.monotonic() - float(
                getattr(_scanner, "_PRELOADED_AT", 0.0) or 0.0)
            if 0 <= _age <= _scanner._PRELOAD_MAX_AGE_SEC:
                _pre = getattr(_scanner, "_PRELOADED_SNAPS", None) or {}
                snapshots = {a: dict(_pre[a]) for a in pending_assets
                             if isinstance(_pre.get(a), dict)}
                pending_assets = [a for a in pending_assets
                                  if a not in snapshots]
            if pending_assets:
                _fresh = await quotes.fetch_all_snapshots(pending_assets) or {}
                for _a, _s in _fresh.items():
                    snapshots[str(_a).upper()] = _s
    except Exception:
        pass
    # Converted-USD risk map (FX risk conversion): upper-cased live spot
    # prices plus snapshot marks the request already holds — NO new feed
    # calls. Feeds preview_order_blocked so the card judges JPY-cross legs
    # (CHFJPY via USDJPY) in USD instead of reading ¥ as $. Fail-soft {}:
    # an empty map behaves exactly like the legacy path.
    rates: dict[str, float] = {}
    try:
        for _rk, _rv in (live_prices or {}).items():
            try:
                _fv = float(_rv)
            except (TypeError, ValueError):
                continue
            if _fv > 0:
                rates[str(_rk).upper()] = _fv
        for _rk, _rs in (snapshots or {}).items():
            try:
                _fv = float((_rs or {}).get("price") or 0)
            except (TypeError, ValueError):
                continue
            if _fv > 0:
                rates.setdefault(str(_rk).upper(), _fv)
    except Exception:
        rates = {}
    # Pending signals past the TTL were already expired by the pass above;
    # approved rows always stay visible. Cards render NEWEST → OLDEST (the
    # user's requested order): approved cards first (newest approval first),
    # then pending cards newest-first — the newest setup is the first card.
    if rows:
        # NEWEST → OLDEST across the whole page (user request 2026-09-04):
        # approved cards first in approval order (newest first), then pending
        # cards newest-first — the newest setup is the first card.
        rows.sort(key=lambda r: (
            (r.get("approval") or "pending") == "approved",
            r.get("approved_at") or r.get("created_at") or "",
        ), reverse=True)
        # Pending = action queue — keep EVERY pending card even when approved
        # history fills the page budget (pending is bounded by the scanner's
        # per-asset dedup, ≤1 per asset). The old combined rows[:8] slice let
        # 8 approved cards push the newest pending signals off the page
        # entirely (prod 2026-09-08: three 11:16 UTC pending cards invisible
        # → user reported "signal ใหม่ไม่ gen" while the scanner kept emitting).
        approved_rows = [r for r in rows if r.get("approval") == "approved"]
        pending_rows = [r for r in rows
                        if (r.get("approval") or "pending") == "pending"]
        rows = approved_rows[:8] + pending_rows
        # Read-time limit note — the scanner keeps generating signals all day
        # even past the user's limits (limits gate ORDER EXECUTION, not signal
        # generation), so pending cards that cannot fire right now carry the
        # reason: "ไม่ได้เปิดออเดอร์เพราะถึง limit แล้ว".
        # ONE shared analytic read-set per request (Task 3 of the
        # shared-gate plan): the builder reads journal + open book +
        # calendar ONCE; every card's preview judges off the same
        # snapshot. None (builder failure) falls back to the legacy
        # per-request select below — same fail-open behaviour as before.
        shared = execution.build_shared_cycle_state(db, s)
        if shared is not None:
            open_rows = list(shared.open_rows)
        else:
            open_rows = db.select("paper_trades", filters={"status": "open"},
                                  limit=100)
        # Assets that already hold an open position — the auto-trader skips
        # pending signals for these (duplicate-position gate), so the card
        # must say so instead of promising "~1 นาที" forever.
        open_assets = {str(r.get("asset") or "").upper() for r in open_rows}
        # Portfolio heat base (shared by every pending card below): open
        # risk $ = Σ|entry−SL|×lots×contract — the same math Gate 6 blocks
        # on, so the card explains the block before it happens.
        heat_open_usd = 0.0
        try:
            for _t in open_rows:
                if _t.get("stop_loss") and _t.get("entry_price"):
                    _t_asset = str(_t.get("asset") or "")
                    _t_entry = float(_t["entry_price"])
                    _t_dist = abs(_t_entry - float(_t["stop_loss"]))
                    _t_lots = float(_t.get("volume") or 0)
                    # FX-aware: the nominal product is in the pair's QUOTE
                    # currency (USDJPY → yen) — convert to USD or an open yen
                    # leg shows ~157× its real risk and the heat bar lies.
                    _t_risk = risk_usd_of_distance(_t_dist, _t_lots,
                                                   _t_asset, _t_entry,
                                                   rates=rates)
                    if _t_risk is None:
                        _t_risk = (_t_dist * _t_lots
                                   * contract_value_for(_t_asset))
                    heat_open_usd += _t_risk
        except Exception:
            heat_open_usd = 0.0
        heat_cap = float(G(s, "capital", zero_as_missing=False) or 0)
        heat_open_pct = (heat_open_usd / heat_cap * 100.0) if heat_cap > 0 else 0.0
        heat_limit = float(G(s, "kill_daily_loss_pct"))
        for r in rows:
            entry = float(r["entry"] or 0)
            stop_loss = float(r["stop_loss"] or 0)
            take_profit = float(r["take_profit"] or 0)
            sl_distance = abs(entry - stop_loss)
            rr = float(r["expected_rr"] or S("rr_target"))
            # Effective SL/TP (same helper execute_signal uses): the stored
            # row carries กลาง prices — re-derive for sl_distance_mode, then
            # tighten to the risk-budget cap. The card's main SL/TP/lots and
            # the limit ladder below all use the effective values, so the
            # card matches the real order. _raw_dist feeds ONLY the 3-tier
            # reference preview (which must stay raw to show all tiers).
            _eff_dir = str(r.get("direction") or "BUY").upper()
            _eff_asset = str(r.get("asset") or "").upper()
            _raw_dist = sl_distance
            _eff_sl, _eff_tp, _eff_dist, _tiered, _capped = effective_sl_tp(
                s, entry, stop_loss, take_profit, _eff_asset, _eff_dir,
                rates=rates)
            # Commit whenever the helper CHANGED the distance, not only when the
            # tier/cap flags fired — the spread floor can widen with both False
            # (prod 2026-09-22 USDJPY SELL: sub-spread 0.005 stop slipped past
            # this guard and the card previewed a trade the guard then killed).
            if entry > 0 and sl_distance > 0 and (
                    _tiered or _capped
                    or abs(_eff_dist - sl_distance) > 1e-12):
                stop_loss, take_profit, sl_distance = _eff_sl, _eff_tp, _eff_dist
            ladder = (
                StrategyEngine.limit_ladder(r["direction"].upper(), entry, sl_distance)
                if entry > 0 and sl_distance > 0 else []
            )
            # Explainability (read-time): same sizing math execute_signal
            # uses — lots from risk_to_lot_for + min_lot floor, spread cost,
            # RR — so the card's "วิธีคำนวณ" matches the real order.
            # _lots_card feeds suggested_lots (the lots the order will open).
            calc_notes: list[str] = []
            _lots_card: float | None = None
            try:
                asset_u = str(r.get("asset") or "").upper()
                if entry > 0 and sl_distance > 0:
                    sl_pct = sl_distance / entry * 100
                    calc_notes.append(
                        f"SL ห่าง {sl_distance:g} ({sl_pct:.2f}% ของ entry "
                        f"{entry:g}) ฝั่ง {str(r.get('direction') or '').upper()}")
                    # Effective SL/TP notes — values are already effective
                    # (same helper as execute_signal); only explain here.
                    if _tiered:
                        _mode = str(G(s, "sl_distance_mode") or "medium")
                        _th = "สั้น" if _mode == "short" else "ยาว"
                        _mult = {"short": 1.0, "long": 2.0}.get(_mode, 1.5)
                        calc_notes.append(
                            f"Tier SL {_th} (×{_mult:g} ATR) ตาม Settings — "
                            f"SL {sl_distance:g} นี้คือระยะที่ระบบจะยิงจริง")
                    if _capped:
                        calc_notes.append(
                            f"SL เกินงบความเสี่ยง → รัดเหลือ {sl_distance:g} "
                            f"(เสี่ยงเท่างบ {float(s.risk_per_trade_pct or 0):g}% "
                            f"ที่ floor {effective_min_lot(s, asset_u):g} lots, "
                            f"TP ขยับตาม RR 1:{rr:g})")
                    tp_dist = abs(take_profit - entry) if take_profit else 0
                    calc_notes.append(
                        f"TP ห่าง {tp_dist:g} → RR 1:{rr:g} "
                        f"(TP {take_profit:g})")
                    lots = risk_to_lot_for(
                        float(s.capital or 0), float(s.risk_per_trade_pct or 0),
                        sl_distance, asset_u, price=entry, rates=rates)
                    floor = effective_min_lot(s, asset_u)
                    lots_used = max(lots, floor)
                    contract = contract_value_for(asset_u)
                    # FX-aware: the raw product is in the pair's QUOTE currency
                    # (USDJPY → yen), so convert to USD for the risk/cost lines.
                    _risk_usd = risk_usd_of_distance(sl_distance, lots_used,
                                                     asset_u, entry,
                                                     rates=rates)
                    risk_usd = (_risk_usd if _risk_usd is not None
                                else sl_distance * lots_used * contract)
                    # Card lots = what the order will actually open (same
                    # math, effective distance already applied above).
                    _lots_card = round(lots_used, 2)
                    calc_notes.append(
                        f"ขนาดไม้: ทุน ${float(s.capital or 0):g} × "
                        f"{float(s.risk_per_trade_pct or 0):g}% = "
                        f"${float(s.capital or 0) * float(s.risk_per_trade_pct or 0) / 100:g} "
                        f"÷ (SL {sl_distance:g} × contract {contract:g}) "
                        f"→ {lots:g} lots (floor {floor:g} → ใช้ {lots_used:g})")
                    calc_notes.append(
                        f"ถ้าโดน SL เสีย ${risk_usd:,.2f} "
                        f"({risk_usd / float(s.capital or 1) * 100:.2f}% ของทุน)")
                    spread = effective_spread(s, asset_u)
                    if spread > 0:
                        _cost_usd = risk_usd_of_distance(spread, lots_used,
                                                         asset_u, entry,
                                                         rates=rates)
                        cost = (_cost_usd if _cost_usd is not None
                                else spread * lots_used * contract)
                        calc_notes.append(
                            f"สเปรด {spread:g} → ต้นทุนเปิดไม้ "
                            f"${cost:,.2f} (fill ±สเปรด/2)")
                    if heat_cap > 0:
                        _h_usd = risk_usd_of_distance(sl_distance, lots_used,
                                                      asset_u, entry,
                                                      rates=rates)
                        if _h_usd is None:
                            _h_usd = sl_distance * lots_used * contract
                        _h_pct = _h_usd / heat_cap * 100.0
                        calc_notes.append(
                            f"Heat พอร์ต ${heat_open_usd:,.2f} ({heat_open_pct:.2f}%) "
                            f"+ ไม้นี้ ${_h_usd:,.2f} ({_h_pct:.2f}%) → "
                            f"รวม {heat_open_pct + _h_pct:.2f}% "
                            f"เทียบงบ daily {heat_limit:g}%")
            except Exception:
                pass
            # Card verdict — SAME pipeline as the real order (single source of
            # truth in execution.preview_order_blocked). The old code
            # hand-maintained a SUBSET here and drifted: cards showed ready
            # while execute_signal blocked on kill/meta/thesis/min-lot/....
            order_block = ""
            if (r.get("approval") or "pending") == "pending":
                asset = str(r.get("asset") or "").upper()
                _opp = r.get("opportunity_score")
                try:
                    order_block = execution.preview_order_blocked(
                        db, s, asset=asset,
                        direction=str(r.get("direction") or ""),
                        entry=entry, stop_loss=stop_loss,
                        take_profit=take_profit,
                        confidence=float(r.get("confidence") or 0),
                        opportunity=(float(_opp)
                                     if _opp is not None else None),
                        signal_row=r,
                        snapshot=snapshots.get(asset),
                        open_assets=open_assets,
                        rates=rates,
                        shared=shared)
                except Exception:
                    # Fail-safe (never fail-open): a preview bug must not
                    # restore the "พร้อมยิง forever" symptom — show that the
                    # check itself failed instead of showing ready.
                    order_block = ("ไม่ได้เปิดออเดอร์นี้เพราะ "
                                   "ตรวจสอบเงื่อนไขไม่สำเร็จ — "
                                   "รอดูรอบถัดไป")
            # Task 9 diagnostics (read-only): ATR policy provenance for the
            # gold badge — from the SAME fresh snapshot the preview above
            # judged (never a new feed fetch). Absent snapshot → all None.
            _snap = snapshots.get(_eff_asset)
            if _snap:
                try:
                    _diag_atr = float(_snap.get("atr_pct")) \
                        if _snap.get("atr_pct") is not None else None
                except (TypeError, ValueError):
                    _diag_atr = None
                _diag_method: str | None = (
                    _snap.get("atr_method") or "simple")
                _diag_feed: str | None = _snap.get("feed_source") or ""
                try:
                    _diag_max: float | None = effective_max_atr_pct(
                        s, _eff_asset)
                except Exception:
                    _diag_max = None
            else:
                _diag_atr, _diag_method, _diag_feed, _diag_max = (
                    None, None, None, None)
            # Freshness metadata for the card's live_price — looked up from
            # the SAME display batch the route already priced every card
            # from (no per-card fetch). Absent meta → neutral fallback,
            # never raise. (price_source = display tick source;
            # feed_source below = snapshot feed the verdict was judged on.)
            _dq = live_meta.get(_eff_asset)
            _meta_source = str(_dq.source) if _dq is not None else ""
            try:
                _meta_age = (float(_dq.age_seconds)
                             if _dq is not None else None)
            except (TypeError, ValueError):
                _meta_age = None
            _meta_state = (str(_dq.market_state)
                           if _dq is not None and _dq.market_state else "open")
            proposals.append(SignalProposal(
                asset=r["asset"], direction=r["direction"].upper(),
                confidence=float(r["confidence"]), entry=entry,
                stop_loss=stop_loss, take_profit=take_profit,
                expected_rr=float(r["expected_rr"] or S("rr_target")),
                risk_per_trade_pct=s.risk_per_trade_pct,
                # explanation เก็บแบบ " | "-joined — แตกกลับเป็นรายข้อเพื่อให้
                # การ์ดจัดหมวด เทรนด์/โมเมนตัม/ผันผวน/ข่าว ได้ (เดิมห่อทั้งก้อน
                # เป็นข้อเดียว classify เลยเทลงหมวดเดียวหมด)
                reason=[p.strip() for p in str(r.get("explanation") or "").split(" | ") if p.strip()],
                recommendation=FinalDecision.trade,
                limit_levels=ladder,
                # 3-tier reference preview — always from the RAW row distance
                # (not the effective one); the effective SL/TP above is the
                # primary value the order will use. Folded into a collapsed
                # block on the card.
                sltp_levels=StrategyEngine.sltp_preview(
                    r["direction"].upper(), entry, _raw_dist,
                    rr_target=float(r["expected_rr"] or S("rr_target")))
                if entry > 0 and _raw_dist > 0 else [],
                sl_distance_mode=s.sl_distance_mode,
                approval=r.get("approval") or "pending",
                approved_at=r.get("approved_at"),
                created_at=r.get("created_at"),
                order_blocked=order_block or None,
                live_price=live_prices.get(str(r["asset"]).upper()),
                feed_status=feed,
                price_source=_meta_source,
                price_age_s=_meta_age,
                market_state=_meta_state,
                calc_notes=calc_notes,
                suggested_lots=_lots_card,
                atr_pct=_diag_atr,
                atr_method=_diag_method,
                feed_source=_diag_feed,
                max_atr_pct=_diag_max,
            ))
            # Countdown for pending cards: how long until this signal ages out
            # of the queue (signal_ttl_min) and the scanner re-evaluates the setup.
            if (r.get("approval") or "pending") == "pending" and r.get("created_at"):
                dt = execution._parse_dt(str(r["created_at"]))
                if dt is not None:
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    left = float(G(s, "signal_ttl_min")) - (
                        datetime.now(timezone.utc) - dt).total_seconds() / 60
                    proposals[-1].expires_min_left = round(max(left, 0.0), 1)
        return proposals

    # No stored signals → empty queue. No live/demo fallback: on-the-fly
    # cards built from live quotes or DEMO constants never passed the
    # scanner gates (min confidence / dedup / breakout) and look like real
    # tradeable signals — the UI shows "ยังไม่มีสัญญาณ — รอ Market Scanner".
    return proposals


@router.post("/approve")
async def approve_signal(payload: ApprovalRequest, request: Request):
    """SEMI-AUTO flow: user approves/rejects → execution gate → broker.

    The approved order goes through the SAME gate pipeline as the auto trader
    (pause → kill switch → frequency → news → correlation → risk officer) and
    is sized by risk_to_lot from settings — never the old hardcoded 0.01.
    """
    db = request.app.state.db
    signals = db.select("signals", filters={"id": payload.signal_id}, limit=1)
    if not signals:
        return {"status": "not_found", "executed": False,
                "message": "signal row not found"}
    row = signals[0]
    if str(row.get("approval") or "pending") != "pending":
        return {"status": "conflict", "executed": False,
                "current_status": row.get("approval")}

    if not payload.approve:
        changed = db.update_if(
            "signals", payload.signal_id, {"approval": "rejected"},
            {"approval": row.get("approval")})
        if not changed:
            return {"status": "conflict", "executed": False,
                    "current_status": "changed"}
        signal_log.log_event(
            db=db, event="rejected", signal_id=str(payload.signal_id),
            asset=str(row.get("asset") or ""),
            direction=str(row.get("direction") or ""),
            confidence=row.get("confidence"), entry=row.get("entry"),
            source="user", reason="ผู้ใช้กดไม่อนุมัติสัญญาณ")
        return {"status": "rejected"}

    # Atomic pending→approved claim mirrors the auto-trader claim and prevents
    # two decision paths from executing the same signal concurrently.
    if not db.update_if(
            "signals", payload.signal_id, {"approval": "approved"},
            {"approval": row.get("approval")}):
        return {"status": "conflict", "executed": False,
                "current_status": "changed"}

    broker = request.app.state.broker
    s = row
    srow = execution.get_app_settings(db)
    # P1-2: entry_mode controls whether ANY order may be opened. "advisory"
    # means signals are informational only — even an explicit Approve must not
    # open a position. "confirm" still allows this human-driven path.
    if not srow.entry_accepts_manual_approve():
        db.update_if(
            "signals", payload.signal_id, {"approval": "rejected"},
            {"approval": "approved"})
        return {"status": "blocked", "executed": False,
                "rejects": [
                    f"entry_mode={srow.effective_entry_mode()} — โหมดให้คำแนะนำ "
                    "เท่านั้น (สัญญาณไม่ถูกเปิดออเดอร์)"],
                "checks": [f"entry_mode={srow.effective_entry_mode()}"]}
    notifier = NotificationService(db, request.app.state.line)
    report = await execution.execute_signal(
        db, broker, notifier, srow,
        user_id=s.get("user_id", execution.DEFAULT_USER),
        asset=s["asset"], direction=s["direction"].upper(),
        entry=float(s["entry"] or 0), stop_loss=s.get("stop_loss"),
        take_profit=s.get("take_profit"),
        confidence=float(s.get("confidence") or 0),
        opportunity=float(s.get("opportunity_score") or s.get("confidence") or 0),
        signal_id=payload.signal_id, source="approved",
        signal_row=s,
    )
    if not report.allowed:
        db.update_if(
            "signals", payload.signal_id, {"approval": "rejected"},
            {"approval": "approved"})
        return {"status": "blocked", "executed": False,
                "rejects": report.rejects, "checks": report.checks}
    # Approval stamp — shown on the signals page (010 migration). The stamp
    # is a separate update on purpose: until 010 is applied the second call
    # is a no-op instead of failing the whole approval write.
    db.update("signals", payload.signal_id, {"approved_at": now_iso()})
    return {"status": "executed", "executed": True,
            "volume": report.size_lots, "checks": report.checks}
