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
from router.models import ExternalModelMapping
from router.observability.request_log import append_request_log
from router.route_algorithm.external_policy import record_key_entry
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
        """Issue #373 hook-2 (after auto routing): apply the resolved model's
        external policy — ``primary`` always diverts, ``backup`` diverts a new
        conversation when the internal deployment is over its threshold and
        keeps a continuation with the holder of its prefix (a provider key, or
        the internal server), a forced rule diverts regardless, ``never``
        never does. VIP-port requests never go external."""
        if ctx.is_vip_channel:
            return False
        model_name = ctx.model.model_name if ctx.model is not None else ctx.parsed.model_name
        if not model_name:
            return False
        service = ExternalRouteService()
        policy = service.policy(model_name)
        if policy is None or policy.mode == ExternalModelMapping.MODE_NEVER:
            return False
        identity = ctx.identity
        holder = self._prefix_holder(ctx, model_name)
        resolved = service.resolve(
            model_name,
            holder=holder,
            model_id=ctx.model_id,
            zone=getattr(ctx.record, "zone", None),
            employee_no=ctx.employee_no,
            department_id=getattr(identity, "department_id", None) if identity is not None else None,
        )
        if resolved is None:
            # Stays internal: the chooser's choose() records the pair.
            return False
        key, policy, reason = resolved
        # The row records what the key placement reuses (issue #373): the
        # key's own entry when the choice followed the holder, (0, None) when
        # it is a cold / overflow / forced key — Attempt.begin writes the pair.
        record_key_entry(ctx.selection, holder, key.id)
        ctx.target_override = Target.external(key, policy, ctx.model_id, holder=holder)
        ctx.external_reason = reason
        return True

    @staticmethod
    def _prefix_holder(ctx: RequestContext, model_name: str):
        """The prefix cache's view of the request for ``model_name`` (issue
        #373): which internal server or provider key holds its longest cached
        prefix. None without a prefix-cache chooser or on a cache failure —
        the decision then treats the request as a new conversation."""
        hook = getattr(ctx.effective_chooser(), "prefix_holder", None)
        if hook is None or ctx.selection is None:
            return None
        try:
            return hook(ctx.selection, model_name=model_name)
        except Exception as exc:  # noqa: BLE001 — the cache is an optimisation
            append_request_log(ctx.request_id, json.dumps({
                "event": "prefix_holder_error",
                "model": model_name,
                "error": str(exc)[:200],
            }, ensure_ascii=False))
            return None
