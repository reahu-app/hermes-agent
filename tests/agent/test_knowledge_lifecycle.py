"""Knowledge lifecycle registry (HR C05 EXTEND) — side-registry semantics.

Mirrors the MK kb_lifecycle test intent: honest untracked reporting,
reason-required state sets, guarded states/paths, registry round-trip.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from agent import knowledge_lifecycle as kl


@pytest.fixture()
def base(tmp_path):
    d = tmp_path / "surface"
    d.mkdir()
    (d / "a.md").write_text("doc a", encoding="utf-8")
    (d / "sub").mkdir()
    (d / "sub" / "b.md").write_text("doc b", encoding="utf-8")
    return d


def test_untracked_reported_never_inferred(base):
    rows = kl.list_states(base)                  # default glob is flat: *.md
    assert [r["path"] for r in rows] == ["a.md"]
    assert rows[0]["state"] == "untracked"
    assert rows[0]["set_by"] is None and rows[0]["reason"] is None
    deep = kl.list_states(base, glob="**/*.md")
    assert [r["state"] for r in deep] == ["untracked", "untracked"]


def test_set_and_roundtrip(base):
    row = kl.set_state(base, "a.md", "experimental", "initial registration",
                       set_by="uic-p3")
    assert row == {"path": "a.md", "state": "experimental", "set_by": "uic-p3",
                   "set_date": row["set_date"], "reason": "initial registration"}
    reg = kl.load_registry(base)
    assert reg["a.md"]["state"] == "experimental"
    data = json.loads((base / "lifecycle.json").read_text(encoding="utf-8"))
    assert data["schema"] == "knowledge-lifecycle-v1"
    assert data["states"] == list(kl.STATES)


def test_reason_required(base):
    with pytest.raises(ValueError, match="without a reason"):
        kl.set_state(base, "a.md", "candidate", "   ")


def test_invalid_state_refused(base):
    with pytest.raises(ValueError, match="state must be one of"):
        kl.set_state(base, "a.md", "accepted", "not a real state")


def test_nonexistent_file_refused(base):
    with pytest.raises(ValueError, match="nonexistent"):
        kl.set_state(base, "ghost.md", "experimental", "should fail")


def test_path_escape_refused(base):
    with pytest.raises(ValueError, match="escapes base"):
        kl.set_state(base, "../outside.md", "experimental", "escape attempt")
    assert not (base.parent / "outside.md").exists()


def test_glob_scopes_tracked_files(base):
    kl.set_state(base, "sub/b.md", "candidate", "sub-surface entry")
    flat = kl.summary(base)                      # default glob: *.md (flat)
    assert flat["n_files"] == 1 and flat["counts"]["untracked"] == 1
    deep = kl.summary(base, glob="**/*.md")      # recursive: sees the entry
    assert deep["n_files"] == 2
    assert deep["counts"]["candidate"] == 1
    assert deep["counts"]["experimental"] == 0
    assert deep["counts"]["untracked"] == 1


def test_registry_survives_reload_and_update(base):
    kl.set_state(base, "a.md", "experimental", "first")
    kl.set_state(base, "a.md", "candidate", "hardened; gate verified")
    reg = kl.load_registry(base)
    assert reg["a.md"]["state"] == "candidate"
    assert reg["a.md"]["reason"] == "hardened; gate verified"


def test_cli_list_and_summary(base, capsys):
    kl.set_state(base, "a.md", "experimental", "cli check")
    assert kl.main(["--base", str(base), "summary"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["counts"]["experimental"] == 1
    assert kl.main(["--base", str(base), "set", "sub/b.md", "validated",
                    "--reason", "operator validated", "--set-by", "operator"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["set"]["state"] == "validated"
    assert kl.main(["--base", str(base), "list", "--glob", "**/*.md"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {r["state"] for r in rows} == {"experimental", "validated"}


def test_cli_set_refusal_exit_code(base, capsys):
    assert kl.main(["--base", str(base), "set", "a.md", "candidate",
                    "--reason", ""]) == 2
    assert "refused" in capsys.readouterr().err
