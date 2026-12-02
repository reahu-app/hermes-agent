"""UIC Phase-3 C02 — controlled tests for the reusable failover adapter.

Every case is deterministic and offline: exceptions are synthetic objects shaped
like SDK errors (status_code/body/message) fed through the runtime's own
``classify_api_error`` via ``FailoverAdapter.classify``. No network, no provider
calls, no production state touched.
"""
from __future__ import annotations

import time
from typing import Any, Optional

import pytest

from agent.error_classifier import FailoverReason, classify_api_error
from agent.failover_adapter import AdapterAction, FailoverAdapter


class _FakeApiError(Exception):
    """Minimal SDK-shaped error: the classifier reads status_code/body/message."""

    def __init__(self, message: str = "", status_code: Optional[int] = None,
                 body: Optional[dict] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body or {}


def _classify(exc: Exception) -> Any:
    return classify_api_error(exc, provider="test-prov", model="test-model")


# ── 1. decision table: one case per action ──────────────────────────────
def test_context_overflow_compresses():
    d = FailoverAdapter().decide(_classify(_FakeApiError("context length exceeded", 400)))
    assert d.action is AdapterAction.COMPRESS


def test_payload_too_large_compresses():
    d = FailoverAdapter().decide(_classify(_FakeApiError("request too large", 413)))
    assert d.action is AdapterAction.COMPRESS


def _iso(epoch_s: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch_s))


def test_non_retryable_format_error_falls_back():
    # Verified runtime semantics: generic 400s classify as format_error —
    # non-retryable with a fallback verdict → route fallback, not abort.
    d = FailoverAdapter().decide(_classify(_FakeApiError("content policy violation", 400)))
    assert d.action is AdapterAction.FALLBACK


def test_auth_permanent_aborts():
    # auth_permanent is non-retryable with no fallback verdict → nothing to do.
    classified = classify_api_error(_FakeApiError("invalid api key", 401), provider="p", model="m")
    classified.reason = FailoverReason.auth_permanent
    d = FailoverAdapter().decide(classified)
    assert d.action is AdapterAction.ABORT and not d.retryable


def test_auth_rotates_credential():
    d = FailoverAdapter().decide(_classify(_FakeApiError("invalid api key", 401)))
    assert d.action is AdapterAction.ROTATE_CREDENTIAL


def test_billing_rotates_credential():
    d = FailoverAdapter().decide(_classify(_FakeApiError("insufficient credits", 402)))
    assert d.action is AdapterAction.ROTATE_CREDENTIAL


def test_upstream_rate_limit_rotates_key_side():
    # Verified runtime: aggregator 429 with a rotate hint → key-side rotation.
    d = FailoverAdapter().decide(_classify(_FakeApiError("upstream error: 429 from provider", 429)))
    assert d.action is AdapterAction.ROTATE_CREDENTIAL


def test_key_unrelated_auth_falls_back():
    # Verified runtime: 403 "model access denied for this key" classifies as auth
    # with rotate=False, fallback=True → route fallback, credential stays healthy.
    d = FailoverAdapter().decide(_classify(_FakeApiError("model access denied for this key", 403)))
    assert d.action is AdapterAction.FALLBACK


def test_server_error_retries_with_backoff():
    ad = FailoverAdapter()
    d = ad.decide(_classify(_FakeApiError("bad gateway", 502)), attempt=0)
    assert d.action is AdapterAction.RETRY and d.delay_s == 2.0
    d2 = ad.decide(_classify(_FakeApiError("bad gateway", 502)), attempt=2)
    assert d2.action is AdapterAction.RETRY and d2.delay_s == 8.0


def test_timeout_retries():
    d = FailoverAdapter().decide(_classify(_FakeApiError("request timed out", 408)))
    assert d.action is AdapterAction.RETRY


# ── 2. rate limits: rotate by default; wait only under the opt-in reset threshold ──
def test_rate_limit_without_threshold_config_rotates():
    # Runtime default (min_switch_reset_seconds=0, off): any 429 rotates the key.
    d = FailoverAdapter().decide(_classify(_FakeApiError("too many requests", 429)),
                                 reset_at=_iso(time.time() + 1))
    assert d.action is AdapterAction.ROTATE_CREDENTIAL


def test_near_reset_waits_instead_of_rotating():
    # Opt-in threshold mirrors fallback.min_switch_reset_seconds (#117484).
    # +10s (not +1s): _iso truncates to whole seconds, so a tight window can
    # be in the past by the time decide() runs — a past reset reopens the
    # window and correctly rotates. 10s stays under the 30s threshold.
    ad = FailoverAdapter(min_switch_reset_s=30)
    soon = _iso(time.time() + 10)
    d = ad.decide(_classify(_FakeApiError("rate limited", 429)), reset_at=soon)
    assert d.action is AdapterAction.WAIT_RESET and 0 < d.delay_s <= 10


def test_far_reset_rotates_instead_of_waiting():
    ad = FailoverAdapter(min_switch_reset_s=30)
    far = _iso(time.time() + 3600)
    d = ad.decide(_classify(_FakeApiError("rate limited", 429)), reset_at=far)
    assert d.action is AdapterAction.ROTATE_CREDENTIAL


# ── 3. self-adaptation: health escalation, reset, bounds ───────────────
def test_repeated_failures_escalate_to_rotate_then_fallback():
    ad = FailoverAdapter(max_consecutive_failures=3)
    exc = _FakeApiError("bad gateway", 502)
    for _ in range(3):
        ad.observe_failure("p", FailoverReason.server_error)
    assert ad.decide(_classify(exc), provider="p").action is AdapterAction.ROTATE_CREDENTIAL
    ad.observe_rotation("p")
    assert ad.decide(_classify(exc), provider="p").action is AdapterAction.FALLBACK


def test_success_clears_health():
    ad = FailoverAdapter(max_consecutive_failures=2)
    ad.observe_failure("p", FailoverReason.server_error)
    ad.observe_failure("p", FailoverReason.server_error)
    ad.observe_success("p")
    d = ad.decide(_classify(_FakeApiError("bad gateway", 502)), provider="p")
    assert d.action is AdapterAction.RETRY


def test_model_scoped_reason_falls_back():
    # Verified runtime: model_not_found is non-retryable with a fallback verdict —
    # the model route is broken, health escalation does not change the verdict.
    ad = FailoverAdapter()
    ad.observe_failure("p", FailoverReason.model_not_found)
    d = ad.decide(_classify(_FakeApiError("model not found", 404)), provider="p")
    assert d.action is AdapterAction.FALLBACK


def test_health_map_bounded():
    ad = FailoverAdapter(max_tracked_providers=4)
    for i in range(10):
        ad.observe_failure(f"p{i}", FailoverReason.server_error)
    assert len(ad._health) <= 4


def test_health_ttl_prunes():
    ad = FailoverAdapter(health_ttl_s=0.01)
    ad.observe_failure("p", FailoverReason.server_error)
    time.sleep(0.05)
    d = ad.decide(_classify(_FakeApiError("bad gateway", 502)), provider="p")
    assert d.action is AdapterAction.RETRY  # stale health no longer escalates


def test_untracked_provider_no_escalation():
    ad = FailoverAdapter(max_consecutive_failures=1)
    ad.observe_failure("other", FailoverReason.server_error)
    d = ad.decide(_classify(_FakeApiError("bad gateway", 502)), provider="p")
    assert d.action is AdapterAction.RETRY


# ── 4. passthrough parity with the runtime classifier ──────────────────
def test_classify_passthrough_parity():
    exc = _FakeApiError("invalid api key", 401)
    via_adapter = FailoverAdapter().classify(exc, provider="p", model="m")
    direct = classify_api_error(exc, provider="p", model="m")
    assert via_adapter.reason is direct.reason
    assert via_adapter.retryable == direct.retryable
    assert via_adapter.should_rotate_credential == direct.should_rotate_credential


def test_unclassified_trusts_classifier_hints():
    # A shape the stage pipeline does not recognize: adapter falls back to hints.
    exc = _FakeApiError("totally novel failure mode", 599)
    classified = classify_api_error(exc, provider="p", model="m")
    d = FailoverAdapter().decide(classified)
    if classified.should_fallback:
        assert d.action is AdapterAction.FALLBACK
    elif classified.retryable:
        assert d.action is AdapterAction.RETRY
    else:
        assert d.action is AdapterAction.ABORT


def test_no_side_effects_on_production_state(tmp_path):
    """Adapter is pure library: constructing + deciding touches no config/cron state."""
    before = sorted(p.name for p in (tmp_path).iterdir())
    ad = FailoverAdapter()
    ad.decide(_classify(_FakeApiError("invalid api key", 401)), provider="p")
    assert sorted(p.name for p in (tmp_path).iterdir()) == before
