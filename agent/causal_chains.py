"""Durable debugging causal chains (HR C04 EXTEND): observed symptom → inspected cause →
verified fix → evidence path.

Debugging already happens (systematic-debugging discipline, incident post-mortems), but the
causal chain stays in prose or in nobody's memory. This module records it as a structured,
deduplicated artifact using the same store idioms as ``cron.incidents`` — one SQLite ledger,
signature dedup so the same symptom under the same source resolves to ONE chain that advances,
and redaction before anything touches disk. It is a separate table in its own database file:
causal chains are debugging evidence, not cron failures, and ``cron/incidents.py`` itself stays
unmodified.

Lifecycle (``CAUSAL_STAGES``): ``observed`` → ``inspected`` → ``verified``. Only ``verified`` is
terminal. Advancement is evidence-gated:

* ``inspected``  — an inspected cause has been recorded;
* ``verified``   — a fix AND an evidence path exist. A fix without evidence never verifies:
  "unknown" never becomes "successful" (the stage simply stays ``inspected``).

Chains never regress: once ``verified``, later ``record_chain`` calls for the same symptom only
refresh ``last_seen_at``. A changed symptom mints a NEW chain (the old one stays as it was).
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from hermes_constants import get_hermes_home
from hermes_time import now as _hermes_now

# Optional test override (mirrors ``cron.incidents.EXECUTIONS_FILE``).
CAUSAL_DB_FILE: Optional[Path] = None

CAUSAL_STAGES = ("observed", "inspected", "verified")
MAX_FIELD_CHARS = 500
_MAX_SIGNATURE_CHARS = 200
# Measured durations differ run to run for the same symptom, so they are masked out of the
# signature (same normalization the cron incident signature uses — status codes still count).
_DURATION_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:ms|s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?)\b"
)

_lock = threading.RLock()


def _db_path() -> Path:
    for override in (CAUSAL_DB_FILE,):
        if override is not None:
            return Path(override)
    return get_hermes_home().resolve() / "state" / "causal_chains.db"


def _connect() -> sqlite3.Connection:
    from hermes_cli.sqlite_util import open_db

    return open_db(
        _db_path(), db_label="state/causal_chains.db", synchronous_full=True,
        initialize=_initialize_schema,
    )


def _initialize_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS causal_chains (
             id            TEXT PRIMARY KEY,
             source        TEXT NOT NULL,
             symptom_sig   TEXT NOT NULL,
             stage         TEXT NOT NULL,
             first_seen_at TEXT NOT NULL,
             last_seen_at  TEXT NOT NULL,
             inspected_at  TEXT,
             verified_at   TEXT,
             symptom       TEXT NOT NULL,
             cause         TEXT,
             fix           TEXT,
             evidence_path TEXT
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_causal_chains_stage ON causal_chains(stage)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_causal_chains_source ON causal_chains(source)"
    )


@contextmanager
def _transaction() -> Iterator[sqlite3.Connection]:
    from hermes_cli.sqlite_util import transaction

    with _lock, transaction(_connect()) as conn:
        yield conn


def _scrub(text: Optional[str]) -> Optional[str]:
    """Redact secrets then bound the length; ``None`` passes through."""
    if text is None:
        return None
    value = str(text)
    try:
        from agent.redact import redact_sensitive_text

        value = redact_sensitive_text(value, force=True)  # persisted to disk: always scrub
    except Exception:
        pass
    return value[:MAX_FIELD_CHARS]


def _normalize_symptom(symptom: str) -> str:
    return re.sub(r"\s+", " ", str(symptom or "")).strip().lower()


def _symptom_signature(source: str, symptom: str) -> str:
    normalized = _DURATION_RE.sub("#s", _normalize_symptom(symptom))[:_MAX_SIGNATURE_CHARS]
    return hashlib.sha256(str(source or "").encode() + normalized.encode()).hexdigest()[:12]


def _chain_id(source: str, symptom_sig: str) -> str:
    return f"cc_{str(source or '')[:6]}_{symptom_sig}"


def _stage_for(cause: Optional[str], fix: Optional[str], evidence_path: Optional[str]) -> str:
    """Highest stage the merged record currently earns. ``verified`` requires fix + evidence."""
    if fix and evidence_path:
        return "verified"
    if cause:
        return "inspected"
    return "observed"


def record_chain(
    source: str,
    symptom: str,
    cause: Optional[str] = None,
    fix: Optional[str] = None,
    evidence_path: Optional[str] = None,
) -> tuple[str, str]:
    """Record (or advance) the causal chain for ``(source, symptom)``; returns
    ``(chain_id, stage)``. A new symptom starts ``observed``; recording a cause moves it to
    ``inspected``; a fix WITH an evidence path moves it to ``verified``. An existing chain
    refreshes ``last_seen_at`` and only ever advances — never regresses, and never verifies
    without an evidence path."""
    source = str(source or "")
    sig = _symptom_signature(source, symptom)
    chain_id = _chain_id(source, sig)
    now = _hermes_now().isoformat()
    symptom_stored = _scrub(symptom) or ""
    cause_stored = _scrub(cause)
    fix_stored = _scrub(fix)
    evidence_stored = str(evidence_path).strip() if evidence_path else None

    with _transaction() as conn:
        row = conn.execute(
            "SELECT stage, cause, fix, evidence_path FROM causal_chains WHERE id=?",
            (chain_id,),
        ).fetchone()
        if row is None:
            stage = _stage_for(cause_stored, fix_stored, evidence_stored)
            conn.execute(
                """INSERT INTO causal_chains
                     (id, source, symptom_sig, stage, first_seen_at, last_seen_at,
                      inspected_at, verified_at, symptom, cause, fix, evidence_path)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    chain_id, source, sig, stage, now, now,
                    now if stage in ("inspected", "verified") else None,
                    now if stage == "verified" else None,
                    symptom_stored, cause_stored, fix_stored, evidence_stored,
                ),
            )
            return chain_id, stage

        merged_cause = cause_stored or row["cause"]
        merged_fix = fix_stored or row["fix"]
        merged_evidence = evidence_stored or row["evidence_path"]
        prev_stage = row["stage"]
        new_stage = max(prev_stage, _stage_for(merged_cause, merged_fix, merged_evidence),
                        key=CAUSAL_STAGES.index)
        conn.execute(
            """UPDATE causal_chains
                 SET last_seen_at=?, stage=?, cause=?, fix=?, evidence_path=?,
                     inspected_at=COALESCE(inspected_at,
                         CASE WHEN ? IN ('inspected','verified') THEN ? END),
                     verified_at=COALESCE(verified_at,
                         CASE WHEN ?='verified' THEN ? END)
                 WHERE id=?""",
            (now, new_stage, merged_cause, merged_fix, merged_evidence,
             new_stage, now, new_stage, now, chain_id),
        )
        return chain_id, new_stage


def _stage_filter(stage: Optional[str]) -> tuple[str, tuple]:
    return ("", ()) if stage is None else (" WHERE stage=?", (stage,))


def list_chains(stage: Optional[str] = None) -> list[dict[str, Any]]:
    """Return chains, newest-activity first, optionally filtered by stage."""
    if stage is not None and stage not in CAUSAL_STAGES:
        return []
    where, params = _stage_filter(stage)
    with _transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM causal_chains" + where
            + " ORDER BY julianday(last_seen_at) DESC, last_seen_at DESC, id DESC",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def get_chain(chain_id: str) -> Optional[dict[str, Any]]:
    with _transaction() as conn:
        row = conn.execute(
            "SELECT * FROM causal_chains WHERE id=?", (str(chain_id or ""),)
        ).fetchone()
    return dict(row) if row is not None else None


def count_chains(stage: Optional[str] = None) -> int:
    if stage is not None and stage not in CAUSAL_STAGES:
        return 0
    where, params = _stage_filter(stage)
    with _transaction() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM causal_chains" + where, params
        ).fetchone()
    return int(row["n"]) if row is not None else 0
