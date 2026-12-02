"""Delegate-task failures recorded into the cron incident ledger (HR C09/C10 EXTEND).

Extends ``cron.incidents`` (HR C09/C10: error_sig dedup + ack/alert/close lifecycle) to
``delegate_task`` child failures. The delegation cache under
``<hermes_home>/cache/delegation/live/deleg_*/`` (``manifest.json`` + ``task-N.log``) is the
failure surface: refusals/crashes surface as ``status=error``, stalls as ``running`` without a
terminal marker, budget exhaustion as ``exit_reason=max_iterations``. This scanner is STRICTLY
READ-ONLY toward the cache: it opens files for reading only and never writes there.

Ledger reuse (no schema change): each child failure is written via ``cron.incidents.upsert_incident``
with ``job_id = "<delegation_id>#task<index>"``, so the same delegation + task + same normalized
error maps to the SAME incident id (dedup works on re-scans), a ``closed`` incident stays closed,
and a recovered child (task now ``completed``) resolves its open incidents via
``close_incidents_for_recovered_job``. The ``cron_incidents.id`` prefix is ``job_id[:6]`` — for
every delegation that is the shared ``deleg_`` prefix, which conveniently groups all
delegation incidents in ``hermes cron incidents`` while the signature keeps them distinct.

Wire-up (deliberately NOT done here): run ``scripts/delegate_incident_scan.py`` from a
``--no-agent`` cron job; see the module docstring of that script and
``D:/tools/hermes-knowledge/uic/drafts/slice2-hermes-extend.md``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# Allow ``python cron/delegate_incidents.py --scan`` in addition to package import.
if __package__ in (None, ""):
    _REPO_ROOT = Path(__file__).resolve().parent.parent
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))

DEFAULT_STALE_HOURS = 6.0
_LOG_TAIL_BYTES = 8192

# Terminal marker at the end of every child task log, e.g.
#   ``final | end status=completed exit_reason=completed``
#   ``end status=error error: Task 1: the delegation backend ...``
_END_RE = re.compile(
    r"end\s+status=(?P<status>\S+)"
    r"(?:\s+exit_reason=(?P<exit_reason>\S+))?"
    r"(?:\s+error:?\s*(?P<error>.*))?"
)

# ``exit_reason`` values that mean the child stopped before real completion even when the
# manifest says ``completed`` (budget/timeout exhaustion). Absent from healthy runs.
_EXHAUSTION_EXIT_REASONS = {"max_iterations", "timeout"}


def delegation_live_dir() -> Path:
    """Default delegation cache location (read-only use)."""
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "cache" / "delegation" / "live"


def _last_end_marker(log_path: Optional[Path]) -> Optional[dict[str, str]]:
    """Return the LAST ``end status=...`` marker in the task log tail, or ``None``.

    A child that never wrote one is either still running or died mid-flight — the manifest
    ``status`` plus mtime staleness decides which (see ``scan_delegation_dir``).
    """
    if log_path is None or not log_path.is_file():
        return None
    with log_path.open("rb") as fh:  # read-only: the cache must never be written
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - _LOG_TAIL_BYTES))
        tail = fh.read().decode("utf-8", "replace")
    marker: Optional[dict[str, str]] = None
    for match in _END_RE.finditer(tail):
        marker = {
            "status": match.group("status") or "",
            "exit_reason": match.group("exit_reason") or "",
            "error": (match.group("error") or "").strip(),
        }
    return marker


def _failure_record(
    delegation_id: str, index: int, goal: str, kind: str, detail: str, log_path: Optional[Path],
    *, failure_type: Optional[str] = None,
) -> dict[str, Any]:
    text = f"delegate task {index} ({(goal or '').strip()[:120]}) {kind}: {detail}".strip()
    return {
        "delegation_id": delegation_id,
        "job_id": f"{delegation_id}#task{index}",
        "index": index,
        "kind": kind,
        "error": text,
        "log": str(log_path) if log_path is not None else None,
        "failure_type": failure_type,
    }


def scan_delegation_dir(
    deleg_dir: Path, *, now_ts: Optional[float] = None, stale_hours: float = DEFAULT_STALE_HOURS,
) -> dict[str, Any]:
    """Evaluate one ``deleg_*`` directory. Returns ``{"failures": [...], "recovered": [job_id, ...]}``.

    Failure surface (cache evidence only):
    - manifest ``status == "error"`` → refused/crashed child; detail from the log's last
      ``end status=error error: ...`` marker (falling back to a generic description);
    - manifest ``status != "completed"`` but the log's last marker says ``error`` → same;
    - no terminal marker and the task has been idle (mtime) longer than ``stale_hours``
      → stalled/crashed child (kind ``stale``);
    - terminal ``exit_reason`` in ``_EXHAUSTION_EXIT_REASONS`` → kind ``exhausted``;
    - ``status == "completed"`` (or a terminal ``completed`` marker) → NOT a failure; if an
      incident exists for that exact task it is reported under ``recovered``.
    """
    if now_ts is None:
        now_ts = time.time()
    delegation_id = deleg_dir.name
    manifest_path = deleg_dir / "manifest.json"
    if not manifest_path.is_file():
        return {"failures": [], "recovered": []}
    with manifest_path.open("r", encoding="utf-8") as fh:  # read-only
        manifest = json.load(fh)

    failures: list[dict[str, Any]] = []
    recovered: list[str] = []
    for task in manifest.get("tasks") or []:
        index = task.get("index")
        if index is None:
            continue
        log_path = deleg_dir / f"task-{index}.log"
        marker = _last_end_marker(log_path)
        status = str(task.get("status") or "")
        goal = str(task.get("goal") or "")
        exit_reason = marker["exit_reason"] if marker else str(task.get("exit_reason") or "")

        if status == "completed" or (marker is not None and marker["status"] == "completed"):
            # Healthy terminal state; treat exit_reason exhaustion as a soft failure so a
            # budget-starved child is not silently recorded as success.
            if exit_reason in _EXHAUSTION_EXIT_REASONS:
                failures.append(_failure_record(
                    delegation_id, index, goal, "exhausted",
                    f"status=completed exit_reason={exit_reason} (budget/timeout exhaustion)",
                    log_path, failure_type="timeout"))
            else:
                recovered.append(f"{delegation_id}#task{index}")
            continue

        if status == "error" or (marker is not None and marker["status"] == "error"):
            detail = marker["error"] if marker and marker["error"] else None
            if not detail:
                bits = [f"status={status or 'error'}"]
                if exit_reason:
                    bits.append(f"exit_reason={exit_reason}")
                if not log_path.is_file():
                    bits.append("task log missing")
                elif marker is None:
                    bits.append("no end marker in task log")
                detail = " ".join(bits)
            failures.append(_failure_record(
                delegation_id, index, goal, "failed", detail, log_path))
            continue

        # status == "running" (or unknown) with no terminal marker: still active unless stale.
        age_hours = max(0.0, (now_ts - log_path.stat().st_mtime) / 3600.0) if log_path.is_file() \
            else max(0.0, (now_ts - manifest_path.stat().st_mtime) / 3600.0)
        if age_hours >= stale_hours:
            failures.append(_failure_record(
                delegation_id, index, goal, "stale",
                f"no end marker after {age_hours:.1f}h (stale threshold {stale_hours:g}h); "
                "child task stalled or died mid-flight",
                log_path if log_path.is_file() else None, failure_type="timeout"))
        # else: active delegation — do not incident it.

    return {"failures": failures, "recovered": recovered}


def scan_and_record(
    cache_dir: Optional[Path] = None, *, stale_hours: float = DEFAULT_STALE_HOURS,
    mark_alerted: bool = False,
) -> dict[str, Any]:
    """Scan every ``deleg_*`` dir under ``cache_dir`` and record results in the ledger.

    Returns a report dict: created/recovered/failed-task counts plus the incident ids touched.
    Read-only toward the cache. With ``mark_alerted`` (opt-in, for the cron-wired run where the
    script's stdout delivery IS the operator ping), newly-created ``detected`` incidents are
    stamped ``alerted`` via ``cron.incidents.set_incident_state``.
    """
    from cron import incidents  # late import: keeps module import cheap and honors overrides

    live_dir = Path(cache_dir) if cache_dir is not None else delegation_live_dir()
    report: dict[str, Any] = {
        "created": [], "refreshed": [], "resolved": [], "alerted": [],
        "failures": [], "recovered": [],
    }
    if not live_dir.is_dir():
        return report

    for deleg_dir in sorted(p for p in live_dir.iterdir() if p.is_dir() and p.name.startswith("deleg_")):
        result = scan_delegation_dir(deleg_dir, stale_hours=stale_hours)
        for record in result["failures"]:
            report["failures"].append(record["job_id"])
            incident_id, is_new = incidents.upsert_incident(
                record["job_id"], record["error"], failure_type=record["failure_type"],
                output_file=record["log"])
            row = incidents.get_incident(incident_id)
            # upsert returns is_new for BOTH a fresh insert and a resolved→detected re-open;
            # a re-opened row keeps its original first_seen_at, a fresh one does not.
            fresh = bool(is_new) and row is not None and row["first_seen_at"] == row["last_seen_at"]
            if fresh:
                report["created"].append(incident_id)
                if mark_alerted and incidents.set_incident_state(incident_id, "alerted"):
                    report["alerted"].append(incident_id)
            else:
                report["refreshed"].append(incident_id)
        for job_id in result["recovered"]:
            report["recovered"].append(job_id)
            if incidents.close_incidents_for_recovered_job(job_id):
                report["resolved"].append(job_id)
    return report


def main(argv: Optional[list[str]] = None) -> int:
    """CLI for the (future) cron job: scan + record; stdout is the operator ping, silence = healthy."""
    parser = argparse.ArgumentParser(description="Record delegate_task child failures into the cron incident ledger.")
    parser.add_argument("--cache", help="delegation live dir override (default <hermes_home>/cache/delegation/live)")
    parser.add_argument("--db", help="executions.db override — redirects the cron_incidents ledger "
                                    "(sets cron.executions.EXECUTIONS_FILE + cron.incidents.EXECUTIONS_FILE)")
    parser.add_argument("--stale-hours", type=float, default=DEFAULT_STALE_HOURS,
                        help=f"'running' task older than this counts as stalled (default {DEFAULT_STALE_HOURS:g})")
    parser.add_argument("--mark-alerted", action="store_true",
                        help="stamp newly created incidents 'alerted' (use only when this run's stdout "
                             "delivery is the operator ping, e.g. the cron-wired --no-agent job)")
    parser.add_argument("--json", dest="as_json", action="store_true", help="emit the report as JSON")
    args = parser.parse_args(argv)

    if args.db:
        from cron import executions as _executions
        from cron import incidents as _incidents

        db_path = Path(args.db)
        _executions.EXECUTIONS_FILE = db_path   # precedence: _executions override wins
        _incidents.EXECUTIONS_FILE = db_path

    report = scan_and_record(
        Path(args.cache) if args.cache else None,
        stale_hours=args.stale_hours, mark_alerted=args.mark_alerted)

    if args.as_json:
        print(json.dumps(report, indent=2))
        return 0
    # Watchdog pattern: print nothing when there is nothing new (empty stdout = silent delivery).
    for incident_id in report["created"]:
        print(f"[delegate-incident] created {incident_id}")
    for incident_id in report["alerted"]:
        print(f"[delegate-incident] alerted {incident_id}")
    for job_id in report["resolved"]:
        print(f"[delegate-incident] resolved {job_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
