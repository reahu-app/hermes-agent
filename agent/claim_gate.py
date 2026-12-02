"""N-gated claim gate for non-trading actions (HR C07 ADAPT).

Ports the trading metacognition B2 n-gate discipline (``D:/apps/binance-agent/metacognition.py``)
to claims and assertions about any action: below the sample-size threshold a claim is emitted as
``unknown`` — recorded, visible, and explicitly NOT accepted — and nothing below the threshold can
ever land as ``accepted``. Above the threshold a claim still needs evidence to be accepted; an
evidence-less claim above the threshold is ``proposed``. ``None``/garbage ``n`` counts as 0
(unknown sample size is not a passing sample size).

Shape mirrors ``metacognition.propose_for_agent``: every call appends one PROPOSED-or-better row
to an append-only JSONL ledger with the gate echo (``{'min_n', 'n', 'passed'}``), and nothing here
auto-activates anything — the record's ``activated`` stays ``False`` by construction. Resolution
past what the evidence supports is operator work, never this loop's.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Optional

from hermes_constants import get_hermes_home
from hermes_time import now as _hermes_now

SCHEMA = "hermes.claim_gate/1"
#: Same threshold the trading metacognition n-gate uses (B2: n >= 10 per agent).
DEFAULT_MIN_N = 10

STATUS_UNKNOWN = "unknown"
STATUS_PROPOSED = "proposed"
STATUS_ACCEPTED = "accepted"
STATUSES = (STATUS_UNKNOWN, STATUS_PROPOSED, STATUS_ACCEPTED)


def _parse_n(n: Any) -> int:
    """Parse a sample size; anything unparseable/absent is 0 (never a pass)."""
    if n is None:
        return 0
    try:
        value = int(n)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _claim_id(claim: str) -> str:
    return "cg-" + hashlib.sha1(
        json.dumps(str(claim or ""), sort_keys=True, default=str).encode()
    ).hexdigest()[:8]


def _scrub(text: str, limit: int = 500) -> str:
    value = str(text or "")
    try:
        from agent.redact import redact_sensitive_text

        value = redact_sensitive_text(value, force=True)  # persisted to disk: always scrub
    except Exception:
        pass
    return value[:limit]


def default_ledger() -> Path:
    return get_hermes_home().resolve() / "state" / "claim_gate.jsonl"


def gate_claim(
    claim: str,
    n: Any,
    *,
    evidence: Optional[Dict[str, Any]] = None,
    min_n: int = DEFAULT_MIN_N,
    source: Optional[str] = None,
    ledger: Optional[Path] = None,
    now: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate one claim against the n-gate and append ONE row to the append-only ledger.

    Returns ``{'emitted': True, 'reason': <why not accepted or None>, 'record': <row>}``:
      * ``n < min_n`` (or unparseable)        -> status ``unknown``,   reason ``n_gate``;
      * ``n >= min_n``, evidence present      -> status ``accepted``;
      * ``n >= min_n``, no evidence           -> status ``proposed``,  reason ``missing_evidence``.

    Never raises on data faults (the fault is carried as the reason); never auto-activates.
    """
    ledger = Path(ledger) if ledger else default_ledger()
    now = now or _hermes_now().isoformat()
    gate = {"min_n": int(min_n), "n": _parse_n(n), "passed": _parse_n(n) >= int(min_n)}
    evidence = dict(evidence) if evidence else None

    if not gate["passed"]:
        status, reason = STATUS_UNKNOWN, "n_gate"
    elif evidence:
        status, reason = STATUS_ACCEPTED, None
    else:
        status, reason = STATUS_PROPOSED, "missing_evidence"

    # Hard guard the headline invariant: below the threshold "accepted" is unreachable.
    if status == STATUS_ACCEPTED and not gate["passed"]:
        status, reason = STATUS_UNKNOWN, "n_gate"

    row = {
        "schema": SCHEMA,
        "claim_id": _claim_id(claim),
        "ts": now,
        "source": source or None,
        "claim": _scrub(claim),
        "n": gate["n"],
        "gate": gate,
        "evidence": evidence,
        "status": status,          # unknown | proposed | accepted — never anything below-gate
        "activated": False,        # no auto-activation, explicit
        "provenance": {"created_by": "claim_gate", "module": "agent.claim_gate"},
    }
    try:
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    except Exception as e:
        return {"emitted": False, "reason": f"ledger write fault: {e!r}", "record": None}
    return {"emitted": True, "reason": reason, "record": row}


def read_ledger(ledger: Optional[Path] = None, limit: int = 200) -> list[Dict[str, Any]]:
    """Return the last ``limit`` ledger rows (oldest first within the window)."""
    ledger = Path(ledger) if ledger else default_ledger()
    if not ledger.is_file():
        return []
    lines = [ln for ln in ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
    rows = []
    for ln in lines[-limit:]:
        try:
            rows.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return rows
