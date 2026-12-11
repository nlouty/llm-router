"""③ Proxy — general beginning → branch by target kind → general ending
(design doc §3.5). Knows nothing about PD, Redis or breakers: those live in
the ``Target`` capability flags and in the paths.

The attempt's ``ServerLedger`` is the *request's* view (``ctx.server_ledger``),
not the composition root's: it knows the request kind, so a routing probe's
failures are exempt from the circuit breaker (design D11) without Proxy or
the paths having to care.
"""
from __future__ import annotations

from typing import Any, Mapping

from router.forwarding.attempt import Attempt
from router.forwarding.contexts import RequestContext, Target
from router.forwarding.contracts import AttemptResult, StreamHandoff, TargetKind


class Proxy:
    def __init__(self, paths: Mapping[TargetKind, Any]):
        self.paths = dict(paths)

    def attempt(self, ctx: RequestContext, target: Target) -> AttemptResult:
        path = self.paths.get(target.kind)
        if path is None:
            raise RuntimeError(f"no forwarding path registered for target kind {target.kind}")
        attempt = Attempt.begin(ctx, target, path.policy, ctx.server_ledger)
        try:
            if ctx.is_stream:
                result = path.open_stream(attempt, ctx.body)
                if isinstance(result, StreamHandoff):
                    return attempt.complete_stream(result)
                # Status line >= 400 on a streaming request is handled like an
                # eager rejection (retry / pass-through), not as an SSE frame.
                return attempt.settle(result)
            return attempt.settle(path.send(attempt, ctx.body))
        except Exception as exc:  # noqa: BLE001 — one terminal row per request, no matter what
            return attempt.abort(exc)
