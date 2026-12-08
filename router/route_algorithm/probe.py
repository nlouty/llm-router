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


__all__ = ["ProbeResponse", "RoutingProbe"]
