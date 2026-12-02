"""Reusable failover decision adapter (UIC Phase-3 C02 formalization).

Formalizes the routing/failover self-adaptation the agent runtime performs live
(``classify_api_error`` → ``recover_after_classification`` → retry loop → fallback
walk) as a standalone decision surface with **no Agent-object coupling**, so
non-runtime consumers (cron retry logic, delegate retries, external agents) can
make the same calls from the same taxonomy.

Semantics mirror the runtime's load-bearing order — see
``agent/turn_recovery.py::recover_after_classification`` (pool rotation before
special-case strips; retry-with-backoff before the fallback walk) and
``agent/fallback_cooldown.py`` (provider-declared reset windows). This module
re-composes ``agent.error_classifier`` only; it adds no classifier rules, no
network calls, no persistence. The sole state is the adapter instance's own
bounded in-memory per-provider health map (the "self-adaptation" part: repeated
failures escalate the recommended action).

Default-OFF by construction: a pure library. Nothing in the runtime or cron
imports it; adopting it is an explicit consumer decision.
"""
from __future__ import annotations

import enum
import time
from dataclasses import dataclass, field
from typing import Optional

from agent.error_classifier import ClassifiedError, FailoverReason, classify_api_error

__all__ = ["AdapterAction", "AdapterDecision", "FailoverAdapter", "ProviderHealth"]


class AdapterAction(str, enum.Enum):
    COMPRESS = "compress"                # shrink payload/context, then retry
    RETRY = "retry"                      # same route, backoff
    WAIT_RESET = "wait_reset"            # same route, sleep out provider-declared window
    ROTATE_CREDENTIAL = "rotate_credential"
    FALLBACK = "fallback"                # different model/provider, key healthy
    ABORT = "abort"                      # deterministic failure; retrying unchanged is futile


# Reasons whose correct response is to shrink or transform the payload, not fail over
# (runtime: image shrink in turn_recovery, overflow compression in turn_overflow).
_COMPRESS_REASONS = frozenset({
    FailoverReason.context_overflow, FailoverReason.payload_too_large,
    FailoverReason.image_too_large, FailoverReason.image_corrupt,
})

# Deterministic per-request refusals: no provider can serve this request unchanged,
# so neither retrying nor falling back is correct (runtime marks these non-retryable).
_ABORT_REASONS = frozenset({
    FailoverReason.auth_permanent, FailoverReason.ssl_cert_verification,
})

# Reasons scoped to a model route, not a credential: rotation cannot fix them.
_MODEL_SCOPE_REASONS = frozenset({FailoverReason.model_not_found, FailoverReason.model_entitlement})


@dataclass
class ProviderHealth:
    """Bounded, in-memory, per-provider failure tally (adapter-local only)."""
    consecutive_failures: int = 0
    last_reason: str = ""
    last_failure_ts: float = 0.0
    rotated: bool = False


@dataclass
class AdapterDecision:
    action: AdapterAction
    reason: str
    retryable: bool
    delay_s: float = 0.0
    detail: str = ""
    health: Optional[ProviderHealth] = None


@dataclass
class _Config:
    max_consecutive_failures: int = 3
    base_backoff_s: float = 2.0
    max_backoff_s: float = 60.0
    health_ttl_s: float = 3600.0
    max_tracked_providers: int = 32
    # Runtime opt-in ``fallback.min_switch_reset_seconds`` (default 0 = off, #117484):
    # when the primary's rate limit reopens sooner than N seconds, switching costs more
    # than waiting. Default-off mirrors the runtime exactly.
    min_switch_reset_s: float = 0.0


class FailoverAdapter:
    """Stateful decision surface over ``classify_api_error`` (see module docstring)."""

    def __init__(self, *, max_consecutive_failures: int = 3, base_backoff_s: float = 2.0,
                 max_backoff_s: float = 60.0, health_ttl_s: float = 3600.0,
                 max_tracked_providers: int = 32, min_switch_reset_s: float = 0.0) -> None:
        self._cfg = _Config(max_consecutive_failures, base_backoff_s, max_backoff_s,
                            health_ttl_s, max_tracked_providers, min_switch_reset_s)
        self._health: dict[str, ProviderHealth] = {}

    # ── intake ──────────────────────────────────────────────────────────
    def classify(self, exc: Exception, *, provider: str = "", model: str = "",
                 **kwargs) -> ClassifiedError:
        """Classify an exception with the runtime's own taxonomy."""
        return classify_api_error(exc, provider=provider, model=model, **kwargs)

    def observe_failure(self, provider: str, reason: FailoverReason | str) -> ProviderHealth:
        h = self._health_for(provider)
        h.consecutive_failures += 1
        h.last_reason = getattr(reason, "value", str(reason))
        h.last_failure_ts = time.time()
        return h

    def observe_success(self, provider: str) -> None:
        self._health.pop(provider, None)

    def observe_rotation(self, provider: str) -> None:
        """Consumer reports it rotated credentials for ``provider``; the next
        escalation step for the same failing route is FALLBACK, not a second rotate."""
        self._health_for(provider).rotated = True

    # ── decision ────────────────────────────────────────────────────────
    def decide(self, classified: ClassifiedError, *, provider: str = "",
               attempt: int = 0, reset_at: Optional[str] = None) -> AdapterDecision:
        """Map a classified error to one action. The taxonomy's own recovery hints
        (retryable / should_compress / should_rotate_credential / should_fallback)
        are the primary source — the adapter never contradicts them — with runtime
        layering on top: compress/strip first, provider-declared reset windows for
        rate limits, health-based escalation only where retrying is actually correct.
        """
        reason = classified.reason
        h = self._health_for(provider) if provider else None
        escalations = h.consecutive_failures if h else 0
        rotated = bool(h and h.rotated)

        def _dec(action: AdapterAction, delay: float = 0.0, detail: str = "") -> AdapterDecision:
            return AdapterDecision(action=action, reason=reason.value,
                                   retryable=classified.retryable, delay_s=delay,
                                   detail=detail, health=h)

        # 1. payload/context shrink always precedes failover (runtime strip-recovery).
        if classified.should_compress or reason in _COMPRESS_REASONS:
            return _dec(AdapterAction.COMPRESS, detail="payload/context shrink per runtime strip-recovery semantics")

        # 2. deterministic per-request refusals: no provider serves this unchanged.
        if reason in _ABORT_REASONS:
            return _dec(AdapterAction.ABORT, detail="deterministic per-request refusal; no retry unchanged")

        # 3. rate limits: the runtime's verdict for any 429 is key rotation; a wait is
        #    chosen only when the opt-in ``min_switch_reset_seconds`` threshold (default
        #    0 = off, #117484) says the window reopens sooner than switching costs.
        if reason is FailoverReason.rate_limit:
            reset_delay = _reset_delay_s(reset_at)
            if (self._cfg.min_switch_reset_s > 0 and reset_delay is not None
                    and reset_delay < self._cfg.min_switch_reset_s):
                return _dec(AdapterAction.WAIT_RESET, delay=reset_delay,
                            detail=f"reset in {reset_delay:.0f}s < min_switch_reset_s="
                                   f"{self._cfg.min_switch_reset_s:.0f}; stay on primary")
            if classified.should_rotate_credential:
                return _dec(AdapterAction.ROTATE_CREDENTIAL,
                            detail="rate limit; rotate credential per runtime verdict")
            return _dec(AdapterAction.RETRY, delay=self._backoff(attempt))

        # 4. taxonomy verdict: key/account side → refresh the credential.
        if classified.should_rotate_credential:
            if reason in _MODEL_SCOPE_REASONS and rotated:
                return _dec(AdapterAction.FALLBACK, detail="model-scoped refusal already rotated; fall back to another model")
            return _dec(AdapterAction.ROTATE_CREDENTIAL)

        # 5. non-retryable with a fallback verdict (format/model/policy refusals on this
        #    route): fall back; without one nothing can serve the request → abort.
        if not classified.retryable:
            if classified.should_fallback:
                return _dec(AdapterAction.FALLBACK, detail="non-retryable refusal; route fallback mirrors runtime hints")
            return _dec(AdapterAction.ABORT, detail="non-retryable, no fallback verdict")

        # 6. retryable route-side failure: fall back where the taxonomy says so,
        #    otherwise escalate with health and finally retry with backoff.
        if classified.should_fallback:
            return _dec(AdapterAction.FALLBACK, detail="key healthy; route/model is the failing side")
        if escalations >= self._cfg.max_consecutive_failures:
            if not rotated:
                return _dec(AdapterAction.ROTATE_CREDENTIAL,
                            detail=f"{escalations} consecutive provider failures; rotate before falling back")
            return _dec(AdapterAction.FALLBACK, detail="rotation did not clear failures; fall back")
        return _dec(AdapterAction.RETRY, delay=self._backoff(attempt))

    # ── internals ───────────────────────────────────────────────────────
    def _health_for(self, provider: str) -> ProviderHealth:
        now = time.time()
        # TTL prune, keep the map bounded.
        stale = [k for k, v in self._health.items()
                 if now - v.last_failure_ts > self._cfg.health_ttl_s]
        for k in stale:
            self._health.pop(k, None)
        h = self._health.get(provider)
        if h is None:
            if len(self._health) >= self._cfg.max_tracked_providers:
                oldest = min(self._health, key=lambda k: self._health[k].last_failure_ts)
                self._health.pop(oldest, None)
            h = ProviderHealth()
            self._health[provider] = h
        return h

    def _backoff(self, attempt: int) -> float:
        return min(self._cfg.base_backoff_s * (2 ** max(attempt, 0)), self._cfg.max_backoff_s)


def _reset_delay_s(reset_at: Optional[str]) -> Optional[float]:
    """Seconds until a provider-declared reset timestamp, or None (mirrors
    ``agent.fallback_cooldown._provider_reset_delay`` arithmetic)."""
    if not reset_at:
        return None
    try:
        from .credential_pool import _parse_absolute_timestamp  # same-package, pytest-safe
        parsed = _parse_absolute_timestamp(reset_at)
    except Exception:
        return None
    if parsed is None:
        return None
    delay = parsed - time.time()
    if delay > 0 and delay < float("inf"):
        return delay
    return None
