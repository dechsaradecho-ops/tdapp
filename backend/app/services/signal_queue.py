"""Deterministic scoring and selection for pending trading signals."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

POLICY_VERSION = 1
PREEMPTION_MARGIN = 10.0
MIN_EFFECTIVE_SCORE = 10.0


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def raw_quality(signal: dict) -> float:
    score = _finite_number(signal.get("opportunity_score"))
    if score is None:
        score = _finite_number(signal.get("confidence"))
    return score if score is not None else 0.0


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def effective_score(signal: dict, now: datetime, ttl_min: float) -> float | None:
    ttl = _finite_number(ttl_min)
    if ttl is None or ttl <= 0:
        raise ValueError("signal_ttl_min must be a finite number > 0")
    created = _parse_utc(signal.get("created_at"))
    if created is None:
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    age_min = max(0.0, (now.astimezone(timezone.utc) - created).total_seconds() / 60.0)
    remaining = max(0.0, 1.0 - age_min / ttl)
    return raw_quality(signal) * remaining


def score_breakdown(signal: dict, now: datetime, ttl_min: float) -> dict | None:
    score = effective_score(signal, now, ttl_min)
    if score is None:
        return None
    ttl = float(ttl_min)
    created = _parse_utc(signal["created_at"])
    evaluated = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    evaluated = evaluated.astimezone(timezone.utc)
    age_min = max(0.0, (evaluated - created).total_seconds() / 60.0)
    remaining = max(0.0, 1.0 - age_min / ttl)
    source = ("opportunity_score"
              if _finite_number(signal.get("opportunity_score")) is not None
              else ("confidence"
                    if _finite_number(signal.get("confidence")) is not None
                    else "none"))
    return {
        "policy_version": POLICY_VERSION,
        "signal_id": signal.get("id"),
        "raw_score": raw_quality(signal),
        "raw_score_source": source,
        "created_at": created.isoformat().replace("+00:00", "Z"),
        "evaluated_at": evaluated.isoformat().replace("+00:00", "Z"),
        "age_minutes": age_min,
        "ttl_minutes": ttl,
        "remaining_factor": remaining,
        "effective_score": score,
        "minimum_effective_score": MIN_EFFECTIVE_SCORE,
    }


def rank_pending_signals(
    signals: list[dict],
    *,
    now: datetime,
    ttl_min: float,
    open_assets: set[str] | None = None,
) -> list[dict]:
    open_set = {str(asset).upper() for asset in (open_assets or set())}
    candidates: list[dict] = []
    for signal in signals:
        if str(signal.get("approval") or "pending") != "pending":
            continue
        asset = str(signal.get("asset") or "").upper()
        if not asset or asset in open_set:
            continue
        breakdown = score_breakdown(signal, now, ttl_min)
        if breakdown is None or breakdown["effective_score"] < MIN_EFFECTIVE_SCORE:
            continue
        candidates.append({
            "signal": signal,
            "score": breakdown,
            "asset": asset,
            "effective_score": breakdown["effective_score"],
            "confidence": _finite_number(signal.get("confidence")) or 0.0,
            "created_at": breakdown["created_at"],
        })

    if not candidates:
        return []
    incumbent = min(
        candidates,
        key=lambda row: (_parse_utc(row["created_at"]), str(row["signal"].get("id") or "")),
    )
    incumbent_score = incumbent["effective_score"]
    for row in candidates:
        row["is_incumbent"] = row is incumbent
        row["incumbent_id"] = incumbent["signal"].get("id")
        row["incumbent_effective_score"] = incumbent_score
        row["margin"] = row["effective_score"] - incumbent_score

    return sorted(
        candidates,
        key=lambda row: (
            -row["effective_score"],
            -row["confidence"],
            -_parse_utc(row["created_at"]).timestamp(),
            str(row["signal"].get("id") or ""),
        ),
    )


def select_next_signal(
    candidates: list[dict],
    *,
    margin: float = PREEMPTION_MARGIN,
) -> tuple[dict | None, str]:
    threshold = _finite_number(margin)
    if threshold is None or threshold < 0:
        raise ValueError("margin must be a finite number >= 0")
    if not candidates:
        return None, "empty"
    incumbent = min(
        candidates,
        key=lambda row: (_parse_utc(row["created_at"]), str(row["signal"].get("id") or "")),
    )
    alternatives = [
        row for row in candidates
        if row is not incumbent
        and row["effective_score"] >= incumbent["effective_score"] + threshold
    ]
    if alternatives:
        chosen = sorted(
            alternatives,
            key=lambda row: (
                -row["effective_score"],
                -row["confidence"],
                -_parse_utc(row["created_at"]).timestamp(),
                str(row["signal"].get("id") or ""),
            ),
        )[0]
        return chosen, "preempted"
    return incumbent, "incumbent"
