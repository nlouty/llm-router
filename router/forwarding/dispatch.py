"""② Dispatch — target resolution, the retry loop, the absolute deadline and
the disconnect scope (design doc §3.4). Home of today's ``_route_with_retry``
/ ``_handle_upstream_error`` overflow branch / ``_overflow_reduction_retry``
/ ``_retry_failure_response``: paths report facts, Dispatch decides.
"""
from __future__ import annotations

import json
import time
from typing import Any

from django.http import HttpRequest, HttpResponse

from router.config import APP_CONFIG
from router.forwarding.contexts import AdmittedRequest, DispatchPolicy, RequestContext, Target
from router.forwarding.domain.body import effective_output_limit, set_output_limit
from router.forwarding.contracts import LLM_CHOOSING_IP_ID, LLM_CHOOSING_USER_AGENT, Outcome, RetryHint
from router.forwarding.transport.finish import (
    error_payload,
    response_content_bytes,
    response_from_upstream,
    response_reason,
)
from router.forwarding.ledger import RequestLedger
from router.forwarding.domain.outcomes import extract_fail_reason
from router.forwarding.proxy import Proxy
from router.forwarding.rewrite import Rewrite
from router.observability.context import (
    clear_llm_choosing_deadline,
    clear_request_id,
    get_request_id,
    set_llm_choosing_deadline,
    set_request_id,
)
from router.observability.request_log import append_request_log, flush_request_log
from router.route_algorithm.probe import ProbeResponse
from router.services import proxy_logging, proxy_response
from router.admission.opencode import OpencodeVersionService
from router.admission.parser import RequestParser


class Dispatch:
    def __init__(self, owner: Any, proxy: Proxy, rewrite: Rewrite):
        self.owner = owner      # the ProxyService facade (candidate selection, VIP pool, chooser)
        self.proxy = proxy
        self.rewrite = rewrite

    # ------------------------------------------------------------------

    def run(self, ctx: RequestContext) -> HttpResponse:
        self._prepare(ctx)
        return self._route(ctx)

    # ------------------------------------------------------------------
    # RoutingProbe implementation (design §3.9 / D11)
    # ------------------------------------------------------------------

    def ask(self, ctx: RequestContext | None, routing_model: Any, payload: dict, *, timeout: float) -> ProbeResponse:
        """Re-enter the pipeline with ``DispatchPolicy.ROUTING_PROBE``: the
        choosing request gets the full client treatment (PD-aware candidates,
        cluster-aware chooser, retries, breaker) under the llm-choosing
        conventions (ip_id=0, user_agent="llm-choosing"), bounded by
        ``timeout``. ``skip_rewrite=True`` makes a second probe impossible.
        The outer request's id is restored afterwards so the caller's own
        candidate selection keeps logging under the outer record."""
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        parsed = RequestParser(
            int(APP_CONFIG.get("proxy", {}).get("default_max_tokens", 58528))
        ).parse(body, "chat/completions", is_vip=False)
        request = HttpRequest()
        request.method = "POST"
        request.path = "/v1/chat/completions"
        request._body = body  # Django 4.2: HttpRequest.body is read-only
        request.META = {
            "QUERY_STRING": "",
            "HTTP_CONTENT_TYPE": "application/json",
            "HTTP_USER_AGENT": LLM_CHOOSING_USER_AGENT,
        }
        record = RequestLedger.create_processing(
            LLM_CHOOSING_IP_ID,
            routing_model.id if routing_model is not None else 0,
            False,
            LLM_CHOOSING_USER_AGENT,
        )
        admitted = AdmittedRequest(
            django_request=request,
            path="chat/completions",
            identity=None,
            ip=None,
            ip_id=LLM_CHOOSING_IP_ID,
            user_ip_id=0,
            parsed=parsed,
            model=routing_model,
            user_agent=LLM_CHOOSING_USER_AGENT,
            is_vip_channel=False,
            is_identity_vip=False,
            is_auto=False,
            employee_no="",
            record=record,
        )
        deadline = time.monotonic() + timeout
        previous_request_id = get_request_id()
        # The contextvar is still what exempts choosing failures from the
        # circuit breaker (CircuitBreakerService has no ctx in hand) and what
        # the legacy ``_deadline_timeout`` reads; the policy carries the same
        # deadline for the kernel's explicit timeout clamping.
        set_llm_choosing_deadline(deadline)
        try:
            response = self.owner.forward_admitted(
                admitted, policy=DispatchPolicy.routing_probe(deadline, self.owner.max_attempts_per_request)
            )
            content = response_content_bytes(response)
            status_code = int(getattr(response, "status_code", 0) or 0)
            reason = response_reason(response)
            ok = status_code == 200
            return ProbeResponse(
                ok=ok, content=content, status_code=status_code, reason=reason,
                fail_reason=None if ok else extract_fail_reason(content, reason),
            )
        except Exception as exc:  # noqa: BLE001 — the probe reports, the router decides
            return ProbeResponse(ok=False, fail_reason=str(exc))
        finally:
            clear_llm_choosing_deadline()
            if previous_request_id is not None:
                set_request_id(previous_request_id)
            else:
                clear_request_id()

    # ------------------------------------------------------------------
    # target resolution
    # ------------------------------------------------------------------

    def _prepare(self, ctx: RequestContext) -> None:
        path = ctx.normalized_path
        if path == "chat/completions":
            if ctx.target_override is not None:
                # Hook-1 already decided (requested name mapped, issue #287):
                # the request diverts before auto routing, exactly like the
                # former early return in views.proxy — the body keeps the
                # requested model (rewritten to the provider name by the path).
                ctx.selection = self.owner.selection_context(ctx, auto_model_selection=False)
                return
            # resolve() always runs for chat: forced-session routing applies to
            # concrete models too (issue #357); the other rewrites are gated
            # by ``selection.auto_model_selection`` inside the algorithm.
            auto = self.rewrite.should_auto_select(ctx)
            ctx.selection = self.owner.selection_context(ctx, auto_model_selection=auto)
            self.rewrite.resolve(ctx)
            if self.rewrite.external_override(ctx):
                return
            self._select_candidates(ctx)
        elif path == "embeddings":
            # Embeddings skip auto routing entirely and select by least
            # connection (random among least-loaded); the body is forwarded
            # unchanged.
            ctx.selection = self.owner.selection_context(ctx, auto_model_selection=False)
            ctx.selection.router_result = path
            self._select_candidates(ctx)
            ctx.active_chooser = self.owner.auto_router.workload_chooser
        else:
            ctx.selection = self.owner.selection_context(ctx, auto_model_selection=False)
            ctx.selection.router_result = path
            self._select_candidates(ctx)

    def _select_candidates(self, ctx: RequestContext) -> None:
        candidates, served_as_vip = self.owner.select_candidates(
            ctx.path, ctx.model, ctx.is_vip_channel, ctx.is_identity_vip
        )
        ctx.candidates = candidates
        if served_as_vip:
            ctx.served_as_vip = True
            ctx.ledger.set_vip(True)

    # ------------------------------------------------------------------
    # the retry loop (today: _route_with_retry)
    # ------------------------------------------------------------------

    def _route(self, ctx: RequestContext) -> HttpResponse:
        state = ctx.state
        if ctx.target_override is None and not ctx.candidates:
            return self.owner.handle_no_candidates(ctx)

        candidates = ctx.candidates
        streaming_response = False
        set_request_id(ctx.request_id)
        try:
            if ctx.target_override is None:
                append_request_log(ctx.request_id, json.dumps({
                    "event": "route_start",
                    "candidates": [
                        {"id": s.id, "base_url": s.base_url, "role": getattr(s, "role", "mixed") or "mixed"}
                        for s in candidates
                    ],
                    "max_attempts": ctx.policy.max_attempts,
                    "stream": ctx.is_stream,
                }, ensure_ascii=False))
            # Absolute timeout budget: once the applicable timeout has
            # elapsed, the request must end as a 504 regardless of the last
            # failure (issue #198). llm-choosing requests carry a short
            # absolute deadline; each attempt's socket timeouts are clamped
            # to the remaining budget (RequestContext.*_timeout).
            request_started = time.monotonic()
            loop_top_deadline = ctx.effective_deadline()
            if loop_top_deadline is not None:
                deadline = loop_top_deadline
            else:
                budget = ctx.timeouts.stream_total if ctx.is_stream else ctx.timeouts.normal_read
                deadline = request_started + budget
            while state.attempts < ctx.policy.max_attempts:
                if ctx.disconnect.disconnect_event.is_set():
                    # The client is gone: nothing this loop can produce will
                    # be delivered. Finish as 499 instead of burning more
                    # attempts (issue #323).
                    return self._client_closed(ctx)
                if loop_top_deadline is not None and time.monotonic() >= deadline:
                    state.last_status = 504
                    state.last_reason = "Gateway Timeout"
                    append_request_log(ctx.request_id, json.dumps({
                        "event": "timeout_budget_exceeded",
                        "elapsed_ms": int((time.monotonic() - request_started) * 1000),
                        "attempts": state.attempts,
                    }, ensure_ascii=False))
                    break
                if ctx.target_override is not None:
                    target = ctx.target_override
                else:
                    server = ctx.effective_chooser().choose(candidates, ctx.selection, state.attempted_server_ids)
                    if server is None:
                        append_request_log(ctx.request_id, json.dumps({
                            "event": "no_server_available",
                            "attempts_exhausted": True,
                        }, ensure_ascii=False))
                        break
                    append_request_log(ctx.request_id, json.dumps({
                        "event": "server_chosen",
                        "server_id": server.id,
                        "base_url": server.base_url,
                        "role": getattr(server, "role", "mixed") or "mixed",
                        "group_id": getattr(server, "group_id", None),
                        "workload": int(getattr(server, "workload", 0) or 0),
                        "active_tokens": float(getattr(server, "active_tokens", 0.0) or 0.0),
                        "attempt": state.attempts + 1,
                    }, ensure_ascii=False))
                    target = Target.for_server(server)

                result = self.proxy.attempt(ctx, target)

                if result.response is not None:
                    streaming_response = result.streaming
                    return result.response
                if result.candidates_override is not None:
                    candidates = result.candidates_override
                if result.body_override is not None:
                    ctx.rewrite_body(result.body_override)
                if result.retry is None:
                    break
                if result.retry.hint is RetryHint.CONTEXT_OVERFLOW:
                    # Retry on a same-model server with a strictly larger
                    # context window; the router never switches models on
                    # overflow (issue #224). With no larger window left, step
                    # the output-token budget down the configured ladder
                    # (issue #306); once that is exhausted the real upstream
                    # error surfaces.
                    higher = self.owner.larger_window_candidates(
                        ctx.path, ctx.model, ctx.served_as_vip, result.retry.failed_context_window
                    )
                    if higher:
                        candidates = higher
                    elif result.retry.allow_output_reduction:
                        reduced = self._overflow_reduction(ctx)
                        if reduced is None:
                            break
                        candidates = reduced
                    else:
                        # The path declared the ladder useless for this
                        # overflow (PD's max_tokens=1 prefill probe): surface
                        # the real upstream error.
                        break
                now = time.monotonic()
                if now >= deadline:
                    state.last_status = 504
                    state.last_reason = "Gateway Timeout"
                    append_request_log(ctx.request_id, json.dumps({
                        "event": "timeout_budget_exceeded",
                        "elapsed_ms": int((now - request_started) * 1000),
                        "attempts": state.attempts,
                    }, ensure_ascii=False))
                    break
                continue
            return self._exhausted(ctx)
        finally:
            if not streaming_response:
                ctx.disconnect.close()
            flush_request_log(ctx.request_id)
            clear_request_id()

    # ------------------------------------------------------------------
    # overflow ladder (today: _overflow_reduction_retry)
    # ------------------------------------------------------------------

    def _overflow_reduction(self, ctx: RequestContext) -> list | None:
        state = ctx.state
        fallbacks = self.owner.context_overflow_output_fallbacks
        current = effective_output_limit(ctx.body)
        while state.overflow_reduction_index < len(fallbacks):
            value = fallbacks[state.overflow_reduction_index]
            state.overflow_reduction_index += 1
            if current is None or value >= current:
                continue
            new_body = set_output_limit(ctx.body, value)
            if new_body is None:
                return None
            append_request_log(ctx.request_id, json.dumps({
                "event": "context_overflow_output_reduction",
                "from_max_tokens": current,
                "to_max_tokens": value,
            }, ensure_ascii=False))
            candidates, _ = self.owner.select_candidates(ctx.path, ctx.model, ctx.served_as_vip)
            if not candidates:
                return None
            # Each step-down is a materially new request: the same servers may
            # fit with the smaller output budget, so the budget resets.
            state.attempts = 0
            state.attempted_server_ids.clear()
            ctx.rewrite_body(new_body)
            return candidates
        return None

    # ------------------------------------------------------------------
    # terminal responses
    # ------------------------------------------------------------------

    def _exhausted(self, ctx: RequestContext) -> HttpResponse:
        """Retries exhausted (all candidates tried or max attempts hit). If the
        last failure was a real upstream error, return that response so the
        caller sees the actual upstream status/body; synthesize 502/504 only
        for failures with no body (today: _retry_failure_response)."""
        state = ctx.state
        proxy_logging.log_request_context_for(ctx.selection)
        final_server_id = state.last_server.id if state.last_server is not None else None
        proxy_logging.maybe_log_multi_server_route(ctx.request_id, state.attempted_server_ids, final_server_id)
        final_target = state.last_target_pod_ip or (
            self.owner.target_identifier(state.last_server) if state.last_server is not None else None
        )

        if state.last_upstream is not None and state.last_status >= 400:
            proxy_logging.log_failure_response(ctx.request_id, final_target, state.last_status, state.last_content)
            proxy_response.finish_upstream_error(
                ctx.record, state.last_status, state.last_fail_reason or state.last_reason,
                final_target, ctx.model, state.attempts, ctx.selection,
            )
            self.owner.after_finish(ctx.served_as_vip, ctx.model)
            self._maybe_delay_opencode(ctx, state.last_status)
            return response_from_upstream(state.last_upstream, state.last_content, state.last_status)

        status = 504 if state.last_status == 504 else 502
        message = "request timeout" if status == 504 else "502 Bad Gateway"
        reason = state.transport_fail_reason or message
        proxy_response.finish_retry_failure(ctx.record, status, reason, final_target, state.attempts, ctx.selection)
        self.owner.after_finish(ctx.served_as_vip, ctx.model)
        error_type = "gateway_timeout_error" if status == 504 else "server_error"
        # The opencode failure delay exists to backpressure retry storms on
        # fast failures. After a 504 the client has already waited the full
        # timeout budget; sleeping another 180s here only postpones the
        # timeout response (and lets an upstream proxy cut it off).
        if status != 504:
            self._maybe_delay_opencode(ctx, status)
        return HttpResponse(json.dumps(error_payload(message, error_type)), status=status, content_type="application/json")

    def _client_closed(self, ctx: RequestContext) -> HttpResponse:
        proxy_response.finish_client_closed(ctx.record)
        self.owner.after_finish(ctx.served_as_vip, ctx.model)
        return HttpResponse(status=499)

    @staticmethod
    def _maybe_delay_opencode(ctx: RequestContext, status_code: int) -> None:
        if ctx.maybe_delay_opencode is not None:
            ctx.maybe_delay_opencode(ctx.user_agent, status_code)


__all__ = ["Dispatch", "Outcome"]
