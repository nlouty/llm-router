"""pd-mix: the single-node forwarding path (design §2.1 ④a).

Two exchanges with the shared layer and nothing else: one eager send or one
stream hand-off. The retry / overflow / pass-through decisions are declared
as a ``FailurePolicy`` and applied by ``Attempt.settle``.
"""
from __future__ import annotations

from router.forwarding.contracts import AttemptDetails, Outcome, PathResult
from router.forwarding.transport.exchange import EagerResult
from router.forwarding.domain.outcomes import FailurePolicy, extract_fail_reason
from router.forwarding.domain.usage import usage_and_id_from_json

PD_MIX_POLICY = (
    FailurePolicy.RETRY_ON_CONNECT
    | FailurePolicy.OVERFLOW_TO_DISPATCH
    | FailurePolicy.SURFACE_UPSTREAM
)


def eager_facts(result: EagerResult) -> PathResult:
    """Translate one eager exchange into the path's report."""
    if result.ok:
        usage, response_id = usage_and_id_from_json(result.content)
        return PathResult(
            Outcome.SUCCEEDED, result.status_code, result.reason, result.content, result.headers,
            details=AttemptDetails(usage=usage, response_id=response_id),
        )
    fail_reason = None
    if result.outcome is Outcome.UPSTREAM_REJECTED:
        fail_reason = extract_fail_reason(result.content, result.reason)
    elif result.exc is not None:
        fail_reason = str(result.exc)[:500]
    return PathResult(
        result.outcome, result.status_code, result.reason, result.content, result.headers,
        fail_reason=fail_reason, error_type=type(result.exc).__name__ if result.exc is not None else None,
    )


class PdMix:
    policy = PD_MIX_POLICY

    def send(self, attempt, body: bytes) -> PathResult:
        result = attempt.exchange.eager(body, timeout=attempt.ctx.mixed_eager_timeout())
        return eager_facts(result)

    def open_stream(self, attempt, body: bytes):
        opened = attempt.exchange.open_stream(body, timeout=attempt.ctx.stream_timeout)
        if isinstance(opened, EagerResult):
            return eager_facts(opened)
        return attempt.handoff(opened)
