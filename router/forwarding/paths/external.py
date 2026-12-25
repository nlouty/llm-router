"""④c External provider path (design doc §3.8, decisions D6–D10).

One attempt against the provider with one of its API keys (issue #373; the
key row is ``target.route``, its workload reserved by the ledger): no retry,
no prefix cache, no PD. The body's ``model`` is rewritten to the provider's
name, the provider ``api_key`` replaces the client credential
(``build_upstream_headers`` via ``Target.server``-less route — see
``_headers``), and failures count toward the *provider* breaker (5xx and
transport errors; 4xx is the client's problem). ``router_result`` is carried
on the target and persisted by ``Attempt.begin``.
"""
from __future__ import annotations

import json
import logging

from router.forwarding.attempt import Attempt, AttemptStreamCallbacks
from router.forwarding.domain.body import rewrite_model
from router.forwarding.contracts import AttemptDetails, Outcome, PathResult
from router.forwarding.transport.exchange import EagerResult
from router.forwarding.domain.outcomes import FailurePolicy, extract_fail_reason
from router.forwarding.domain.usage import usage_and_id_from_json
from router.observability.request_log import append_request_log

logger = logging.getLogger(__name__)

EXTERNAL_POLICY = FailurePolicy.SURFACE_UPSTREAM  # never retry: Target.retry is NEVER


class External:
    policy = EXTERNAL_POLICY

    # -- Path protocol -----------------------------------------------------------

    def send(self, attempt: Attempt, body: bytes) -> PathResult:
        ctx = attempt.ctx
        body = self._rewrite(attempt, body)
        self._log_route(attempt)
        result = attempt.exchange.eager(body, timeout=ctx.external_eager_timeout())
        if result.ok:
            self._success(attempt)
            usage, response_id = usage_and_id_from_json(result.content)
            return PathResult(
                Outcome.SUCCEEDED, result.status_code, result.reason, result.content, result.headers,
                details=AttemptDetails(usage=usage, response_id=response_id), breaker_accounted=True,
            )
        return self._failed(attempt, result)

    def open_stream(self, attempt: Attempt, body: bytes):
        ctx = attempt.ctx
        body = self._rewrite(attempt, body)
        self._log_route(attempt)
        opened = attempt.exchange.open_stream(body, timeout=ctx.stream_timeout)
        if isinstance(opened, EagerResult):
            return self._failed(attempt, opened)
        return attempt.handoff(
            opened,
            callbacks=_ExternalStreamCallbacks(attempt, status_code=opened.status_code, reason=opened.reason),
        )

    # -- helpers ------------------------------------------------------------------

    def _rewrite(self, attempt: Attempt, body: bytes) -> bytes:
        """Rewrite the body's ``model`` to the provider's name, keeping the
        parsed copy in sync."""
        ctx, target = attempt.ctx, attempt.target
        try:
            new_body, new_data = rewrite_model(ctx.parsed.data, body, target.mapping.external_model_name, False)
        except Exception:  # noqa: BLE001 — a non-JSON body is forwarded as-is
            return body
        if new_data is not None:
            ctx.parsed.data = new_data
        return new_body

    @staticmethod
    def _log_route(attempt: Attempt) -> None:
        target, ctx = attempt.target, attempt.ctx
        append_request_log(ctx.request_id, json.dumps({
            "event": "external_route",
            "request_id": ctx.request_id,
            "provider": target.route.name,
            "base_url": target.route.base_url,
            "key_id": target.route.id,
            "internal_model": target.mapping.internal_model_name,
            "external_model": target.mapping.external_model_name,
            "stream": bool(ctx.is_stream),
        }, ensure_ascii=False))

    def _success(self, attempt: Attempt) -> None:
        attempt.servers.record_success(attempt.target)   # → ProviderBreaker(route)

    def _failure(self, attempt: Attempt) -> None:
        attempt.servers.record_failure(attempt.target)

    def _failed(self, attempt: Attempt, result: EagerResult) -> PathResult:
        ctx, target = attempt.ctx, attempt.target
        if result.outcome is Outcome.UPSTREAM_REJECTED:
            # Only provider-side failures (5xx) count toward the circuit: a
            # 4xx (e.g. a bad per-employee key) is the client's problem and
            # must not open the circuit for colleagues sharing the provider.
            if (result.status_code or 0) >= 500:
                self._failure(attempt)
            fail_reason = extract_fail_reason(result.content, result.reason)
            append_request_log(ctx.request_id, json.dumps({
                "event": "external_upstream_error",
                "provider": target.route.name,
                "status": result.status_code,
                "fail_reason": fail_reason[:200],
            }, ensure_ascii=False))
            return PathResult(
                Outcome.UPSTREAM_REJECTED, result.status_code, result.reason, result.content, result.headers,
                fail_reason=fail_reason, breaker_accounted=True, allow_overflow_retry=False,
            )

        # Transport failure: counts toward the provider circuit; the terminal
        # 504/502 is synthesized by Dispatch, which never retries a NEVER target.
        self._failure(attempt)
        if result.outcome is Outcome.READ_TIMEOUT:
            append_request_log(ctx.request_id, json.dumps({
                "event": "external_read_timeout", "provider": target.route.name,
            }, ensure_ascii=False))
        else:
            append_request_log(ctx.request_id, json.dumps({
                "event": "external_upstream_exception",
                "provider": target.route.name,
                "error": result.error_type if hasattr(result, "error_type") else (type(result.exc).__name__ if result.exc else None),
                "reason": str(result.exc)[:200] if result.exc is not None else "",
            }, ensure_ascii=False))
            ctx.state.transport_fail_reason = f"external provider unreachable: {result.exc}"[:200] if result.exc is not None else "external provider unreachable"
        return PathResult(
            result.outcome, fail_reason=(str(result.exc)[:500] if result.exc is not None else None),
            error_type=type(result.exc).__name__ if result.exc is not None else None,
            breaker_accounted=True,
        )


class _ExternalStreamCallbacks(AttemptStreamCallbacks):
    """Relay callbacks for the provider stream: no fake-success rule, the
    terminal row never carries a model name (so no ``models`` row is created
    for a provider-only name), and every failure counts toward the provider
    breaker except a client disconnect."""

    def on_success(self, usage: dict | None) -> None:
        self._record_success()
        self._finish_success(usage)

    def _finish_success(self, usage: dict | None) -> None:
        # No model name on the terminal row: a provider-only name must never
        # create a ``models`` row (``finish_stream_success`` would do so).
        self.a.ledger.finish_stream_success(
            self.status_code, self.reason, usage, self.target_key,
            None, self.a.ctx.state.attempts, self.a.ctx.selection, self.a.ttft_ms,
        )

    def on_total_timeout(self) -> None:
        self._record_failure()

    def on_read_timeout(self) -> None:
        self._record_failure()

    def on_request_exception(self) -> None:
        self._record_failure()

    def on_unhandled(self, exc: BaseException) -> None:
        fail_reason = f"unhandled external stream {type(exc).__name__}: {exc}"[:200]
        logger.error(
            "external stream unhandled %s request_id=%s: %s",
            type(exc).__name__, self.a.ctx.request_id, str(exc)[:200],
        )
        try:
            self.a.ledger.finish(502, fail_reason, target_key=self.target_key, attempt_count=self.a.ctx.state.attempts)
        except Exception:  # noqa: BLE001
            logger.exception("failed to finish external streaming record %s after unhandled exception", self.a.ctx.request_id)

    def _record_failure(self) -> None:
        self.a.servers.record_failure(self.a.target)


__all__ = ["EXTERNAL_POLICY", "External"]
