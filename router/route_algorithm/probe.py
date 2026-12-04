"""The routing-LLM probe port (design doc §3.9 / decision D11).

``AutoRouteAlgorithm`` needs to ask a routing model for a complexity score.
It only knows this Protocol; the forwarding layer (``Dispatch.ask``) implements
it by re-entering the pipeline with ``DispatchPolicy.ROUTING_PROBE``. That
inverts the former dependency (``auto.py`` calling back into
``ProxyService.forward_internal``) and keeps ``route_algorithm`` free of any
``services`` / ``forwarding`` import.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from router.models import Model


@dataclass(frozen=True)
class ProbeResponse:
    ok: bool
    content: bytes = b""
    status_code: int | None = None
    reason: str = ""
    fail_reason: str | None = None


class RoutingProbe(Protocol):
    def ask(self, ctx: Any, routing_model: Model, payload: dict, *, timeout: float | None = None) -> ProbeResponse:
        """Send ``payload`` to ``routing_model`` through the router's own
        pipeline, bounded by ``timeout`` seconds (None: the probe's own
        configured choosing budget). ``ctx`` is the outer request context
        (used to nest the probe's request-id under it)."""
        ...


class LegacyProxyProbe:
    """Adapts an object exposing the historical ``forward_internal(body,
    model)`` method (test stubs) to the ``RoutingProbe`` port."""

    def __init__(self, proxy: Any):
        self._proxy = proxy

    def ask(self, ctx, routing_model, payload: dict, *, timeout: float | None = None) -> ProbeResponse:
        import json

        from router.forwarding.domain.outcomes import extract_fail_reason

        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        response = self._proxy.forward_internal(body, routing_model)
        content = getattr(response, "content", b"") or b""
        if isinstance(content, str):
            content = content.encode("utf-8", errors="replace")
        reason = getattr(response, "reason", "") or ""
        status_code = int(getattr(response, "status_code", 0) or 0)
        ok = status_code == 200
        return ProbeResponse(
            ok=ok, content=bytes(content), status_code=status_code, reason=reason,
            fail_reason=None if ok else extract_fail_reason(bytes(content), reason),
        )


__all__ = ["LegacyProxyProbe", "ProbeResponse", "RoutingProbe"]
