"""Shadow-mode wrapper for skill/workflow changes (HR C08 ADAPT).

Ports the trading phase-8 shadow discipline (``p8_flags.py`` + ``p8_shadow_runner.py`` tick) to
proposed skill/workflow changes: a candidate change may be OBSERVED next to the live behavior, but
only as a log-only record — the caller keeps the live (baseline) result, nothing is auto-promoted,
and promotion has no env path at all.

Flags (all default OFF = dark, unknown names raise KeyError — a silently-False unknown flag would
look like a working dark launch when it is nothing at all):

* ``UIC_SKILL_SHADOW``         — log-only shadow comparison (the master).
* ``UIC_SKILL_SHADOW_PROMOTE`` — promotion trap flag: ANY truthy value raises ``ShadowLawError``.
  Promotion is operator-only and deliberately has no runtime switch; the flag exists so a script
  that tries to promote fails loudly instead of silently succeeding.

SHADOW LAW: while ``UIC_SKILL_SHADOW`` is on, the wrapper only observes. ``run_shadow`` executes
the baseline (real) callable and returns its result UNCHANGED, runs the candidate purely for the
record, and appends one hash-chained observation (flags echo, ``mode='LOG_ONLY'``,
``would_promote=False`` hard-coded) to an append-only JSONL audit file. If the candidate raises,
the fault is recorded and the baseline result still comes back — a broken shadow must never break
the real path. Flag OFF (the default) means zero footprint: no candidate run, no observation file.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

from hermes_constants import get_hermes_home

SCHEMA = "hermes.skill_shadow/1"

FLAG_DEFAULTS: Dict[str, bool] = {
    "UIC_SKILL_SHADOW": False,          # log-only shadow observation (master)
    "UIC_SKILL_SHADOW_PROMOTE": False,  # trap: promotion has no env path, ever
}

_TRUTHY = ("1", "true", "yes", "on")


class ShadowLawError(RuntimeError):
    """Raised when a flag combination violates the log-only shadow law."""


def enabled(name: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """Flag state: explicit env value wins (1/true/yes/on -> True, else False); unset falls back
    to the registry default. Unknown flag names raise KeyError (typo guard)."""
    env = os.environ if env is None else env
    if name not in FLAG_DEFAULTS:
        raise KeyError(f"unknown skill-shadow flag: {name}")
    if name not in env:
        return bool(FLAG_DEFAULTS[name])
    raw = str(env.get(name, "")).strip().lower()
    return raw in _TRUTHY


def enforce_law(env: Optional[Mapping[str, str]] = None) -> Dict[str, bool]:
    """Validate flag combinations. Returns the resolved state dict.

    Rules:
      * UIC_SKILL_SHADOW_PROMOTE truthy -> ShadowLawError (no env path to promotion, ever);
      * UIC_SKILL_SHADOW on is log-only by construction (nothing else is required or allowed).
    """
    state = {name: enabled(name, env) for name in FLAG_DEFAULTS}
    if state["UIC_SKILL_SHADOW_PROMOTE"]:
        raise ShadowLawError(
            "UIC_SKILL_SHADOW_PROMOTE is a trap flag: promotion is operator-only and has no "
            "runtime switch (shadow law)")
    return state


def default_observations_path() -> Path:
    return get_hermes_home().resolve() / "logs" / "skill_shadow" / "shadow_observations.jsonl"


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def _jsonable(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return str(value)


def _last_record(path: Path) -> Optional[dict]:
    if not path.is_file():
        return None
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return None
    try:
        return json.loads(lines[-1])
    except json.JSONDecodeError:
        return None


def _append_observation(path: Path, record: dict) -> str:
    """Hash-chained append (prev_hash -> hash), the p8 shadow observation chain."""
    path.parent.mkdir(parents=True, exist_ok=True)
    prev = _last_record(path)
    record["prev_hash"] = prev["hash"] if prev else "GENESIS"
    payload = record["prev_hash"] + "|" + _canonical(
        {k: v for k, v in record.items() if k != "hash"})
    record["hash"] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    with path.open("a", encoding="utf-8") as fh:
        fh.write(_canonical(record) + "\n")
    return record["hash"]


def read_observations(path: Optional[Path] = None, limit: int = 200) -> list[dict]:
    """Return the last ``limit`` shadow observations (oldest first within the window)."""
    path = Path(path) if path else default_observations_path()
    if not path.is_file():
        return []
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    rows = []
    for ln in lines[-limit:]:
        try:
            rows.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return rows


def run_shadow(
    baseline_fn: Callable,
    candidate_fn: Callable,
    *args: Any,
    label: Optional[str] = None,
    observations: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    **kwargs: Any,
) -> Any:
    """Run ``baseline_fn`` (the live behavior) and return its result UNCHANGED.

    Flag OFF (default): the baseline runs exactly as before and NOTHING else happens — no
    candidate run, no observation file (byte-identical behavior; rollback = flag off).

    Shadow ON: the candidate (the proposed skill/workflow change) additionally runs purely for
    the record; its result is stored as a PROPOSED-only observation and is never used. The caller
    always receives the baseline result. A candidate that raises is recorded as the fault and the
    baseline result still returns — the shadow never breaks the real path and never promotes.
    """
    flags = enforce_law(env)  # promotion has no env path: ShadowLawError beats everything
    if not flags["UIC_SKILL_SHADOW"]:
        return baseline_fn(*args, **kwargs)

    observations = Path(observations) if observations else default_observations_path()
    now = datetime.now(timezone.utc).isoformat()
    baseline_result = baseline_fn(*args, **kwargs)

    candidate_error = None
    candidate_result = None
    try:
        candidate_result = _jsonable(candidate_fn(*args, **kwargs))
    except Exception as e:
        candidate_error = repr(e)

    record = {
        "schema": SCHEMA,
        "kind": "skill_shadow_observation",
        "ts_utc": now,
        "label": label or None,
        "flags": flags,
        "mode": "LOG_ONLY",
        "would_promote": False,   # hard-coded: the shadow never promotes, by construction
        "baseline_result": _jsonable(baseline_result),
        "candidate_result": candidate_result,
        "candidate_error": candidate_error,
    }
    _append_observation(observations, record)
    return baseline_result
