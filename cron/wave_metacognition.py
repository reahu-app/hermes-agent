"""Quantified self-assessment per coding-wave decision (HR C06 EXTEND, B2 analog).

Mirrors the trading B2 metacognition shape (``D:/apps/binance-agent/metacognition.py``) on the
Hermes side, over the *coding-wave* decision surface: "did this wave dispatch earn its cost?"
Inputs are the durable per-task rows ``cron.delegate_telemetry`` writes (read-only); output is a
PROPOSED-only JSONL ledger (``<hermes_home>/audit/coding_wave_proposals.jsonl``) with two row
kinds:

- ``wave_self_assessment`` — one per delegation (decision), with the quantified outcome
  (dispatched / completed / failed / running / failure_rate / error families). Honest by
  construction: a wave with no terminal evidence has ``failure_rate=None`` (unknown) and is
  never reported as a success.
- ``wave_reliability_scaffold`` — the n-gated advisory: only once >= ``MIN_TERMINAL`` terminal
  child decisions exist AND the failure rate >= ``FAILURE_RATE_THRESHOLD`` does the writer emit
  a scaffold proposal; otherwise it emits nothing (reason ``n_gate`` / ``below_threshold`` /
  ``no_data``).

Standing constraints, copied from B2: PROPOSED-only (this module writes proposals and nothing
else — there is no apply/enable function by design), no auto-activation (``active_scaffold``
is gated by ``HERMES_C06_DECISION_HOOK``, default OFF: flag OFF → ``None``, decide-time
behavior unchanged), honesty (unknown stays unknown), abstention first-class (the scaffold
text explicitly names "dispatch nothing" as a valid decision). Resolution is operator-only
(``resolve_proposal``; statuses rejected/applied_by_operator/superseded). Terminal status
propagates in event-time order (B2 FINDING-1 lifecycle): a resolution closes its own
``proposal_id`` and lifts the ``COOLDOWN_DAYS`` suppression — a rejected proposal frees a
NEW scaffold to be raised (resolve-then-rediscuss), an unresolved one keeps the cooldown.

No network, no LLM, no side effects beyond ledger appends. Rollback = proposal-only mode:
delete the ledger file and unset the flag; nothing else depends on it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

# Allow ``python cron/wave_metacognition.py`` in addition to package import.
if __package__ in (None, ""):
    _REPO_ROOT = Path(__file__).resolve().parent.parent
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))

SCHEMA = "wave-metacognition/v1"
SCOPE = "coding_wave"

KIND_ASSESSMENT = "wave_self_assessment"
KIND_SCAFFOLD = "wave_reliability_scaffold"
KIND_RESOLUTION = "proposal_resolution"

STATUS_PROPOSED = "proposed"
RESOLVED_STATUSES = ("rejected", "applied_by_operator", "superseded")

# n-gate + thresholds (B2 knobs, re-tuned for child-task outcomes: a coding wave is expected
# to land most children, so the scaffold fires at 20% failures, not B2's 15% score bucket).
MIN_TERMINAL = 10
FAILURE_RATE_THRESHOLD = 0.2
COOLDOWN_DAYS = 7
COOLDOWN_SECONDS = COOLDOWN_DAYS * 86400.0
TAIL_ROWS = 500

DECISION_HOOK_ENV = "HERMES_C06_DECISION_HOOK"
LEDGER_ENV = "HERMES_C06_LEDGER"
_FLAG_TRUE = {"1", "true", "yes", "on"}

SCAFFOLD_TEXT = (
    "Wave reliability scaffold (PROPOSED, C06 — advisory only): over the last coding waves, "
    "{n} of {terminal} terminal child decisions failed ({rate:.0%}; families: {families}). "
    "Treat wave dispatch accordingly: size waves to what the fleet can land, re-verify a "
    "failed child's goal before re-dispatching it, prefer one explicit retry with a narrowed "
    "goal over blind re-runs, and remember that dispatching nothing (abstention) is a valid "
    "decision when the evidence does not justify the spend. Unknowns stay unknown: a wave "
    "with no terminal evidence is never counted as a success."
)


def _ledger_path(ledger: Optional[Path] = None) -> Path:
    if ledger is not None:
        return Path(ledger)
    override = os.getenv(LEDGER_ENV)
    if override:
        return Path(override)
    from hermes_constants import get_hermes_home

    return get_hermes_home().resolve() / "audit" / "coding_wave_proposals.jsonl"


def _now_iso() -> str:
    from hermes_time import now as _hermes_now

    return _hermes_now().isoformat()


def _read_rows(ledger: Path) -> list[dict[str, Any]]:
    """Read the ledger (bounded tail). Malformed lines are skipped and counted — never
    reinterpreted as data (honesty): the count surfaces in ``sweep``'s result."""
    rows: list[dict[str, Any]] = []
    if not ledger.is_file():
        return rows
    try:
        lines = ledger.read_text(encoding="utf-8", errors="replace").splitlines()[-TAIL_ROWS:]
    except OSError:
        return rows
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            rows.append({"malformed": True})
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _append(row: dict[str, Any], ledger: Path) -> None:
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _terminal(row: dict[str, Any]) -> bool:
    return row["outcome"] != "running"


def _failure_like(row: dict[str, Any]) -> bool:
    return row["outcome"] in ("failed", "stale", "exhausted")


def assess_wave(delegation_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Quantified self-assessment for one wave (delegation). Unknown stays unknown: with no
    terminal evidence ``failure_rate`` is ``None``, never 0."""
    from cron.delegate_telemetry import TERMINAL_FAILURE_OUTCOMES

    terminal = [r for r in rows if _terminal(r)]
    failed = [r for r in terminal if _failure_like(r)]
    families: dict[str, int] = {}
    for row in failed:
        family = row.get("failure_type") or "unknown"
        families[family] = families.get(family, 0) + 1
    return {
        "wave_id": delegation_id,
        "day": rows[0]["day"] if rows else None,
        "model": next((r["model"] for r in rows if r.get("model")), None),
        "dispatched": len(rows),
        "completed": sum(1 for r in terminal if r["outcome"] == "completed"),
        "failed": len(failed),
        "running": sum(1 for r in rows if not _terminal(r)),
        "terminal": len(terminal),
        "failure_rate": (len(failed) / len(terminal)) if terminal else None,
        "families": families,
        "failure_outcomes": sorted(TERMINAL_FAILURE_OUTCOMES),
    }


def _proposal_id(prefix: str, seed: dict[str, Any]) -> str:
    blob = json.dumps(seed, sort_keys=True).encode()
    return f"{prefix}_{hashlib.sha256(blob).hexdigest()[:12]}"


_TS_UNKNOWN = float("-inf")  # untimeable events sort before any known event time


def _event_ts(row: dict[str, Any]) -> Optional[float]:
    """Recorded event time of a ledger row as epoch seconds (a naive ts reads as local
    wall time, matching how rows are written), or ``None`` when absent/unparseable —
    unknown stays unknown, never fabricated (B2 lifecycle honesty)."""
    ts_text = str(row.get("ts") or "")
    if not ts_text:
        return None
    try:
        from datetime import datetime

        return datetime.fromisoformat(ts_text).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _open_scaffold(rows: list[dict[str, Any]], *, now_ts: Optional[float]) -> Optional[dict[str, Any]]:
    """Latest still-open (PROPOSED) scaffold, for cooldown dedup; ``now_ts`` bounds the window.

    Openness is event-time-ordered (B2 proposal-lifecycle pattern, FINDING-1): the
    effective latest lifecycle event per ``proposal_id`` — ``KIND_SCAFFOLD`` or
    ``KIND_RESOLUTION`` rows, ordered by recorded ``ts`` with file position as tiebreak —
    decides. Terminal status propagates: a resolution row (rejected /
    applied_by_operator / superseded) closes its own ``proposal_id`` only, so a resolved
    proposal is never re-emitted as an open scaffold by age alone within
    ``COOLDOWN_SECONDS``; a LATER-event-time PROPOSED scaffold row re-opens the id as a
    genuinely new instance (resolve-then-rediscuss). Untimeable rows order by file
    position among themselves but never supersede a known event time, and unknown
    statuses fail closed (never counted as proposed). An unparseable-ts scaffold that
    survives reconciliation is still treated as open (conservative cooldown)."""
    import time as _time

    if now_ts is None:
        now_ts = _time.time()
    latest: dict[str, tuple[tuple[float, int], dict[str, Any]]] = {}
    for pos, row in enumerate(rows):
        if row.get("malformed") or row.get("kind") not in (KIND_SCAFFOLD, KIND_RESOLUTION):
            continue
        pid = row.get("proposal_id")
        if not pid:
            continue
        ts = _event_ts(row)
        key = (_TS_UNKNOWN if ts is None else ts, pos)
        prev = latest.get(pid)
        if prev is None or key > prev[0]:
            latest[pid] = (key, row)
    best: Optional[dict[str, Any]] = None
    best_key: Optional[tuple[float, int]] = None
    for key, row in latest.values():
        if row.get("kind") != KIND_SCAFFOLD or row.get("status") != STATUS_PROPOSED:
            continue  # terminal / non-proposed latest event: closed (fails closed)
        if best_key is None or key > best_key:
            best, best_key = row, key
    if best is None:
        return None
    ts_text = str(best.get("ts") or "")
    try:
        # ISO-8601 with offset or naive-local: both parse via fromisoformat; naive
        # .timestamp() interprets as local wall time, matching how rows are written.
        from datetime import datetime

        age = now_ts - datetime.fromisoformat(ts_text).timestamp()
        if 0 <= age <= COOLDOWN_SECONDS:
            return best
    except (TypeError, ValueError):
        return best  # unparseable ts: treat as still-open (conservative cooldown)
    return None


def sweep(
    ledger: Optional[Path] = None, *, cache_dir: Optional[Path] = None,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Collect durable telemetry, then write PROPOSED-only assessments for unseen waves and
    evaluate the n-gated scaffold gate. Emits nothing (and says why) when the gate does not
    pass — never an empty success. ``cache_dir`` is a test/CLI hook; default scans the real
    delegation cache (read-only)."""
    if now_ts is None:
        import time as _time

        now_ts = _time.time()
    ledger_path = _ledger_path(ledger)
    existing = _read_rows(ledger_path)
    malformed = sum(1 for r in existing if r.get("malformed"))

    from cron import delegate_telemetry

    delegate_telemetry.collect(cache_dir)
    by_wave: dict[str, list[dict[str, Any]]] = {}
    for row in delegate_telemetry.list_rows():
        by_wave.setdefault(str(row["deleg_id"]), []).append(row)

    known = {r.get("wave_id") for r in existing if r.get("kind") == KIND_ASSESSMENT}
    assessments: list[dict[str, Any]] = []
    for wave_id in sorted(by_wave):
        if wave_id in known:
            continue
        assessment = assess_wave(wave_id, by_wave[wave_id])
        row = {
            "schema": SCHEMA, "scope": SCOPE, "ts": _now_iso(),
            "kind": KIND_ASSESSMENT, "status": STATUS_PROPOSED,
            "proposal_id": f"wss_{wave_id}", "wave_id": wave_id,
            "assessment": assessment,
        }
        _append(row, ledger_path)
        assessments.append(row)

    # Gate over ALL terminal decisions (not just unseen waves): the scaffold is about fleet
    # reliability, so the evidence base is cumulative.
    all_rows = [r for rows in by_wave.values() for r in rows]
    terminal = [r for r in all_rows if _terminal(r)]
    failed = [r for r in terminal if _failure_like(r)]
    rate = (len(failed) / len(terminal)) if terminal else None
    gate = {
        "min_terminal": MIN_TERMINAL, "n_terminal": len(terminal),
        "failure_rate": rate, "threshold": FAILURE_RATE_THRESHOLD,
        "passed": bool(terminal) and len(terminal) >= MIN_TERMINAL,
    }
    scaffold: dict[str, Any] = {"emitted": False, "reason": "no_data"}
    if not terminal:
        scaffold = {"emitted": False, "reason": "no_data"}
    elif len(terminal) < MIN_TERMINAL:
        scaffold = {"emitted": False, "reason": "n_gate", "n_terminal": len(terminal)}
    elif rate is None or rate < FAILURE_RATE_THRESHOLD:
        scaffold = {"emitted": False, "reason": "below_threshold", "failure_rate": rate}
    else:
        open_proposal = _open_scaffold(existing, now_ts=now_ts)
        if open_proposal is not None:
            scaffold = {"emitted": False, "reason": "cooldown",
                        "proposal_id": open_proposal.get("proposal_id")}
        else:
            families: dict[str, int] = {}
            for row in failed:
                family = row.get("failure_type") or "unknown"
                families[family] = families.get(family, 0) + 1
            evidence = {
                "n_terminal": len(terminal), "failed": len(failed),
                "failure_rate": rate, "families": families,
                "per_wave": [
                    {"wave_id": r["wave_id"], "day": r["day"], "dispatched": r["dispatched"],
                     "completed": r["completed"], "failed": r["failed"],
                     "failure_rate": r["failure_rate"]}
                    for r in (assess_wave(w, rows) for w, rows in sorted(by_wave.items()))
                ],
            }
            proposal_id = _proposal_id("wrs", evidence)
            row = {
                "schema": SCHEMA, "scope": SCOPE, "ts": _now_iso(),
                "kind": KIND_SCAFFOLD, "status": STATUS_PROPOSED, "proposal_id": proposal_id,
                "gate": {"min_terminal": MIN_TERMINAL, "n_terminal": len(terminal),
                         "failure_rate": rate, "threshold": FAILURE_RATE_THRESHOLD},
                "scaffold_text": SCAFFOLD_TEXT.format(
                    n=len(failed), terminal=len(terminal), rate=rate,
                    families=", ".join(f"{k}={v}" for k, v in sorted(families.items())) or "none"),
                "evidence": evidence,
            }
            _append(row, ledger_path)
            scaffold = {"emitted": True, "reason": "gate_passed", "proposal_id": proposal_id}

    return {"assessments": assessments, "gate": gate, "scaffold": scaffold,
            "ledger": str(ledger_path), "malformed_lines_skipped": malformed}


def decision_hook_active() -> bool:
    """Default OFF. Only an explicit true-ish value arms the decide-time read path; a garbage
    value is OFF, not ON (fail closed, like B2)."""
    return os.getenv(DECISION_HOOK_ENV, "").strip().lower() in _FLAG_TRUE


def active_scaffold(ledger: Optional[Path] = None, *, now_ts: Optional[float] = None) -> Optional[dict[str, Any]]:
    """Decide-time read path. Flag OFF (default) → ``None``: decide-time behavior is
    byte-identical to pre-C06. Flag ON → the latest still-open scaffold proposal, or ``None``.
    This NEVER activates anything — it only surfaces an advisory for a human or caller that
    already opted in."""
    if not decision_hook_active():
        return None
    rows = [r for r in _read_rows(_ledger_path(ledger)) if not r.get("malformed")]
    proposal = _open_scaffold(rows, now_ts=now_ts)
    if proposal is None:
        return None
    return {
        "proposal_id": proposal.get("proposal_id"),
        "kind": proposal.get("kind"),
        "status": proposal.get("status"),
        "ts": proposal.get("ts"),
        "scaffold_text": proposal.get("scaffold_text"),
        "evidence": proposal.get("evidence"),
    }


def resolve_proposal(
    proposal_id: str, status: str, *, ledger: Optional[Path] = None, by: str = "operator",
    reason: Optional[str] = None,
) -> dict[str, Any]:
    """Operator-only resolution. Guarded: an unknown/PROPOSED status raises ``ValueError``
    (nothing silently rewrites the ledger). Appends a resolution row; the original proposal
    row is never edited. Terminal status propagates: the resolution closes its id for
    cooldown/advisory purposes in event-time order, freeing a NEW scaffold proposal."""
    status = str(status or "").strip()
    if status not in RESOLVED_STATUSES:
        raise ValueError(f"status must be one of {RESOLVED_STATUSES}")
    row = {
        "schema": SCHEMA, "scope": SCOPE, "ts": _now_iso(),
        "kind": KIND_RESOLUTION, "status": status,
        "proposal_id": str(proposal_id), "resolved_by": by,
        "reason": reason,
    }
    _append(row, _ledger_path(ledger))
    return {"resolved": True, "proposal_id": str(proposal_id), "status": status}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write PROPOSED-only wave self-assessments + n-gated reliability scaffold "
                    "from durable coding-wave telemetry.")
    parser.add_argument("--ledger", help="proposals ledger override (default <hermes_home>/audit/coding_wave_proposals.jsonl)")
    parser.add_argument("--json", dest="as_json", action="store_true", help="emit the sweep result as JSON")
    args = parser.parse_args(argv)

    result = sweep(Path(args.ledger) if args.ledger else None)
    hook = "on" if decision_hook_active() else "off"
    if args.as_json:
        print(json.dumps({**result, "decision_hook": hook}, indent=2))
        return 0
    scaffold = result["scaffold"]
    print("[wave-metacognition] hook={hook} assessments_new={n} "
          "scaffold={emitted} reason={reason}".format(
              hook=hook, n=len(result["assessments"]),
              emitted=scaffold["emitted"], reason=scaffold["reason"]))
    gate = result["gate"]
    rate = gate["failure_rate"]
    print("[wave-metacognition] gate n_terminal={n_terminal}/{min_terminal} "
          "failure_rate={rate} threshold={threshold}".format(
              **gate, rate=f"{rate:.0%}" if rate is not None else "unknown"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
