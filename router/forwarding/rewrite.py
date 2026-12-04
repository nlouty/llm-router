"""② Request rewriting (design doc §2.1 ``rewrite.py``): the auto-routing
entrance, body synchronisation, the optional real tokenizer count and the
external-provider lookup after the model has been resolved (hook-2).

The routing LLM call itself is made through ``AutoRouteAlgorithm`` which, for
now, still reaches ``ProxyService.forward_internal``; the ``RoutingProbe``
port inversion is Phase 6.
"""
from __future__ import annotations

from typing import Any

from router.forwarding.contexts import RequestContext, Target
from router.admission.external_routes import ExternalRouteService


class Rewrite:
    def __init__(self, owner: Any):
        self.owner = owner  # the ProxyService facade: auto_router + _count_tokens_after_selection

    def should_auto_select(self, ctx: RequestContext) -> bool:
        if ctx.policy.skip_rewrite:
            return False
        return self.owner.auto_router.should_auto_select(ctx.parsed, ctx.model, ctx.is_vip_channel)

    def resolve(self, ctx: RequestContext) -> None:
        """Resolve the final model (multimodal → forced session → small
        request → complexity) and keep every body representation in sync.
        The context is attached to the selection so the routing probe can
        nest its own request-id under this request (design D11)."""
        ctx.selection.ctx = ctx
        decision = self.owner.auto_router.resolve(
            ctx.parsed, ctx.record, ctx.selection, ctx.model, ctx.is_vip_channel
        )
        ctx.model = decision.model
        self.owner.count_tokens_after_selection(ctx.parsed, ctx.record, ctx.model)

    def external_override(self, ctx: RequestContext) -> bool:
        """Issue #287 hook-2: after auto routing ran, a resolved model that is
        mapped on the employee's provider diverts the request there. VIP-port
        requests never go external."""
        if not ctx.employee_no or ctx.is_vip_channel or ctx.model is None:
            return False
        external = ExternalRouteService().resolve(ctx.employee_no, ctx.model.model_name)
        if external is None:
            return False
        route, mapping = external
        ctx.target_override = Target.external(route, mapping, ctx.model_id)
        return True
