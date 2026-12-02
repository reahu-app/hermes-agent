"""Durable coding-wave telemetry from the delegation cache (HR C12 EXTEND).

Extends the slice-2 scanner's patterns (``cron.delegate_incidents``: STRICTLY READ-ONLY toward
``<hermes_home>/cache/delegation/live/deleg_*/``) from *failures* to *outcomes*: every dispatched
child task of every coding wave is mapped to one durable row in ``cron/executions.db`` (its own
table ``cron_delegate_telemetry`` — no schema change to ``cron_incidents``), so that "MEASURE
coding-wave success telemetry" stays measurable after the cache prunes old ``deleg_*`` dirs.

Aggregates (per local dispatch day): dispatches (one row per dispatched task), completed, failed
(``failed`` + ``stale`` + ``exhausted`` — a budget-starved child is never counted as success,
mirroring the scanner's exhaustion rule), still-running, and error-family counts reusing
``cron.incidents._classify_failure_type`` (the same rate_limit/timeout/auth/delivery/config/
script/agent families as the incident ledger).

Terminal classification is REUSED, not duplicated: ``delegate_incidents.scan_delegation_dir``
decides failed/stale/exhausted vs recovered(completed); this module only fills in the
``running`` remainder and the per-day/per-model dimension. Rows are keyed
``(deleg_id, task_index)`` and upserted, so re-scans are idempotent — a task that flips
``running`` → ``completed`` updates in place instead of double counting, and rows for
already-pruned delegations persist untouched (absence of cache evidence never rewrites history).

Read-only toward the cache: files are opened for reading only; nothing is ever written there.
Not wired into any cron job — wiring is the parent's hand, like slice-2 (see
``D:/tools/hermes-knowledge/uic/drafts/slice3-hermes-extend.md``).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional

# Allow ``python cron/delegate_telemetry.py`` in addition to package import.
if __package__ in (None, ""):
    _REPO_ROOT = Path(__file__).resolve().parent.parent
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))

from cron.delegate_incidents import DEFAULT_STALE_HOURS, delegation_live_dir, scan_delegation_dir

EXECUTIONS_FILE: Optional[Path] = None  # test/CLI override; resolved at call time like incidents

OUTCOME_COMPLETED = "completed"
OUTCOME_FAILED = "failed"          # covers failed + stale + exhausted in family counts
OUTCOME_RUNNING = "running"
TERMINAL_FAILURE_OUTCOMES = ("failed", "stale", "exhausted")

_DAY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS cron_delegate_telemetry (
        deleg_id      TEXT NOT NULL,
        task_index    INTEGER NOT NULL,
        day           TEXT NOT NULL,
        model         TEXT,
        outcome       TEXT NOT NULL,
        failure_type  TEXT,
        first_seen_at TEXT NOT NULL,
        last_seen_at  TEXT NOT NULL,
        PRIMARY KEY (deleg_id, task_index)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cron_delegate_telemetry_day ON cron_delegate_telemetry (day)",
)


def _db_path() -> Path:
    """Same precedence as ``cron.incidents._db_path``: the ``cron.executions`` override wins,
    then this module's own override, then the profile's ``cron/executions.db``."""
    from cron import executions as _executions

    override = getattr(_executions, "EXECUTIONS_FILE", None)
    if override:
        return Path(override)
    if EXECUTIONS_FILE:
        return Path(EXECUTIONS_FILE)
    from hermes_constants import get_hermes_home

    return get_hermes_home().resolve() / "cron" / "executions.db"


def _open():
    from hermes_cli.sqlite_util import open_db

    def _initialize(conn) -> None:
        for stmt in _SCHEMA:
            conn.execute(stmt)

    return open_db(_db_path(), db_label="delegate-telemetry", initialize=_initialize)


def _hermes_now_iso() -> str:
    from hermes_time import now as _hermes_now

    return _hermes_now().isoformat()


def _delegation_day(manifest_path: Path, manifest: dict[str, Any]) -> str:
    """Local dispatch day: the ``started`` field's date when parseable, else the manifest's
    mtime date. Unknown dates must not crash the collector — they just fall back to mtime."""
    started = str(manifest.get("started") or "")
    match = _DAY_RE.match(started)
    if match:
        return match.group(1)
    return time.strftime("%Y-%m-%d", time.localtime(manifest_path.stat().st_mtime))


def _index_from_job_id(job_id: str) -> Optional[int]:
    tail = str(job_id or "").rsplit("#task", 1)
    if len(tail) != 2 or not tail[1].isdigit():
        return None
    return int(tail[1])


def outcomes_for_delegation(
    deleg_dir: Path, *, now_ts: Optional[float] = None, stale_hours: float = DEFAULT_STALE_HOURS,
) -> Optional[dict[str, Any]]:
    """Map one ``deleg_*`` dir to ``{"day", "model", "outcomes": {index: (outcome, family)}}``.

    Terminal states come from ``delegate_incidents.scan_delegation_dir`` (reused, read-only):
    ``recovered`` → completed, ``failures`` → failed/stale/exhausted. Family classification:
    the scanner's ``failure_type`` when set (``timeout`` for stale/exhausted), else
    ``incidents._classify_failure_type`` on the scanner's error text (the same families the
    incident ledger uses). Every other indexed task is ``running`` (no terminal evidence yet —
    running stays running, never silently completed).
    """
    from cron import incidents

    manifest_path = deleg_dir / "manifest.json"
    if not manifest_path.is_file():
        return None
    with manifest_path.open("r", encoding="utf-8") as fh:  # read-only
        manifest = json.load(fh)
    result = scan_delegation_dir(deleg_dir, now_ts=now_ts, stale_hours=stale_hours)

    outcomes: dict[int, tuple[str, Optional[str]]] = {}
    for record in result["failures"]:
        index = record.get("index")
        if index is None:
            continue
        kind = str(record.get("kind") or "failed")
        family = record.get("failure_type") or incidents._classify_failure_type(record["error"])
        outcomes[int(index)] = (kind, family or "unknown")
    for job_id in result["recovered"]:
        index = _index_from_job_id(job_id)
        if index is not None:
            outcomes[index] = (OUTCOME_COMPLETED, None)

    for task in manifest.get("tasks") or []:
        index = task.get("index")
        if index is None or int(index) in outcomes:
            continue
        outcomes[int(index)] = (OUTCOME_RUNNING, None)

    manifest_model = manifest.get("model")
    return {
        "delegation_id": deleg_dir.name,
        "day": _delegation_day(manifest_path, manifest),
        "model": str(manifest_model) if manifest_model else None,
        "outcomes": outcomes,
    }


def collect(
    cache_dir: Optional[Path] = None, *, stale_hours: float = DEFAULT_STALE_HOURS,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Scan every ``deleg_*`` dir and upsert one row per dispatched task. Read-only toward the
    cache; idempotent on re-scan (existing rows with a changed outcome are updated in place,
    unchanged rows only refresh ``last_seen_at``). Rows for delegations no longer in the cache
    are kept — durable beyond the cache."""
    if now_ts is None:
        now_ts = time.time()
    live_dir = Path(cache_dir) if cache_dir is not None else delegation_live_dir()
    report: dict[str, Any] = {
        "delegations": 0, "skipped_no_manifest": 0,
        "rows_new": 0, "rows_updated": 0, "rows_unchanged": 0,
        "days": [],
    }
    if not live_dir.is_dir():
        return report

    now_iso = _hermes_now_iso()
    rows: list[tuple] = []
    for deleg_dir in sorted(p for p in live_dir.iterdir() if p.is_dir() and p.name.startswith("deleg_")):
        outcome_map = outcomes_for_delegation(
            deleg_dir, now_ts=now_ts, stale_hours=stale_hours)
        if outcome_map is None:
            report["skipped_no_manifest"] += 1
            continue
        report["delegations"] += 1
        report["days"].append(outcome_map["day"])
        for index, (outcome, family) in sorted(outcome_map["outcomes"].items()):
            rows.append((
                outcome_map["delegation_id"], index, outcome_map["day"],
                outcome_map["model"], outcome, family, now_iso,
            ))
    report["days"] = sorted(set(report["days"]))
    if not rows:
        return report

    with _open() as conn:  # commit + ALWAYS close (fd-leak fix, sqlite_util)
        for deleg_id, index, day, model, outcome, family, seen_iso in rows:
            existing = conn.execute(
                "SELECT outcome, failure_type, day, model FROM cron_delegate_telemetry "
                "WHERE deleg_id=? AND task_index=?",
                (deleg_id, index),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """INSERT INTO cron_delegate_telemetry
                       (deleg_id, task_index, day, model, outcome, failure_type,
                        first_seen_at, last_seen_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (deleg_id, index, day, model, outcome, family, seen_iso, seen_iso),
                )
                report["rows_new"] += 1
                continue
            if (existing["outcome"], existing["failure_type"], existing["day"], existing["model"]) \
                    == (outcome, family, day, model):
                conn.execute(
                    "UPDATE cron_delegate_telemetry SET last_seen_at=? "
                    "WHERE deleg_id=? AND task_index=?",
                    (seen_iso, deleg_id, index),
                )
                report["rows_unchanged"] += 1
            else:
                conn.execute(
                    """UPDATE cron_delegate_telemetry
                       SET day=?, model=?, outcome=?, failure_type=?, last_seen_at=?
                       WHERE deleg_id=? AND task_index=?""",
                    (day, model, outcome, family, seen_iso, deleg_id, index),
                )
                report["rows_updated"] += 1
    return report


def list_rows() -> list[dict[str, Any]]:
    """All telemetry rows (read path for ``cron.wave_metacognition``), day-ordered."""
    with _open() as conn:
        rows = conn.execute(
            "SELECT * FROM cron_delegate_telemetry ORDER BY day, deleg_id, task_index"
        ).fetchall()
    return [dict(row) for row in rows]


def daily_counts() -> list[dict[str, Any]]:
    """Per-day durable aggregates: dispatches / completed / failed / running + error families."""
    with _open() as conn:
        days = conn.execute(
            """SELECT day,
                      COUNT(*) AS dispatches,
                      SUM(CASE WHEN outcome='completed' THEN 1 ELSE 0 END) AS completed,
                      SUM(CASE WHEN outcome IN ('failed','stale','exhausted')
                               THEN 1 ELSE 0 END) AS failed,
                      SUM(CASE WHEN outcome='running' THEN 1 ELSE 0 END) AS running
               FROM cron_delegate_telemetry GROUP BY day ORDER BY day"""
        ).fetchall()
        families = conn.execute(
            """SELECT day, failure_type, COUNT(*) AS n
               FROM cron_delegate_telemetry
               WHERE outcome IN ('failed','stale','exhausted')
               GROUP BY day, failure_type ORDER BY day"""
        ).fetchall()
    by_day = {row["day"]: dict(row) for row in days}
    for row in by_day.values():
        row["families"] = {}
    for row in families:
        day = by_day.get(row["day"])
        if day is not None:
            day["families"][row["failure_type"] or "unknown"] = int(row["n"])
    return [by_day[day] for day in sorted(by_day)]


def row_count() -> int:
    with _open() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM cron_delegate_telemetry").fetchone()
    return int(row["n"]) if row is not None else 0


def main(argv: Optional[list[str]] = None) -> int:
    """CLI for the (future) cron job: collect + print durable aggregates."""
    parser = argparse.ArgumentParser(
        description="Aggregate delegation-cache coding-wave outcomes into durable per-day telemetry.")
    parser.add_argument("--cache", help="delegation live dir override (default <hermes_home>/cache/delegation/live)")
    parser.add_argument("--db", help="executions.db override (sets cron.executions.EXECUTIONS_FILE + "
                                    "cron.delegate_telemetry.EXECUTIONS_FILE)")
    parser.add_argument("--stale-hours", type=float, default=DEFAULT_STALE_HOURS,
                        help=f"'running' task older than this counts as stalled (default {DEFAULT_STALE_HOURS:g})")
    parser.add_argument("--json", dest="as_json", action="store_true", help="emit report + daily counts as JSON")
    args = parser.parse_args(argv)

    if args.db:
        from cron import executions as _executions

        db_path = Path(args.db)
        _executions.EXECUTIONS_FILE = db_path  # precedence: _executions override wins
        globals()["EXECUTIONS_FILE"] = db_path

    report = collect(
        Path(args.cache) if args.cache else None, stale_hours=args.stale_hours)
    if args.as_json:
        print(json.dumps({"report": report, "daily_counts": daily_counts()}, indent=2))
        return 0
    # Watchdog pattern: one compact summary line; silence-friendly for --no-agent delivery.
    print("[delegate-telemetry] delegations={delegations} rows new={rows_new} "
          "updated={rows_updated} unchanged={rows_unchanged} days={days}".format(**report))
    for counts in daily_counts():
        print("[delegate-telemetry] {day} dispatches={dispatches} completed={completed} "
              "failed={failed} running={running} families={families}".format(**counts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
