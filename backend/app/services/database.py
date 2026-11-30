"""Lightweight data-access service over Supabase (service-role on the backend).

All methods are defensive: if Supabase credentials are missing (local dev without
a project), calls degrade gracefully instead of crashing workers/API.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional

from app.core.config import get_settings

log = logging.getLogger(__name__)

# ONE shared keep-alive httpx client for every Database instance in this
# process. Prod 2026-11-03: simple log endpoints took 8-9s for ~12 tiny DB
# roundtrips while the DB answers in ~0.15s — every query paid a fresh TLS
# handshake because supabase-py got no shared client. Connection reuse only
# happens when requests flow through the same client object, so this lives
# at module level (per-process pool; threads share it — httpx pools are
# thread-safe). Timeout mirrors supabase-py's own postgrest default (120s)
# so slow queries behave exactly as before; only the handshake is saved.
_POOL_LIMITS_TIMEOUT_S = 120.0
_shared_httpx: Any = None


def _pooled_options() -> Optional[Any]:
    """ClientOptions carrying the shared keep-alive client, else None.

    None = fail-soft to a plain create_client() (ancient supabase-py without
    httpx_client support, missing httpx, whatever). Pooling is an
    optimization — never a reason to lose the DB.
    """
    global _shared_httpx
    try:
        import httpx
        from supabase import ClientOptions
        if _shared_httpx is None:
            _shared_httpx = httpx.Client(
                limits=httpx.Limits(max_connections=20,
                                    max_keepalive_connections=10),
                timeout=httpx.Timeout(_POOL_LIMITS_TIMEOUT_S),
            )
        return ClientOptions(httpx_client=_shared_httpx)
    except Exception:
        return None


class Database:
    def __init__(self) -> None:
        s = get_settings()
        self._client = None
        self.init_error: Optional[str] = None
        if not s.supabase_url and not s.effective_service_key:
            self.init_error = "env missing: SUPABASE_URL and SUPABASE_SECRET_KEY are both unset"
        elif not s.supabase_url:
            self.init_error = "env missing: SUPABASE_URL is unset"
        elif not s.effective_service_key:
            self.init_error = "env missing: SUPABASE_SECRET_KEY (or legacy SUPABASE_SERVICE_KEY) is unset"
        else:
            try:
                from supabase import create_client
                options = _pooled_options()
                if options is None:
                    self._client = create_client(s.supabase_url,
                                                 s.effective_service_key)
                else:
                    self._client = create_client(s.supabase_url,
                                                 s.effective_service_key,
                                                 options=options)
            except Exception as exc:  # pragma: no cover
                self.init_error = f"create_client failed: {exc}"
                log.warning("Supabase init failed (%s) — running without DB", exc)

    @property
    def available(self) -> bool:
        return self._client is not None

    # ------------------------------------------------------------------
    def insert(self, table: str,
               row: dict[str, Any] | list[dict[str, Any]]) -> Optional[Any]:
        """Insert one row (dict) or a batch (list of dicts). Never raises.

        A list is POSTed as a single JSON array — one PostgREST request per
        batch, written in one transaction — and the response data list is
        returned as-is. Single-dict behavior is unchanged (first row or
        None). Any failure (single or batch) is logged and yields None so
        callers fail closed.
        """
        if not self._client:
            log.debug("DB unavailable — skip insert into %s", table)
            return None
        try:
            resp = self._client.table(table).insert(row).execute()
            data = resp.data or []
            if isinstance(row, list):
                return data if data else None
            return data[0] if data else None
        except Exception as exc:
            log.error("insert %s failed: %s", table, exc)
            return None

    def insert_raw(self, table: str,
                   row: dict[str, Any]) -> tuple[Optional[dict], Optional[str]]:
        """Insert that returns the RAW error string instead of swallowing it.

        Used by the /api/system/db-check probe to surface RLS/policy/schema
        errors that `insert` normally reduces to a log line.
        """
        if not self._client:
            return None, "client unavailable"
        try:
            resp = self._client.table(table).insert(row).execute()
            return (resp.data[0] if resp.data else None), None
        except Exception as exc:
            return None, str(exc)

    def select(self, table: str, filters: Optional[dict] = None,
               order: str = "created_at", desc: bool = True, limit: int = 50,
               offset: int = 0, columns: str = "*",
               after: Optional[dict[str, Any]] = None) -> list[dict]:
        if not self._client:
            return []
        try:
            q = self._client.table(table).select(columns)
            for col, val in (filters or {}).items():
                q = q.eq(col, val)
            # Gap-safe keyset filter (e.g. {"seq": last_seen}) — strict
            # greater-than, applied before ordering/paging. Independent of
            # `offset` so callers can page by value instead of position.
            for col, val in (after or {}).items():
                q = q.gt(col, val)
            q = q.order(order, desc=desc).limit(limit).offset(offset)
            return list(q.execute().data or [])
        except Exception as exc:
            log.error("select %s failed: %s", table, exc)
            return []

    def count(self, table: str, filters: Optional[dict] = None,
              created_after: Optional[str] = None,
              like: Optional[dict[str, str]] = None,
              not_like: Optional[dict[str, str]] = None) -> Optional[int]:
        """Exact row count WITHOUT fetching rows (PostgREST count=exact).

        WHY: summary cards used to `select_paged` up to 20000 full rows into
        memory on every Logs page open — slow on Render free and silently
        capped once quote_api_logs (thousands of rows/day, 7-day TTL)
        grows past max_rows. Counting needs one tiny `limit=1` request per
        bucket and is exact at any table size.

        `like`/`not_like` values use PostgREST wildcards (`*heuristic*` =
        substring match). Returns None (never raises) when the client is
        down or the count header is missing — callers fall back to the
        legacy scan or zeros.
        """
        if not self._client:
            return None
        try:
            q = self._client.table(table).select("id", count="exact")
            for col, val in (filters or {}).items():
                q = q.eq(col, val)
            if created_after:
                q = q.gte("created_at", created_after)
            for col, pat in (like or {}).items():
                q = q.like(col, pat)
            for col, pat in (not_like or {}).items():
                q = q.not_.like(col, pat)
            resp = q.limit(1).execute()
            return resp.count
        except Exception as exc:
            log.warning("count %s failed: %s", table, exc)
            return None

    def select_ex(self, table: str, filters: Optional[dict] = None,
                  order: str = "created_at", desc: bool = True, limit: int = 50,
                  offset: int = 0) -> list[dict]:
        """Like select() but errors PROPAGATE to the caller.

        Safety gates must distinguish 'no rows' from 'read failed': select()
        swallows errors into [], which once made the auto-trader's
        duplicate-position gate blind (prod 2026-09-06 21:25 UTC — a transient
        read failure let duplicate AUDUSD/XAUUSD orders fire on top of open
        ones). Fail-closed callers use this and abort the action when the
        read breaks.
        """
        if not self._client:
            raise RuntimeError(
                f"db unavailable: {self.init_error or 'client missing'}")
        q = self._client.table(table).select("*")
        for col, val in (filters or {}).items():
            q = q.eq(col, val)
        q = q.order(order, desc=desc).limit(limit).offset(offset)
        return list(q.execute().data or [])

    def select_paged(self, table: str, filters: Optional[dict] = None,
                     order: str = "created_at", desc: bool = True,
                     page_size: int = 1000,
                     max_rows: int = 20000) -> list[dict]:
        """Read ALL matching rows by paging through them (offset pagination).

        WHY: PostgREST caps a single request at 1000 rows, so a plain
        select(limit=1000) silently truncates — summary cards then undercount
        once a table grows past 1000 rows. This walks pages of `page_size`
        until a short page arrives (or max_rows safety cap is hit).

        FakeDatabase in tests ignores offset and returns everything at once,
        which still terminates correctly (first page shorter than page_size).
        """
        out: list[dict] = []
        offset = 0
        while offset < max_rows:
            page = self.select(table, filters=filters, order=order,
                               desc=desc, limit=page_size, offset=offset)
            if not page:
                break
            out.extend(page)
            if len(page) < page_size:
                break
            offset += page_size
        return out

    def update(self, table: str, row_id: str, changes: dict[str, Any]) -> bool:
        if not self._client:
            return False
        try:
            self._client.table(table).update(changes).eq("id", row_id).execute()
            return True
        except Exception as exc:
            log.error("update %s/%s failed: %s", table, row_id, exc)
            return False

    def update_if(self, table: str, row_id: str, changes: dict[str, Any],
                  expected: dict[str, Any]) -> bool:
        """Atomically update a row only while every expected value still matches.

        Returns True only when the database confirms an affected row. Queue
        lifecycle transitions use this so a concurrent approve/reject cannot be
        overwritten by cleanup or followed by an auto-trader execution.
        """
        if not self._client:
            return False
        try:
            q = self._client.table(table).update(changes).eq("id", row_id)
            for column, value in expected.items():
                q = q.eq(column, value)
            resp = q.select("id").execute()
            return bool(resp.data)
        except Exception as exc:
            log.error("conditional update %s/%s failed: %s", table, row_id, exc)
            return False

    def delete(self, table: str, filters: dict[str, Any]) -> bool:
        """Delete rows matching simple equality filters (probe cleanup)."""
        if not self._client:
            return False
        try:
            q = self._client.table(table).delete()
            for col, val in filters.items():
                q = q.eq(col, val)
            q.execute()
            return True
        except Exception as exc:
            log.error("delete %s %s failed: %s", table, filters, exc)
            return False

    def delete_before(self, table: str, column: str, iso_cutoff: str) -> int:
        """Delete rows where `column` < iso_cutoff. Returns deleted count.

        Used by quote_log's 7-day auto-expiry (one PostgREST call instead of
        per-row deletes). Never raises.
        """
        if not self._client:
            return 0
        try:
            resp = (self._client.table(table)
                    .delete()
                    .lt(column, iso_cutoff)
                    .execute())
            return len(resp.data or [])
        except Exception as exc:
            log.error("delete_before %s/%s failed: %s", table, column, exc)
            return 0

    def max_ticket(self, table: str, prefix: str = "PAPER-",
                   scan: int = 200) -> int:
        """Highest numeric suffix among `<prefix>NNNNNN` tickets in `table`.

        WHY: `PaperBroker._seq` lives in memory and restarts at 0 with every
        process, so a redeploy re-issues ticket numbers a PERMANENT table
        still remembers. Prod 2026-09-14: the AUDCHF row opened 11:10 got
        `PAPER-000001` — the same ticket the AUDNZD trade had closed with at
        10:34 — so the monitor's SL/TP timeline (grouped by ticket) showed
        the old trade's close under the new position.

        Seeding the order sequence from the highest ticket the journal and
        the log still hold makes a number reusable only once NOTHING
        remembers it (at which point there is no history left to mix up).

        Never raises: 0 when the table is empty/unavailable or the `like`
        filter is unsupported.
        """
        if not self._client:
            return 0
        try:
            resp = (self._client.table(table)
                    .select("ticket")
                    .like("ticket", f"{prefix}*")
                    .order("ticket", desc=True)
                    .limit(max(1, int(scan)))
                    .execute())
        except Exception as exc:
            log.warning("max_ticket %s failed: %s", table, exc)
            return 0
        pat = re.compile(rf"^{re.escape(prefix)}(\d+)")
        best = 0
        for row in resp.data or []:
            m = pat.match(str((row or {}).get("ticket") or ""))
            if m:
                try:
                    best = max(best, int(m.group(1)))
                except ValueError:          # pragma: no cover
                    continue
        return best


def queue_notification(db: Database, user_id: str, ntype: str, message: str,
                       channel: str = "line", status: str = "pending") -> None:
    """Persist a notification row (worker #4 picks up pending rows).

    Disabled categories are skipped upstream in NotificationService.notify —
    so rows here always represent deliverable messages.

    GOTCHA (prod 2026-09-07): notifications.user_id is a uuid FK but the app
    runs on the pseudo-user "demo" — the uuid cast error killed EVERY queued
    row silently (Database.insert swallows), so non-critical alerts
    (trade_opened / trade_closed / daily_digest) never reached LINE. Retry
    once with user_id stripped: the column is nullable and dispatch treats
    NULL as broadcast-to-all-enabled-targets.
    """
    row = {
        "user_id": user_id or None, "channel": channel, "type": ntype,
        "message": message, "status": status,
        # Explicit stamp — the risk_warning cooldown and the daily-digest
        # dedup read created_at back; don't depend on the DB default (fakes
        # in tests never fill it).
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if db.insert("notifications", row) is not None:
        return
    row["user_id"] = None  # uuid cast retry — see GOTCHA above
    db.insert("notifications", row)
