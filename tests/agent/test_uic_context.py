"""Regression tests for the UIC shared context-injection path.

Covers agent/uic_context.py (the §6 one-shared-path surface): default OFF,
per-section fail-open, honest absence, and the single injection site in
build_system_prompt_parts' volatile tier.
"""

import json
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import agent.uic_context as uic
import cron.wave_metacognition as wave_meta
from agent.system_prompt import build_system_prompt_parts


def _make_agent(**overrides):
    """Mirror of tests/agent/test_system_prompt.py::_make_agent."""
    base = dict(
        load_soul_identity=False,
        skip_context_files=False,
        valid_tool_names=[],
        _task_completion_guidance=False,
        _tool_use_enforcement=False,
        _environment_probe=False,
        _kanban_worker_guidance="",
        _memory_store=None,
        _memory_manager=None,
        model="",
        provider="",
        platform="",
        pass_session_id=False,
        session_id="",
        _emit_status=lambda *_args, **_kwargs: None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@contextmanager
def _hermetic_prompt_patches():
    """Silence the external prompt surfaces the existing tests patch."""
    with (
        patch("agent.prompt_builder.load_soul_md", return_value=""),
        patch("agent.prompt_builder.build_environment_hints", return_value=""),
        patch("agent.prompt_builder.build_context_files_prompt", return_value=""),
    ):
        yield


def _silence_all_surfaces(tmp_path, monkeypatch):
    """Point every section at absent paths so honest absence yields None."""
    monkeypatch.delenv(uic.OPS_CACHE_ENV, raising=False)
    monkeypatch.delenv(uic.KL_BASE_ENV, raising=False)
    monkeypatch.delenv("HERMES_C06_DECISION_HOOK", raising=False)
    monkeypatch.setattr(uic, "OPS_FORECAST_CACHE", tmp_path / "state" / "ops_forecast.json")
    monkeypatch.setattr(uic, "UIC_SCAFFOLD_LEDGER", tmp_path / "audit" / "wave.jsonl")
    monkeypatch.setattr(
        "agent.causal_chains.CAUSAL_DB_FILE", tmp_path / "state" / "causal_chains.db"
    )


def test_context_flag_default_off(tmp_path, monkeypatch):
    monkeypatch.delenv(uic.ENV_FLAG, raising=False)
    assert uic.uic_context_enabled() is False
    assert uic.build_uic_context() is None


def test_context_flag_truthy_parsing(monkeypatch):
    for value in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv(uic.ENV_FLAG, value)
        assert uic.env_flag_enabled(uic.ENV_FLAG) is True
    for value in ("", "0", "garbage", "off"):
        monkeypatch.setenv(uic.ENV_FLAG, value)
        assert uic.env_flag_enabled(uic.ENV_FLAG) is False


def test_enabled_with_no_surfaces_returns_none(tmp_path, monkeypatch):
    monkeypatch.setenv(uic.ENV_FLAG, "1")
    _silence_all_surfaces(tmp_path, monkeypatch)
    assert uic.build_uic_context() is None


def _write_ops_cache(path, *, generated_ts, ttl_s=3600, stale_drop_s=7200, forecast):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "hermes.ops_forecast/1",
        "generated_ts": generated_ts,
        "ttl_s": ttl_s,
        "stale_drop_s": stale_drop_s,
        "forecast": forecast,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_fresh_ops_forecast_renders(tmp_path, monkeypatch):
    monkeypatch.setenv(uic.ENV_FLAG, "1")
    monkeypatch.delenv(uic.OPS_CACHE_ENV, raising=False)
    cache = tmp_path / "state" / "ops_forecast.json"
    monkeypatch.setattr(uic, "OPS_FORECAST_CACHE", cache)
    forecast = {
        "status": "ok",
        "n_days": 9,
        "window": {"first": "2026-11-25", "last": "2026-12-03"},
        "next_day_dispatches": {"point": 12.5, "trend": "flat"},
        "completion_rate": 0.92,
        "failure_families": {"network": 3, "auth": 1},
    }
    _write_ops_cache(cache, generated_ts=time.time(), forecast=forecast)
    block = uic.build_uic_context()
    assert block is not None
    assert block.startswith("## Applicable Universal Capabilities")
    assert "next-day dispatches ~12.5" in block
    assert "completion rate 0.92" in block
    assert "Failure families: network 3, auth 1" in block


def test_insufficient_data_forecast_is_honest(tmp_path, monkeypatch):
    monkeypatch.setenv(uic.ENV_FLAG, "1")
    monkeypatch.delenv(uic.OPS_CACHE_ENV, raising=False)
    cache = tmp_path / "state" / "ops_forecast.json"
    monkeypatch.setattr(uic, "OPS_FORECAST_CACHE", cache)
    _write_ops_cache(
        cache,
        generated_ts=time.time(),
        forecast={"status": "insufficient_data", "n_days": 4, "min_days": 10},
    )
    block = uic.build_uic_context()
    assert block is not None
    assert "insufficient data (4 distinct days < min 10)" in block
    assert "no numeric forecast claimed" in block


def test_stale_ops_cache_is_omitted(tmp_path, monkeypatch):
    monkeypatch.setenv(uic.ENV_FLAG, "1")
    monkeypatch.delenv(uic.OPS_CACHE_ENV, raising=False)
    cache = tmp_path / "state" / "ops_forecast.json"
    monkeypatch.setattr(uic, "OPS_FORECAST_CACHE", cache)
    _write_ops_cache(cache, generated_ts=time.time() - 6 * 3600, forecast={"status": "ok"})
    assert uic.build_uic_context() is None


def _fake_proposal():
    filler = "filler " * 60
    return {
        "proposal_id": "wss_test1",
        "kind": wave_meta.KIND_SCAFFOLD,
        "status": wave_meta.STATUS_PROPOSED,
        "ts": "2026-12-04T00:00:00+00:00",
        "scaffold_text": "line one\nline two " + filler,
        "evidence": None,
    }


def test_scaffold_renders_only_when_producer_opted_in(monkeypatch):
    monkeypatch.setenv(uic.ENV_FLAG, "1")
    monkeypatch.setattr(
        wave_meta, "active_scaffold", lambda ledger=None, **_kw: _fake_proposal()
    )
    block = uic.build_uic_context()
    assert block is not None
    assert "wss_test1" in block
    assert "NOT activated" in block
    assert "line one line two" in block  # newlines collapsed onto one line


def test_scaffold_omitted_while_c06_hook_off(tmp_path, monkeypatch):
    # §12 preservation: with the producer module's own hook at its default
    # OFF and no override ledger, the UIC block must not surface scaffold
    # content even with HERMES_UIC_CONTEXT_ENABLED=1.
    monkeypatch.setenv(uic.ENV_FLAG, "1")
    _silence_all_surfaces(tmp_path, monkeypatch)
    assert uic.build_uic_context() is None


def test_chains_section_counts_recorded_chains(tmp_path, monkeypatch):
    monkeypatch.setenv(uic.ENV_FLAG, "1")
    monkeypatch.setenv(uic.CHAIN_ENV_FLAG, "1")
    _silence_all_surfaces(tmp_path, monkeypatch)
    from agent.causal_chains import count_chains, record_chain

    record_chain(
        source="turn_recovery",
        symptom="ConnectionError|boom",
        fix="recover_before_classification",
    )
    assert count_chains() == 1
    block = uic.build_uic_context()
    assert block is not None
    assert "Causal-chain debugging ledger" in block
    assert "1 chains" in block
    assert "observed 1" in block
    assert uic.CHAIN_ENV_FLAG in block


def test_chains_section_never_creates_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv(uic.ENV_FLAG, "1")
    db = tmp_path / "state" / "causal_chains.db"
    monkeypatch.setattr("agent.causal_chains.CAUSAL_DB_FILE", db)
    assert uic.build_uic_context() is None
    assert not db.exists()


def test_lifecycle_section_with_configured_base(tmp_path, monkeypatch):
    monkeypatch.setenv(uic.ENV_FLAG, "1")
    _silence_all_surfaces(tmp_path, monkeypatch)
    base = tmp_path / "kb"
    base.mkdir()
    (base / "note.md").write_text("# note\n", encoding="utf-8")
    monkeypatch.setenv(uic.KL_BASE_ENV, str(base))
    block = uic.build_uic_context()
    assert block is not None
    assert "Knowledge lifecycle" in block
    assert "untracked 1" in block


def test_fail_open_drops_only_failed_section(monkeypatch, tmp_path):
    monkeypatch.setenv(uic.ENV_FLAG, "1")
    _silence_all_surfaces(tmp_path, monkeypatch)
    monkeypatch.setattr(
        wave_meta, "active_scaffold", lambda ledger=None, **_kw: _fake_proposal()
    )

    def boom(cache, **_kwargs):
        raise RuntimeError("synthetic telemetry failure")

    monkeypatch.setattr("cron.ops_forecast.read_cache", boom)
    block = uic.build_uic_context()
    assert block is not None
    assert "wss_test1" in block  # healthy section still renders
    assert "Ops load forecast" not in block  # failed section dropped, no raise


def test_injection_site_flag_off_leaves_volatile_unchanged(monkeypatch):
    monkeypatch.delenv(uic.ENV_FLAG, raising=False)
    agent = _make_agent()
    with _hermetic_prompt_patches():
        parts = build_system_prompt_parts(agent)
    assert "Applicable Universal Capabilities" not in parts["volatile"]


def test_injection_site_appends_block_when_enabled(monkeypatch):
    monkeypatch.setenv(uic.ENV_FLAG, "1")
    monkeypatch.setattr(
        "agent.uic_context.build_uic_context",
        lambda agent=None: "- UIC sentinel section",
    )
    agent = _make_agent()
    with _hermetic_prompt_patches():
        parts = build_system_prompt_parts(agent)
    assert "- UIC sentinel section" in parts["volatile"]
