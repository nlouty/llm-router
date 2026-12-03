"""``ProxyService`` — the forwarding kernel's facade (design doc §2.3).

The orchestration itself lives in ``router.forwarding``:

* ``admission.admit``               — the admission stage (called from ``views.proxy``)
* ``forwarding.dispatch.Dispatch``   — the retry loop / deadline / overflow ladder
* ``forwarding.proxy.Proxy``         — general beginning → path → general ending
* ``forwarding.attempt.Attempt``     — per-attempt bookkeeping and completion
* ``forwarding.paths.*``             — pd-mix (native), PD / external (legacy adapters until Phases 4/5)

This class keeps the public entry points (``forward`` with the historical
signature, ``forward_internal``) and the candidate / VIP / chooser plumbing the
loop depends on, and it is still the seam the existing tests use
(``_perform_request`` for the mixed path, ``_route_with_retry``).
"""
from __future__ import annotations

import importlib
import json
import logging
import random
import time
import traceback
from dataclasses import dataclass
from typing import Any

from django.http import HttpResponse
import requests  # noqa: F401  (imported by tests via ``router.services.proxy.requests``)

from router.config import APP_CONFIG
from router.forwarding.contexts import (
    AdmittedRequest,
    DispatchPolicy,
    RequestContext,
    RetryState,
    Target,
)
from router.forwarding.dispatch import Dispatch
from router.forwarding.paths.external import External
from router.forwarding.paths.pd_disaggregation import PdDisaggregation
from router.forwarding.paths.pd_mix import PdMix
from router.forwarding.proxy import Proxy
from router.forwarding.rewrite import Rewrite
from router.forwarding.transport import http
from router.forwarding.contracts import TargetKind
from router.forwarding.transport.finish import attach_response_close_hook, error_payload, error_response
from router.forwarding.ledger import RepositoryServerLedger
from router.forwarding.domain.body import effective_output_limit, set_output_limit
from router.repositories.requests import (
    LLM_CHOOSING_IP_ID,
    LLM_CHOOSING_USER_AGENT,
    RequestRepository,
)
from router.repositories.servers import ServerRepository
from router.route_algorithm.base import ServerSelectionContext
from router.route_algorithm.least_connection import LeastConnectionServerChooser
from router.breaker import CircuitBreakerService
from router.admission.opencode import OpencodeVersionService
from router.admission.parser import ParsedRequest, RequestParser
from router.services import proxy_logging, proxy_response
from router.observability.context import (
    clear_llm_choosing_deadline,
    clear_request_id,
    get_llm_choosing_deadline,
    get_request_id,
    set_llm_choosing_deadline,
    set_request_id,
)
from router.observability.request_log import append_request_log, append_verbose_request_log, flush_request_log
from router.services.vip_channel import VIPChannelService
from router.route_algorithm.auto import AutoRouteAlgorithm
from router.utils.session import extract_session_id
from router.utils.target import server_target
from router.utils.token_count import count_tokens_with_latency

logger = logging.getLogger(__name__)

# Compatibility alias: the loop state used to be a private class here.
_RetryState = RetryState


@dataclass
class _RouteAttemptResult:
    """Legacy result shape still produced by ``PDForwardService`` (removed in
    Phase 4 together with the legacy adapter)."""

    response: Any = None
    should_retry: bool = False
    candidates: Any = None
    model: Any = None
    body: bytes | None = None


class ProxyService:
    def __init__(self, chooser=None):
        proxy_config = APP_CONFIG.get("proxy", {})
        lb_config = APP_CONFIG.get("load_balancer", {})
        self.max_attempts_per_request = int(lb_config.get("max_attempts_per_request", 3))
        self.chooser = chooser or self._load_chooser(str(lb_config.get("chooser_class", "router.route_algorithm.least_connection.LeastConnectionServerChooser")))
        # The routing LLM is reached through the RoutingProbe port (D11); the
        # facade implements it (``ask``) and still exposes ``_pd_holders_cached``
        # for the algorithm's per-request candidate memo.
        self.auto_router = AutoRouteAlgorithm(self.chooser, proxy=self, probe=self)
        self.stream_timeout = (
            float(proxy_config.get("stream_connect_timeout_seconds", 30)),
            float(proxy_config.get("stream_read_timeout_seconds", 3660)),
        )
        self.normal_timeout = (
            float(proxy_config.get("normal_connect_timeout_seconds", 5)),
            float(proxy_config.get("normal_read_timeout_seconds", 3660)),
        )
        self.llm_choosing_timeout = float(proxy_config.get("llm_choosing_timeout_seconds", 10))
        self.stream_total_timeout = float(proxy_config.get("stream_total_timeout_seconds", 3660))
        self.context_overflow_output_fallbacks = [
            int(v) for v in proxy_config.get("context_overflow_output_fallbacks", [38528, 18528])
        ]
        self.client_disconnect_check_interval = float(proxy_config.get("client_disconnect_check_interval_seconds", 0.5))
        self.opencode_failure_delay = float(proxy_config.get("opencode_failure_delay_seconds", 30))
        self.circuit_breaker = CircuitBreakerService()
        self.vip_service = VIPChannelService()
        self.vip_port = int(APP_CONFIG.get("server", {}).get("vip_port", 8008))
        self.tokenizer_enabled = bool(APP_CONFIG.get("tokenizer", {}).get("enabled", False))
        self._active_chooser = None
        # Per-request memo for candidate queries (one ProxyService instance
        # serves exactly one request).
        self._candidate_cache: dict = {}

        # forwarding kernel wiring
        self.server_ledger = RepositoryServerLedger()
        self.proxy = Proxy(
            {
                TargetKind.MIXED: PdMix(),
                TargetKind.PREFILLER: PdDisaggregation(),
                TargetKind.EXTERNAL: External(),
            },
            self.server_ledger,
        )
        self.rewrite = Rewrite(self)
        self.dispatch = Dispatch(self, self.proxy, self.rewrite)

    # ==================================================================
    # entry points
    # ==================================================================

    def forward(self, django_request, path: str, parsed, ip_id: int | None, model, user_agent: str | None,
                is_vip_channel: bool = False, user_ip_id: int = 0, is_identity_vip: bool = False,
                skip_auto_selection: bool = False, employee_no: str = ""):
        """Historical entry point (kept for callers and tests): creates the
        processing record, then hands an ``AdmittedRequest`` to the kernel."""
        normalized = path.rstrip("/")
        session = extract_session_id(dict(django_request.headers)) if normalized == "chat/completions" else None
        record = self._create_processing_record(ip_id, model, parsed, user_agent, user_ip_id=user_ip_id, session=session)
        admitted = AdmittedRequest(
            django_request=django_request,
            path=path,
            identity=None,
            ip=None,
            ip_id=ip_id,
            user_ip_id=user_ip_id,
            parsed=parsed,
            model=model,
            user_agent=user_agent,
            is_vip_channel=is_vip_channel,
            is_identity_vip=is_identity_vip,
            is_auto=False,
            employee_no=employee_no,
            record=record,
        )
        policy = DispatchPolicy.client(self.max_attempts_per_request)
        if skip_auto_selection:
            policy = DispatchPolicy(policy.kind, True, policy.deadline, policy.max_attempts)
        return self.forward_admitted(admitted, policy=policy)

    def forward_admitted(self, admitted: AdmittedRequest, policy: DispatchPolicy | None = None) -> HttpResponse:
        """Open the per-request log for the (already recorded) request and run
        the kernel. Any exception before/after an attempt finishes the record
        in place — exactly one row per request."""
        record = admitted.record
        django_request = admitted.django_request
        append_verbose_request_log(record.id, django_request.body)
        # Open the per-request log for every proxied request, not only when a
        # server is chosen: failures before that point (e.g. no candidates)
        # would otherwise leave the DB row without a <request_id>.log.
        set_request_id(record.id)
        try:
            event = {
                "event": "request_received",
                "request_id": record.id,
                "path": f"/v1/{admitted.path.rstrip('/')}",
                "model": (getattr(admitted.model, "model_name", None) or admitted.parsed.model_name),
                "stream": bool(admitted.parsed.stream),
                "is_vip_channel": admitted.is_vip_channel,
                "user_ip_id": admitted.user_ip_id,
            }
            if admitted.target_override is not None:
                event["external"] = True
            append_request_log(record.id, json.dumps(event, ensure_ascii=False))
            ctx = RequestContext.from_admitted(
                admitted,
                policy=policy or DispatchPolicy.client(self.max_attempts_per_request),
                server_ledger=self.server_ledger,
                legacy_send=self._perform_request,
                timeouts=http.Timeouts.from_service(self),
                chooser=self.chooser,
                maybe_delay_opencode=self._maybe_delay_opencode_failure,
                after_finish=self._after_finish,
            )
            return self._route_with_retry(ctx)
        except Exception as exc:  # noqa: BLE001
            # Any unhandled exception inside routing/forwarding must finish the
            # processing record this request created (exactly one row per
            # request) rather than propagating to views.py.
            return self._finish_unhandled(record, exc)
        finally:
            flush_request_log(record.id)
            clear_request_id()

    def forward_internal(self, body: bytes | dict, model, path: str = "chat/completions") -> HttpResponse:
        """Historical entry point for the routing-LLM call. The real probe is
        ``Dispatch.ask`` (``RoutingProbe`` port, design D11); this wrapper
        keeps the old ``forward_internal(body, model) -> HttpResponse``
        contract for callers and tests."""
        payload = json.loads(body) if isinstance(body, (bytes, bytearray)) else body
        probe = self.dispatch.ask(None, model, payload, timeout=self.llm_choosing_timeout)
        return HttpResponse(probe.content, status=probe.status_code or 502, content_type="application/json")

    def ask(self, ctx, routing_model, payload: dict, *, timeout: float | None = None):
        """``RoutingProbe`` implementation used by ``AutoRouteAlgorithm``. The
        choosing budget lives here (``llm_choosing_timeout``) so overrides on
        the service are honored."""
        return self.dispatch.ask(ctx, routing_model, payload, timeout=self.llm_choosing_timeout if timeout is None else timeout)

    def _route_with_retry(self, ctx: RequestContext) -> HttpResponse:
        """Legacy seam (tests monkeypatch this to inject failures): the loop
        itself is ``Dispatch.run``."""
        return self.dispatch.run(ctx)

    def _finish_unhandled(self, record, exc: BaseException) -> HttpResponse:
        """Finish the processing record after an otherwise-unhandled exception.
        Guarantees one terminal row per request and a generic 502; must never
        raise, so the response still goes out."""
        fail_reason = f"unhandled {type(exc).__name__}: {exc}"[:200]
        logger.error("proxy unhandled %s request_id=%s: %s", type(exc).__name__, record.id, str(exc)[:200])
        try:
            proxy_logging.safe_append_request_log(
                record.id,
                f"proxy unhandled exception: {fail_reason}\n{traceback.format_exc()}",
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            RequestRepository.finish(record, 502, fail_reason)
        except Exception:  # noqa: BLE001
            logger.exception("failed to finish processing record %s after unhandled exception", record.id)
        return error_response(502, "502 Bad Gateway", "server_error")

    # ==================================================================
    # record + selection plumbing used by Dispatch / the paths
    # ==================================================================

    @staticmethod
    def _create_processing_record(ip_id: int | None, model, parsed, user_agent: str | None, user_ip_id: int = 0, session: str | None = None):
        return RequestRepository.create_processing(
            ip_id,
            model.id if model else 0,
            parsed.stream,
            user_agent,
            user_ip_id=user_ip_id,
            estimate_tokens=parsed.estimated_full_body_tokens,
            session=session,
        )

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
            body_data=getattr(parsed, "data", None),
            estimate_tokens=int(getattr(parsed, "estimated_full_body_tokens", 0) or 0),
        )

    _selection_context = selection_context  # legacy name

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

    _count_tokens_after_selection = count_tokens_after_selection

    # ==================================================================
    # candidates / VIP pool / overflow (owned here until the candidate
    # provider moves into Dispatch — see design §2.1)
    # ==================================================================

    @staticmethod
    def _build_url(base_url: str, path: str, query_string: str) -> str:
        return http.build_url(base_url, path, query_string)

    def _candidates_for_request(self, path: str, model_id: int | None, vip: bool | None = None, min_context_window: int = 0):
        if path.rstrip("/") == "models" and model_id is None:
            candidates = ServerRepository.list_all_online()
            return [random.choice(candidates)] if candidates else []
        return self._pd_holders_cached(model_id, vip=vip, min_context_window=min_context_window)

    def _pd_holders_cached(self, model_id: int | None, vip: bool | None = None, min_context_window: int = 0) -> list:
        """list_pd_holders memoized for the lifetime of this request."""
        key = ("pd_holders", model_id, vip, min_context_window)
        cached = self._candidate_cache.get(key)
        if cached is None:
            cached = ServerRepository.list_pd_holders(
                model_id, vip=vip, min_context_window=min_context_window
            )
            self._candidate_cache[key] = cached
        return cached

    def select_candidates(self, path: str, model, is_vip_channel: bool, is_identity_vip: bool = False, min_context_window: int = 0):
        model_id = model.id if model else None
        if path.rstrip("/") == "models" and model_id is None:
            return self._candidates_for_request(path, None), False

        if self.vip_service.is_vip_eligible(model):
            ServerRepository.demote_expired_cooldowns(self.vip_service.cooldown_seconds, model.id)

        if (is_vip_channel or is_identity_vip) and self.vip_service.is_vip_eligible(model):
            return self.vip_service.select_candidates(model)
        return self._candidates_for_request(path, model_id, vip=False, min_context_window=min_context_window), False

    _select_candidates = select_candidates

    def larger_window_candidates(self, path, model, served_as_vip, failed_context_window: int) -> list:
        """Same-model candidates whose context window is strictly larger than
        ``failed_context_window`` (NULL counts as unlimited)."""
        candidates, _ = self.select_candidates(
            path, model, served_as_vip, min_context_window=failed_context_window,
        )
        return candidates

    def handle_no_candidates(self, ctx: RequestContext) -> HttpResponse:
        return self._handle_no_candidates(ctx.record, ctx.user_agent, ctx.selection, ctx.model)

    def _handle_no_candidates(self, record, user_agent, context, model) -> HttpResponse:
        reason = "no available server"
        if model is not None:
            reason = f"no available server for model {model.model_name}"
        append_request_log(record.id, json.dumps({
            "event": "no_candidates",
            "request_id": record.id,
            "reason": reason,
            "model": model.model_name if model else None,
        }, ensure_ascii=False))
        proxy_logging.log_request_context_for(context)
        proxy_response.finish_no_candidates(record, reason, context, model)
        self._maybe_delay_opencode_failure(user_agent, 502)
        return HttpResponse(
            json.dumps(error_payload("502 Bad Gateway", "server_error")),
            status=502,
            content_type="application/json",
        )

    def after_finish(self, served_as_vip: bool, model) -> None:
        if served_as_vip and model is not None:
            self.vip_service.maybe_scale_down(model)

    _after_finish = after_finish

    # ==================================================================
    # send seam + helpers (kept for the legacy PD adapter and the tests)
    # ==================================================================

    def _perform_request(self, django_request, server, upstream_url, headers, body, is_stream, upstream_client):
        """The single send seam for the mixed path (tests monkeypatch it)."""
        if is_stream:
            return http.send(django_request, server, upstream_url, headers, body, True, upstream_client, self.stream_timeout)
        return http.send(django_request, server, upstream_url, headers, body, False, upstream_client, self._deadline_timeout(self.normal_timeout))

    @staticmethod
    def _deadline_timeout(base):
        return http.deadline_timeout(base, get_llm_choosing_deadline())

    @staticmethod
    def _is_connection_failure(exc: BaseException) -> bool:
        return http.is_connection_failure(exc)

    def _client_closed_response(self, record, served_as_vip: bool = False, model=None) -> HttpResponse:
        proxy_response.finish_client_closed(record)
        self.after_finish(served_as_vip, model)
        return HttpResponse(status=499)

    def _maybe_delay_opencode_failure(self, user_agent: str | None, status_code: int) -> None:
        if self.opencode_failure_delay > 0 and OpencodeVersionService.should_delay_failure(user_agent, status_code):
            time.sleep(self.opencode_failure_delay)

    def _notify_chooser_response(self, server, context, status_code: int, *, record_circuit: bool = True) -> None:
        # Circuit-breaker bookkeeping only. The chooser's on_response hook
        # (the Redis prefix-cache write) is deferred until after the client
        # response has been delivered via _attach_chooser_response_hook.
        if record_circuit and 200 <= status_code < 300:
            self.circuit_breaker.record_success(server)

    def _attach_chooser_response_hook(self, response, server, context, status_code: int):
        hook = getattr(self._effective_chooser(), "on_response", None)
        if hook is None:
            return response

        def callback():
            try:
                hook(server, context, status_code)
            except Exception as exc:  # noqa: BLE001
                proxy_logging.log_chooser_response_hook_error(context, server, status_code, exc)

        return self._attach_response_close_hook(response, callback)

    @staticmethod
    def _attach_response_close_hook(response, callback):
        return attach_response_close_hook(response, callback)

    def _mark_unhealthy(self, server) -> None:
        if getattr(server, "id", 0) != 0:
            self.circuit_breaker.record_failure(server)

    def _increment_workload(self, server) -> None:
        if server and getattr(server, "id", 0) != 0:
            ServerRepository.increment_workload(server)

    def _decrement_workload(self, server) -> None:
        if server and getattr(server, "id", 0) != 0:
            ServerRepository.decrement_workload(server)

    @staticmethod
    def _effective_output_tokens(body: bytes) -> int | None:
        return effective_output_limit(body)

    @staticmethod
    def _with_output_tokens(body: bytes, value: int) -> bytes | None:
        return set_output_limit(body, value)

    @staticmethod
    def _load_chooser(path: str):
        try:
            module_name, class_name = path.rsplit(".", 1)
            chooser_class = getattr(importlib.import_module(module_name), class_name)
            return chooser_class()
        except (ImportError, AttributeError, ValueError, TypeError):
            return LeastConnectionServerChooser()

    def _effective_chooser(self):
        return self._active_chooser or self.chooser

    @staticmethod
    def target_identifier(server) -> str | None:
        if not server:
            return None
        # Qualified with #s<id> when several active rows share the base_url
        # (issue #310), so stale cleanup attributes to the exact row.
        return server_target(server)

    _target_identifier = target_identifier


__all__ = ["ProxyService", "RetryState", "Target", "_RetryState", "_RouteAttemptResult"]
