"""Failure classification and the retry decision (design doc §3.11 ``shared/outcomes.py``).

Replaces ``ProxyService._is_connection_failure`` / ``_handle_read_timeout`` /
``_handle_request_exception`` / the non-overflow part of
``_handle_upstream_error``, the seven transport-error branches in
the former PD forward service and ``AutoRouteAlgorithm.check_context_overflow``.

``plan_eager`` is pure: it turns the facts of one eager exchange into the
 ``(Outcome, RetryPlan | None, UpstreamError | None, fail_reason)`` tuple that
``Attempt.settle`` applies (decision D5: paths report, Dispatch decides).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping

import requests

from router.forwarding.contracts import Outcome, RetryHint, RetryPlan, RetryPolicy, UpstreamError

def is_connection_failure(exc: BaseException) -> bool:
    """A connection failure guarantees the request body never reached the
    upstream, so retrying on another server is safe even for non-idempotent
    POST. ReadTimeout and other RequestException subclasses mean the
    connection was established (the server may have started processing),
    so they must not trigger a retry. ConnectTimeout subclasses
    ConnectionError and is therefore treated as a connection failure."""
    return isinstance(exc, requests.exceptions.ConnectionError)


__all__ = [
    "FailurePolicy",
    "EagerFacts",
    "check_context_overflow",
    "extract_fail_reason",
    "is_connection_failure",
    "plan_eager",
]


class FailurePolicy:
    """Flags OR-ed together by each path (plain ints keep it trivially serialisable)."""

    RETRY_ON_CONNECT = 1        # CONNECT_FAILED → RetryPlan(NEXT_SERVER)
    OVERFLOW_TO_DISPATCH = 2    # 400 naming the context window → RetryPlan(CONTEXT_OVERFLOW)
    SURFACE_UPSTREAM = 4        # ≥ 400 with no retry plan → pass the upstream body through
    BREAKER_ON_4XX = 8          # count 4xx toward the breaker too (PD legs; mixed/external count 5xx only)
    NEVER_RETRY = 0


@dataclass(frozen=True)
class EagerFacts:
    """What one eager exchange observed (see ``exchange.EagerResult``)."""

    outcome: Outcome
    status_code: int | None = None
    reason: str = ""
    content: bytes = b""
    headers: Mapping[str, str] | None = None
    allow_overflow_retry: bool = True
    allow_output_reduction: bool = True


def check_context_overflow(status_code: int, context_window: int | None, fail_reason: str) -> bool:
    """The upstream server reports its own configured context window in the
    400 error body when a request exceeds it. A NULL context window means
    the server advertises no limit, so it never signals overflow."""
    return status_code == 400 and bool(context_window) and str(context_window) in fail_reason


def extract_fail_reason(content: bytes, http_reason: str) -> str:
    """Extract the most specific failure reason from an upstream error body.

    Returns the server-provided detail when available (a JSON ``error.message``,
    a top-level ``message``/``detail``, or the raw body text). When the server
    responded with no body at all, returns ``"no detailed reason from server"``
    — this signals a real HTTP response was received (vs. a timeout/connection
    failure that never got one) but the server gave nothing to diagnose.
    """
    text = ""
    if content:
        try:
            text = content.decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            text = repr(content)
    if not text.strip():
        return "no detailed reason from server"
    try:
        data = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return text.strip()[:200]
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            msg = (error.get("message") or "").strip()
            err_type = (error.get("type") or "").strip()
            if msg:
                return f"{err_type}: {msg}" if err_type else msg
        elif isinstance(error, str) and error.strip():
            return error.strip()
        msg = data.get("message") or data.get("detail")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    return text.strip()[:200]


def plan_eager(facts: EagerFacts, *, policy: int, target: Any) -> tuple[Outcome, RetryPlan | None, UpstreamError | None, str | None]:
    """Translate one eager exchange into the attempt's decision inputs.

    * ``SUCCEEDED`` → terminal success.
    * ``CONNECT_FAILED`` → ``NEXT_SERVER`` when the policy allows and the
      target is retryable (request never reached the upstream).
    * ``READ_TIMEOUT`` / ``UPSTREAM_ABORTED`` → terminal (504 / 502 synthesized
      by Dispatch).
    * ``UPSTREAM_REJECTED`` → the upstream error is captured for pass-through;
      a real context overflow becomes ``CONTEXT_OVERFLOW`` when the policy says
      so (Dispatch then picks a larger window or steps the output budget).
    """
    if facts.outcome is Outcome.SUCCEEDED:
        return Outcome.SUCCEEDED, None, None, None
    if facts.outcome in (Outcome.CLIENT_CLOSED, Outcome.TOTAL_TIMEOUT, Outcome.PROXY_ERROR):
        # Already terminal by definition; the attempt applies them directly.
        return facts.outcome, None, None, None
    if facts.outcome is Outcome.CONNECT_FAILED:
        retry = None
        if policy & FailurePolicy.RETRY_ON_CONNECT and getattr(target, "retry", RetryPolicy.CONNECT_ONLY) is not RetryPolicy.NEVER:
            retry = RetryPlan(RetryHint.NEXT_SERVER)
        return Outcome.CONNECT_FAILED, retry, None, None
    if facts.outcome in (Outcome.READ_TIMEOUT, Outcome.UPSTREAM_ABORTED):
        return facts.outcome, None, None, None
    # UPSTREAM_REJECTED
    fail_reason = extract_fail_reason(facts.content, facts.reason)
    upstream_error = UpstreamError(
        facts.status_code or 502, facts.reason or "", facts.content, dict(facts.headers or {})
    )
    retry = None
    if (
        facts.allow_overflow_retry
        and policy & FailurePolicy.OVERFLOW_TO_DISPATCH
        and check_context_overflow(facts.status_code or 0, getattr(target, "context_window", None), fail_reason)
    ):
        retry = RetryPlan(
            RetryHint.CONTEXT_OVERFLOW,
            getattr(target, "context_window", None),
            allow_output_reduction=facts.allow_output_reduction,
        )
    return Outcome.UPSTREAM_REJECTED, retry, upstream_error, fail_reason
