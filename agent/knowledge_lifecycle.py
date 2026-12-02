"""Knowledge lifecycle registry (HR C05 EXTEND, UIC Phase 3).

Adopts the trading experimental/candidate/validated/rejected lifecycle
(the ``learn.py`` promotion-gate schema; MK port: ``research/kb_lifecycle.py``)
over Hermes-side knowledge surfaces WITHOUT touching the underlying files:

- knowledge docs  (default target: ``D:/tools/hermes-knowledge``)
- memories store  (``<hermes_home>/memories``)
- skill ledger    (the ``skills/`` tree of the hermes-agent repo)

State changes live ONLY in ``<base>/lifecycle.json`` (a side registry,
additive); no mass-relabeling, no default labels, no inference.

Schema (mirrors kb-lifecycle-v1):
    entry = {
      "path":     "<relative, forward slashes>",
      "state":    "experimental" | "candidate" | "validated" | "rejected",
      "set_by":   who set it (operator/agent name),
      "set_date": ISO date the state was set,
      "reason":   one line — REQUIRED; a state without a reason is refused
    }
Convention: a file with NO registry entry is 'untracked' and is reported as
such — the tool never writes or infers a default label for it. States are
bookkeeping only: NOTHING here promotes, activates, or changes behavior
(no consumer reads this registry on any execution path). Promotion is an
operator decision, the trading gate (EVOLUTION.md §2: >=10 samples, frozen
OOS slice, net-of-cost expectancy above the noise margin, gain > max
drawdown) stays the canonical promotion criterion.

Usage:
    python -m agent.knowledge_lifecycle --base <dir> list [--glob "*.md"]
    python -m agent.knowledge_lifecycle --base <dir> set <path> <state>
            --reason "..." [--set-by NAME]
    python -m agent.knowledge_lifecycle --base <dir> summary [--glob "*.md"]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

STATES = ("experimental", "candidate", "validated", "rejected")
TERMINAL_STATES = ("validated", "rejected")
REGISTRY_NAME = "lifecycle.json"


def registry_path(base: Path) -> Path:
    return Path(base) / REGISTRY_NAME


def load_registry(base: Path) -> dict[str, dict]:
    try:
        data = json.loads(registry_path(base).read_text(encoding="utf-8"))
        entries = data.get("entries", [])
    except (OSError, json.JSONDecodeError):
        entries = []
    return {e["path"]: e for e in entries if e.get("path")}


def save_registry(base: Path, reg: dict[str, dict]) -> None:
    registry_path(base).write_text(
        json.dumps({"schema": "knowledge-lifecycle-v1",
                    "states": list(STATES),
                    "convention": "untracked files are reported as untracked; "
                                  "no default label is written or inferred",
                    "entries": [reg[p] for p in sorted(reg)]},
                   indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _resolve_under(base: Path, rel: str) -> Path:
    """Resolve ``rel`` under ``base``; refuse escapes and absolute paths."""
    norm = str(rel).replace("\\", "/").lstrip("/")
    candidate = (Path(base) / norm).resolve()
    base_resolved = Path(base).resolve()
    if base_resolved not in candidate.parents and candidate != base_resolved:
        raise ValueError(f"path escapes base dir: {rel}")
    return candidate


def set_state(base: Path, path: str, state: str, reason: str,
              set_by: str | None = None) -> dict:
    if state not in STATES:
        raise ValueError(f"state must be one of {STATES}, got: {state!r}")
    if not (reason or "").strip():
        raise ValueError("refusing to set a lifecycle state without a reason "
                         "(a state without a reason is not honest bookkeeping)")
    norm = str(path).replace("\\", "/")
    target = _resolve_under(base, norm)
    if not target.is_file():
        raise ValueError(f"refusing to track a nonexistent file: {norm}")
    rel = target.resolve().relative_to(Path(base).resolve()).as_posix()
    reg = load_registry(base)
    reg[rel] = {"path": rel, "state": state,
                "set_by": set_by or "operator",
                "set_date": date.today().isoformat(),
                "reason": reason.strip()}
    save_registry(base, reg)
    return reg[rel]


def tracked_files(base: Path, glob: str = "*.md") -> list[str]:
    base_resolved = Path(base).resolve()
    return sorted(p.resolve().relative_to(base_resolved).as_posix()
                  for p in Path(base).glob(glob) if p.is_file())


def list_states(base: Path, glob: str = "*.md") -> list[dict]:
    reg = load_registry(base)
    rows = []
    for f in tracked_files(base, glob):
        e = reg.get(f)
        rows.append({"path": f,
                     "state": e["state"] if e else "untracked",
                     "set_by": e.get("set_by") if e else None,
                     "set_date": e.get("set_date") if e else None,
                     "reason": e.get("reason") if e else None})
    return rows


def summary(base: Path, glob: str = "*.md") -> dict:
    rows = list_states(base, glob)
    counts = {s: sum(1 for r in rows if r["state"] == s)
              for s in STATES + ("untracked",)}
    return {"schema": "knowledge-lifecycle-v1", "states": list(STATES),
            "base": str(Path(base).resolve()),
            "glob": glob, "n_files": len(rows), "counts": counts,
            "files": rows}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Knowledge lifecycle registry (side file; no behavior change).")
    ap.add_argument("--base", default=os.environ.get("UIC_KL_BASE") or os.getcwd(),
                    help="surface base dir (knowledge docs / memories / skills tree)")
    ap.add_argument("cmd", choices=("list", "set", "summary"))
    ap.add_argument("path", nargs="?")
    ap.add_argument("state", nargs="?", choices=STATES)
    ap.add_argument("--reason")
    ap.add_argument("--set-by")
    ap.add_argument("--glob", default="*.md")
    args = ap.parse_args(argv)
    base = Path(args.base)
    if args.cmd == "set":
        if not args.path or not args.state:
            ap.error("set requires <path> <state> --reason")
        try:
            row = set_state(base, args.path, args.state, args.reason or "",
                            set_by=args.set_by)
        except ValueError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
        sys.stdout.write(json.dumps({"set": row}, indent=2, ensure_ascii=False) + "\n")
    elif args.cmd == "summary":
        sys.stdout.write(json.dumps(summary(base, args.glob), indent=2,
                                    ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(json.dumps(list_states(base, args.glob), indent=2,
                                    ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
