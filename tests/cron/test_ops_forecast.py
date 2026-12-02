"""Ops load forecasting seed (HR C03 ADAPT) — n-gate honesty + cache pattern."""

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from cron import ops_forecast


def _rows_for_days(days: int, *, per_day: int = 5, fail_last_week: bool = False):
    """Synthetic durable-telemetry rows spread over ``days`` distinct days."""
    rows = []
    base = 1_796_000_000  # fixed epoch day offset; day labels derived below
    for i in range(days):
        day = time.strftime("%Y-%m-%d", time.gmtime(base + i * 86400))
        for t in range(per_day):
            outcome = "completed"
            if fail_last_week and i >= days - 3 and t == 0:
                outcome = "failed"
            rows.append({"day": day, "deleg_id": f"deleg_{i:06d}",
                         "task_index": t, "model": "test/model",
                         "outcome": outcome,
                         "failure_type": "timeout" if outcome == "failed" else None})
    return rows


def test_insufficient_data_no_numbers(tmp_path):
    rows = _rows_for_days(3)
    f = ops_forecast.build_forecast(rows)
    assert f["status"] == "insufficient_data"
    assert f["n_days"] == 3 and f["min_days"] == ops_forecast.MIN_DAYS
    assert "next_day_dispatches" not in f
    assert f["spend"]["status"] == "insufficient_data"


def test_ok_forecast_sanity(tmp_path):
    rows = _rows_for_days(14, per_day=5)
    f = ops_forecast.build_forecast(rows)
    assert f["status"] == "ok" and f["window_days"] == ops_forecast.WINDOW_DAYS
    point = f["next_day_dispatches"]["point"]
    assert point == 5.0 and f["next_day_dispatches"]["method"] == "trailing-7-mean"
    assert f["next_day_dispatches"]["trend"] == "flat"
    assert f["completion_rate"] == 1.0
    assert f["failure_families"] == {}
    assert f["spend"]["status"] == "insufficient_data"


def test_rising_trend_detected():
    rows = _rows_for_days(14, per_day=4) + _rows_for_days(0)  # baseline window flat
    rows = _rows_for_days(7, per_day=4)
    rows += _rows_for_days(7, per_day=8)  # last week double dispatches
    # rebuild with distinct day labels: shift second week forward
    extra = []
    base = 1_796_000_000 + 7 * 86400
    for i in range(7):
        day = time.strftime("%Y-%m-%d", time.gmtime(base + i * 86400))
        for t in range(8):
            extra.append({"day": day, "deleg_id": f"deleg_x{i}{t}",
                          "task_index": t, "model": "m", "outcome": "completed",
                          "failure_type": None})
    f = ops_forecast.build_forecast(_rows_for_days(7, per_day=4) + extra)
    assert f["next_day_dispatches"]["trend"] == "rising"
    assert f["next_day_dispatches"]["point"] == 8.0
    assert f["next_day_dispatches"]["prev7_mean"] == 4.0


def test_failure_families_counted():
    rows = _rows_for_days(10, per_day=4, fail_last_week=True)
    f = ops_forecast.build_forecast(rows)
    assert f["failure_families"] == {"timeout": 3}
    assert 0 < f["completion_rate"] < 1


def test_refresh_atomic_and_ttl(tmp_path):
    cache = tmp_path / "state" / "ops_forecast.json"
    ops_forecast.refresh(cache, _rows_for_days(10))
    assert cache.is_file() and not cache.with_suffix(".json.tmp").exists()
    now = time.time()
    read = ops_forecast.read_cache(cache, now_ts=now)
    assert read["fresh"] is True and read["stale"] is False
    assert read["forecast"]["status"] == "ok"

    # within TTL -> fresh; past stale_drop -> stale with reason, never "fresh"
    read_old = ops_forecast.read_cache(cache, now_ts=now + ops_forecast.TTL_S + 60)
    assert read_old["fresh"] is False and read_old["stale"] is False  # stale band
    read_drop = ops_forecast.read_cache(
        cache, now_ts=now + ops_forecast.STALE_DROP_S + 60)
    assert read_drop["stale"] is True and "stale_drop_s" in read_drop["reason"]


def test_read_cache_missing_and_unreadable(tmp_path):
    r = ops_forecast.read_cache(tmp_path / "nope.json")
    assert r == {"fresh": False, "stale": False, "reason": "no_cache_file"}
    bad = tmp_path / "bad.json"
    bad.write_text("{broken", encoding="utf-8")
    r2 = ops_forecast.read_cache(bad)
    assert r2["reason"] == "unreadable_cache"


def test_insufficient_payload_still_cached_honestly(tmp_path):
    cache = tmp_path / "c.json"
    ops_forecast.refresh(cache, _rows_for_days(2))
    data = json.loads(cache.read_text(encoding="utf-8"))
    assert data["forecast"]["status"] == "insufficient_data"
    assert "next_day_dispatches" not in data["forecast"]
