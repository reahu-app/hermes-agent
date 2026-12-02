"""Ops load forecasting seed (HR C03 ADAPT, UIC Phase 3).

Ports the trading fleet-forecast-refresh PATTERN (forecast_cache.py +
scripts/fleet_forecast_refresh.py) to Hermes ops load: forecast compute lives
OUTSIDE any decision path — a sidecar refresh writes a small disk cache
(atomic tmp+replace, TTL + stale-drop); consumers only ever READ the cache.
The forecasted surface is the durable coding-wave telemetry
(``cron.delegate_telemetry`` daily_counts: dispatches / completed / failed /
running per day, plus failure families).

Honesty (B2/claim_gate discipline): fewer than MIN_DAYS distinct days ->
``status='insufficient_data'`` and NO numeric forecast is claimed; spend
forecasting is reported ``insufficient_data`` for as long as the telemetry
carries no cost fields (model names are not costs — never invented). The
output is descriptive/advisory (PROPOSED-only by construction); nothing here
schedules waves, sizes anything, or feeds a decision path.

Usage:
    python -m cron.ops_forecast refresh --cache <path>   # sidecar write
    python -m cron.ops_forecast show    --cache <path>   # consumer read
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional

from hermes_time import now as _hermes_now

SCHEMA = "hermes.ops_forecast/1"
CACHE_NAME_DEFAULT = "ops_forecast.json"
TTL_S = 12 * 3600          # same freshness contract as the trading cache
STALE_DROP_S = 36 * 3600   # older than this -> reported stale, never shown as fresh
WINDOW_DAYS = 14
MIN_DAYS = 7               # below this: insufficient_data, no numbers
FLAT_DELTA_FRACTION = 0.1  # |delta| below 10% of prev-7 mean -> 'flat'


def _day_rows(rows: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    per_day: dict[str, dict[str, int]] = defaultdict(
        lambda: {"dispatches": 0, "completed": 0, "failed": 0, "running": 0})
    for r in rows:
        day = str(r.get("day") or "")
        if not day:
            continue
        outcome = str(r.get("outcome") or "running")
        bucket = per_day[day]
        bucket["dispatches"] += 1
        if outcome == "running":
            bucket["running"] += 1
        elif outcome == "completed":
            bucket["completed"] += 1
        elif outcome in ("failed", "stale", "exhausted"):
            bucket["failed"] += 1
    return dict(per_day)


def build_forecast(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute the load forecast from durable telemetry rows. Read-only."""
    per_day = _day_rows(rows)
    days = sorted(per_day)
    if len(days) < MIN_DAYS:
        return {"schema": SCHEMA, "status": "insufficient_data",
                "n_days": len(days), "min_days": MIN_DAYS,
                "reason": "fewer distinct telemetry days than the n-gate; "
                          "no numeric forecast is claimed",
                "spend": {"status": "insufficient_data",
                          "reason": "telemetry carries model names, not costs"},
                "generated_at": _hermes_now().isoformat()}

    window = days[-WINDOW_DAYS:]
    counts = [per_day[d]["dispatches"] for d in window]
    last7 = counts[-7:]
    prev7 = counts[-14:-7] if len(counts) >= 14 else counts[:-7]
    point = round(statistics.mean(last7), 2)
    prev_mean = round(statistics.mean(prev7), 2) if prev7 else None
    delta = round(point - prev_mean, 2) if prev_mean is not None else None
    if prev_mean is None or delta is None or prev_mean == 0:
        trend = "flat"
    elif delta > FLAT_DELTA_FRACTION * prev_mean:
        trend = "rising"
    elif delta < -FLAT_DELTA_FRACTION * prev_mean:
        trend = "falling"
    else:
        trend = "flat"

    completed = sum(per_day[d]["completed"] for d in window)
    failed = sum(per_day[d]["failed"] for d in window)
    terminal = completed + failed
    families: dict[str, int] = defaultdict(int)
    for r in rows:
        if str(r.get("outcome")) in ("failed", "stale", "exhausted"):
            families[str(r.get("failure_type") or "unknown")] += 1

    return {
        "schema": SCHEMA, "status": "ok",
        "n_days": len(days), "window_days": len(window),
        "window": {"first": window[0], "last": window[-1]},
        "next_day_dispatches": {"point": point,
                                "method": "trailing-7-mean",
                                "prev7_mean": prev_mean,
                                "delta": delta, "trend": trend},
        "completion_rate": round(completed / terminal, 4) if terminal else None,
        "daily_dispatches": {d: per_day[d]["dispatches"] for d in window},
        "failure_families": dict(sorted(families.items())),
        "spend": {"status": "insufficient_data",
                  "reason": "telemetry carries model names, not costs"},
        "generated_at": _hermes_now().isoformat(),
    }


def refresh(cache: Path, rows: list[dict[str, Any]], *,
            now_ts: Optional[float] = None) -> dict[str, Any]:
    """Sidecar write: compute + atomically persist the cache (tmp+replace)."""
    now_ts = time.time() if now_ts is None else now_ts
    forecast = build_forecast(rows)
    payload = {"schema": SCHEMA, "generated_ts": now_ts,
               "ttl_s": TTL_S, "stale_drop_s": STALE_DROP_S,
               "forecast": forecast}
    cache = Path(cache)
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                   encoding="utf-8")
    tmp.replace(cache)
    return payload


def read_cache(cache: Path, *, now_ts: Optional[float] = None) -> dict[str, Any]:
    """Consumer read: fresh per TTL, stale after STALE_DROP_S, honest otherwise."""
    now_ts = time.time() if now_ts is None else now_ts
    cache = Path(cache)
    if not cache.is_file():
        return {"fresh": False, "stale": False, "reason": "no_cache_file"}
    try:
        payload = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"fresh": False, "stale": False, "reason": "unreadable_cache"}
    age = now_ts - float(payload.get("generated_ts") or 0)
    payload["age_s"] = round(age, 1)
    payload["fresh"] = age <= float(payload.get("ttl_s") or TTL_S)
    payload["stale"] = age > float(payload.get("stale_drop_s") or STALE_DROP_S)
    if payload["stale"]:
        payload["reason"] = "older than stale_drop_s; not shown as fresh"
    return payload


def main(argv: Optional[list[str]] = None) -> int:
    from cron import delegate_telemetry

    parser = argparse.ArgumentParser(description="Ops load forecast (seed, advisory only)")
    parser.add_argument("cmd", choices=("refresh", "show"))
    parser.add_argument("--cache", required=True, help="cache file path")
    parser.add_argument("--db", help="executions.db override (delegate telemetry)")
    args = parser.parse_args(argv)
    cache = Path(args.cache)
    if args.db:
        db_path = Path(args.db)
        import cron.executions as _executions
        _executions.EXECUTIONS_FILE = db_path      # precedence: override wins
        delegate_telemetry.EXECUTIONS_FILE = db_path
    if args.cmd == "refresh":
        payload = refresh(cache, delegate_telemetry.list_rows())
        print(json.dumps({"status": payload["forecast"]["status"],
                          "cache": str(cache)}, ensure_ascii=False))
    else:
        print(json.dumps(read_cache(cache), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
