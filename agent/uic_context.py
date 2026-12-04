"""UIC shared context-injection path (the §6 one-shared-path surface).

ONE module through which every wired UIC capability's advisory output flows
into agent context assembly. The only injection site is
``agent/system_prompt.py::build_system_prompt_parts`` (volatile tier).

Safety contract (U-X5):

- **Default OFF:** ``build_uic_context`` returns ``None`` unless
  ``HERMES_UIC_CONTEXT_ENABLED`` is explicitly truthy. With the flag unset,
  the volatile tier is byte-identical to pre-UIC.
- **Advisory-only / fail-open:** every surface is built inside its own
  try/except (``_fail_open``); a broken surface drops its section and never
  raises into the runtime. Telemetry errors must never break agent operation.
- **Honest absence:** surfaces that are inactive, absent, stale, or gated
  OFF are omitted — absence is never dressed up as data.

Wired surfaces (consumer side, all read-only):

- ``cron.ops_forecast.read_cache`` — ops load forecast sidecar cache
  (default ``<hermes_home>/state/ops_forecast.json``; fresh-only rendering).
- ``cron.wave_metacognition.active_scaffold`` — C06 decision scaffold; that
  module's own ``HERMES_C06_DECISION_HOOK`` default OFF keeps this section
  ``None`` unless a producer already opted in (§12 preservation).
- ``agent.causal_chains`` — debugging causal-chain counts from the
  ``state/causal_chains.db`` ledger written by ``agent/turn_api_error.py``
  while ``HERMES_UIC_CHAINS_ENABLED=1`` (default OFF).
- ``agent.knowledge_lifecycle.summary`` — knowledge lifecycle registry
  counts, surfaced only when ``UIC_KL_BASE`` points at a real directory.

Retire-row candidates (no genuine consumer; deliberately NOT wired here):
``agent.claim_gate``, ``agent.skill_shadow``, ``agent.failover_adapter`` —
see the U-X5 verdict for evidence and recommendations.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

ENV_FLAG = "HERMES_UIC_CONTEXT_ENABLED"
CHAIN_ENV_FLAG = "HERMES_UIC_CHAINS_ENABLED"
KL_BASE_ENV = "UIC_KL_BASE"
OPS_CACHE_ENV = "HERMES_UIC_OPS_CACHE"

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_MAX_SCAFFOLD_CHARS = 280

# Operator/test override points (mirrors agent.causal_chains.CAUSAL_DB_FILE).
OPS_FORECAST_CACHE: Optional[Path] = None
UIC_SCAFFOLD_LEDGER: Optional[Path] = None

_HEADER = (
    "## Applicable Universal Capabilities (UIC advisory)\n"
    "Observational telemetry only - nothing below gates, schedules, or sizes\n"
    "any behavior. Surfaces that are inactive or default-OFF are omitted;\n"
    "absence is honest."
)


def env_flag_enabled(flag: str) -> bool:
    """True only when *flag* is explicitly truthy; unset or garbage is OFF."""
    return str(os.environ.get(flag, "")).strip().lower() in _TRUE_VALUES


def uic_context_enabled() -> bool:
    """Default-safe gate for the whole advisory block (§12: default OFF)."""
    return env_flag_enabled(ENV_FLAG)


def _ops_forecast_section() -> Optional[str]:
    from cron.ops_forecast import CACHE_NAME_DEFAULT, read_cache
    from hermes_constants import get_hermes_home

    env_cache = os.environ.get(OPS_CACHE_ENV, "")
    cache = Path(env_cache) if env_cache else (
        OPS_FORECAST_CACHE or get_hermes_home().resolve() / "state" / CACHE_NAME_DEFAULT
    )
    payload = read_cache(cache)
    if not payload.get("fresh"):
        return None  # stale/missing/unreadable cache: honest absence, no narrative
    forecast = payload.get("forecast") or {}
    status = str(forecast.get("status") or "unavailable")
    if status == "insufficient_data":
        n_days = forecast.get("n_days")
        min_days = forecast.get("min_days")
        return (
            f"- Ops load forecast: insufficient data ({n_days} distinct days"
            f" < min {min_days}); no numeric forecast claimed."
        )
    window = forecast.get("window") or {}
    dispatches = forecast.get("next_day_dispatches") or {}
    trend = dispatches.get("trend")
    completion = forecast.get("completion_rate")
    line = (
        f"- Ops load forecast (trailing-7 mean, window {window.get('first')}.."
        f"{window.get('last')}): next-day dispatches ~{dispatches.get('point')}"
        f" (trend: {trend}), completion rate {completion}."
    )
    families = forecast.get("failure_families") or {}
    if families:
        top = ", ".join(f"{key} {val}" for key, val in list(families.items())[:3])
        line += f" Failure families: {top}."
    return line


def _scaffold_section() -> Optional[str]:
    from cron.wave_metacognition import active_scaffold

    proposal = active_scaffold(ledger=UIC_SCAFFOLD_LEDGER)
    if not proposal:
        return None  # hook OFF (its default) or nothing open: honest absence
    text = " ".join(str(proposal.get("scaffold_text") or "").split())
    if len(text) > _MAX_SCAFFOLD_CHARS:
        text = text[: _MAX_SCAFFOLD_CHARS - 3].rstrip() + "..."
    proposal_id = proposal.get("proposal_id") or "unknown"
    status = proposal.get("status") or "unknown"
    kind = proposal.get("kind") or "unknown"
    return (
        f"- C06 decision scaffold {proposal_id} (status: {status}, kind: {kind})"
        f" is proposed but NOT activated: {text}"
    )


def _chains_section() -> Optional[str]:
    from hermes_constants import get_hermes_home

    from agent import causal_chains

    # Read-side mirror of causal_chains._db_path(); a count query must never
    # create the ledger, so guard on existence before counting.
    db_file = causal_chains.CAUSAL_DB_FILE or (
        get_hermes_home().resolve() / "state" / "causal_chains.db"
    )
    if not Path(db_file).is_file():
        return None
    total = causal_chains.count_chains()
    if not total:
        return None
    per_stage = ", ".join(
        f"{stage} {causal_chains.count_chains(stage=stage)}"
        for stage in causal_chains.CAUSAL_STAGES
    )
    return (
        f"- Causal-chain debugging ledger: {total} chains ({per_stage});"
        f" written only while {CHAIN_ENV_FLAG}=1."
    )


def _lifecycle_section() -> Optional[str]:
    from agent.knowledge_lifecycle import summary

    base = os.environ.get(KL_BASE_ENV, "")
    if not base or not Path(base).is_dir():
        return None  # no knowledge base configured: honest absence
    report = summary(Path(base))
    counts = report.get("counts") or {}
    detail = ", ".join(f"{state} {count}" for state, count in counts.items() if count)
    if not detail:
        return None
    return (
        f"- Knowledge lifecycle ({report.get('n_files', 0)} surfaces at"
        f" {report.get('base')}): {detail}."
    )


_SECTIONS: tuple[tuple[str, Callable[[], Optional[str]]], ...] = (
    ("ops_forecast", _ops_forecast_section),
    ("wave_scaffold", _scaffold_section),
    ("causal_chains", _chains_section),
    ("knowledge_lifecycle", _lifecycle_section),
)


def _fail_open(name: str, builder: Callable[[], Optional[str]]) -> Optional[str]:
    """Run one section builder; any failure logs at debug and drops the section."""
    try:
        return builder()
    except Exception:
        logger.debug("uic_context: section %s failed (fail-open)", name, exc_info=True)
        return None


def build_uic_context(agent: Any = None) -> Optional[str]:
    """Assemble the 'applicable universal capabilities' block, or ``None``.

    Gated by ``HERMES_UIC_CONTEXT_ENABLED`` (default OFF). Per-section
    fail-open; returns ``None`` when the gate is off or no surface has
    content. Callers must treat ``None`` as "no injection", never as an
    error. ``agent`` is accepted for call-site symmetry and reserved for
    future per-agent context; it is not read today.
    """
    if not uic_context_enabled():
        return None
    lines = [
        section
        for name, builder in _SECTIONS
        if (section := _fail_open(name, builder))
    ]
    if not lines:
        return None
    return _HEADER + "\n" + "\n".join(lines)
