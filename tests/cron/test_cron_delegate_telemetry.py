"""Durable coding-wave telemetry (HR C12 EXTEND).

``cron.delegate_telemetry`` maps every dispatched child of every ``deleg_*`` wave to one durable
row in ``cron/executions.db`` (its own ``cron_delegate_telemetry`` table) and rolls them up into
per-day dispatch/completion/failure/error-family aggregates. Terminal classification is REUSED
from ``cron.delegate_incidents.scan_delegation_dir`` (completed / failed / stale / exhausted);
the collector only fills in the ``running`` remainder. Like the scanner, it is STRICTLY READ-ONLY
toward the delegation cache — asserted with an mtime/size snapshot, and durable beyond the cache
is asserted by keeping rows for delegations that no longer exist in the cache.
"""

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from cron import delegate_incidents
from cron import delegate_telemetry


def _point_db(monkeypatch, tmp_path) -> Path:
    db_path = tmp_path / "cron" / "executions.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(delegate_telemetry, "EXECUTIONS_FILE", db_path)
    return db_path


def _make_delegation(
    cache_dir: Path, deleg_id: str,
    tasks: list[tuple[str, str, object]], *,
    manifest_status: str = "running",
) -> Path:
    deleg_dir = cache_dir / deleg_id
    deleg_dir.mkdir(parents=True, exist_ok=True)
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
        "status": manifest_status,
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


def _row(db_path: Path, deleg_id: str, index: int) -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM cron_delegate_telemetry WHERE deleg_id=? AND task_index=?",
            (deleg_id, index)).fetchone()
        if row is None:
            raise AssertionError(f"no telemetry row for {deleg_id}#task{index}")
        return dict(row)
    finally:
        conn.close()


def test_collect_maps_outcomes_and_persists_beyond_cache(monkeypatch, tmp_path):
    db_path = _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    deleg = _make_delegation(
        cache, "deleg_a1b2c3",
        [("fix the widget", "error", "error"),
         ("write the report", "completed", "completed"),
         ("polish the copy", "running", None)])
    _write_log(deleg, 0, "end status=error error: the model provider refused the request")
    _write_log(deleg, 1, "final | end status=completed exit_reason=completed")
    _write_log(deleg, 2, "2026-12-01T00:00:00 | streaming tokens...")  # active, no marker

    report = delegate_telemetry.collect(cache)
    assert report["delegations"] == 1 and report["skipped_no_manifest"] == 0
    assert report["rows_new"] == 3 and report["days"] == ["2026-12-01"]

    failed = _row(db_path, "deleg_a1b2c3", 0)
    assert failed["outcome"] == "failed"
    assert failed["failure_type"] == "agent"  # 'provider' keyword, same family as incidents
    assert failed["day"] == "2026-12-01"      # from the manifest's started date
    assert _row(db_path, "deleg_a1b2c3", 1)["outcome"] == "completed"
    running = _row(db_path, "deleg_a1b2c3", 2)
    assert running["outcome"] == "running" and running["failure_type"] is None

    # Durable beyond the cache: rows survive after the deleg_* dir is pruned.
    import shutil
    before = delegate_telemetry.daily_counts()
    shutil.rmtree(cache)
    assert delegate_telemetry.list_rows() and delegate_telemetry.row_count() == 3
    assert delegate_telemetry.daily_counts() == before  # history is never rewritten by absence


def test_rescan_is_idempotent_and_updates_outcomes_in_place(monkeypatch, tmp_path):
    db_path = _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    deleg = _make_delegation(cache, "deleg_d4e5f6", [("long haul child", "running", None)])
    _write_log(deleg, 0, "2026-12-01T00:00:00 | streaming tokens...")

    first = delegate_telemetry.collect(cache)
    assert first["rows_new"] == 1 and first["rows_updated"] == 0

    report2 = delegate_telemetry.collect(cache)
    assert report2["rows_new"] == 0 and report2["rows_updated"] == 0
    assert report2["rows_unchanged"] == 1
    assert delegate_telemetry.row_count() == 1

    # The child stalls (old mtime) → the reused scanner reclassifies it as stale/timeout,
    # updated in place, never double-counted.
    old = time.time() - 8 * 3600
    os.utime(deleg / "task-0.log", (old, old))
    os.utime(deleg / "manifest.json", (old, old))
    report3 = delegate_telemetry.collect(cache, stale_hours=6.0)
    assert report3["rows_updated"] == 1
    stalled = _row(db_path, "deleg_d4e5f6", 0)
    assert stalled["outcome"] == "stale" and stalled["failure_type"] == "timeout"


def test_daily_counts_roll_up_dispatches_failures_and_families(monkeypatch, tmp_path):
    db_path = _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    deleg = _make_delegation(
        cache, "deleg_9a8b7c",
        [("a", "error", "error"), ("b", "error", "error"),
         ("c", "completed", "completed"), ("d", "completed", "completed"),
         ("e", "completed", "max_iterations"), ("f", "running", None)])
    _write_log(deleg, 0, "end status=error error: usage limit exceeded for task 0")
    _write_log(deleg, 1, "end status=error error: the model provider refused the request")
    _write_log(deleg, 2, "final | end status=completed exit_reason=completed")
    _write_log(deleg, 3, "final | end status=completed exit_reason=completed")
    # task 4: completed manifest status + exhaustion exit_reason → failed(budget), family timeout
    _write_log(deleg, 4, "final | end status=completed exit_reason=max_iterations")
    _write_log(deleg, 5, "2026-12-01T00:00:00 | working...")

    delegate_telemetry.collect(cache)
    daily = delegate_telemetry.daily_counts()
    assert len(daily) == 1
    counts = daily[0]
    assert counts["day"] == "2026-12-01"
    assert counts["dispatches"] == 6
    assert counts["completed"] == 2
    assert counts["failed"] == 3      # 2 error + 1 exhausted — a budget-starved child is
    assert counts["running"] == 1     # never counted as success
    assert counts["families"] == {"rate_limit": 1, "agent": 1, "timeout": 1}


def test_collector_is_read_only_toward_the_delegation_cache(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    deleg = _make_delegation(
        cache, "deleg_0f1e2d",
        [("one", "error", "error"), ("two", "running", None), ("three", "completed", "completed")])
    _write_log(deleg, 0, "end status=error error: boom")
    _write_log(deleg, 2, "final | end status=completed exit_reason=completed")

    before = _snapshot(cache)
    delegate_telemetry.collect(cache)
    delegate_incidents.scan_and_record(cache)  # sibling scanner in the same pass, too
    assert _snapshot(cache) == before  # no file under the cache was touched, renamed, or deleted


def test_manifest_timestamp_formats_and_missing_fields_stay_honest(monkeypatch, tmp_path):
    db_path = _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    deleg_dir = cache / "deleg_5c6d7e"
    deleg_dir.mkdir(parents=True)
    # Live manifests use naive-local timestamps; fixtures used ISO+07:00. Both must parse;
    # a manifest with NO timestamp falls back to mtime — never a crash, never a dropped wave.
    naive = {
        "delegation_id": "deleg_5c6d7e", "started": "2026-11-30 15:06:21", "task_count": 1,
        "model": "z-ai/glm-5.3-flash", "provider": None,
        "tasks": [{"index": 0, "goal": "g", "log": "task-0.log", "status": "completed",
                   "exit_reason": "completed", "model": "z-ai/glm-5.3-flash"}],
        "completed": "2026-11-30 15:07:58",
    }
    (deleg_dir / "manifest.json").write_text(json.dumps(naive), encoding="utf-8")
    _write_log(deleg_dir, 0, "final | end status=completed exit_reason=completed")

    empty_dir = cache / "deleg_999999"
    empty_dir.mkdir(parents=True)
    (empty_dir / "manifest.json").write_text(
        json.dumps({"delegation_id": "deleg_999999", "tasks": []}), encoding="utf-8")

    report = delegate_telemetry.collect(cache)
    assert report["delegations"] == 2
    assert _row(db_path, "deleg_5c6d7e", 0)["day"] == "2026-11-30"
    # A dir whose manifest is missing entirely is skipped-and-counted, not silently absorbed.
    (cache / "deleg_778899").mkdir()
    report2 = delegate_telemetry.collect(cache)
    assert report2["skipped_no_manifest"] == 1
