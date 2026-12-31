"""② Dispatch — target resolution, the retry loop, the absolute deadline and
the disconnect scope (design doc §3.4). Home of today's ``_route_with_retry``
/ ``_handle_upstream_error`` overflow branch / ``_overflow_reduction_retry``
/ ``_retry_failure_response``: paths report facts, Dispatch decides.

Target resolution (the selection view, the candidate pools with their
per-request memo, the VIP pool and its scale-down) moved here from the
``ProxyService`` facade in Phase C4a; candidate reads go through the
``ServerLedger`` port so the kernel never imports ``repositories``.
"""
from __future__ import annotations

import json
import random
import time
from typing import Any

from django.http import HttpRequest, HttpResponse

from router.config import APP_CONFIG
from router.governance.vip import VIPChannelService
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
    clear_request_id,
    get_request_id,
    set_request_id,
)
from router.observability.request_log import append_request_log, flush_request_log
from router.route_algorithm.base import ServerSelectionContext
from router.route_algorithm.probe import ProbeResponse
from router.utils.headers import requests_new_server
from router.utils.target import server_target
from router.observability import events
from router.admission.parser import RequestParser


class Dispatch:
    def __init__(self, owner: Any, proxy: Proxy, rewrite: Rewrite, *, servers: Any,
                 max_attempts_per_request: int, context_overflow_output_fallbacks: list[int],
                 workload_chooser: Any = None):
        # ``owner`` is the ProxyService facade and is reached for exactly one
        # thing: ``forward_admitted``, the probe re-entry (design D11).
        # Everything else Dispatch needs it owns itself.
        self.owner = owner
        self.proxy = proxy
        self.rewrite = rewrite
        self.servers = servers                                   # ServerLedger (reads + VIP cooldown demotion)
        self.max_attempts_per_request = int(max_attempts_per_request)
        self.context_overflow_output_fallbacks = list(context_overflow_output_fallbacks)
        self.vip_service = VIPChannelService()
        # The embeddings path selects by least connection (random among the
        # least-loaded servers by ``servers.workload``); injected by the
        # composition root so Dispatch never reaches into the auto router.
        self.workload_chooser = workload_chooser
        # Per-request memo for candidate queries (one Dispatch instance
        # serves exactly one request).
        self._candidate_cache: dict = {}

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
        # The policy carries the deadline: the probe's context clamps every
        # leg's socket timeouts to it (RequestContext.*_timeout) and its
        # ledger view exempts its failures from the circuit breaker (D11).
        try:
            response = self.owner.forward_admitted(
                admitted, policy=DispatchPolicy.routing_probe(deadline, self.max_attempts_per_request)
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
            # resolve() always runs for chat: forced-session routing applies to
            # concrete models too (issue #357); the other rewrites are gated
            # by ``selection.auto_model_selection`` inside the algorithm.
            # The external policy (issue #373) is applied to the *resolved*
            # model at hook-2: a primary model, a forced rule, or a backup
            # model's overflow diverts before any internal candidate is
            # selected.
            auto = self.rewrite.should_auto_select(ctx)
            ctx.selection = self.selection_context(ctx, auto_model_selection=auto)
            self.rewrite.resolve(ctx)
            if self.rewrite.external_override(ctx):
                return
            self._select_candidates(ctx)
        elif path == "embeddings":
            # Embeddings skip auto routing entirely and select by least
            # connection (random among least-loaded); the body is forwarded
            # unchanged.
            ctx.selection = self.selection_context(ctx, auto_model_selection=False)
            ctx.selection.router_result = path
            self._select_candidates(ctx)
            ctx.active_chooser = self.workload_chooser
        else:
            ctx.selection = self.selection_context(ctx, auto_model_selection=False)
            ctx.selection.router_result = path
            self._select_candidates(ctx)

    def _select_candidates(self, ctx: RequestContext) -> None:
        candidates, served_as_vip = self.select_candidates(
            ctx.path, ctx.model, ctx.is_vip_channel, ctx.is_identity_vip
        )
        ctx.candidates = candidates
        if served_as_vip:
            ctx.served_as_vip = True
            ctx.ledger.set_vip(True)

    # ------------------------------------------------------------------
    # target resolution: selection view, candidate pools, VIP pool
    # (moved from the ProxyService facade in Phase C4a)
    # ------------------------------------------------------------------

    def selection_context(self, ctx: RequestContext, *, auto_model_selection: bool) -> ServerSelectionContext:
        parsed, record, model = ctx.parsed, ctx.record, ctx.model
        return ServerSelectionContext(
            request_id=record.id,
            ip_id=ctx.ip_id,
            model_id=model.id if model else 0,
            model_name=model.model_name if model else None,
            path=ctx.path,
            method=ctx.method,
            is_stream=parsed.stream,
            body=parsed.body,
            headers=ctx.headers,
            origin_model_name=parsed.model_name,
            auto_model_selection=auto_model_selection,
            session=getattr(record, "session", None),
            retry_with_new_server=requests_new_server(ctx.headers),
            body_data=getattr(parsed, "data", None),
            estimate_tokens=int(getattr(parsed, "estimated_full_body_tokens", 0) or 0),
        )

    def candidates_for_request(self, path: str, model_id: int | None, vip: bool | None = None, min_context_window: int = 0):
        if path.rstrip("/") == "models" and model_id is None:
            candidates = self.servers.list_all_online()
            return [random.choice(candidates)] if candidates else []
        return self.pd_holders_cached(model_id, vip=vip, min_context_window=min_context_window)

    def pd_holders_cached(self, model_id: int | None, vip: bool | None = None, min_context_window: int = 0) -> list:
        """list_pd_holders memoized for the lifetime of this request."""
        key = ("pd_holders", model_id, vip, min_context_window)
        cached = self._candidate_cache.get(key)
        if cached is None:
            cached = self.servers.list_pd_holders(model_id, vip=vip, min_context_window=min_context_window)
            self._candidate_cache[key] = cached
        return cached

    def select_candidates(self, path: str, model, is_vip_channel: bool, is_identity_vip: bool = False, min_context_window: int = 0):
        model_id = model.id if model else None
        if path.rstrip("/") == "models" and model_id is None:
            return self.candidates_for_request(path, None), False

        if self.vip_service.is_vip_eligible(model):
            self.servers.demote_expired_cooldowns(self.vip_service.cooldown_seconds, model.id)

        if (is_vip_channel or is_identity_vip) and self.vip_service.is_vip_eligible(model):
            return self.vip_service.select_candidates(model)
        return self.candidates_for_request(path, model_id, vip=False, min_context_window=min_context_window), False

    def larger_window_candidates(self, path, model, served_as_vip, failed_context_window: int) -> list:
        """Same-model candidates whose context window is strictly larger than
        ``failed_context_window`` (NULL counts as unlimited)."""
        candidates, _ = self.select_candidates(
            path, model, served_as_vip, min_context_window=failed_context_window,
        )
        return candidates

    def handle_no_candidates(self, ctx: RequestContext) -> HttpResponse:
        record, context, model = ctx.record, ctx.selection, ctx.model
        reason = "no available server"
        if model is not None:
            reason = f"no available server for model {model.model_name}"
        append_request_log(record.id, json.dumps({
            "event": "no_candidates",
            "request_id": record.id,
            "reason": reason,
            "model": model.model_name if model else None,
        }, ensure_ascii=False))
        events.log_request_context_for(context)
        ctx.ledger.finish_no_candidates(reason, context, model)
        self._maybe_delay_opencode(ctx, 502)
        return HttpResponse(
            json.dumps(error_payload("502 Bad Gateway", "server_error")),
            status=502,
            content_type="application/json",
        )

    def after_finish(self, served_as_vip: bool, model) -> None:
        """VIP scale-down once the request reached a terminal state."""
        if served_as_vip and model is not None:
            self.vip_service.maybe_scale_down(model)

    # ------------------------------------------------------------------
    # the retry loop (today: _route_with_retry)
    # ------------------------------------------------------------------

    def _route(self, ctx: RequestContext) -> HttpResponse:
        state = ctx.state
        if ctx.target_override is None and not ctx.candidates:
            return self.handle_no_candidates(ctx)

        candidates = ctx.candidates
        streaming_response = False
        set_request_id(ctx.request_id)
        try:
            if ctx.target_override is None:
                self._log_route_start(ctx)
            # Absolute timeout budget: once the applicable timeout has
            # elapsed, the request must end as a 504 regardless of the last
            # failure (issue #198). llm-choosing requests carry a short
            # absolute deadline; each attempt's socket timeouts are clamped
            # to the remaining budget (RequestContext.*_timeout).
            request_started = time.monotonic()
            loop_top_deadline, deadline = self._absolute_deadline(ctx, request_started)
            while state.attempts < ctx.policy.max_attempts:
                if ctx.disconnect.disconnect_event.is_set():
                    # The client is gone: nothing this loop can produce will
                    # be delivered. Finish as 499 instead of burning more
                    # attempts (issue #323).
                    return self._client_closed(ctx)
                if loop_top_deadline is not None and time.monotonic() >= deadline:
                    self._log_timeout_budget_exceeded(ctx, request_started, time.monotonic())
                    break
                if ctx.target_override is not None:
                    target = ctx.target_override
                else:
                    target = self._choose_target(ctx, candidates)
                    if target is None:
                        break

                response, streaming_response, candidates, stop = self._attempt_round(
                    ctx, target, candidates, deadline, request_started
                )
                if response is not None:
                    return response
                if stop:
                    break
            return self._exhausted(ctx)
        finally:
            if not streaming_response:
                ctx.disconnect.close()
            flush_request_log(ctx.request_id)
            clear_request_id()

    @staticmethod
    def _log_route_start(ctx: RequestContext) -> None:
        append_request_log(ctx.request_id, json.dumps({
            "event": "route_start",
            "candidates": [
                {"id": s.id, "base_url": s.base_url, "role": getattr(s, "role", "mixed") or "mixed"}
                for s in ctx.candidates
            ],
            "max_attempts": ctx.policy.max_attempts,
            "stream": ctx.is_stream,
        }, ensure_ascii=False))

    @staticmethod
    def _absolute_deadline(ctx: RequestContext, request_started: float) -> tuple[float | None, float]:
        """``(configured deadline or None, effective deadline)``: the request's own
        absolute deadline when it carries one (llm-choosing), else the start time
        plus the applicable total budget. Only a configured deadline is re-checked
        at the loop top."""
        configured = ctx.effective_deadline()
        if configured is not None:
            return configured, configured
        budget = ctx.timeouts.stream_total if ctx.is_stream else ctx.timeouts.normal_read
        return None, request_started + budget

    @staticmethod
    def _log_timeout_budget_exceeded(ctx: RequestContext, request_started: float, now: float) -> None:
        """The absolute budget is spent: the request ends as a 504 whatever the
        last failure was (issue #198)."""
        ctx.state.last_status = 504
        ctx.state.last_reason = "Gateway Timeout"
        append_request_log(ctx.request_id, json.dumps({
            "event": "timeout_budget_exceeded",
            "elapsed_ms": int((now - request_started) * 1000),
            "attempts": ctx.state.attempts,
        }, ensure_ascii=False))

    def _choose_target(self, ctx: RequestContext, candidates: list) -> Target | None:
        """The chooser's next server as a Target, with the server_chosen log;
        ``None`` (logged as no_server_available) when nothing is left."""
        server = ctx.effective_chooser().choose(candidates, ctx.selection, ctx.state.attempted_server_ids)
        if server is None:
            append_request_log(ctx.request_id, json.dumps({
                "event": "no_server_available",
                "attempts_exhausted": True,
            }, ensure_ascii=False))
            return None
        append_request_log(ctx.request_id, json.dumps({
            "event": "server_chosen",
            "server_id": server.id,
            "base_url": server.base_url,
            "role": getattr(server, "role", "mixed") or "mixed",
            "group_id": getattr(server, "group_id", None),
            "workload": int(getattr(server, "workload", 0) or 0),
            "active_tokens": float(getattr(server, "active_tokens", 0.0) or 0.0),
            "attempt": ctx.state.attempts + 1,
        }, ensure_ascii=False))
        return Target.for_server(server)

    def _attempt_round(
        self, ctx: RequestContext, target: Target, candidates: list, deadline: float, request_started: float
    ) -> tuple[HttpResponse | None, bool, list, bool]:
        """One attempt on ``target``: returns ``(response to deliver now or None,
        whether it streams, candidates for the next round, stop)``. ``stop`` is
        set when the attempt is terminal or the budget ran out."""
        result = self.proxy.attempt(ctx, target)
        if result.response is not None:
            return result.response, result.streaming, candidates, False
        if result.candidates_override is not None:
            candidates = result.candidates_override
        if result.body_override is not None:
            ctx.rewrite_body(result.body_override)
        if result.retry is None:
            return None, False, candidates, True
        if result.retry.hint is RetryHint.CONTEXT_OVERFLOW:
            retry_candidates = self._overflow_candidates(ctx, result.retry)
            if retry_candidates is None:
                return None, False, candidates, True
            candidates = retry_candidates
        now = time.monotonic()
        if now >= deadline:
            self._log_timeout_budget_exceeded(ctx, request_started, now)
            return None, False, candidates, True
        return None, False, candidates, False

    def _overflow_candidates(self, ctx: RequestContext, retry) -> list | None:
        """Candidates for a context-overflow retry: the router never switches
        models on overflow (issue #224), so first a same-model server with a
        strictly larger context window; with no larger window left, the
        output-token budget steps down the configured ladder (issue #306) when
        the path allows it. ``None`` means the real upstream error surfaces:
        the ladder is exhausted, or the path declared it useless for this
        overflow (PD's max_tokens=1 prefill probe)."""
        higher = self.larger_window_candidates(
            ctx.path, ctx.model, ctx.served_as_vip, retry.failed_context_window
        )
        if higher:
            return higher
        if retry.allow_output_reduction:
            return self._overflow_reduction(ctx)
        return None

    # ------------------------------------------------------------------
    # overflow ladder (today: _overflow_reduction_retry)
    # ------------------------------------------------------------------

    def _overflow_reduction(self, ctx: RequestContext) -> list | None:
        state = ctx.state
        fallbacks = self.context_overflow_output_fallbacks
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
            candidates, _ = self.select_candidates(ctx.path, ctx.model, ctx.served_as_vip)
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
        events.log_request_context_for(ctx.selection)
        final_server_id = state.last_server.id if state.last_server is not None else None
        events.maybe_log_multi_server_route(ctx.request_id, state.attempted_server_ids, final_server_id)
        final_target = state.last_target_pod_ip or (
            server_target(state.last_server) if state.last_server is not None else None
        )

        if state.last_upstream is not None and state.last_status >= 400:
            events.log_failure_response(ctx.request_id, final_target, state.last_status, state.last_content)
            ctx.ledger.finish_upstream_error(
                state.last_status, state.last_fail_reason or state.last_reason,
                final_target, ctx.model, state.attempts, ctx.selection,
            )
            self.after_finish(ctx.served_as_vip, ctx.model)
            self._maybe_delay_opencode(ctx, state.last_status)
            return response_from_upstream(state.last_upstream, state.last_content, state.last_status)

        status = 504 if state.last_status == 504 else 502
        message = "request timeout" if status == 504 else "502 Bad Gateway"
        reason = state.transport_fail_reason or message
        ctx.ledger.finish_retry_failure(status, reason, final_target, state.attempts, ctx.selection)
        self.after_finish(ctx.served_as_vip, ctx.model)
        error_type = "gateway_timeout_error" if status == 504 else "server_error"
        # The opencode failure delay exists to backpressure retry storms on
        # fast failures. After a 504 the client has already waited the full
        # timeout budget; sleeping another 180s here only postpones the
        # timeout response (and lets an upstream proxy cut it off).
        if status != 504:
            self._maybe_delay_opencode(ctx, status)
        return HttpResponse(json.dumps(error_payload(message, error_type)), status=status, content_type="application/json")

    def _client_closed(self, ctx: RequestContext) -> HttpResponse:
        ctx.ledger.finish_client_closed()
        self.after_finish(ctx.served_as_vip, ctx.model)
        return HttpResponse(status=499)

    @staticmethod
    def _maybe_delay_opencode(ctx: RequestContext, status_code: int) -> None:
        if ctx.maybe_delay_opencode is not None:
            ctx.maybe_delay_opencode(ctx.user_agent, status_code)


__all__ = ["Dispatch", "Outcome"]
