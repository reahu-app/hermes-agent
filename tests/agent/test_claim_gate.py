"""N-gated claim gate (HR C07 ADAPT): claims below the n threshold are emitted as
UNKNOWN/proposed, never as accepted.

``agent.claim_gate`` ports the trading metacognition B2 n-gate discipline (``metacognition.py``:
``{'emitted': ..., 'reason': 'n_gate'}``, MIN_SCORED=10, PROPOSED-only rows, gate echo in the
record) to non-trading actions.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from agent import claim_gate as cg


def test_below_threshold_is_unknown_never_accepted(tmp_path):
    ledger = tmp_path / "claim_gate.jsonl"
    out = cg.gate_claim("the new poster hook doubles replies", 3, ledger=ledger)

    assert out["emitted"] is True
    assert out["reason"] == "n_gate"
    assert out["record"]["status"] == cg.STATUS_UNKNOWN
    assert out["record"]["gate"] == {"min_n": cg.DEFAULT_MIN_N, "n": 3, "passed": False}
    assert out["record"]["activated"] is False
    # The headline invariant: below the threshold, accepted is unreachable.
    assert out["record"]["status"] != cg.STATUS_ACCEPTED


def test_n_boundary_passes_at_min(tmp_path):
    ledger = tmp_path / "claim_gate.jsonl"
    evidence = {"wins": 6, "losses": 4, "metric": "reply_rate"}
    out = cg.gate_claim("hook A beats hook B on reply rate", 10, evidence=evidence,
                        ledger=ledger)

    assert out["reason"] is None
    assert out["record"]["status"] == cg.STATUS_ACCEPTED
    assert out["record"]["gate"]["passed"] is True
    assert out["record"]["activated"] is False  # even accepted rows never auto-activate


def test_above_threshold_without_evidence_is_proposed(tmp_path):
    ledger = tmp_path / "claim_gate.jsonl"
    out = cg.gate_claim("weekly posting beats daily", 25, evidence=None, ledger=ledger)

    assert out["record"]["status"] == cg.STATUS_PROPOSED
    assert out["reason"] == "missing_evidence"
    assert out["record"]["activated"] is False


def test_unknown_n_never_becomes_accepted(tmp_path):
    ledger = tmp_path / "claim_gate.jsonl"

    for bad_n in (None, "lots", "", -2, 0, float("nan")):
        out = cg.gate_claim("claim with an unusable n", bad_n, evidence={"note": "vibes"},
                            ledger=ledger)
        # A sample size we cannot parse is UNKNOWN, not a pass — "unknown never becomes
        # accepted/successful".
        assert out["record"]["status"] == cg.STATUS_UNKNOWN
        assert out["record"]["gate"]["n"] == 0
        assert out["record"]["gate"]["passed"] is False


def test_ledger_append_only_and_claim_id_stable(tmp_path):
    ledger = tmp_path / "claim_gate.jsonl"

    first = cg.gate_claim("workflow change cuts p95 latency", 2, ledger=ledger)
    second = cg.gate_claim("workflow change cuts p95 latency", 2, ledger=ledger, source="bench")
    cg.gate_claim("different claim entirely", 12, evidence={"n": 12}, ledger=ledger)

    rows = cg.read_ledger(ledger)
    assert len(rows) == 3
    assert rows[0]["claim_id"] == rows[1]["claim_id"] == first["record"]["claim_id"]
    assert rows[2]["claim_id"] != rows[0]["claim_id"]
    # append-only: the first record is untouched by later writes
    assert rows[0]["source"] is None and rows[1]["source"] == "bench"
    # every row carries the gate echo
    assert all(set(r["gate"]) == {"min_n", "n", "passed"} for r in rows)


def test_min_n_override_and_scrubbed_claim_text(tmp_path):
    ledger = tmp_path / "claim_gate.jsonl"

    out = cg.gate_claim("claim id api_key=sk-SECRET1234567890ABCDEF", 5, min_n=5,
                        evidence={"n": 5, "note": "stricter operator gate"},
                        ledger=ledger)
    assert out["record"]["status"] == cg.STATUS_ACCEPTED  # meets the stricter custom gate

    out2 = cg.gate_claim("claim id api_key=sk-SECRET1234567890ABCDEF", 4, min_n=5, ledger=ledger)
    assert out2["record"]["status"] == cg.STATUS_UNKNOWN
    # persisted text is redacted, not the raw secret
    persisted = json.loads(ledger.read_text(encoding="utf-8").splitlines()[0])
    assert "sk-SECRET1234567890ABCDEF" not in persisted["claim"]


def test_read_ledger_missing_file(tmp_path):
    assert cg.read_ledger(tmp_path / "nope.jsonl") == []
