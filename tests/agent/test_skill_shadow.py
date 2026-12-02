"""p8 shadow-mode port (HR C08 ADAPT): skill/workflow changes run shadow — flag default OFF,
log-only, never auto-promotes.

``agent.skill_shadow`` mirrors the trading phase-8 discipline: ``p8_flags``-style registry
(default OFF, unknown names KeyError, shadow law enforced) plus ``p8_shadow_runner``-style
hash-chained log-only observations.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from agent import skill_shadow as ss
import pytest


def _read(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def test_flag_defaults_off_and_unknown_name_raises():
    # Default (empty env): both flags OFF — dark by construction.
    state = ss.enforce_law(env={})
    assert state == {"UIC_SKILL_SHADOW": False, "UIC_SKILL_SHADOW_PROMOTE": False}
    # Typo guard: an unknown flag name is a loud KeyError, never a silently-False flag.
    with pytest.raises(KeyError):
        ss.enabled("UIC_SKILL_SHADOWS", env={})


def test_flag_off_zero_footprint(monkeypatch, tmp_path):
    monkeypatch.setenv("UIC_SKILL_SHADOW", "")  # default dark
    obs_path = tmp_path / "obs.jsonl"
    calls = {"baseline": 0, "candidate": 0}

    def baseline(work):
        calls["baseline"] += 1
        return f"live:{work}"

    def candidate(work):
        calls["candidate"] += 1
        return f"proposed:{work}"

    result = ss.run_shadow(baseline, candidate, "task", observations=obs_path)

    assert result == "live:task"
    assert calls == {"baseline": 1, "candidate": 0}  # candidate never even ran
    assert not obs_path.exists()  # zero footprint: no shadow artifacts at all


def test_shadow_on_returns_baseline_unchanged_and_records_log_only(tmp_path):
    env = {"UIC_SKILL_SHADOW": "1"}
    obs_path = tmp_path / "obs.jsonl"

    def baseline(work):
        return {"status": "delivered", "to": work}

    def candidate(work):
        return {"status": "would-deliver", "to": work.upper()}

    result = ss.run_shadow(baseline, candidate, "rick", label="workflow-v2",
                           observations=obs_path, env=env)

    # The caller keeps the LIVE result; the candidate's result is never substituted.
    assert result == {"status": "delivered", "to": "rick"}
    rows = _read(obs_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["mode"] == "LOG_ONLY"
    assert row["would_promote"] is False  # hard-coded: never auto-promotes
    assert row["flags"] == {"UIC_SKILL_SHADOW": True, "UIC_SKILL_SHADOW_PROMOTE": False}
    assert row["candidate_result"] == {"status": "would-deliver", "to": "RICK"}
    assert row["baseline_result"] == {"status": "delivered", "to": "rick"}
    assert row["prev_hash"] == "GENESIS"


def test_hash_chain_chains_observations(tmp_path):
    env = {"UIC_SKILL_SHADOW": "1"}
    obs_path = tmp_path / "obs.jsonl"

    for i in range(3):
        ss.run_shadow(lambda i=i: f"live{i}", lambda i=i: f"prop{i}",
                      observations=obs_path, env=env, label=f"tick{i}")

    rows = _read(obs_path)
    assert [r["label"] for r in rows] == ["tick0", "tick1", "tick2"]
    assert rows[0]["prev_hash"] == "GENESIS"
    assert rows[1]["prev_hash"] == rows[0]["hash"]
    assert rows[2]["prev_hash"] == rows[1]["hash"]
    assert len(rows[2]["hash"]) == 64


def test_candidate_crash_never_breaks_the_real_path(tmp_path):
    env = {"UIC_SKILL_SHADOW": "1"}
    obs_path = tmp_path / "obs.jsonl"

    def baseline():
        return "live-ok"

    def candidate():
        raise ValueError("proposed change exploded")

    result = ss.run_shadow(baseline, candidate, observations=obs_path, env=env)
    assert result == "live-ok"  # the real path is untouched
    row = _read(obs_path)[0]
    assert row["candidate_error"] is not None and "proposed change exploded" in row["candidate_error"]
    assert row["candidate_result"] is None


def test_promote_flag_is_a_trap_and_runs_nothing(monkeypatch, tmp_path):
    obs_path = tmp_path / "obs.jsonl"
    calls = {"baseline": 0}

    def baseline():
        calls["baseline"] += 1
        return "live"

    # Any truthy promote value raises the shadow law error — promotion has no env path.
    with pytest.raises(ss.ShadowLawError):
        ss.run_shadow(baseline, lambda: "prop", observations=obs_path,
                      env={"UIC_SKILL_SHADOW": "1", "UIC_SKILL_SHADOW_PROMOTE": "1"})
    with pytest.raises(ss.ShadowLawError):
        ss.run_shadow(baseline, lambda: "prop", observations=obs_path,
                      env={"UIC_SKILL_SHADOW_PROMOTE": "yes"})

    assert calls == {"baseline": 0}  # nothing ran
    assert not obs_path.exists()
    # Falsey spellings stay OFF without error.
    assert ss.enforce_law(env={"UIC_SKILL_SHADOW_PROMOTE": "0"})["UIC_SKILL_SHADOW_PROMOTE"] is False


def test_shadow_reads_env_without_polluting(monkeypatch, tmp_path):
    # Explicit env dict wins; os.environ is irrelevant.
    monkeypatch.setenv("UIC_SKILL_SHADOW", "1")
    obs_path = tmp_path / "obs.jsonl"
    result = ss.run_shadow(lambda: "live", lambda: "prop", observations=obs_path, env={})
    assert result == "live"
    assert not obs_path.exists()  # explicit OFF env beats the ambient ON env
