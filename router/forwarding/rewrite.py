"""② Request rewriting (design doc §2.1 ``rewrite.py``): the auto-routing
entrance, body synchronisation and the optional real tokenizer count (moved
here from the facade in Phase C4a), plus the external-provider lookup after
the model has been resolved (hook-2).

The routing LLM call itself is made through ``AutoRouteAlgorithm`` which
reaches the kernel via the ``RoutingProbe`` port (D11).
"""
from __future__ import annotations

import json
from typing import Any

from router.forwarding.contexts import RequestContext, Target
from router.admission.external_routes import ExternalRouteService
from router.admission.parser import ParsedRequest
from router.observability.request_log import append_request_log
from router.utils.token_count import count_tokens_with_latency


class Rewrite:
    def __init__(self, owner: Any, tokenizer_enabled: bool = False):
        self.owner = owner  # the ProxyService facade: auto_router
        self.tokenizer_enabled = bool(tokenizer_enabled)   # config toggle (the facade exposes it as a property)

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
        self.count_tokens_after_selection(ctx.parsed, ctx.record, ctx.model)

    def count_tokens_after_selection(self, parsed, record, model) -> None:
        """Count tokens with the resolved model's tokenizer when enabled.
        Runs after model selection so a real tokenizer path is always known.
        Skipped when the toggle is off (default) or the model has no path."""
        if not self.tokenizer_enabled:
            return
        if model is None or not getattr(model, "model_path", None):
            return
        if not isinstance(parsed, ParsedRequest):
            return
        count, latency_ms, error = count_tokens_with_latency(
            model.model_path,
            parsed.body.decode("utf-8", errors="replace"),
        )
        parsed.estimated_full_body_tokens = count
        parsed.tokenizer_latency_ms = latency_ms
        parsed.tokenizer_error = error
        record.estimate_tokens = count
        record.save(update_fields=["estimate_tokens"])
        tokenizer_event = {"event": "tokenizer_count", "request_id": record.id, "tokens": count, "latency_ms": latency_ms}
        if error:
            tokenizer_event["error"] = error
        append_request_log(record.id, json.dumps(tokenizer_event, ensure_ascii=False))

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
