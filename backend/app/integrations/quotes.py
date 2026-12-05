"""Live market data fetcher.

Feed chain (2026-09-07 — Yahoo เป็นหลัก):
  1) Yahoo chart API — REAL intraday OHLC candles สำหรับทุกคู่ใน
     SUPPORTED_ASSETS (FX ผ่าน `XXXYYY=X` ทุกคู่, ทองผ่าน COMEX `GC=F`)
  2) Frankfurter (ECB) — FX เท่านั้น, เฉพาะราคาปิดรายวัน (fallback เมื่อ
     Yahoo ล่ม); ฟรี ไม่ต้องมี API key, OHLC สังเคราะห์จาก close ต่อเนื่อง
  2b) Twelve Data — ทองคำ (XAUUSD) เฉพาะเมื่อ Yahoo ล่ม, ต้องมี API key
  3) Spot: Yahoo → exchangerate-api.com (6 rotating keys, คู่ ECB ทั้งหมด)

Degrades gracefully: on network failure it raises QuotesUnavailable and the
market scanner falls back to the random-walk demo feed.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import httpx

from app.core.config import get_settings
from app.core.gold_policy import true_ema as _true_ema
from app.core.gold_policy import wilder_atr as _wilder_atr
from app.integrations import biquote
from app.services import quote_log

log = logging.getLogger(__name__)

# Feed routing per asset — SECONDARY feeds only. Yahoo candles are the
# primary source for every supported asset (see fetch_candles); the mapping
# below is the fallback chain used when the Yahoo candle request fails.
FEED_FRANKFURTER = "frankfurter"   # FX daily closes (no key)
FEED_TWELVEDATA = "twelvedata"     # Gold OHLC (free key required)
FEED_YAHOO = "yahoo"               # primary: real intraday OHLC, no key

ASSET_FEEDS: dict[str, str] = {
    "EURUSD": FEED_FRANKFURTER,
    "GBPUSD": FEED_FRANKFURTER,
    "USDJPY": FEED_FRANKFURTER,
    "AUDUSD": FEED_FRANKFURTER,
    "XAUUSD": FEED_TWELVEDATA,
}

# ---- Supported trading universe (Settings page list) ---------------------
# Every pair here is covered by the PRIMARY feed (Yahoo: any FX spot symbol
# `XXXYYY=X`) AND by the fallbacks (Frankfurter/exchangerate support any
# ECB-reference pair; gold stays on TwelveData/GC=F). Pairs listed = pairs
# the app can actually price — nothing outside this registry is selectable
# in the Settings page.
DEFAULT_ASSETS = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "XAUUSD"]

SUPPORTED_ASSETS: list[str] = [
    # Majors
    "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "NZDUSD", "USDCAD", "USDCHF",
    # EUR crosses
    "EURGBP", "EURJPY", "EURAUD", "EURNZD", "EURCAD", "EURCHF",
    # GBP crosses
    "GBPJPY", "GBPAUD", "GBPNZD", "GBPCAD", "GBPCHF",
    # AUD / NZD crosses
    "AUDJPY", "AUDNZD", "AUDCAD", "AUDCHF", "NZDJPY", "NZDCAD",
    # CAD / CHF crosses
    "CADJPY", "CADCHF", "CHFJPY",
    # Metals (Yahoo: COMEX future GC=F, TwelveData: XAU/USD)
    "XAUUSD",
]

# Currencies covered by the fallback rate APIs (ECB reference set — the
# Frankfurter + exchangerate-api payload universe).
_ECB_CURRENCIES = {
    "AUD", "BGN", "BRL", "CAD", "CHF", "CNY", "CZK", "DKK", "EUR", "GBP",
    "HKD", "HUF", "IDR", "ILS", "INR", "ISK", "JPY", "KRW", "MXN", "MYR",
    "NOK", "NZD", "PHP", "PLN", "RON", "SEK", "SGD", "THB", "TRY", "USD",
    "ZAR",
}

# asset → (base, quote) for Frankfurter
FX_PAIRS: dict[str, tuple[str, str]] = {
    "EURUSD": ("EUR", "USD"),
    "GBPUSD": ("GBP", "USD"),
    "USDJPY": ("USD", "JPY"),
    "AUDUSD": ("AUD", "USD"),
}


def fx_parts(asset: str) -> tuple[str, str] | None:
    """6-char FX symbol → (base, quote); None for non-FX (XAUUSD) assets.

    Generic derivation keeps every SUPPORTED_ASSETS FX pair priceable by
    the fallback rate feeds without per-pair tables. Metals (XAUUSD) are
    excluded — they have no rate-API mapping and must stay on their own
    feeds (Yahoo GC=F / TwelveData).
    """
    a = str(asset).upper()
    if len(a) != 6 or not a.isalpha() or a in ("XAUUSD", "XAGUSD"):
        return None
    return a[:3], a[3:]


def is_supported_asset(asset: str) -> bool:
    """True when the pair is in the priceable universe (Settings whitelist)."""
    return str(asset).upper() in SUPPORTED_ASSETS

FRANKFURTER_URL = "https://api.frankfurter.dev/v1"  # .app domain 301-redirects มาที่นี่
TWELVEDATA_URL = "https://api.twelvedata.com/time_series"
GOLD_SYMBOL = "XAU/USD"

# --- Spot feed (Yahoo chart API first, exchangerate-api.com fallback) -----
# Frankfurter only publishes ONE close per business day (ECB), so intraday
# positions opened at today's close look "pinned" until tomorrow.
# Priority: Yahoo chart API (real intraday FX spots + gold via the COMEX
# future GC=F) → Yahoo INVERSE for unquoted conversion legs (CHFUSD = 1/USDCHF,
# same intraday feed) → v6.exchangerate-api.com (6 rotating keys, FX pairs only).
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart"
YAHOO_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
YAHOO_SYMBOLS: dict[str, str] = {
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "USDJPY": "USDJPY=X",
    "AUDUSD": "AUDUSD=X",
    "XAUUSD": "GC=F",  # COMEX gold future ≈ spot (no XAUUSD symbol on Yahoo)
}


def _yahoo_symbol(asset: str) -> str | None:
    """asset → Yahoo chart symbol (explicit map first, generic FX after).

    Yahoo serves ANY FX spot pair as `XXXYYY=X`, so every 6-letter FX pair
    in SUPPORTED_ASSETS works without a per-pair table. Gold maps to the
    COMEX future GC=F. Non-FX / unknown assets return None.
    """
    a = str(asset).upper()
    if a in YAHOO_SYMBOLS:
        return YAHOO_SYMBOLS[a]
    if fx_parts(a) and a in SUPPORTED_ASSETS:
        return f"{a}=X"
    return None


def _yahoo_inverse_symbol(asset: str) -> str | None:
    """Yahoo symbol of the INVERSE pair (FEDCBA=X for ABCDEF), or None.

    Conversion legs (CHFUSD, JPYUSD, CADUSD, USDNZD, …) are not quoted
    anywhere — but their inverse (USDCHF, USDJPY, USDCAD, NZDUSD) IS a real
    Yahoo spot symbol, so the leg prices as 1/inverse from the same
    intraday feed. Only for 6-letter alpha FX; never metals/crypto.
    Prod 2026-09-24: these legs fell through to exchangerate-api.com and
    burned its whole monthly quota (HTTP 429) because Yahoo was never
    tried for the inverse.
    """
    a = str(asset or "").upper()
    if len(a) == 6 and a.isalpha() and a not in YAHOO_SYMBOLS:
        inv = a[3:] + a[:3]
        if inv != a:
            return f"{inv}=X"
    return None
SPOT_TTL = 30.0  # seconds — monitor polls every 10s; 30s cache keeps feeds tiny
_spot_cache: dict[str, tuple[float, float]] = {}  # asset → (monotonic_ts, price)

PRICE_PREOPEN_REFRESH_MINUTES = 15


def price_fetch_mode(now: datetime | None = None) -> str:
    """Return ``live``, ``preopen`` or ``closed`` for external price polling.

    Closed markets serve last-good in-process cache only. A short pre-open
    window is allowed so the first open-market cycle does not start cold.
    The import is local to avoid the schemas ↔ quotes module cycle.
    """
    from app.models.schemas import is_market_closed, next_market_open

    now = now or datetime.now(timezone.utc)
    if not is_market_closed(now):
        return "live"
    seconds_to_open = (next_market_open(now) - now).total_seconds()
    if 0 <= seconds_to_open <= PRICE_PREOPEN_REFRESH_MINUTES * 60:
        return "preopen"
    return "closed"

# asset → (monotonic_ts, price) of the last REAL intraday print (Yahoo chart
# meta). Kept separately from _spot_cache (30s) because the question here is
# "how stale is the last tick we actually saw", which needs a longer memory.
_spot_live: dict[str, tuple[float, float]] = {}
# asset → "spot" | "daily": WHERE the last successful price came from. The
# exchangerate fallback publishes ONE rate per business day, so callers that
# gate hard stops (position_guard) must be able to refuse it.
_spot_source: dict[str, str] = {}

SPOT_LIVE_TTL = 900.0        # 15 min — reuse the last intraday print this long
SPOT_LIVE_REF_TTL = 86400.0  # 24 h  — window for the plausibility check below
SPOT_DAILY_MAX_DEVIATION = 0.005  # 0.5 % — max gap daily-vs-live we will trust

# Why the above exists (prod, 2026-09-14): Yahoo timed out for NZDUSD, the
# chain fell through to exchangerate and handed back 0.5812 — a daily rate
# already 2h40m old, while Yahoo printed 0.5766/0.5767 minutes either side.
# The guard marked the position at 0.5812, so PAPER-000005 (BUY 0.5763,
# TP 0.58081) "closed at TP 0.5812" for +14.70 and the trailing SL moved to
# 0.58057 (= 0.5812 − 1.0 × ATR) — both from a price the market never traded.

# ---- Timeout budgets (2026-09-11: scheduler-stall hardening) --------------
# Per-request httpx timeouts (10s/15s) were never the problem — the stall
# was the LACK of a total budget: fetch_all_snapshots created one
# AsyncClient PER ASSET (28× TLS handshakes per scanner cycle) and
# asyncio.gather waited for the SLOWEST asset with no cap, so a single
# hung feed could block position_guard's 1-min cycle past its deadline
# (SL never trailed: "เคยขึ้นไป 1R ทำไมไม่ขยับ sl"). These caps bound the
# whole batch; on expiry callers get cache hits + partials, never a hang.
_SPOT_PER_ASSET_TIMEOUT = 12.0   # Yahoo 10s + exchangerate fallback margin
_SPOT_TOTAL_TIMEOUT = 12.0      # whole spot batch (guard 1-min cycle)
_SNAP_PER_ASSET_TIMEOUT = 30.0  # Yahoo 15s + fallback 15s margin
_SNAP_TOTAL_TIMEOUT = 20.0      # whole snapshot batch

# exchangerate-api.com state — keys rotate when one exhausts its quota (429)
EXCHANGERATE_URL = "https://v6.exchangerate-api.com/v6"
_exchange_key_idx = 0


def _exchange_pair(asset: str) -> tuple[str, str] | None:
    """asset → (base, quote) for exchangerate-api; None for unsupported (XAUUSD)."""
    if asset in FX_PAIRS:
        return FX_PAIRS[asset]
    parts = fx_parts(asset)
    if parts and all(c in _ECB_CURRENCIES for c in parts):
        return parts
    return None


async def _fetch_spot_exchangerate(
    asset: str, client: httpx.AsyncClient | None = None,
) -> tuple[float, str]:
    """Spot price via exchangerate-api.com, rotating through all keys.

    /latest/{base} returns conversion rates for every quote currency, so one
    request per key covers all four FX pairs. Returns (price, "") on success
    or (0.0, reason) when every key fails. Reuses the caller's shared
    AsyncClient when provided (avoids a new TLS handshake per key).
    """
    global _exchange_key_idx
    pair = _exchange_pair(asset)
    if pair is None:
        return 0.0, f"{asset}: no exchangerate mapping"

    base, quote = pair
    keys = get_settings().exchangerate_key_list
    if not keys:
        return 0.0, "no EXCHANGERATE_API_KEYS configured"

    async def _get(url: str, shared: httpx.AsyncClient | None):
        if shared is not None:
            return await shared.get(url, timeout=10.0)
        async with httpx.AsyncClient(follow_redirects=True) as own:
            return await own.get(url, timeout=10.0)

    last_err = "no keys tried"
    for _ in range(len(keys)):
        key = keys[_exchange_key_idx % len(keys)]
        _exchange_key_idx += 1
        url = f"{EXCHANGERATE_URL}/{key}/latest/{base}"
        t0 = time.monotonic()
        try:
            resp = await _get(url, client)
            dur = int((time.monotonic() - t0) * 1000)
            if resp.status_code == 429 or resp.status_code >= 400:
                last_err = f"exchangerate key #{_exchange_key_idx % len(keys)}: HTTP {resp.status_code}"
                quote_log.log_call(
                    asset=asset, category=quote_log.category_for(asset),
                    provider="exchangerate", url=url, status="error",
                    http_status=resp.status_code,
                    error=f"HTTP {resp.status_code}",
                    duration_ms=dur,
                    api_key_hint=quote_log.mask_key(key))
                continue  # rotate to the next key
            payload = resp.json()
            rate = ((payload.get("conversion_rates") or {}).get(quote))
            if not rate:
                last_err = f"{asset}: no {quote} rate in exchangerate payload"
                quote_log.log_call(
                    asset=asset, category=quote_log.category_for(asset),
                    provider="exchangerate", url=url, status="error",
                    http_status=resp.status_code,
                    error=f"no {quote} rate in payload",
                    duration_ms=dur,
                    api_key_hint=quote_log.mask_key(key))
                continue
            quote_log.log_call(
                asset=asset, category=quote_log.category_for(asset),
                provider="exchangerate", url=url, status="success",
                http_status=resp.status_code, price=float(rate),
                duration_ms=dur,
                api_key_hint=quote_log.mask_key(key))
            return float(rate), ""
        except (httpx.HTTPError, ValueError) as exc:
            dur = int((time.monotonic() - t0) * 1000)
            last_err = f"exchangerate request failed ({exc})"
            quote_log.log_call(
                asset=asset, category=quote_log.category_for(asset),
                provider="exchangerate", url=url, status="error",
                error=str(exc), duration_ms=dur,
                api_key_hint=quote_log.mask_key(key))
            continue
    return 0.0, f"{asset}: {last_err}"


class QuotesUnavailable(Exception):
    """Raised when the live data feed fails — caller decides on fallback."""


@dataclass
class Candle:
    o: float
    h: float
    l: float
    c: float
    # Unix timestamp (UTC seconds) of the bar. 0 = unknown: older callers and
    # unit tests build Candles without time, and the snapshot math never reads
    # it. Price-history storage REQUIRES it — a dateless bar is skipped rather
    # than stored under a guessed date.
    t: int = 0


# Yahoo /chart 1d candles: requested calendar span per `days` of bars.
def _yahoo_candle_range(days: int) -> str:
    if days <= 7:
        return "5d"
    if days <= 30:
        return "1mo"
    if days <= 90:
        return "3mo"
    if days <= 365:
        return "1y"
    return "2y"


async def _fetch_yahoo_candles(asset: str, client: httpx.AsyncClient,
                               days: int) -> list[Candle]:
    """PRIMARY candle feed — Yahoo chart API daily OHLC, oldest-first.

    Covers every SUPPORTED_ASSETS pair (FX via `XXXYYY=X`, gold via the
    COMEX future GC=F) with REAL high/low data — no key required. Null bars
    (holidays/half sessions) are skipped. Raises QuotesUnavailable on any
    HTTP/parse failure so the caller can fall through to Frankfurter/
    TwelveData.
    """
    sym = _yahoo_symbol(asset)
    if not sym:
        raise QuotesUnavailable(f"{asset}: no yahoo symbol mapping")
    url = f"{YAHOO_CHART_URL}/{sym}"
    t0 = time.monotonic()
    try:
        resp = await client.get(
            url, params={"interval": "1d", "range": _yahoo_candle_range(days)},
            headers={"User-Agent": YAHOO_UA}, timeout=15.0)
        dur = int((time.monotonic() - t0) * 1000)
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        dur = int((time.monotonic() - t0) * 1000)
        quote_log.log_call(
            asset=asset, category=quote_log.category_for(asset),
            provider="yahoo", url=url, status="error",
            error=str(exc), duration_ms=dur)
        raise QuotesUnavailable(f"{asset}: yahoo candle request failed ({exc})") from exc

    result = ((payload.get("chart") or {}).get("result") or [None])[0]
    quote_block = (((result or {}).get("indicators") or {}).get("quote") or [None])[0]
    if not result or not quote_block:
        err = ((payload.get("chart") or {}).get("error") or {}).get("description", "empty chart payload")
        quote_log.log_call(
            asset=asset, category=quote_log.category_for(asset),
            provider="yahoo", url=url, status="error",
            http_status=resp.status_code, error=err, duration_ms=dur)
        raise QuotesUnavailable(f"{asset}: yahoo chart payload unusable ({err})")

    # Yahoo dates its bars (result.timestamp, UTC seconds). Attach by index —
    # but a bar WITHOUT a usable timestamp still enters with t=0, because the
    # live snapshot math never reads time. Price-history storage is the place
    # that requires dates, and it skips t=0 bars there rather than guessing.
    stamps = (result or {}).get("timestamp") or []
    candles: list[Candle] = []
    for i, (o, h, l, c) in enumerate(zip(quote_block.get("open") or [],
                                         quote_block.get("high") or [],
                                         quote_block.get("low") or [],
                                         quote_block.get("close") or [])):
        if o is None or h is None or l is None or c is None:
            continue  # holiday / half-session bar
        try:
            t = int(stamps[i]) if i < len(stamps) else 0
        except (TypeError, ValueError):
            t = 0
        candles.append(Candle(o=float(o), h=float(h), l=float(l), c=float(c),
                              t=t if t > 0 else 0))

    quote_log.log_call(
        asset=asset, category=quote_log.category_for(asset),
        provider="yahoo", url=url, status="success",
        http_status=resp.status_code,
        price=candles[-1].c if candles else None,
        duration_ms=dur)
    return candles


async def _fetch_fx(asset: str, client: httpx.AsyncClient,
                    days: int) -> list[Candle]:
    """Frankfurter time series → daily-close candles (oldest-first).

    FALLBACK feed (Yahoo ล่มเท่านั้น) — ECB publishes one close per business
    day; weekends/holidays are absent from the payload entirely (no null-gap
    rows to filter).
    """
    parts = FX_PAIRS.get(asset) or fx_parts(asset)
    if not parts:
        raise QuotesUnavailable(f"{asset}: no FX pair mapping for frankfurter")
    base, quote = parts
    # ~1.6 calendar days per trading day covers weekends + ECB holidays,
    # +10 days slack so short months still satisfy the 30-bar minimum.
    start = (date.today() - timedelta(days=int(days * 1.6) + 10)).isoformat()
    end = date.today().isoformat()
    url = f"{FRANKFURTER_URL}/{start}..{end}"
    t0 = time.monotonic()
    try:
        resp = await client.get(url, params={"from": base, "to": quote},
                                timeout=15.0)
        dur = int((time.monotonic() - t0) * 1000)
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        dur = int((time.monotonic() - t0) * 1000)
        quote_log.log_call(
            asset=asset, category=quote_log.category_for(asset),
            provider="frankfurter", url=url, status="error",
            error=str(exc), duration_ms=dur)
        raise QuotesUnavailable(f"{asset}: frankfurter request failed ({exc})") from exc

    rates = payload.get("rates") or {}
    if not rates:
        quote_log.log_call(
            asset=asset, category=quote_log.category_for(asset),
            provider="frankfurter", url=url, status="error",
            http_status=resp.status_code, error="empty rates payload",
            duration_ms=dur)
        raise QuotesUnavailable(f"{asset}: empty frankfurter rates")

    closes: list[float] = []
    for day in sorted(rates):  # ISO dates sort chronologically
        val = (rates[day] or {}).get(quote)
        if val is None:
            continue
        closes.append(float(val))

    quote_log.log_call(
        asset=asset, category=quote_log.category_for(asset),
        provider="frankfurter", url=url, status="success",
        http_status=resp.status_code,
        price=closes[-1] if closes else None,
        duration_ms=dur)

    closes: list[float] = []
    for day in sorted(rates):  # ISO dates sort chronologically
        val = (rates[day] or {}).get(quote)
        if val is None:
            continue
        closes.append(float(val))

    # Synthesize OHLC from consecutive closes: open = previous close,
    # high/low envelope the bar. Honest representation of close-only data
    # and keeps TR/DM math (hence ATR/ADX) meaningful.
    candles: list[Candle] = []
    prev: float | None = None
    for day, c in zip(sorted(rates), closes):
        o = prev if prev is not None else c
        try:
            t = int(datetime.fromisoformat(str(day)).replace(
                tzinfo=timezone.utc).timestamp())
        except ValueError:
            t = 0
        candles.append(Candle(o=o, h=max(o, c), l=min(o, c), c=c, t=t))
        prev = c
    return candles


async def _fetch_gold(client: httpx.AsyncClient, days: int) -> list[Candle]:
    """Twelve Data /time_series → real XAU/USD daily OHLC (oldest-first)."""
    api_key = get_settings().twelvedata_api_key
    if not api_key:
        raise QuotesUnavailable("XAUUSD: TWELVEDATA_API_KEY not set (free key: twelvedata.com)")
    params = {"symbol": GOLD_SYMBOL, "interval": "1day",
              "outputsize": str(days), "apikey": api_key}
    t0 = time.monotonic()
    try:
        resp = await client.get(TWELVEDATA_URL, params=params, timeout=15.0)
        dur = int((time.monotonic() - t0) * 1000)
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        dur = int((time.monotonic() - t0) * 1000)
        quote_log.log_call(
            asset="XAUUSD", category="gold", provider="twelvedata",
            url=quote_log.strip_key_from_url(TWELVEDATA_URL), status="error",
            error=str(exc), duration_ms=dur,
            api_key_hint=quote_log.mask_key(api_key))
        raise QuotesUnavailable(f"XAUUSD: twelvedata request failed ({exc})") from exc

    if str(payload.get("status", "")) == "error":
        quote_log.log_call(
            asset="XAUUSD", category="gold", provider="twelvedata",
            url=quote_log.strip_key_from_url(TWELVEDATA_URL), status="error",
            http_status=resp.status_code,
            error=f"twelvedata error {payload.get('code')}: {payload.get('message')}",
            duration_ms=dur, api_key_hint=quote_log.mask_key(api_key))
        raise QuotesUnavailable(
            f"XAUUSD: twelvedata error {payload.get('code')}: {payload.get('message')}")

    values = payload.get("values") or []
    candles: list[Candle] = []
    for row in reversed(values):  # TD returns newest-first → flip
        try:
            o = float(row["open"])
            h = float(row["high"])
            l = float(row["low"])
            c = float(row["close"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            t = int(datetime.fromisoformat(
                str(row.get("datetime") or "")[:10]).replace(
                    tzinfo=timezone.utc).timestamp())
        except ValueError:
            t = 0
        candles.append(Candle(o=o, h=h, l=l, c=c, t=t))

    quote_log.log_call(
        asset="XAUUSD", category="gold", provider="twelvedata",
        url=quote_log.strip_key_from_url(TWELVEDATA_URL), status="success",
        http_status=resp.status_code,
        price=candles[-1].c if candles else None,
        duration_ms=dur, api_key_hint=quote_log.mask_key(api_key))
    return candles


# ---- Trusted gold feed (XAUUSD gold gate) ---------------------------------
# Biquote-first OHLC + spot. Consumed by Tasks 5-8 (scanner/guard/routes).
# Non-gold paths elsewhere in this module are byte-identical.
@dataclass(frozen=True)
class CandleFeedResult:
    """Candles plus provenance: `source` names the winning feed."""
    candles: list[Candle]
    source: str       # "biquote" | "twelvedata" | "yahoo" | "frankfurter" | "yahoo_degraded"
    trusted: bool     # False only for degraded Yahoo (display-only)


@dataclass(frozen=True)
class TrustedQuote:
    """Last tradable gold quote (never a degraded-Yahoo print)."""
    price: float      # mid
    bid: float
    ask: float
    spread: float     # ask - bid
    source: str       # "biquote" | "twelvedata"
    timestamp: float  # epoch seconds of the quote
    age_seconds: float


# Gold caches — the ONLY new global TTL constants in this module.
_GOLD_TICK_TTL = 10.0    # Biquote tick cache (seconds)
_GOLD_CACHE_TTL = 300.0  # closed daily OHLC + Twelve Data rate cache (5 min)

_GOLD_TICK_CACHE: tuple[float, object] | None = None   # (monotonic_ts, BiquoteTick)
_gold_ohlc_cache: tuple[float, list] | None = None     # (monotonic_ts, [BiquoteBar])
_td_rate_cache: tuple[float, float, float] | None = None  # (mono_ts, price, remote_ts)
_trusted_quotes: dict[str, TrustedQuote] = {}          # UPPER asset → quote
_gold_price_source: dict[str, str] = {}                # UPPER asset → tick source

TD_EXCHANGE_RATE_URL = "https://api.twelvedata.com/exchange_rate"
TD_GOLD_SYMBOL = "XAU/USD"
TD_MAX_RATE_AGE = 300.0  # max accepted Twelve Data quote age (5 min)


def trusted_quote(asset: str) -> TrustedQuote | None:
    """Last tradable quote for `asset`, or None (degraded-only/unknown)."""
    return _trusted_quotes.get(str(asset or "").upper())


def live_spread(asset: str) -> float | None:
    """Live spread of the last tradable quote, or None when untrusted."""
    q = trusted_quote(asset)
    return None if q is None else q.spread


async def _gold_tick(client: httpx.AsyncClient):
    """Biquote XAUUSD tick, cached 10 s. Raises on stale/closed/missing."""
    global _GOLD_TICK_CACHE
    now = time.monotonic()
    if _GOLD_TICK_CACHE is not None and now - _GOLD_TICK_CACHE[0] < _GOLD_TICK_TTL:
        return _GOLD_TICK_CACHE[1]
    tick = await biquote.fetch_tick(client=client)
    _GOLD_TICK_CACHE = (now, tick)
    return tick


async def _fetch_td_gold_rate(client: httpx.AsyncClient) -> tuple[float, float]:
    """Twelve Data /exchange_rate XAU/USD → (price, epoch ts).

    Throttled to one poll per 5 min (cached); rejects quotes older than
    5 min. Raises QuotesUnavailable without a key or on stale/error.
    """
    global _td_rate_cache
    now = time.monotonic()
    if _td_rate_cache is not None:
        if now - _td_rate_cache[0] < _GOLD_CACHE_TTL:
            price, remote_ts = _td_rate_cache[1], _td_rate_cache[2]
            if remote_ts > 0 and time.time() - remote_ts <= TD_MAX_RATE_AGE:
                return price, remote_ts
        # Poll window elapsed or the quote aged past TD_MAX_RATE_AGE while
        # cached — evict and refetch below (a rate accepted at ~4 min old
        # must never be served again at ~8–9 min total age).
        _td_rate_cache = None
    api_key = get_settings().twelvedata_api_key
    if not api_key:
        raise QuotesUnavailable("XAUUSD: TWELVEDATA_API_KEY not set (free key: twelvedata.com)")
    t0 = time.monotonic()
    try:
        resp = await client.get(
            TD_EXCHANGE_RATE_URL,
            params={"symbol": TD_GOLD_SYMBOL, "apikey": api_key}, timeout=10.0)
        dur = int((time.monotonic() - t0) * 1000)
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        quote_log.log_call(
            asset="XAUUSD", category="gold", provider="twelvedata",
            url=TD_EXCHANGE_RATE_URL, status="error",
            error=str(exc), duration_ms=int((time.monotonic() - t0) * 1000),
            api_key_hint=quote_log.mask_key(api_key))
        raise QuotesUnavailable(f"XAUUSD: twelvedata rate failed ({exc})") from exc
    try:
        price = float(payload["rate"])
        remote_ts = float(payload.get("timestamp") or 0)
    except (KeyError, TypeError, ValueError) as exc:
        raise QuotesUnavailable(f"XAUUSD: twelvedata rate unusable ({exc})") from exc
    age = time.time() - remote_ts if remote_ts > 0 else 0.0
    if remote_ts <= 0 or age > TD_MAX_RATE_AGE:
        quote_log.log_call(
            asset="XAUUSD", category="gold", provider="twelvedata",
            url=TD_EXCHANGE_RATE_URL, status="error",
            http_status=resp.status_code, error=f"stale rate ({age:.0f}s)",
            duration_ms=dur, api_key_hint=quote_log.mask_key(api_key))
        raise QuotesUnavailable(f"XAUUSD: twelvedata rate stale ({age:.0f}s)")
    quote_log.log_call(
        asset="XAUUSD", category="gold", provider="twelvedata",
        url=TD_EXCHANGE_RATE_URL, status="success",
        http_status=resp.status_code, price=price,
        duration_ms=dur, api_key_hint=quote_log.mask_key(api_key))
    _td_rate_cache = (now, price, remote_ts)
    return price, remote_ts


def _yahoo_meta_age(meta: dict) -> float | None:
    """Yahoo chart meta regularMarketTime → quote age in seconds.

    None when the payload carries no usable timestamp — callers must treat
    the print as delayed (never fresh-glow), e.g. a weekend Yahoo
    Friday-close must not render สด with age 0.
    """
    try:
        rmt = float((meta or {}).get("regularMarketTime") or 0)
    except (TypeError, ValueError):
        return None
    if rmt <= 0:
        return None
    return max(0.0, time.time() - rmt)


async def _fetch_yahoo_gold_spot(client: httpx.AsyncClient) -> tuple[float, float | None]:
    """Degraded Yahoo GC=F intraday print — display only, never an order fill.

    Returns (price, age_seconds or None when regularMarketTime is missing).
    """
    url = f"{YAHOO_CHART_URL}/GC=F"
    t0 = time.monotonic()
    try:
        resp = await client.get(
            url, params={"interval": "1m", "range": "1d"},
            headers={"User-Agent": YAHOO_UA}, timeout=10.0)
        dur = int((time.monotonic() - t0) * 1000)
        resp.raise_for_status()
        meta = ((resp.json().get("chart") or {}).get("result") or [{}])[0].get("meta", {})
        price = meta.get("regularMarketPrice")
        if not price:
            raise QuotesUnavailable("XAUUSD: no regularMarketPrice (yahoo degraded)")
        age = _yahoo_meta_age(meta)
        quote_log.log_call(
            asset="XAUUSD", category="gold", provider="yahoo", url=url,
            status="success", http_status=resp.status_code,
            price=float(price), duration_ms=dur)
        return float(price), age
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
        quote_log.log_call(
            asset="XAUUSD", category="gold", provider="yahoo", url=url,
            status="error", error=str(exc),
            duration_ms=int((time.monotonic() - t0) * 1000))
        raise QuotesUnavailable(f"XAUUSD: yahoo degraded spot failed ({exc})") from exc


async def _gold_spot_one(asset: str, client: httpx.AsyncClient,
                         ) -> tuple[str, float | None, str, str]:
    """XAUUSD spot chain: Biquote tick → Twelve Data rate → degraded Yahoo.

    Returns the shared (asset, price, err, src) tuple. Trusted wins cache a
    TrustedQuote; the degraded Yahoo print is display-only (no TrustedQuote,
    price_source recorded separately) so writers can refuse it.
    """
    key = str(asset or "").upper()
    # 1) Biquote tick — trusted.
    try:
        tick = await _gold_tick(client)
        quote = TrustedQuote(
            price=tick.mid, bid=tick.bid, ask=tick.ask, spread=tick.spread,
            source="biquote", timestamp=tick.timestamp.timestamp(),
            age_seconds=float(tick.quote_age_seconds))
        _trusted_quotes[key] = quote
        _gold_price_source[key] = "biquote"
        _gold_yahoo_age.pop(key, None)
        return asset, tick.mid, "", "spot"
    except (biquote.BiquoteError, QuotesUnavailable, ValueError):
        pass
    # 2) Twelve Data /exchange_rate — trusted (timestamped, ≤5 min old).
    try:
        price, remote_ts = await _fetch_td_gold_rate(client)
        _trusted_quotes[key] = TrustedQuote(
            price=price, bid=price, ask=price, spread=0.0,
            source="twelvedata", timestamp=remote_ts,
            age_seconds=max(0.0, time.time() - remote_ts))
        _gold_price_source[key] = "twelvedata"
        _gold_yahoo_age.pop(key, None)
        return asset, price, "", "spot"
    except QuotesUnavailable:
        pass
    # 3) Degraded Yahoo — display only.
    try:
        price, y_age = await _fetch_yahoo_gold_spot(client)
    except QuotesUnavailable as exc:
        _trusted_quotes.pop(key, None)
        _gold_yahoo_age.pop(key, None)
        return asset, None, f"XAUUSD: no gold feed ({exc})", ""
    _trusted_quotes.pop(key, None)  # a stale trusted quote must not linger
    _gold_price_source[key] = "yahoo_degraded"
    _gold_yahoo_age[key] = y_age
    return asset, price, "", "spot"


def _gold_history_sufficient(candles: list[Candle]) -> bool:
    """True when gold history supports EMA200 + Wilder ATR14 (fail closed).

    Mirrors the snapshot math: short history yields None indicators, so the
    feed must report untrusted rather than let a `trusted=True` flag carry
    a None-indicator snapshot past downstream guards.
    """
    try:
        _true_ema([c.c for c in candles], 200)
        _wilder_atr(candles, 14)
    except ValueError:
        return False
    return True


async def _fetch_gold_biquote_bars(client: httpx.AsyncClient) -> list:
    """500 Biquote daily bars for XAUUSD (closed-bar cache, 5 min)."""
    global _gold_ohlc_cache
    now = time.monotonic()
    if _gold_ohlc_cache is not None and now - _gold_ohlc_cache[0] < _GOLD_CACHE_TTL:
        return _gold_ohlc_cache[1]
    bars = await biquote.fetch_daily_bars(limit=500, client=client)
    _gold_ohlc_cache = (now, bars)
    return bars


async def fetch_candles_with_source(asset: str, client: httpx.AsyncClient,
                                    days: int = 40) -> CandleFeedResult:
    """Fetch ~`days` daily candles plus feed provenance.

    Gold (XAUUSD) ignores `days` and always requests 500 Biquote daily bars;
    on Biquote failure it falls back to Twelve Data `XAU/USD`, then to
    degraded Yahoo (`GC=F`, `trusted=False`). Biquote FX OHLC first (500 daily bars, `isOpen` bar excluded),
    then the Yahoo-primary → mapped-fallback chain. Raises QuotesUnavailable when
    every feed fails or fewer than 30 bars come back.
    """
    if price_fetch_mode() == "closed":
        raise QuotesUnavailable("market closed — candle fetch paused")
    if asset not in SUPPORTED_ASSETS and asset not in ASSET_FEEDS:
        raise QuotesUnavailable(f"no feed mapping for {asset}")

    if str(asset).upper() == "XAUUSD":
        return await _fetch_gold_candles_with_source(client)

    # 0) Biquote FX OHLC — trusted, 500 daily bars, isOpen bar excluded
    # (same bar→Candle mapping as the gold leg). Any Biquote failure falls
    # through to the Yahoo → Frankfurter chain below unchanged.
    try:
        bars = await biquote.fetch_daily_bars(
            str(asset).upper(), limit=500, client=client)
        bq_candles = [Candle(o=b.open, h=b.high, l=b.low, c=b.close,
                             t=int(b.open_time.timestamp()))
                      for b in bars if not b.is_open]
        if len(bq_candles) >= 30:
            return CandleFeedResult(
                candles=bq_candles, source="biquote", trusted=True)
    except biquote.BiquoteError:
        pass

    candles: list[Candle] = []
    source = FEED_YAHOO
    try:
        candles = await _fetch_yahoo_candles(asset, client, days)
    except QuotesUnavailable as yahoo_exc:
        feed = ASSET_FEEDS.get(asset)
        if feed is None:
            raise yahoo_exc from None
        try:
            if feed == FEED_TWELVEDATA:
                candles = await _fetch_gold(client, days)
            else:
                candles = await _fetch_fx(asset, client, days)
            source = feed
        except QuotesUnavailable as fallback_exc:
            raise QuotesUnavailable(
                f"{asset}: yahoo failed ({yahoo_exc}) and fallback failed ({fallback_exc})") from fallback_exc

    if len(candles) < 30:  # need enough bars for EMA200-substitute + ADX
        raise QuotesUnavailable(f"{asset}: only {len(candles)} candles")

    return CandleFeedResult(candles=candles, source=source, trusted=True)


async def _fetch_gold_candles_with_source(
        client: httpx.AsyncClient) -> CandleFeedResult:
    """XAUUSD OHLC chain: Biquote (500 bars) → Twelve Data → Yahoo degraded."""
    errors: list[str] = []
    # 1) Biquote — trusted, always 500 daily bars regardless of `days`.
    try:
        bars = await _fetch_gold_biquote_bars(client)
        candles = [Candle(o=b.open, h=b.high, l=b.low, c=b.close,
                          t=int(b.open_time.timestamp()))
                   for b in bars if not b.is_open]
        if len(candles) < 30:
            raise QuotesUnavailable(
                f"XAUUSD: only {len(candles)} closed biquote bars")
        # Short history (< 200 bars) yields None EMA200/ATR → untrusted,
        # fail closed: downstream guards key off `trusted`.
        return CandleFeedResult(candles=candles, source="biquote",
                                trusted=_gold_history_sufficient(candles))
    except (biquote.BiquoteError, QuotesUnavailable) as exc:
        errors.append(f"biquote failed ({exc})")
    # 2) Twelve Data XAU/USD — trusted fallback.
    try:
        candles = await _fetch_gold(client, 500)
        if len(candles) < 30:
            raise QuotesUnavailable(
                f"XAUUSD: only {len(candles)} twelvedata candles")
        return CandleFeedResult(candles=candles, source="twelvedata",
                                trusted=_gold_history_sufficient(candles))
    except QuotesUnavailable as exc:
        errors.append(f"twelvedata failed ({exc})")
    # 3) Yahoo GC=F — display-only/degraded, never trusted for orders.
    try:
        candles = await _fetch_yahoo_candles("XAUUSD", client, 500)
        if len(candles) < 30:
            raise QuotesUnavailable(
                f"XAUUSD: only {len(candles)} yahoo candles")
        return CandleFeedResult(candles=candles, source="yahoo_degraded",
                                trusted=False)
    except QuotesUnavailable as exc:
        errors.append(f"yahoo failed ({exc})")
    raise QuotesUnavailable(f"XAUUSD: {'; '.join(errors)}")


async def fetch_candles(asset: str, client: httpx.AsyncClient,
                        days: int = 40) -> list[Candle]:
    """Fetch ~`days` daily candles for an asset. Raises QuotesUnavailable.

    Thin compatibility wrapper over fetch_candles_with_source — returns
    only the candles. Chain: Biquote (FX + XAUUSD) → Yahoo (real OHLC)
    → mapped fallback feed (Frankfurter FX / TwelveData gold).
    Only assets inside SUPPORTED_ASSETS (or the explicit ASSET_FEEDS map)
    are priceable.
    """
    return (await fetch_candles_with_source(asset, client, days)).candles


def _ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2 / (period + 1)
    emas = [values[0]]
    for v in values[1:]:
        emas.append(v * k + emas[-1] * (1 - k))
    return emas


def _rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    gains, losses = 0.0, 0.0
    for i in range(-period, 0):
        change = closes[i] - closes[i - 1]
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    if losses == 0:
        return 100.0 if gains > 0 else 50.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)


def _atr_pct(candles: list[Candle], period: int = 14) -> float:
    if len(candles) < period + 1:
        return 0.0
    trs: list[float] = []
    for i in range(1, len(candles)):
        prev_close = candles[i - 1].c
        tr = max(candles[i].h - candles[i].l,
                 abs(candles[i].h - prev_close),
                 abs(candles[i].l - prev_close))
        trs.append(tr)
    trs = trs[-period:]
    atr = sum(trs) / len(trs)
    price = candles[-1].c
    if price <= 0:
        return 0.0
    return atr / price * 100.0


def _adx(candles: list[Candle], period: int = 14) -> float:
    """Simplified Wilder ADX (trend strength 0-100)."""
    if len(candles) < 2 * period + 1:
        return 0.0
    plus_dm: list[float] = []
    minus_dm: list[float] = []
    trs: list[float] = []
    for i in range(1, len(candles)):
        up = candles[i].h - candles[i - 1].h
        down = candles[i - 1].l - candles[i].l
        plus_dm.append(up if (up > down and up > 0) else 0.0)
        minus_dm.append(down if (down > up and down > 0) else 0.0)
        prev_close = candles[i - 1].c
        trs.append(max(candles[i].h - candles[i].l,
                       abs(candles[i].h - prev_close),
                       abs(candles[i].l - prev_close)))

    def _wilder_smooth(vals: list[float]) -> list[float]:
        out = [sum(vals[:period])]
        for v in vals[period:]:
            out.append(out[-1] - out[-1] / period + v)
        return out

    atr = _wilder_smooth(trs)
    plus = _wilder_smooth(plus_dm)
    minus = _wilder_smooth(minus_dm)

    dxs: list[float] = []
    for i in range(len(atr)):
        if atr[i] == 0:
            continue
        pdi = 100.0 * plus[i] / atr[i]
        mdi = 100.0 * minus[i] / atr[i]
        denom = (pdi + mdi)
        if denom == 0:
            continue
        dxs.append(100.0 * abs(pdi - mdi) / denom)

    if len(dxs) < period:
        return 0.0
    return sum(dxs[-period:]) / period


def _breakout_state(candles: list[Candle], lookback: int = 20,
                    retest_tol_pct: float = 0.15) -> tuple[float, float]:
    """Breakout-retest state over the last ``lookback`` bars (gold-specific).

    The level is the highest high of the 20 bars BEFORE the previous bar
    (window excludes both the breakout bar and the current bar).

    Returns (breakout_state, breakout_level):
      state 2 = breakout: the last close crosses ABOVE the prior high
                while the previous close was still below/at it.
      state 1 = retest: the last candle dipped into the level zone
                (low ≤ level + tol) and closed ABOVE the level — the classic
                "retest สำเร็จ" entry trigger.
      state 0 = no active breakout setup.
    breakout_level = the broken N-bar high (invalidation reference for the
    SL), 0.0 when no breakout.
    """
    if len(candles) < lookback + 2:
        return 0.0, 0.0
    window = candles[-(lookback + 2):-2]
    level = max(c.h for c in window)
    last = candles[-1]
    prev = candles[-2]
    if last.c > level and prev.c <= level:
        return 2.0, round(level, 5)
    tol = level * retest_tol_pct / 100.0
    if last.c > level and last.l <= level + tol:
        return 1.0, round(level, 5)
    return 0.0, 0.0


def _supertrend_dir(candles: list[Candle], period: int = 10, mult: float = 3.0) -> int:
    """Coarse Supertrend direction: +1 up / -1 down (price vs trailing band)."""
    if len(candles) < period + 1:
        return 0
    atr_pct = _atr_pct(candles, period)
    price = candles[-1].c
    sma = sum(c.c for c in candles[-period:]) / period
    if sma <= 0 or price <= 0:
        return 0
    band = sma * (atr_pct / 100.0) * mult
    if price > sma + band:
        return 1
    if price < sma - band:
        return -1
    # inside the band: follow recent closes direction
    return 1 if price > sma else -1


def snapshot_from_candles(asset: str, candles: list[Candle],
                          news_sentiment: float = 0.0,
                          high_impact_event: bool = False,
                          *,
                          source: str | None = None,
                          price_source: str | None = None,
                          ohlc_source: str | None = None,
                          trusted: bool | None = None) -> dict:
    """Compute all engine fields from OHLCV candles. Returns a dict.

    Gold (XAUUSD) uses true EMA200 + Wilder ATR14 and records provenance
    (`feed_source` for backward compat, `price_source`/`ohlc_source`,
    `ema_slow_period`, `atr_method`, `atr_period`, `bar_count`, `trusted`).
    Other assets keep EMA100 + simple ATR14. Short gold history yields None
    indicator fields (fail closed — never propagate math exceptions).
    """
    is_gold = str(asset or "").upper() == "XAUUSD"
    closes = [c.c for c in candles]
    price = closes[-1]
    ema_fast_series = _ema(closes, 50)
    ema_slow_series = _ema(closes, 100)
    ema_fast = ema_fast_series[-1]
    if is_gold:
        try:
            ema_slow: float | None = _true_ema(closes, 200)
        except ValueError:
            ema_slow = None
        ema_slow_period = 200
        atr_method = "wilder"
    else:
        ema_slow = ema_slow_series[-1]
        ema_slow_period = 100
        atr_method = "simple"

    # 20-day change
    ref = closes[-21] if len(closes) >= 21 else closes[0]
    change_pct = (price - ref) / ref * 100.0 if ref else 0.0

    ema_fast_series = ema_fast_series[-len(candles):]
    if is_gold:
        if ema_slow is not None and price:
            macd_hist = (ema_fast - ema_slow) / price * 100.0
        else:
            macd_hist = None
    else:
        macd_hist = ema_fast_series[-1] - ema_slow_series[-1] if len(ema_slow_series) else 0.0
        # scale MACD histogram relative to price so thresholds behave across assets
        macd_hist = macd_hist / price * 100.0

    if is_gold:
        try:
            atr_raw = _wilder_atr(candles, 14)
            atr_pct: float | None = atr_raw / price * 100.0 if price > 0 else 0.0
        except ValueError:
            atr_pct = None
    else:
        atr_pct = _atr_pct(candles)
    # volatility index proxy: normalized ATR (percent-of-price based 0-100 scale)
    vol_index = min(atr_pct * 8.0, 100.0) if atr_pct is not None else None

    # Breakout-retest context (gold-specific entry strategy D). Other assets
    # keep 0.0 — the scanner gate only consumes it for XAUUSD.
    breakout_state, breakout_level = _breakout_state(candles) \
        if asset.upper() == "XAUUSD" else (0.0, 0.0)

    ohlc_src = ohlc_source or source or "unknown"
    snap = {
        "asset": asset,
        "price": round(price, 5),
        "ema_fast": ema_fast,
        "ema_slow": ema_slow,
        "adx": round(_adx(candles), 1),
        "supertrend_dir": _supertrend_dir(candles),
        "rsi": round(_rsi(closes), 1),
        "macd_hist": round(macd_hist, 2) if macd_hist is not None else None,
        "price_change_pct_20": round(change_pct, 2),
        "atr_pct": round(atr_pct, 2) if atr_pct is not None else None,
        "volatility_index": round(vol_index, 1) if vol_index is not None else None,
        "news_sentiment": news_sentiment,
        "high_impact_event": high_impact_event,
        "breakout_state": breakout_state,
        "breakout_level": breakout_level,
        "feed_source": source or ohlc_src,
        "price_source": price_source or ohlc_src,
        "ohlc_source": ohlc_src,
        "ema_slow_period": ema_slow_period,
        "atr_method": atr_method,
        "atr_period": 14,
        "bar_count": len(candles),
        "trusted": trusted,
    }
    return snap


async def fetch_snapshot(asset: str, client: httpx.AsyncClient,
                         news_sentiment: float = 0.0,
                         high_impact_event: bool = False) -> dict:
    """Convenience: candles → indicator dict. Raises QuotesUnavailable."""
    result = await fetch_candles_with_source(asset, client)
    if str(asset or "").upper() == "XAUUSD":
        price_src = _gold_price_source.get("XAUUSD", result.source)
    else:
        price_src = result.source
    return snapshot_from_candles(
        asset, result.candles, news_sentiment, high_impact_event,
        source=result.source, price_source=price_src,
        ohlc_source=result.source, trusted=result.trusted)


async def fetch_spot_prices(assets: list[str]) -> tuple[dict[str, float], dict[str, str]]:
    """Intraday spot prices via Yahoo chart API (exchangerate fallback), cached ~30s.

    Returns (prices, failures) where failures maps asset → human-readable
    reason (timeout/HTTP/missing data). Prices that fail are simply absent
    from the dict — callers show a feed-status banner instead of guessing.
    Per-asset failures are isolated: one dead symbol never blocks the rest.
    """
    now = time.monotonic()
    out: dict[str, float] = {}
    failures: dict[str, str] = {}
    todo: list[str] = []
    for a in assets:
        hit = _spot_cache.get(a)
        if hit is not None and now - hit[0] < SPOT_TTL:
            out[a] = hit[1]
        else:
            todo.append(a)
    if todo and price_fetch_mode() == "closed":
        for asset in todo:
            hit = _spot_cache.get(asset) or _spot_live.get(asset)
            if hit is not None:
                out[asset] = hit[1]
            else:
                failures[asset] = "market closed — no cached quote"
        return out, failures
    if todo:
        headers = {"User-Agent": YAHOO_UA}

        async def _yahoo_one(asset: str, client: httpx.AsyncClient,
                             ) -> tuple[str, float | None, str]:
            sym = _yahoo_symbol(asset)
            inverse_sym = _yahoo_inverse_symbol(asset) if not sym else None
            if not sym and not inverse_sym:
                return asset, None, f"no spot symbol mapping for {asset}"
            # Unmapped conversion legs (CHFUSD, …) price via the inverse
            # pair's real Yahoo quote (USDCHF=X → 1/price). Only attempted
            # when there is NO direct mapping — a mapped pair whose fetch
            # fails goes straight to the existing fallback (no doubled
            # outage traffic).
            target = inverse_sym or sym
            invert = bool(inverse_sym)
            url = f"{YAHOO_CHART_URL}/{target}"
            t0 = time.monotonic()
            try:
                resp = await client.get(
                    url,
                    params={"interval": "1m", "range": "1d"},
                    headers=headers, timeout=10.0)
                dur = int((time.monotonic() - t0) * 1000)
                resp.raise_for_status()
                meta = ((resp.json().get("chart") or {}).get("result")
                        or [{}])[0].get("meta", {})
                price = meta.get("regularMarketPrice")
                if not price:
                    quote_log.log_call(
                        asset=asset, category=quote_log.category_for(asset),
                        provider="yahoo", url=url, status="error",
                        http_status=resp.status_code,
                        error="no regularMarketPrice", duration_ms=dur)
                    return asset, None, f"{asset}: no regularMarketPrice"
                quote_log.log_call(
                    asset=asset, category=quote_log.category_for(asset),
                    provider="yahoo", url=url, status="success",
                    http_status=resp.status_code, price=float(price),
                    duration_ms=dur)
                final = (1.0 / float(price)) if invert else float(price)
                _spot_live[asset] = (time.monotonic(), final)
                return asset, final, ""
            except httpx.TimeoutException:
                quote_log.log_call(
                    asset=asset, category=quote_log.category_for(asset),
                    provider="yahoo", url=url, status="error",
                    error="spot feed timeout",
                    duration_ms=int((time.monotonic() - t0) * 1000))
                return asset, None, f"{asset}: spot feed timeout"
            except (httpx.HTTPError, ValueError, IndexError, KeyError) as exc:
                quote_log.log_call(
                    asset=asset, category=quote_log.category_for(asset),
                    provider="yahoo", url=url, status="error",
                    error=str(exc),
                    duration_ms=int((time.monotonic() - t0) * 1000))
                return asset, None, f"{asset}: spot feed error ({exc})"

        async def _one(asset: str, client: httpx.AsyncClient,
                       ) -> tuple[str, float | None, str, str]:
            # Per-asset cap: a hung feed resolves to a failure row, never
            # blocks the batch past _SPOT_PER_ASSET_TIMEOUT.
            try:
                return await asyncio.wait_for(
                    _one_inner(asset, client),
                    timeout=_SPOT_PER_ASSET_TIMEOUT)
            except asyncio.TimeoutError:
                return asset, None, f"{asset}: spot batch timeout", ""

        async def _one_inner(asset: str, client: httpx.AsyncClient,
                             ) -> tuple[str, float | None, str, str]:
            # Gold runs its own trusted chain (Biquote → TD rate → Yahoo
            # degraded); every other asset keeps the path below byte-identical.
            if str(asset or "").upper() == "XAUUSD":
                return await _gold_spot_one(asset, client)
            # 0) Biquote tick first (fresh-open only, allow_stale=False).
            # Failures fall through silently to the Yahoo chain below —
            # no new failure modes surface (Ruling C).
            t0 = time.monotonic()
            try:
                tick = await biquote.fetch_tick(
                    str(asset).upper(), allow_stale=False, client=client)
                dur = int((time.monotonic() - t0) * 1000)
                quote_log.log_call(
                    asset=asset, category=quote_log.category_for(asset),
                    provider="biquote",
                    url=f"{biquote.BASE_URL}/api/{str(asset).upper()}",
                    status="success", price=float(tick.mid),
                    duration_ms=dur)
                _spot_live[asset] = (time.monotonic(), float(tick.mid))
                return asset, float(tick.mid), "", "spot"
            except biquote.BiquoteError as exc:
                quote_log.log_call(
                    asset=asset, category=quote_log.category_for(asset),
                    provider="biquote",
                    url=f"{biquote.BASE_URL}/api/{str(asset).upper()}",
                    status="error", error=str(exc),
                    duration_ms=int((time.monotonic() - t0) * 1000))
            # 1) Yahoo chart API first (real intraday spots; only XAUUSD source)
            asset_y, y_price, y_err = await _yahoo_one(asset, client)
            if y_price:
                return asset, y_price, "", "spot"
            # 2a) Primary intraday feed is down — prefer the last tick we
            # really saw over a rate that is only published once a day. The
            # note travels in `failures` so the feed banner stays honest.
            seen = _spot_live.get(asset)
            if seen is not None and time.monotonic() - seen[0] <= SPOT_LIVE_TTL:
                age = time.monotonic() - seen[0]
                return (asset, seen[1],
                        f"{asset}: live feed down — ใช้ราคา intraday ล่าสุด "
                        f"({age:.0f}s ที่แล้ว)", "spot")
            # 2b) exchangerate-api.com fallback (6 rotating keys — FX pairs
            # only), accepted only when it is plausible against the last
            # intraday print we know. Cold start has nothing to compare with,
            # so the historical "fallback saves the day" path is preserved.
            price, err = await _fetch_spot_exchangerate(asset, client)
            if price:
                ref = _spot_live.get(asset)
                if ref is not None and ref[1] > 0 \
                        and time.monotonic() - ref[0] <= SPOT_LIVE_REF_TTL:
                    dev = abs(price - ref[1]) / ref[1]
                    if dev > SPOT_DAILY_MAX_DEVIATION:
                        return (asset, None,
                                f"{asset}: fallback rate {price:g} ห่างจากราคา "
                                f"intraday {ref[1]:g} {dev * 100:.2f}% — "
                                f"ปฏิเสธ (rate รายวัน)", "")
                return asset, price, "", "daily"
            return asset, None, f"{y_err}; {err}", ""

        # ONE shared client for the whole batch (was: one AsyncClient per
        # asset → 28× TLS handshakes per scanner cycle). Total budget caps
        # the batch so the guard's 1-min cycle can never stall on feeds;
        # completed partials are kept on expiry (not discarded).
        results: list[tuple[str, float | None, str, str]] = []
        try:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                tasks = {asyncio.create_task(_one(a, client)): a
                         for a in todo}
                done, pending = await asyncio.wait(
                    tasks.keys(), timeout=_SPOT_TOTAL_TIMEOUT)
                for t in done:
                    try:
                        results.append(t.result())
                    except Exception as exc:  # defensive — record, don't crash
                        results.append((tasks[t], None, f"spot error ({exc})", ""))
                if pending:
                    log.warning("spot batch timed out after %.0fs "
                                "(%d/%d assets done) — returning cache hits + "
                                "partials", _SPOT_TOTAL_TIMEOUT,
                                len(done), len(todo))
                    for t in pending:
                        t.cancel()
                    # Mark unfinished assets as timeout failures so callers
                    # see them in `failures` instead of silently dropping.
                    finished = {r[0] for r in results}
                    for t, a in tasks.items():
                        if a not in finished:
                            results.append((a, None, f"{a}: spot batch timeout", ""))
        except Exception as exc:
            log.warning("spot batch failed (%s) — returning cache hits", exc)
        now = time.monotonic()
        for asset, price, err, src in results:
            if price is not None:
                _spot_cache[asset] = (now, price)
                _spot_source[asset] = src or "spot"
                out[asset] = price
                if err:
                    # Served WITH a caveat (live feed down → last intraday
                    # print reused). Never silent: it lands in feed_status.
                    failures[asset] = err
                    log.warning("spot feed: %s", err)
            else:
                failures[asset] = err
                log.warning("spot feed: %s", err)
    quote_log.purge_old_logs(quote_log.get_db())
    return out, failures


def spot_source(asset: str) -> str:
    """Where the last successfully fetched spot price for `asset` came from.

    "spot"  — intraday print from the primary feed (Yahoo chart meta), or the
              last such print reused while that feed was briefly down.
    "daily" — exchangerate.com daily-rate fallback: ONE value per business
              day, so it may price/display a position but must never be the
              trigger for an intraday stop (see position_guard._live_marks).
    """
    a = str(asset or "")
    return _spot_source.get(a) or _spot_source.get(a.upper()) or ""


async def fetch_trusted_spot(assets: list[str],
                             ) -> tuple[dict[str, float], dict[str, str]]:
    """fetch_spot_prices() with every DAILY fallback rate REMOVED.

    Use this on any path that WRITES something out of the price — entry
    re-anchor, signal cards, plan legs, order fills. A daily rate may be
    DISPLAYED (badged "daily") but must never become a stored number: prod
    2026-09-14, the NZDUSD daily rate 0.5812 opened/trailed/closes at prices
    that never traded. Display-only callers keep fetch_spot_prices(), which
    still returns the daily value so the page can show it with its badge.

    Rejected assets are absent from the returned dict (callers already treat
    a missing asset as "no fresh price — keep what I had") and the reason is
    logged once per call, never silently dropped.
    """
    prices, failures = await fetch_spot_prices(assets)
    trusted: dict[str, float] = {}
    dropped: list[str] = []
    for asset, price in (prices or {}).items():
        if spot_source(asset) == "daily":
            dropped.append(asset)
            continue
        if str(asset or "").upper() == "XAUUSD" and trusted_quote(asset) is None:
            # Only degraded Yahoo fed this cycle — display-only, never a
            # stored number (gold order-data chain stops at Twelve Data).
            dropped.append(asset)
            continue
        trusted[asset] = price
    if dropped:
        log.warning(
            "spot: ปฏิเสธราคา daily fallback สำหรับ %s — ผู้เรียกใช้ราคาเดิมแทน "
            "(ห้ามเขียน/เปิดออเดอร์จาก rate รายวัน)", ", ".join(sorted(dropped)))
        for asset in dropped:
            failures.setdefault(
                asset,
                f"{asset}: ปฏิเสธราคา daily fallback — ไม่ใช้เขียนออเดอร์/การ์ด")
    return trusted, failures


# ---- Display spot feed (Biquote-first batched, 2s TTL) --------------------
# Display-only path: Biquote batch first (ONE /api/latest call per cycle),
# per-asset Yahoo fallback, then the legacy legs. Execution paths
# (fetch_spot_prices/fetch_trusted_spot) and their caches are untouched —
# this section keeps its own short-TTL cache and never writes _spot_cache,
# _spot_live, or _spot_source.
_DISPLAY_TTL = 2.0       # seconds — matches the 1–2s display refresh cadence
_DISPLAY_FRESH_AGE = 10.0  # seconds — badge cutoff: open + !stale + age ≤ 10s
# Timeout budgets (C1: the old sequential per-asset legs could block
# GET /api/signals/latest and monitor_snapshot for minutes during a
# correlated outage — the 2s poll must never wait that long).
_DISPLAY_PER_ASSET_TIMEOUT = 12.0  # one display leg (Yahoo + legacy) at most
_DISPLAY_TOTAL_TIMEOUT = 12.0      # whole display batch incl. Biquote batch
_display_cache: dict[str, tuple[float, float, "DisplayQuote"]] = {}
# Last degraded-Yahoo age per asset (None when regularMarketTime missing) —
# filled by _gold_spot_one, read by _display_gold_one. Trusted wins evict it.
_gold_yahoo_age: dict[str, float | None] = {}


@dataclass(frozen=True)
class DisplayQuote:
    """One display price plus the freshness metadata glow/badges consume."""
    price: float
    source: str       # "biquote" | "yahoo_fallback" | "yahoo" | legacy ("daily"/"twelvedata"/"yahoo_degraded")
    age_seconds: float | None  # None = unknown (delayed, never fresh-glow)
    market_state: str  # "open" | "closed" (Biquote state when known)
    stale: bool


def _display_is_fresh(tick: biquote.BiquoteTick) -> bool:
    """Fresh-open per the badge cutoff (fetch_latest never rejects stale)."""
    try:
        return (tick.market_state == "open" and not tick.stale
                and float(tick.quote_age_seconds) <= _DISPLAY_FRESH_AGE)
    except (TypeError, ValueError):
        return False


def _display_log_fallback(asset: str, primary_price: float,
                          fallback_price: float, winner: str) -> None:
    """Divergence visibility: asset + both prices + winner on every fallback."""
    log.warning("display fallback %s: biquote=%s fallback=%s winner=%s",
                asset, primary_price, fallback_price, winner)


async def _display_yahoo_one(asset: str, client: httpx.AsyncClient,
                             ) -> tuple[float | None, float | None, str]:
    """Display-only Yahoo intraday print (mirrors the spot `_yahoo_one` leg).

    Same URL/params/inverse-leg handling and quote-log rows, but WITHOUT the
    _spot_live write — display must not perturb the execution caches.
    Returns (price, age_seconds or None when regularMarketTime is missing,
    err). Unknown age ⇒ delayed downstream, never fresh-glow.
    """
    sym = _yahoo_symbol(asset)
    inverse_sym = _yahoo_inverse_symbol(asset) if not sym else None
    if not sym and not inverse_sym:
        return None, None, f"no spot symbol mapping for {asset}"
    target = inverse_sym or sym
    invert = bool(inverse_sym)
    url = f"{YAHOO_CHART_URL}/{target}"
    t0 = time.monotonic()
    try:
        resp = await client.get(
            url, params={"interval": "1m", "range": "1d"},
            headers={"User-Agent": YAHOO_UA}, timeout=10.0)
        dur = int((time.monotonic() - t0) * 1000)
        resp.raise_for_status()
        meta = ((resp.json().get("chart") or {}).get("result")
                or [{}])[0].get("meta", {})
        price = meta.get("regularMarketPrice")
        if not price:
            quote_log.log_call(
                asset=asset, category=quote_log.category_for(asset),
                provider="yahoo", url=url, status="error",
                http_status=resp.status_code,
                error="no regularMarketPrice", duration_ms=dur)
            return None, None, f"{asset}: no regularMarketPrice"
        age = _yahoo_meta_age(meta)
        quote_log.log_call(
            asset=asset, category=quote_log.category_for(asset),
            provider="yahoo", url=url, status="success",
            http_status=resp.status_code, price=float(price),
            duration_ms=dur)
        return (1.0 / float(price)) if invert else float(price), age, ""
    except httpx.TimeoutException:
        quote_log.log_call(
            asset=asset, category=quote_log.category_for(asset),
            provider="yahoo", url=url, status="error",
            error="spot feed timeout",
            duration_ms=int((time.monotonic() - t0) * 1000))
        return None, None, f"{asset}: spot feed timeout"
    except (httpx.HTTPError, ValueError, IndexError, KeyError) as exc:
        quote_log.log_call(
            asset=asset, category=quote_log.category_for(asset),
            provider="yahoo", url=url, status="error",
            error=str(exc),
            duration_ms=int((time.monotonic() - t0) * 1000))
        return None, None, f"{asset}: spot feed error ({exc})"


async def _display_one_fx(asset: str, tick: biquote.BiquoteTick | None,
                          client: httpx.AsyncClient,
                          ) -> tuple[float | None, DisplayQuote | None, str]:
    """Non-gold display chain: fresh Biquote → Yahoo → legacy (read-only).

    A Biquote `closed` tick is surfaced as-is when Yahoo has nothing fresher
    (a weekend Yahoo Friday-close must never glow as live, and the closed
    tick never falls through to the daily rate as open) — only a genuinely
    fresh Yahoo print (known age ≤ cutoff) displaces it. Unknown Yahoo ages
    never count as fresh.
    """
    if tick is not None and _display_is_fresh(tick):
        dq = DisplayQuote(price=tick.mid, source="biquote",
                          age_seconds=float(tick.quote_age_seconds),
                          market_state=tick.market_state, stale=tick.stale)
        return tick.mid, dq, ""
    if tick is not None and tick.market_state == "closed":
        yahoo_price, yahoo_age, yahoo_err = await _display_yahoo_one(
            asset, client)
        if (yahoo_price is not None and yahoo_age is not None
                and yahoo_age <= _DISPLAY_FRESH_AGE):
            _display_log_fallback(asset, tick.mid, yahoo_price,
                                  "yahoo_fallback")
            dq = DisplayQuote(price=yahoo_price, source="yahoo_fallback",
                              age_seconds=yahoo_age, market_state="open",
                              stale=False)
            return yahoo_price, dq, ""
        dq = DisplayQuote(price=tick.mid, source="biquote",
                          age_seconds=float(tick.quote_age_seconds),
                          market_state="closed", stale=tick.stale)
        return tick.mid, dq, yahoo_err
    yahoo_price, yahoo_age, yahoo_err = await _display_yahoo_one(asset, client)
    if yahoo_price is not None:
        source = "yahoo_fallback" if tick is not None else "yahoo"
        if tick is not None:
            _display_log_fallback(asset, tick.mid, yahoo_price, source)
        dq = DisplayQuote(price=yahoo_price, source=source,
                          age_seconds=yahoo_age, market_state="open",
                          stale=False)
        return yahoo_price, dq, ""
    # Legacy legs (read-only: never write the execution caches).
    seen = _spot_live.get(asset)
    if seen is not None and time.monotonic() - seen[0] <= SPOT_LIVE_TTL:
        if tick is not None:
            _display_log_fallback(asset, tick.mid, seen[1], "yahoo")
        dq = DisplayQuote(price=seen[1], source="yahoo",
                          age_seconds=time.monotonic() - seen[0],
                          market_state="open", stale=False)
        return seen[1], dq, ""
    price, err = await _fetch_spot_exchangerate(asset, client)
    if price:
        if tick is not None:
            _display_log_fallback(asset, tick.mid, price, "daily")
        dq = DisplayQuote(price=price, source="daily",
                          age_seconds=None, market_state="open", stale=False)
        return price, dq, ""
    return None, None, f"{yahoo_err}; {err}"


async def _display_gold_one(asset: str, client: httpx.AsyncClient,
                            ) -> tuple[float | None, DisplayQuote | None, str]:
    """XAUUSD display via the existing trusted gold spot path (no duplication).

    Single resolution: `_gold_spot_one` already fetches/caches the Biquote
    tick (or TD rate / degraded Yahoo) — the DisplayQuote is built from that
    cached result, never a second tick fetch.
    """
    key = str(asset or "").upper()
    try:
        _, price, err, _ = await _gold_spot_one(asset, client)
    except Exception as exc:
        return None, None, f"{asset}: no gold feed ({exc})"
    if price is None:
        return None, None, err or f"{asset}: no gold feed"
    tag = _gold_price_source.get(key, "")
    if tag == "biquote":
        # Trusted ⇒ the tick passed fresh-open (marketState open, !stale);
        # the cached quote carries its age.
        q = trusted_quote(key)
        return price, DisplayQuote(
            price=price, source="biquote",
            age_seconds=float(q.age_seconds) if q else None,
            market_state="open", stale=False), ""
    if tag == "twelvedata":
        q = trusted_quote(key)
        return price, DisplayQuote(
            price=price, source="twelvedata",
            age_seconds=float(q.age_seconds) if q else None,
            market_state="open", stale=False), ""
    return price, DisplayQuote(
        price=price, source="yahoo_degraded",
        age_seconds=_gold_yahoo_age.get(key),
        market_state="open", stale=False), ""


async def fetch_display_prices(
        assets: list[str],
) -> tuple[dict[str, float], dict[str, DisplayQuote], dict[str, str]]:
    """Batched display prices: Biquote batch first, per-asset Yahoo fallback.

    Returns (prices, meta, failures). One Biquote /api/latest call covers the
    whole cycle (never one request per symbol); failures are per-asset rows —
    a single dead symbol never raises or blanks the rest. Served from a 2s
    TTL cache so 1–2s polling stays cheap. The whole batch (Biquote call +
    per-asset legs fanned out via gather) resolves within
    _DISPLAY_TOTAL_TIMEOUT via a SINGLE shared deadline computed once in
    _fetch_display_uncached — cache hits + per-asset failure rows, never a
    correlated-outage hang past the 2s poll cadence. There is deliberately
    no outer asyncio.wait_for here: an outer cap would discard partials
    already collected (blanket wipeout); the inner deadline is the bound
    (total ≤ _DISPLAY_TOTAL_TIMEOUT + scheduling overhead).
    """
    now = time.monotonic()
    out: dict[str, float] = {}
    meta: dict[str, DisplayQuote] = {}
    failures: dict[str, str] = {}
    todo: list[str] = []
    for a in assets:
        hit = _display_cache.get(a)
        if hit is not None and now - hit[0] < _DISPLAY_TTL:
            out[a], meta[a] = hit[1], hit[2]
        else:
            todo.append(a)
    if not todo:
        return out, meta, failures
    if price_fetch_mode() == "closed":
        for asset in todo:
            hit = _display_cache.get(asset)
            if hit is None:
                failures[asset] = "market closed — no cached quote"
                continue
            cached = hit[2]
            out[asset] = cached.price
            meta[asset] = DisplayQuote(
                price=cached.price,
                source=cached.source,
                age_seconds=cached.age_seconds,
                market_state="closed",
                stale=True,
            )
        return out, meta, failures

    fx = [a for a in todo if str(a or "").upper() != "XAUUSD"]
    gold = [a for a in todo if str(a or "").upper() == "XAUUSD"]
    b_out, b_meta, b_fail = await _fetch_display_uncached(fx, gold)
    out.update(b_out)
    meta.update(b_meta)
    failures.update(b_fail)
    now = time.monotonic()
    for a in todo:
        if a in out and a in meta:
            _display_cache[a] = (now, out[a], meta[a])
    return out, meta, failures


# Last price before the market closed — quote_api_logs keeps every successful
# print for 7 days, so it survives a process restart (the in-process caches
# above do not). Display-only fallback: never feeds an order/quote decision.
_LAST_CLOSE_CACHE_TTL = 300.0
_last_close_cache: dict[str, tuple[float, float]] = {}


def fetch_last_close_prices(db, assets: list[str],
                            ttl: float = _LAST_CLOSE_CACHE_TTL) -> dict[str, float]:
    """Newest logged successful price per asset (closed-market display mark).

    Closed markets serve in-process caches only; after a restart those are
    empty and a monitor mark would fall back to entry (flat PnL). The newest
    success row in quote_api_logs is the last real print before the close.
    Returns only finite positive prices, newest per asset. Never raises — a
    broken DB just yields no fallback prices.
    """
    now = time.monotonic()
    wanted = sorted({str(a or "").upper() for a in assets if a})
    out: dict[str, float] = {}
    missing: list[str] = []
    for asset in wanted:
        hit = _last_close_cache.get(asset)
        if hit is not None and now - hit[0] < ttl:
            out[asset] = hit[1]
        else:
            missing.append(asset)
    if not missing:
        return out
    try:
        rows = db.select(quote_log.TABLE, filters={"status": "success"},
                         order="created_at", desc=True, limit=500) or []
    except Exception as exc:
        log.warning("last-close prices unavailable: %s", exc)
        return out
    newest: dict[str, tuple[str, float]] = {}
    for row in rows:
        asset = str(row.get("asset") or "").upper()
        if asset not in missing:
            continue
        try:
            price = float(row.get("price") or 0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(price) or price <= 0:
            continue
        stamp = str(row.get("created_at") or "")
        if asset not in newest or stamp > newest[asset][0]:
            newest[asset] = (stamp, price)
    for asset, (_, price) in newest.items():
        out[asset] = price
        _last_close_cache[asset] = (now, price)
    return out


async def fetch_daily_reference_prices(assets: list[str]) -> dict[str, float]:
    """Daily reference (Friday-close) prices from Frankfurter for closed markets.

    Intraday spot is blocked while the market is closed, but Frankfurter
    publishes one ECB close per business day and is free, so a daily reference
    price for any supported FX cross is always available — including on
    weekends. Used as a DISPLAY-ONLY fallback for conv legs (and trade assets
    the intraday log missed) so unrealized PnL stays convertible instead of
    collapsing to "no PnL" or, worse, being priced by a mis-scaled log row.

    Returns only finite positive prices. Never raises. Network failures
    simply leave the asset absent (caller fails closed).
    """
    out: dict[str, float] = {}
    wanted = sorted({str(a or "").upper() for a in assets if a})
    if not wanted:
        return out
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
            async def _one(asset: str) -> tuple[str, float | None]:
                if len(asset) != 6 or not asset.isalpha():
                    return asset, None
                base, quote = asset[:3], asset[3:]
                try:
                    resp = await client.get(
                        f"{FRANKFURTER_URL}/latest",
                        params={"from": base, "to": quote})
                    resp.raise_for_status()
                    rate = (resp.json().get("rates") or {}).get(quote)
                    if rate is None:
                        return asset, None
                    pv = float(rate)
                    if not math.isfinite(pv) or pv <= 0:
                        return asset, None
                    return asset, pv
                except (httpx.HTTPError, ValueError, KeyError, TypeError):
                    return asset, None

            results = await asyncio.gather(*(_one(a) for a in wanted))
            for asset, price in results:
                if price is not None:
                    out[asset] = price
    except Exception as exc:
        log.warning("daily reference prices unavailable: %s", exc)
    return out


async def _fetch_display_uncached(
        fx: list[str], gold: list[str],
) -> tuple[dict[str, float], dict[str, DisplayQuote], dict[str, str]]:
    """One Biquote batch + per-asset legs fanned out under a single deadline.

    deadline = monotonic + _DISPLAY_TOTAL_TIMEOUT is computed ONCE here and
    shared by both stages, so the stages can never stack (Biquote batch +
    fan-out ≤ _DISPLAY_TOTAL_TIMEOUT + scheduling overhead): the Biquote
    batch waits at most the remaining budget (floored at 0.1s; on expiry it
    is treated as a batch failure → per-asset Yahoo fallback, exactly like
    a 500 today), and the per-asset fan-out's asyncio.wait uses whatever
    budget is left — unfinished legs become per-asset timeout failure rows.
    Mirrors the fetch_spot_prices pattern otherwise: a per-asset cap keeps
    one hung leg a failure row. Callers get cache hits + partials, never a
    hang and never a wipeout of already-collected partials.
    """
    out: dict[str, float] = {}
    meta: dict[str, DisplayQuote] = {}
    failures: dict[str, str] = {}
    deadline = time.monotonic() + _DISPLAY_TOTAL_TIMEOUT

    async def _fx_one(a: str, tick: biquote.BiquoteTick | None,
                      client: httpx.AsyncClient,
                      ) -> tuple[float | None, DisplayQuote | None, str]:
        try:
            return await asyncio.wait_for(
                _display_one_fx(a, tick, client),
                timeout=_DISPLAY_PER_ASSET_TIMEOUT)
        except asyncio.TimeoutError:
            return None, None, f"{a}: display timeout"

    async def _gold_one(a: str, client: httpx.AsyncClient,
                        ) -> tuple[float | None, DisplayQuote | None, str]:
        try:
            return await asyncio.wait_for(
                _display_gold_one(a, client),
                timeout=_DISPLAY_PER_ASSET_TIMEOUT)
        except asyncio.TimeoutError:
            return None, None, f"{a}: display timeout"

    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            ticks: dict[str, biquote.BiquoteTick] = {}
            if fx:
                try:
                    batch_budget = deadline - time.monotonic()
                    ticks = await asyncio.wait_for(
                        biquote.fetch_latest(fx, client=client),
                        timeout=max(
                            min(_DISPLAY_PER_ASSET_TIMEOUT,
                                batch_budget), 0.1))
                except (asyncio.TimeoutError, Exception) as exc:
                    log.warning("display biquote batch failed (%s) — "
                                "per-asset yahoo fallback", exc)
                    ticks = {}
            tasks: dict[asyncio.Task, str] = {}
            for a in fx:
                tick = ticks.get(a) or ticks.get(str(a).upper())
                tasks[asyncio.create_task(_fx_one(a, tick, client))] = a
            for a in gold:
                tasks[asyncio.create_task(_gold_one(a, client))] = a
            if not tasks:
                return out, meta, failures
            fanout_budget = deadline - time.monotonic()
            done, pending = await asyncio.wait(
                tasks.keys(), timeout=max(fanout_budget, 0.0))
            for t in done:
                a = tasks[t]
                try:
                    price, dq, err = t.result()
                except Exception as exc:  # defensive — record, don't crash
                    price, dq, err = None, None, f"{a}: display error ({exc})"
                if price is not None and dq is not None:
                    out[a], meta[a] = price, dq
                    if err:
                        failures[a] = err
                else:
                    failures[a] = err or f"{a}: no display price"
            if pending:
                log.warning("display batch timed out after %.0fs "
                            "(%d/%d assets done) — returning cache hits + "
                            "partials", _DISPLAY_TOTAL_TIMEOUT,
                            len(done), len(tasks))
                for t in pending:
                    t.cancel()
                # Mark unfinished assets as timeout failures so callers
                # see them in `failures` instead of silently dropping.
                for t, a in tasks.items():
                    if a not in out and a not in failures:
                        failures[a] = f"{a}: display batch timeout"
    except Exception as exc:
        for a in list(fx) + list(gold):
            if a not in out and a not in failures:
                failures[a] = f"{a}: display batch failed ({exc})"
    return out, meta, failures


_QUOTE_TTL = 60.0  # seconds — protects Twelve Data's 800 credits/day
# from 10s dashboard polling (8,640 req/day → 1,440/day cached).
# (2026-09-04: tried 30 min to cut Frankfurter calls — user prefers fresh
# snapshots every minute, reverted.)
_quote_cache: dict[str, tuple[float, dict]] = {}


async def fetch_all_snapshots(assets: list[str], concurrency: int = 5,
                              ttl: float | None = None) -> dict[str, dict]:
    """Fetch snapshots for all assets concurrently (in-memory cached).

    Cache TTL defaults to 60s: FX comes from Frankfurter (free) and gold
    from Twelve Data (800 credits/day on the free tier) — uncached polling
    every 10s from a single monitor page would burn the daily quota in ~2h.
    Returns {asset: snapshot_dict} for successes; failures are logged and
    simply missing from the result (caller can decide fallback).
    """
    now = time.monotonic()
    effective_ttl = _QUOTE_TTL if ttl is None else ttl
    out: dict[str, dict] = {}
    missing: list[str] = []
    for a in assets:
        hit = _quote_cache.get(a)
        if hit is not None and now - hit[0] < effective_ttl:
            out[a] = hit[1]
        else:
            missing.append(a)
    if not missing:
        return out
    if price_fetch_mode() == "closed":
        for asset in missing:
            hit = _quote_cache.get(asset)
            if hit is not None:
                out[asset] = hit[1]
        return out

    sem = asyncio.Semaphore(concurrency)

    async def _one(asset: str, client: httpx.AsyncClient,
                   ) -> tuple[str, dict | None]:
        # Per-asset cap: a hung feed resolves to a miss, never blocks the
        # batch (and therefore never the guard's 1-min cycle).
        async with sem:
            try:
                snap = await asyncio.wait_for(
                    fetch_snapshot(asset, client),
                    timeout=_SNAP_PER_ASSET_TIMEOUT)
                return asset, snap
            except asyncio.TimeoutError:
                log.warning("snapshot %s timed out after %.0fs",
                            asset, _SNAP_PER_ASSET_TIMEOUT)
                return asset, None
            except QuotesUnavailable as exc:
                log.warning("Live quote unavailable for %s: %s", asset, exc)
                return asset, None
            except Exception:  # unexpected — don't kill the scan
                log.exception("Unexpected quote error for %s", asset)
                return asset, None

    # ONE shared client for the whole batch (was: one AsyncClient per
    # asset). Total budget caps the batch so scheduler cycles return
    # cache hits + partials instead of hanging on a dead feed.
    pairs: list[tuple[str, dict | None]] = []
    try:
        async with httpx.AsyncClient() as client:
            tasks = {asyncio.create_task(_one(a, client)): a
                     for a in missing}
            done, pending = await asyncio.wait(
                tasks.keys(), timeout=_SNAP_TOTAL_TIMEOUT)
            for t in done:
                try:
                    pairs.append(t.result())
                except Exception:  # defensive — skip, don't crash the batch
                    log.exception("snapshot task failed for %s", tasks[t])
            if pending:
                log.warning("snapshot batch timed out after %.0fs "
                            "(%d/%d assets done) — returning cache hits + "
                            "partials", _SNAP_TOTAL_TIMEOUT,
                            len(done), len(missing))
                for t in pending:
                    t.cancel()
    except Exception as exc:
        log.warning("snapshot batch failed (%s) — returning cache hits", exc)
    fetched = {a: s for a, s in pairs if s is not None}
    now = time.monotonic()
    for a, s in fetched.items():
        _quote_cache[a] = (now, s)
    out.update(fetched)
    return out
