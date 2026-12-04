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
from datetime import UTC, datetime, timedelta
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


# ---------------------------------------------------------------------------
# FINDING-1 (U-X2) — terminal-status propagation, ported from the trading B2
# proposal-lifecycle pattern (tests/test_metacognition_lifecycle.py,
# "event-time-ordered openness"). Openness is derived from the ledger in
# recorded event-time order (file position as tiebreak): a KIND_RESOLUTION row
# (rejected / applied_by_operator / superseded) closes its own proposal_id, so
# a resolved proposal is never re-emitted as an open scaffold by age alone
# within COOLDOWN_DAYS; a later-event-time PROPOSED scaffold row is a
# genuinely NEW instance (resolve-then-rediscuss); unresolved proposals keep
# the cooldown. Row-level fixtures mirror the reference battery's _creation /
# _resolution shape; live state is never touched (tmp_path ledger only).


def _ts(*, days_ago: float = 0.0, hours_ago: float = 0.0) -> str:
    t = datetime.now(UTC) - timedelta(days=days_ago, hours=hours_ago)
    return t.isoformat()


def _scaffold_row(pid: str, ts: str, *, status: str | None = wave_metacognition.STATUS_PROPOSED):
    return {
        "schema": wave_metacognition.SCHEMA, "scope": wave_metacognition.SCOPE,
        "ts": ts, "kind": wave_metacognition.KIND_SCAFFOLD, "status": status,
        "proposal_id": pid, "scaffold_text": f"PROPOSED scaffold for {pid}",
        "evidence": {"n_terminal": 12, "failed": 6, "failure_rate": 0.5},
    }


def _resolution_row(pid: str, status: str, ts: str):
    return {
        "schema": wave_metacognition.SCHEMA, "scope": wave_metacognition.SCOPE,
        "ts": ts, "kind": wave_metacognition.KIND_RESOLUTION, "status": status,
        "proposal_id": pid, "resolved_by": "operator", "reason": "lifecycle-battery",
    }


def _assessment_row(pid: str, ts: str):
    return {
        "schema": wave_metacognition.SCHEMA, "scope": wave_metacognition.SCOPE,
        "ts": ts, "kind": wave_metacognition.KIND_ASSESSMENT, "status": "proposed",
        "proposal_id": pid, "assessment": {"wave_id": pid},
    }


def _write_rows(ledger: Path, rows) -> None:
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")


def _append_rows(ledger: Path, rows) -> None:
    with ledger.open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")


def _latest_open(ledger: Path, *, now_ts: float | None = None):
    rows = wave_metacognition._read_rows(ledger)
    return wave_metacognition._open_scaffold(
        rows, now_ts=now_ts if now_ts is not None else time.time())


def _ledger_rows(ledger: Path):
    return [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]


# ---- required matrix (1)/(4): rejected not re-emitted by age; unresolved still suppressed
def test_finding1_unresolved_proposal_still_suppressed_within_window(monkeypatch, tmp_path):
    ledger = _ledger(tmp_path)
    pid = "wrs_unresolved0"
    _write_rows(ledger, [_scaffold_row(pid, _ts(days_ago=6))])
    monkeypatch.setenv(wave_metacognition.DECISION_HOOK_ENV, "1")
    best = _latest_open(ledger)
    assert best is not None and best["proposal_id"] == pid
    advisory = wave_metacognition.active_scaffold(ledger, now_ts=time.time())
    assert advisory is not None and advisory["proposal_id"] == pid


def test_finding1_rejected_proposal_not_re_emitted_by_age_alone_within_window(monkeypatch, tmp_path):
    ledger = _ledger(tmp_path)
    pid = "wrs_rejected00"
    _write_rows(ledger, [_scaffold_row(pid, _ts(days_ago=1))])
    assert _latest_open(ledger) is not None  # unresolved: suppressed by age, as before
    _append_rows(ledger, [_resolution_row(pid, "rejected", _ts())])
    # The rejection — not the passage of time — is what must lift the suppression.
    assert _latest_open(ledger) is None, "rejected proposal must not re-open by age alone"
    monkeypatch.setenv(wave_metacognition.DECISION_HOOK_ENV, "1")
    assert wave_metacognition.active_scaffold(ledger, now_ts=time.time()) is None
    rows = _ledger_rows(ledger)
    assert rows[0]["status"] == wave_metacognition.STATUS_PROPOSED  # original never edited


# ---- required matrix (3): accepted proposal stays closed
def test_finding1_accepted_proposal_stays_closed(monkeypatch, tmp_path):
    ledger = _ledger(tmp_path)
    pid = "wrs_accepted0"
    _write_rows(ledger, [_scaffold_row(pid, _ts(days_ago=1))])
    _append_rows(ledger, [_resolution_row(pid, "applied_by_operator", _ts())])
    monkeypatch.setenv(wave_metacognition.DECISION_HOOK_ENV, "1")
    assert _latest_open(ledger) is None
    assert wave_metacognition.active_scaffold(ledger, now_ts=time.time()) is None
    assert _ledger_rows(ledger)[0]["status"] == wave_metacognition.STATUS_PROPOSED


def test_finding1_superseded_proposal_stays_closed(tmp_path):
    ledger = _ledger(tmp_path)
    pid = "wrs_supersede"
    _write_rows(ledger, [_scaffold_row(pid, _ts(days_ago=1))])
    _append_rows(ledger, [_resolution_row(pid, "superseded", _ts())])
    assert _latest_open(ledger) is None


# ---- required matrix (2): new post-resolution scaffold IS emitted (full sweep flow)
def test_finding1_rejection_frees_a_new_sweep_emission_resolve_then_rediscuss(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    cache = tmp_path / "cache" / "delegation" / "live"
    ledger = _ledger(tmp_path)
    _seed_fleet(cache, n_waves=3, n_failed_per_wave=2, n_completed_per_wave=2)

    now = time.time()
    r1 = wave_metacognition.sweep(ledger, cache_dir=cache, now_ts=now)
    assert r1["scaffold"]["emitted"] is True
    pid1 = r1["scaffold"]["proposal_id"]

    # Unresolved: the 7-day suppression holds.
    r2 = wave_metacognition.sweep(ledger, cache_dir=cache, now_ts=now + 60)
    assert r2["scaffold"] == {"emitted": False, "reason": "cooldown", "proposal_id": pid1}

    # Operator rejects; evidence drifts (one more failed child) so the fresh
    # emission is a genuinely different proposal, not a stale replay.
    wave_metacognition.resolve_proposal(pid1, "rejected", ledger=ledger)
    _make_wave(cache, "deleg_extra", [("error", "error"), ("completed", "completed")])
    r3 = wave_metacognition.sweep(ledger, cache_dir=cache, now_ts=now + 120)
    assert r3["scaffold"]["emitted"] is True, "rejection must lift the 7-day suppression"
    pid3 = r3["scaffold"]["proposal_id"]
    assert pid3 != pid1

    # The new instance re-arms its own cooldown window (cooldown never disabled).
    r4 = wave_metacognition.sweep(ledger, cache_dir=cache, now_ts=now + 180)
    assert r4["scaffold"] == {"emitted": False, "reason": "cooldown", "proposal_id": pid3}

    # Append-only: originals intact, exactly one resolution row.
    rows = _ledger_rows(ledger)
    scaffolds = [r for r in rows if r["kind"] == wave_metacognition.KIND_SCAFFOLD]
    resolutions = [r for r in rows if r["kind"] == wave_metacognition.KIND_RESOLUTION]
    assert len(scaffolds) == 2 and len(resolutions) == 1
    assert [s["status"] for s in scaffolds] == ["proposed", "proposed"]


def test_finding1_untimeable_fleet_proposal_untouched_by_resolution_of_another_pid(monkeypatch, tmp_path):
    """Resolution binds to its own proposal_id only (interleaved ids + an
    assessment row that must not participate in the scaffold lifecycle)."""
    ledger = _ledger(tmp_path)
    _write_rows(ledger, [
        _scaffold_row("wrs_aaa", _ts(days_ago=1)),
        _scaffold_row("wrs_bbb", _ts(days_ago=1)),
        _assessment_row("wss_wave_000000", _ts()),
        _resolution_row("wrs_bbb", "rejected", _ts()),
        _resolution_row("wss_wave_000000", "rejected", _ts()),
    ])
    monkeypatch.setenv(wave_metacognition.DECISION_HOOK_ENV, "1")
    best = _latest_open(ledger)
    assert best is not None and best["proposal_id"] == "wrs_aaa"
    advisory = wave_metacognition.active_scaffold(ledger, now_ts=time.time())
    assert advisory is not None and advisory["proposal_id"] == "wrs_aaa"


# ---- event-time-ordered openness (TR pattern port)
def test_finding1_out_of_order_merged_ledger_resolution_still_wins(tmp_path):
    """A resolution whose event time is LATER than its proposal's but filed
    BEFORE it (merged-ledger segment) must still close the pid."""
    ledger = _ledger(tmp_path)
    _write_rows(ledger, [
        _resolution_row("wrs_ooo", "rejected", _ts(hours_ago=-1)),  # event T+1h
        _scaffold_row("wrs_ooo", _ts()),                            # event T
    ])
    assert _latest_open(ledger) is None, "resolution must reconcile despite file order"


def test_finding1_stale_tail_resurrection_is_ignored(tmp_path):
    """A duplicate PROPOSED row carrying the ORIGINAL (older) event time,
    appended after the resolution, must not resurrect the pid."""
    ledger = _ledger(tmp_path)
    t0, t1 = _ts(hours_ago=2), _ts(hours_ago=1)
    _write_rows(ledger, [
        _scaffold_row("wrs_stale", t0),
        _resolution_row("wrs_stale", "rejected", t1),
        _scaffold_row("wrs_stale", t0),  # stale copy at the physical tail
    ])
    assert _latest_open(ledger) is None


def test_finding1_equal_ts_tie_honors_file_position(tmp_path):
    same = _ts()
    ledger = _ledger(tmp_path)
    _write_rows(ledger, [
        _resolution_row("wrs_tie", "rejected", same),
        _scaffold_row("wrs_tie", same),  # filed later: latest event, indistinguishable re-emission
    ])
    best = _latest_open(ledger)
    assert best is not None and best["proposal_id"] == "wrs_tie"


def test_finding1_untimeable_resolution_cannot_supersede_known_ts_proposal(tmp_path):
    """Honesty invariant: an untimeable resolution is never fabricated into a
    'subsequent' event; the proposal stays open (fail-open)."""
    ledger = _ledger(tmp_path)
    _write_rows(ledger, [
        _scaffold_row("wrs_utime", _ts()),
        _resolution_row("wrs_utime", "rejected", ""),  # no recorded event time
    ])
    best = _latest_open(ledger)
    assert best is not None and best["proposal_id"] == "wrs_utime"


def test_finding1_repeated_resolution_events_close_and_history_grows(tmp_path):
    ledger = _ledger(tmp_path)
    _write_rows(ledger, [_scaffold_row("wrs_repeat", _ts(days_ago=1))])
    _append_rows(ledger, [
        _resolution_row("wrs_repeat", "rejected", _ts()),
        _resolution_row("wrs_repeat", "rejected", _ts()),
        _resolution_row("wrs_repeat", "superseded", _ts()),
    ])
    assert _latest_open(ledger) is None
    assert len(_ledger_rows(ledger)) == 4  # append-only history grows


def test_finding1_later_ts_proposed_row_is_a_genuinely_new_instance(tmp_path):
    """A later-event-time PROPOSED row re-opens the pid after resolution —
    and the new instance is independently resolvable."""
    ledger = _ledger(tmp_path)
    _write_rows(ledger, [
        _scaffold_row("wrs_newinst", _ts(hours_ago=2)),
        _resolution_row("wrs_newinst", "rejected", _ts(hours_ago=1)),
        _scaffold_row("wrs_newinst", _ts()),  # fresh instance, later event time
    ])
    best = _latest_open(ledger)
    assert best is not None and best["proposal_id"] == "wrs_newinst"
    _append_rows(ledger, [_resolution_row("wrs_newinst", "superseded", _ts())])
    assert _latest_open(ledger) is None, "new instance must be resolvable on its own"


def test_finding1_unknown_status_fails_closed(tmp_path):
    """A typo'd resolution never counts as proposed, and a scaffold row with a
    missing status cannot open the pid (fails closed, like B2)."""
    ledger = _ledger(tmp_path)
    _write_rows(ledger, [_scaffold_row("wrs_typo", _ts(days_ago=1))])
    _append_rows(ledger, [_resolution_row("wrs_typo", "reject", _ts())])  # typo
    assert _latest_open(ledger) is None, "unknown status must never count as proposed"

    ledger2 = _ledger(tmp_path / "l2")
    _write_rows(ledger2, [_scaffold_row("wrs_nost", _ts(days_ago=1), status=None)])
    assert _latest_open(ledger2) is None


def test_finding1_malformed_line_is_skipped_never_resolving(tmp_path):
    """A truncated resolution line carries no evidence: the proposal must
    remain open (data loss must not silently resolve a pid)."""
    ledger = _ledger(tmp_path)
    _write_rows(ledger, [_scaffold_row("wrs_trunc", _ts(days_ago=1))])
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write('{"proposal_id": "wrs_trunc", "status": "rejected", TRUNC\n')
    best = _latest_open(ledger)
    assert best is not None and best["proposal_id"] == "wrs_trunc"


def test_finding1_unresolved_proposal_outside_window_no_longer_blocks(tmp_path):
    """Window expiry is preserved: an old unresolved scaffold is not returned,
    so a new emission is allowed once COOLDOWN_DAYS have passed."""
    ledger = _ledger(tmp_path)
    _write_rows(ledger, [_scaffold_row("wrs_expired", _ts(days_ago=8))])
    assert wave_metacognition._read_rows(ledger)  # row present
    assert _latest_open(ledger) is None  # age > COOLDOWN_SECONDS: window expired
