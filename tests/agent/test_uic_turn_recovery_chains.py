"""Regression tests for UIC causal-chain recording in the turn error path.

Covers agent/turn_api_error.py::_record_uic_chain (the producer side of the
§6 one-shared-path): default OFF, fail-open, honest stage semantics, and the
pre-classification recovery trigger inside handle_api_error.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import agent.turn_api_error as tae
import agent.uic_context as uic


def _point_db(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "agent.causal_chains.CAUSAL_DB_FILE", tmp_path / "state" / "causal_chains.db"
    )


def test_chain_flag_default_off_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv(uic.CHAIN_ENV_FLAG, raising=False)
    _point_db(tmp_path, monkeypatch)
    tae._record_uic_chain("recover_before_classification", RuntimeError("boom"))
    assert not (tmp_path / "state" / "causal_chains.db").exists()


def test_unclassified_error_stays_observed(tmp_path, monkeypatch):
    monkeypatch.setenv(uic.CHAIN_ENV_FLAG, "1")
    _point_db(tmp_path, monkeypatch)
    from agent.causal_chains import count_chains

    tae._record_uic_chain(
        "recover_before_classification", ConnectionError("conn refused")
    )
    assert count_chains() == 1
    assert count_chains(stage="observed") == 1
    assert count_chains(stage="inspected") == 0


def test_classified_error_advances_to_inspected(tmp_path, monkeypatch):
    monkeypatch.setenv(uic.CHAIN_ENV_FLAG, "1")
    _point_db(tmp_path, monkeypatch)
    from agent.causal_chains import count_chains

    classified = SimpleNamespace(reason="server_error", status_code=503)
    tae._record_uic_chain(
        "recover_after_classification",
        RuntimeError("x"),
        classified=classified,
        fix="recover_after_classification",
    )
    assert count_chains(stage="inspected") == 1


def test_chain_record_is_fail_open(tmp_path, monkeypatch):
    monkeypatch.setenv(uic.CHAIN_ENV_FLAG, "1")
    _point_db(tmp_path, monkeypatch)

    def boom(**_kwargs):
        raise RuntimeError("synthetic telemetry failure")

    monkeypatch.setattr("agent.causal_chains.record_chain", boom)
    # Must not raise: telemetry never breaks recovery.
    tae._record_uic_chain("recover_before_classification", RuntimeError("x"))


def test_handle_api_error_pre_classification_trigger(monkeypatch):
    calls = []
    monkeypatch.setattr(
        tae,
        "_record_uic_chain",
        lambda trigger, api_error, classified=None, fix=None: calls.append(trigger),
    )
    monkeypatch.setattr(
        tae,
        "recover_before_classification",
        lambda agent, api_error, **_kwargs: (True, agent.active_system_prompt),
    )
    agent = SimpleNamespace(thinking_callback=None, active_system_prompt=None)
    verdict = tae.handle_api_error(
        agent,
        api_error=ConnectionError("boom"),
        _retry=None,
        thinking_spinner=None,
        messages=[],
        api_messages=[],
        api_kwargs={},
        system_message=None,
        active_system_prompt=None,
        conversation_history=None,
        approx_tokens=0,
        retry_count=0,
        max_retries=1,
        compression_attempts=0,
        max_compression_attempts=0,
        api_call_count=0,
        api_request_id="req-1",
        api_start_time=0.0,
        effective_task_id="task-1",
        turn_id="turn-1",
    )
    assert verdict is not None
    assert calls == ["recover_before_classification"]
