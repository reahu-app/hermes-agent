"""Quantified self-assessment per wave decision (HR C06 EXTEND, B2 analog).

``cron.wave_metacognition`` reads the durable telemetry rows (read-only) and writes a
PROPOSED-only JSONL ledger (``audit/coding_wave_proposals.jsonl``): one ``wave_self_assessment``
per unseen wave, and an n-gated ``wave_reliability_scaffold`` proposal only when >= 10 terminal
child decisions exist with a failure rate >= 20%. Mirrors the trading B2 metacognition shape:
default-OFF decide-time hook (``HERMES_C06_DECISION_HOOK``), no activation path, honesty
(unknown stays unknown — a wave with no terminal evidence has ``failure_rate=None`` and the
gate reports ``no_data``, never an empty success), and operator-only resolution.
"""

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from cron import delegate_telemetry
from cron import wave_metacognition


def _point_db(monkeypatch, tmp_path) -> Path:
    db_path = tmp_path / "cron" / "executions.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(delegate_telemetry, "EXECUTIONS_FILE", db_path)
    return db_path


def _ledger(tmp_path) -> Path:
    return tmp_path / "audit" / "coding_wave_proposals.jsonl"


def _make_wave(cache: Path, deleg_id: str, outcomes):
    """outcomes: list of (manifest_status, exit_reason); log tails are derived per outcome."""
    deleg_dir = cache / deleg_id
    deleg_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "delegation_id": deleg_id,
        "started": "2026-12-01T00:00:00+07:00",
        "task_count": len(outcomes), "model": "test/model", "provider": None,
        "tasks": [{"index": i, "goal": f"task {i}", "log": f"task-{i}.log",
                   "status": status, "exit_reason": exit_reason, "model": "test/model"}
                  for i, (status, exit_reason) in enumerate(outcomes)],
        "completed": None, "status": "running",
    }
    (deleg_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    for i, (status, exit_reason) in enumerate(outcomes):
        if status == "error":
            tail = "end status=error error: the model provider refused the request"
        elif status == "completed":
            tail = f"final | end status=completed exit_reason={exit_reason}"
        else:
            tail = "2026-12-01T00:00:00 | working..."  # no terminal marker → running
        (deleg_dir / f"task-{i}.log").write_text(f"goal: task {i}\n{tail}\n", encoding="utf-8")
    return deleg_dir


def _seed_fleet(cache: Path, *, n_waves: int, n_failed_per_wave: int, n_completed_per_wave: int):
    """Build ``n_waves`` delegations with fixed completed/failed children (all terminal)."""
    for w in range(n_waves):
        outcomes = ([("error", "error")] * n_failed_per_wave +
                    [("completed", "completed")] * n_completed_per_wave)
        _make_wave(cache, f"deleg_{w:06d}", outcomes)


def _rows_for_wave(db_path: Path, deleg_id: str):
    return [r for r in delegate_telemetry.list_rows() if r["deleg_id"] == deleg_id]


def test_sweep_writes_assessments_and_n_gate_blocks_small_fleet(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    ledger = _ledger(tmp_path)
    _seed_fleet(cache, n_waves=1, n_failed_per_wave=1, n_completed_per_wave=1)  # 2 terminal < 10

    result = wave_metacognition.sweep(ledger, cache_dir=cache)
    assert len(result["assessments"]) == 1
    assessment = result["assessments"][0]["assessment"]
    assert assessment["dispatched"] == 2 and assessment["completed"] == 1
    assert assessment["failed"] == 1
    assert abs(assessment["failure_rate"] - 0.5) < 1e-9
    assert assessment["families"] == {"agent": 1}
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert [r["kind"] for r in rows] == ["wave_self_assessment"]
    assert all(r["status"] == "proposed" for r in rows)  # PROPOSED-only

    # n-gate: 2 terminal < MIN_TERMINAL → NO scaffold, and the reason is explicit.
    assert result["gate"]["passed"] is False
    assert result["gate"]["n_terminal"] == 2
    assert result["scaffold"] == {"emitted": False, "reason": "n_gate", "n_terminal": 2}

    # Idempotent: a second sweep re-assesses nothing and stays quiet about the gate.
    result2 = wave_metacognition.sweep(ledger, cache_dir=cache)
    assert result2["assessments"] == []
    assert result2["scaffold"]["emitted"] is False


def test_honesty_running_only_fleet_is_unknown_not_successful(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    ledger = _ledger(tmp_path)
    _make_wave(cache, "deleg_run001", [("running", None), ("running", None)])

    result = wave_metacognition.sweep(ledger, cache_dir=cache)
    assessment = result["assessments"][0]["assessment"]
    assert assessment["running"] == 2
    assert assessment["terminal"] == 0
    assert assessment["failure_rate"] is None  # unknown never becomes 0 (a "success")
    # And the gate reports no_data instead of pretending a healthy fleet.
    assert result["scaffold"] == {"emitted": False, "reason": "no_data"}


def test_scaffold_emits_at_n_gate_and_failure_threshold_then_cooldown(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    ledger = _ledger(tmp_path)
    # 3 waves x 4 terminal children = 12 >= 10; failures 6/12 = 50% >= 20%.
    _seed_fleet(cache, n_waves=3, n_failed_per_wave=2, n_completed_per_wave=2)

    now_ts = time.time()
    result = wave_metacognition.sweep(ledger, cache_dir=cache, now_ts=now_ts)
    assert result["gate"]["passed"] is True and result["gate"]["n_terminal"] == 12
    assert result["scaffold"]["emitted"] is True
    scaffold_row = [json.loads(line) for line
                    in ledger.read_text(encoding="utf-8").splitlines()
                    if json.loads(line)["kind"] == "wave_reliability_scaffold"][-1]
    assert scaffold_row["status"] == "proposed"  # PROPOSED-only: no activation row, ever
    assert "PROPOSED" in scaffold_row["scaffold_text"]
    assert "abstention" in scaffold_row["scaffold_text"] or "abstain" in scaffold_row["scaffold_text"]
    evidence = scaffold_row["evidence"]
    assert evidence["n_terminal"] == 12 and evidence["failed"] == 6
    assert set(evidence["families"]) <= {
        "rate_limit", "timeout", "auth", "delivery", "config", "script", "agent", "unknown"}

    # Cooldown: an immediate second sweep must NOT emit a second scaffold.
    result2 = wave_metacognition.sweep(ledger, now_ts=now_ts + 60)
    assert result2["scaffold"] == {"emitted": False, "reason": "cooldown",
                                   "proposal_id": scaffold_row["proposal_id"]}
    scaffold_count = sum(
        1 for line in ledger.read_text(encoding="utf-8").splitlines()
        if json.loads(line)["kind"] == "wave_reliability_scaffold")
    assert scaffold_count == 1

    # Below threshold (healthy fleet): explicit no-op, never an emitted "success".
    # Fresh DB so fleet-1 rows above don't leak into this gate.
    monkeypatch.setattr(
        delegate_telemetry, "EXECUTIONS_FILE", tmp_path / "cron2" / "executions.db")
    cache2 = tmp_path / "cache2" / "delegation" / "live"
    _seed_fleet(cache2, n_waves=2, n_failed_per_wave=0, n_completed_per_wave=6)
    result3 = wave_metacognition.sweep(_ledger(tmp_path / "l2"), cache_dir=cache2, now_ts=now_ts)
    assert result3["scaffold"]["emitted"] is False
    assert result3["scaffold"]["reason"] == "below_threshold"


def test_decision_hook_default_off_and_active_scaffold_never_activates(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    ledger = _ledger(tmp_path)
    _seed_fleet(cache, n_waves=3, n_failed_per_wave=2, n_completed_per_wave=2)
    result = wave_metacognition.sweep(ledger, cache_dir=cache)
    assert result["scaffold"]["emitted"] is True

    # Default: flag unset → decide-time path returns None (behavior identical to pre-C06).
    monkeypatch.delenv(wave_metacognition.DECISION_HOOK_ENV, raising=False)
    assert wave_metacognition.decision_hook_active() is False
    assert wave_metacognition.active_scaffold(ledger, now_ts=time.time()) is None

    # Garbage value is OFF, not ON (fail closed).
    monkeypatch.setenv(wave_metacognition.DECISION_HOOK_ENV, "garbage")
    assert wave_metacognition.decision_hook_active() is False

    # Explicit ON surfaces the advisory — read-only, still no activation path exists.
    monkeypatch.setenv(wave_metacognition.DECISION_HOOK_ENV, "1")
    advisory = wave_metacognition.active_scaffold(ledger, now_ts=time.time())
    assert advisory is not None
    assert advisory["kind"] == wave_metacognition.KIND_SCAFFOLD
    assert advisory["status"] == wave_metacognition.STATUS_PROPOSED
    assert "scaffold_text" in advisory and advisory["evidence"]["n_terminal"] == 12

    # A garbage ledger line is skipped and counted, never reinterpreted as data.
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write("not json at all\n")
    result2 = wave_metacognition.sweep(ledger, cache_dir=cache, now_ts=time.time())
    assert result2["malformed_lines_skipped"] == 1
    assert result2["scaffold"]["emitted"] is False  # cooldown still holds on the real row


def test_resolve_proposal_is_operator_only_and_guarded(monkeypatch, tmp_path):
    ledger = _ledger(tmp_path)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({
        "schema": wave_metacognition.SCHEMA, "scope": wave_metacognition.SCOPE,
        "ts": "2026-12-01T00:00:00+07:00", "kind": wave_metacognition.KIND_SCAFFOLD,
        "status": wave_metacognition.STATUS_PROPOSED, "proposal_id": "wrs_deadbeefcafe",
    }) + "\n", encoding="utf-8")

    resolved = wave_metacognition.resolve_proposal(
        "wrs_deadbeefcafe", "applied_by_operator", ledger=ledger, by="rick", reason="ok")
    assert resolved["resolved"] is True and resolved["status"] == "applied_by_operator"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["status"] == "proposed"  # original row never edited
    assert rows[1]["kind"] == wave_metacognition.KIND_RESOLUTION
    assert rows[1]["status"] == "applied_by_operator" and rows[1]["resolved_by"] == "rick"

    # Guarded: only the three resolved statuses pass; PROPOSED/anything-else raises.
    for bad in ("proposed", "applied", "enabled", ""):
        raised = False
        try:
            wave_metacognition.resolve_proposal("wrs_deadbeefcafe", bad, ledger=ledger)
        except ValueError:
            raised = True
        assert raised, f"status={bad!r} must be rejected"
    # resolve_proposal is the ONLY write API beyond sweep — module has no activation function.
    assert not hasattr(wave_metacognition, "apply") and not hasattr(wave_metacognition, "activate")
