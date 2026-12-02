"""Causal chains: observed symptom → inspected cause → verified fix → evidence path.

HR C04 EXTEND: ``agent.causal_chains`` records debugging causal chains as deduplicated SQLite
artifacts using the ``cron.incidents`` store idioms (sig dedup, one chain per symptom, evidence-
gated advancement, evidence-path required before ``verified``).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from agent import causal_chains as cc


def _row(mod, chain_id):
    row = mod.get_chain(chain_id)
    assert row is not None, f"chain {chain_id} missing"
    return row


def _point_db(monkeypatch, tmp_path):
    monkeypatch.setattr(cc, "CAUSAL_DB_FILE", tmp_path / "state" / "causal_chains.db")
    return cc


def test_observed_chain_created_and_rescan_dedups(monkeypatch, tmp_path):
    mod = _point_db(monkeypatch, tmp_path)

    chain_id, stage = mod.record_chain("syst-debugging", "TypeError: NoneType has no attr 'x' (retry in 30s)")
    assert stage == "observed"
    assert chain_id == _row(mod, chain_id)["id"]
    first = _row(mod, chain_id)
    assert first["stage"] == "observed"
    assert first["inspected_at"] is None
    assert first["verified_at"] is None

    # Same source + same (duration-masked) symptom: same chain, no duplicate, refresh.
    chain_id2, stage2 = mod.record_chain("syst-debugging", "TypeError: NoneType has no attr 'x' (retry in 61s)")
    assert chain_id2 == chain_id
    assert stage2 == "observed"
    assert mod.count_chains() == 1
    again = _row(mod, chain_id)
    assert again["last_seen_at"] >= first["last_seen_at"]
    assert again["first_seen_at"] == first["first_seen_at"]


def test_cause_advances_to_inspected(monkeypatch, tmp_path):
    mod = _point_db(monkeypatch, tmp_path)

    chain_id, stage = mod.record_chain("postmortem", "cron job silently skipped")
    assert stage == "observed"

    chain_id, stage = mod.record_chain(
        "postmortem", "cron job silently skipped",
        cause="dead-letter retry swallowed the exception before the scheduler saw it")
    assert stage == "inspected"
    row = _row(mod, chain_id)
    assert row["stage"] == "inspected"
    assert row["inspected_at"] is not None
    assert "swallowed the exception" in row["cause"]


def test_fix_plus_evidence_advances_to_verified(monkeypatch, tmp_path):
    mod = _point_db(monkeypatch, tmp_path)

    mod.record_chain("session", "duplicate spend rows")
    chain_id, stage = mod.record_chain(
        "session", "duplicate spend rows",
        cause="idempotency key missing on the insert path",
        fix="add a UNIQUE constraint on (day, sku)",
        evidence_path="D:/tools/hermes-knowledge/uic/drafts/slice3-hermes-validate.md",
    )
    assert stage == "verified"
    row = _row(mod, chain_id)
    assert row["verified_at"] is not None
    assert row["inspected_at"] is not None
    assert mod.count_chains(stage="verified") == 1


def test_fix_without_evidence_path_never_verifies(monkeypatch, tmp_path):
    mod = _point_db(monkeypatch, tmp_path)

    chain_id, stage = mod.record_chain(
        "session", "flag reads as ON when it was never set",
        cause="unknown env name silently fell back to False",
        fix="KeyError typo guard added",
        evidence_path=None,
    )
    # "unknown" never becomes "successful": a fix with no evidence path stays inspected.
    assert stage == "inspected"
    row = _row(mod, chain_id)
    assert row["stage"] == "inspected"
    assert row["verified_at"] is None


def test_chains_never_regress(monkeypatch, tmp_path):
    mod = _point_db(monkeypatch, tmp_path)

    mod.record_chain(
        "session", "gateway double-delivered the ping",
        cause="acked event was not removed from the inbox before delivery",
        fix="ack-before-deliver ordering",
        evidence_path="AUDIT/shadow_observations.jsonl",
    )
    chain_id, _ = mod.record_chain("session", "gateway double-delivered the ping")  # no fields
    row = _row(mod, chain_id)
    assert row["stage"] == "verified"
    assert row["cause"] is not None and row["fix"] is not None

    # Even a re-observation with an empty cause/fix/evidence must not clear or regress it.
    chain_id, stage = mod.record_chain("session", "gateway double-delivered the ping")
    assert stage == "verified"


def test_changed_symptom_mints_new_chain(monkeypatch, tmp_path):
    mod = _point_db(monkeypatch, tmp_path)

    chain_id_a, _ = mod.record_chain("job", "timeout after 120s")
    chain_id_b, _ = mod.record_chain("job", "timeout after 120s but connection reset after handshake")
    assert chain_id_a != chain_id_b
    assert mod.count_chains() == 2


def test_list_get_count_and_invalid_stage(monkeypatch, tmp_path):
    mod = _point_db(monkeypatch, tmp_path)

    mod.record_chain("a", "symptom one")
    mod.record_chain("b", "symptom two", cause="cause two")
    mod.record_chain("c", "symptom three", cause="c3", fix="f3", evidence_path="e3")

    assert mod.count_chains() == 3
    assert mod.count_chains(stage="observed") == 1
    assert mod.count_chains(stage="inspected") == 1
    assert mod.count_chains(stage="verified") == 1
    rows = mod.list_chains(stage="verified")
    assert len(rows) == 1 and rows[0]["evidence_path"] == "e3"
    assert mod.list_chains(stage="not-a-stage") == []
    assert mod.get_chain("cc_missing_0000") is None
