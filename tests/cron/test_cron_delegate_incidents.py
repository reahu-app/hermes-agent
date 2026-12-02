"""Delegate-task failures flow into the cron incident ledger with the same lifecycle.

HR C09/C10 EXTEND: the delegation cache (``cache/delegation/live/deleg_*/``) is the failure
surface; ``cron.delegate_incidents`` is strictly read-only toward it and writes through
``cron.incidents`` so signature dedup + detected/alerted/resolved/closed apply unchanged.
"""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from cron import incidents
from cron import delegate_incidents


def _point_db(monkeypatch, tmp_path):
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", tmp_path / "cron" / "executions.db")
    return incidents


def _get(inc, incident_id):
    row = incidents.get_incident(incident_id)
    assert row is not None, f"incident {incident_id} missing"
    return row


def _make_delegation(
    cache_dir: Path, deleg_id: str, tasks: list, *, manifest_status: str = "running",
) -> Path:
    """Build one deleg_* dir the way the live cache looks (manifest.json + task-N.log)."""
    deleg_dir = cache_dir / deleg_id
    deleg_dir.mkdir(parents=True)
    manifest = {
        "delegation_id": deleg_id,
        "started": "2026-12-01T00:00:00+07:00",
        "task_count": len(tasks),
        "model": "test/model",
        "provider": None,
        "tasks": [
            {"index": i, "goal": goal, "log": f"task-{i}.log", "status": status,
             "exit_reason": exit_reason, "model": "test/model"}
            for i, (goal, status, exit_reason) in enumerate(tasks)
        ],
        "completed": None,
    }
    (deleg_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return deleg_dir


def _write_log(deleg_dir: Path, index: int, tail: str) -> Path:
    log_path = deleg_dir / f"task-{index}.log"
    log_path.write_text(
        f"goal: demo task {index}\n2026-12-01T00:00:00 | working...\n{tail}\n", encoding="utf-8")
    return log_path


def _snapshot(dir_path: Path) -> dict:
    out = {}
    for path in sorted(dir_path.rglob("*")):
        st = path.stat()
        out[str(path)] = (st.st_mtime_ns, st.st_size)
    return out


def test_error_task_creates_incident_and_rescan_dedups(monkeypatch, tmp_path):
    inc = _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    deleg = _make_delegation(
        cache, "deleg_aaaaaa",
        [("fix the widget", "error", "error"), ("write the report", "completed", "completed")])
    _write_log(deleg, 0, "end status=error error: Task 0: the delegation backend refused to start task 0")
    _write_log(deleg, 1, "final | end status=completed exit_reason=completed")

    report = delegate_incidents.scan_and_record(cache)

    assert report["failures"] == ["deleg_aaaaaa#task0"]
    assert len(report["created"]) == 1
    incident = _get(inc,report["created"][0])
    assert incident["state"] == "detected"
    assert incident["job_id"] == "deleg_aaaaaa#task0"
    assert incident["error_sig"] and len(incident["error_sig"]) == 12
    assert incident["output_file"] == str(deleg / "task-0.log")
    assert incident["error"].startswith("delegate task 0 (fix the widget) failed:")
    assert "backend refused" in incident["error"]
    assert incident["first_seen_at"] == incident["last_seen_at"]

    # Re-scan: same delegation + same error => SAME incident, last_seen refreshed, no duplicate.
    before = dict(incident)
    report2 = delegate_incidents.scan_and_record(cache)
    assert report2["created"] == [] and len(report2["refreshed"]) == 1
    assert inc.count_incidents() == 1
    after = _get(inc,report["created"][0])
    assert after["id"] == before["id"] and after["first_seen_at"] == before["first_seen_at"]
    assert after["last_seen_at"] > before["last_seen_at"]
    # the completed sibling task minted nothing and is reported as recovery
    assert "deleg_aaaaaa#task1" in report["recovered"]
    assert inc.count_incidents() == 1


def test_recovered_task_resolves_open_incident_and_repeat_reopens(monkeypatch, tmp_path):
    inc = _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    deleg = _make_delegation(cache, "deleg_bbbbbb", [("polish the copy", "running", None)])
    _write_log(deleg, 0, "end status=error error: child crashed mid-task")

    report = delegate_incidents.scan_and_record(cache)
    assert len(report["created"]) == 1
    incident_id = report["created"][0]
    assert _get(inc,incident_id)["state"] == "detected"

    # The child recovers: manifest flips to completed with a healthy terminal marker.
    manifest = json.loads((deleg / "manifest.json").read_text(encoding="utf-8"))
    manifest["tasks"][0]["status"] = "completed"
    manifest["tasks"][0]["exit_reason"] = "completed"
    (deleg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    _write_log(deleg, 0, "final | end status=completed exit_reason=completed")

    report2 = delegate_incidents.scan_and_record(cache)
    assert report2["created"] == [] and report2["refreshed"] == []
    assert report2["recovered"] == ["deleg_bbbbbb#task0"]
    assert _get(inc,incident_id)["state"] == "resolved"
    assert _get(inc,incident_id)["closed_at"]

    # The same error returns later => the resolved incident re-opens as detected.
    manifest["tasks"][0]["status"] = "error"
    (deleg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    _write_log(deleg, 0, "end status=error error: child crashed mid-task")
    report3 = delegate_incidents.scan_and_record(cache)
    assert report3["created"] == [] and report3["refreshed"] == [incident_id]
    reopened = _get(inc, incident_id)
    assert reopened["state"] == "detected" and reopened["closed_at"] is None
    assert inc.count_incidents() == 1  # re-opened in place, not duplicated


def test_operator_ack_keeps_the_signature_silent(monkeypatch, tmp_path):
    inc = _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    deleg = _make_delegation(cache, "deleg_cccccc", [("known flaky child", "error", "error")])
    _write_log(deleg, 0, "end status=error error: refused, known flake")

    incident_id = delegate_incidents.scan_and_record(cache)["created"][0]
    assert inc.ack_incident(incident_id) is True

    report = delegate_incidents.scan_and_record(cache)
    assert report["created"] == [] and report["refreshed"] == [incident_id]
    acked = _get(inc,incident_id)
    assert acked["state"] == "closed" and acked["closed_at"]
    assert inc.count_incidents() == 1  # a re-run of the same error mints nothing new


def test_stale_running_task_flagged_only_after_threshold(monkeypatch, tmp_path):
    inc = _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    deleg = _make_delegation(cache, "deleg_dddddd", [("long haul child", "running", None)])
    _write_log(deleg, 0, "2026-12-01T00:00:00 | streaming tokens...")  # no end marker

    # Fresh mtime: an ACTIVE delegation — must not incident.
    report = delegate_incidents.scan_and_record(cache, stale_hours=1.0)
    assert report["failures"] == [] and inc.count_incidents() == 0

    # Same task, but its last activity is 8h old: stalled child => timeout-family incident.
    old = time.time() - 8 * 3600
    os.utime(deleg / "task-0.log", (old, old))
    os.utime(deleg / "manifest.json", (old, old))
    report = delegate_incidents.scan_and_record(cache, stale_hours=6.0)
    assert report["failures"] == ["deleg_dddddd#task0"]
    assert len(report["created"]) == 1
    incident = _get(inc,report["created"][0])
    assert incident["state"] == "detected"
    assert incident["failure_type"] == "timeout"
    assert "no end marker after 8.0h" in incident["error"]
    assert incident["error_sig"]  # dedup key exists like every other incident


def test_scanner_is_read_only_toward_the_delegation_cache(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    deleg = _make_delegation(
        cache, "deleg_eeeeee",
        [("one", "error", "error"), ("two", "running", None), ("three", "completed", "completed")])
    _write_log(deleg, 0, "end status=error error: boom")
    _write_log(deleg, 2, "final | end status=completed exit_reason=completed")

    before = _snapshot(cache)
    delegate_incidents.scan_and_record(cache)
    delegate_incidents.scan_and_record(cache, mark_alerted=True)
    assert _snapshot(cache) == before  # no file under the cache was touched, renamed, or deleted


def test_missing_log_and_exhaustion_edge_cases(monkeypatch, tmp_path):
    inc = _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    _make_delegation(
        cache, "deleg_ffffff",
        [("no log child", "error", "error"), ("budget child", "completed", "max_iterations")])

    report = delegate_incidents.scan_and_record(cache)
    assert report["failures"] == ["deleg_ffffff#task0", "deleg_ffffff#task1"]
    assert len(report["created"]) == 2
    created_by_job = {_get(inc,i)["job_id"]: i for i in report["created"]}
    assert set(created_by_job) == {"deleg_ffffff#task0", "deleg_ffffff#task1"}
    no_log = _get(inc,created_by_job["deleg_ffffff#task0"])
    assert "task log missing" in no_log["error"]
    exhausted = _get(inc,created_by_job["deleg_ffffff#task1"])
    assert "exit_reason=max_iterations" in exhausted["error"]
    assert exhausted["failure_type"] == "timeout"
    # ids share the delegation prefix and stay distinct per task/error signature
    assert no_log["id"] != exhausted["id"]
    assert no_log["id"].startswith("deleg_") and exhausted["id"].startswith("deleg_")
