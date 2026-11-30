from datetime import datetime, timezone

import pytest

from app.services.signal_queue import (
    effective_score,
    rank_pending_signals,
    raw_quality,
    score_breakdown,
    select_next_signal,
)


def test_raw_quality_prefers_finite_opportunity_score():
    assert raw_quality({"opportunity_score": 82.5, "confidence": 60}) == 82.5


def test_raw_quality_falls_back_to_confidence_and_rejects_invalid_values():
    assert raw_quality({"opportunity_score": float("nan"), "confidence": 77}) == 77
    assert raw_quality({"opportunity_score": True, "confidence": 55}) == 55
    assert raw_quality({}) == 0


def test_effective_score_decays_linearly_and_reaches_zero():
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    signal = {"opportunity_score": 90, "created_at": "2026-11-30T11:45:00Z"}
    assert effective_score(signal, now, 30) == 45
    signal["created_at"] = "2026-11-30T11:30:00Z"
    assert effective_score(signal, now, 30) == 0


def test_invalid_ttl_raises_and_invalid_timestamp_is_excluded():
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="signal_ttl_min"):
        effective_score({"created_at": "2026-11-30T11:45:00Z"}, now, 0)
    assert effective_score({"created_at": "bad"}, now, 30) is None


def test_score_breakdown_exposes_reproducible_inputs():
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    signal = {"id": "s1", "opportunity_score": 90, "confidence": 60,
              "created_at": "2026-11-30T11:45:00Z"}
    row = score_breakdown(signal, now, 30)
    assert row["policy_version"] == 1
    assert row["raw_score"] == 90
    assert row["raw_score_source"] == "opportunity_score"
    assert row["age_minutes"] == 15
    assert row["ttl_minutes"] == 30
    assert row["remaining_factor"] == 0.5
    assert row["effective_score"] == 45
    assert row["minimum_effective_score"] == 10
    assert row["evaluated_at"] == "2026-11-30T12:00:00Z"


def test_newer_preempts_at_exactly_ten_effective_points():
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    old = {"id": "a", "asset": "EURUSD", "opportunity_score": 70,
           "created_at": "2026-11-30T11:50:00Z", "approval": "pending"}
    new = {"id": "b", "asset": "GBPUSD", "opportunity_score": 68,
           "created_at": "2026-11-30T11:55:00Z", "approval": "pending"}
    chosen, reason = select_next_signal(
        rank_pending_signals([new, old], now=now, ttl_min=30))
    assert chosen["signal"]["id"] == "b"
    assert reason == "preempted"


def test_older_incumbent_wins_below_margin_and_open_assets_are_excluded():
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    old = {"id": "a", "asset": "EURUSD", "opportunity_score": 70,
           "created_at": "2026-11-30T11:50:00Z", "approval": "pending"}
    new = {"id": "b", "asset": "GBPUSD", "opportunity_score": 67,
           "created_at": "2026-11-30T11:55:00Z", "approval": "pending"}
    chosen, reason = select_next_signal(
        rank_pending_signals([new, old], now=now, ttl_min=30))
    assert chosen["signal"]["id"] == "a"
    assert reason == "incumbent"
    assert rank_pending_signals(
        [old], now=now, ttl_min=30, open_assets={"EURUSD"}) == []


def test_effective_score_is_monotonic_bounded_and_deterministic():
    created = "2026-11-30T11:30:00Z"
    signal = {"opportunity_score": 90, "created_at": created}
    scores = [
        effective_score(signal, datetime(2026, 11, 30, 11, minute, tzinfo=timezone.utc), 30)
        for minute in (30, 35, 40, 45, 50)
    ]
    assert scores == pytest.approx([90, 75, 60, 45, 30])
    assert all(0 <= score <= 90 for score in scores)
    assert scores == sorted(scores, reverse=True)


def test_rank_excludes_non_pending_and_below_floor_rows():
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    rows = [
        {"id": "a", "asset": "EURUSD", "opportunity_score": 50,
         "created_at": "2026-11-30T11:55:00Z", "approval": "pending"},
        {"id": "b", "asset": "GBPUSD", "opportunity_score": 90,
         "created_at": "2026-11-30T11:55:00Z", "approval": "approved"},
        {"id": "c", "asset": "USDJPY", "opportunity_score": 11,
         "created_at": "2026-11-30T11:00:00Z", "approval": "pending"},
    ]
    ranked = rank_pending_signals(rows, now=now, ttl_min=30)
    assert [row["signal"]["id"] for row in ranked] == ["a"]


def test_decayed_incumbent_can_be_overtaken_by_lower_raw_score():
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    old = {"id": "a", "asset": "EURUSD", "opportunity_score": 90,
           "created_at": "2026-11-30T11:35:00Z", "approval": "pending"}
    new = {"id": "b", "asset": "GBPUSD", "opportunity_score": 70,
           "created_at": "2026-11-30T11:55:00Z", "approval": "pending"}
    chosen, reason = select_next_signal(
        rank_pending_signals([old, new], now=now, ttl_min=30))
    assert chosen["signal"]["id"] == "b"
    assert reason == "preempted"


def test_rank_final_tie_uses_lower_id_and_ignores_input_order():
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    rows = [
        {"id": "b", "asset": "GBPUSD", "opportunity_score": 80,
         "created_at": "2026-11-30T11:55:00Z", "approval": "pending"},
        {"id": "a", "asset": "EURUSD", "opportunity_score": 80,
         "created_at": "2026-11-30T11:55:00Z", "approval": "pending"},
    ]
    first = rank_pending_signals(rows, now=now, ttl_min=30)
    second = rank_pending_signals(list(reversed(rows)), now=now, ttl_min=30)
    assert [row["signal"]["id"] for row in first] == ["a", "b"]
    assert [row["signal"]["id"] for row in second] == ["a", "b"]


def test_highest_clear_alternative_wins():
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    rows = [
        {"id": "old", "asset": "EURUSD", "opportunity_score": 60,
         "created_at": "2026-11-30T11:40:00Z", "approval": "pending"},
        {"id": "mid", "asset": "GBPUSD", "opportunity_score": 75,
         "created_at": "2026-11-30T11:50:00Z", "approval": "pending"},
        {"id": "best", "asset": "USDJPY", "opportunity_score": 90,
         "created_at": "2026-11-30T11:55:00Z", "approval": "pending"},
    ]
    chosen, reason = select_next_signal(
        rank_pending_signals(rows, now=now, ttl_min=30))
    assert chosen["signal"]["id"] == "best"
    assert reason == "preempted"
