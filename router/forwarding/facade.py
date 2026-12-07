"""``ProxyService`` — the forwarding kernel's facade (design doc §2.3 ``forwarding/facade.py``;
moved from ``services/proxy.py`` in Phase C4b).

The orchestration itself lives in ``router.forwarding``:

* ``admission.admit``               — the admission stage (called from ``views.proxy``)
* ``forwarding.dispatch.Dispatch``   — target resolution (candidates / VIP pool), the retry loop,
                                       deadline, overflow ladder (moved here from this class in Phase C4a)
* ``forwarding.rewrite.Rewrite``     — auto-route entry, model rewrite, the optional tokenizer count
* ``forwarding.proxy.Proxy``         — general beginning → path → general ending
* ``forwarding.attempt.Attempt``     — per-attempt bookkeeping and completion
* ``forwarding.paths.*``             — pd-mix, PD disaggregation, external

This class is the composition root (it wires the kernel with the governance
services) and keeps the public entry points (``forward`` with the historical
signature, ``forward_internal``) and the seams the existing tests use
(``_perform_request`` for the mixed path, ``_route_with_retry``, and thin
delegates onto Dispatch / Rewrite). Terminal writes go through
``RequestLedger`` (Phase C3).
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
from router.repositories.requests import RequestRepository
from router.route_algorithm.least_connection import LeastConnectionServerChooser
from router.governance.breaker import CircuitBreakerService
from router.admission.opencode import OpencodeVersionService
from router.observability import events
from router.observability.context import (
    clear_request_id,
    get_llm_choosing_deadline,
    get_request_id,
    set_request_id,
)
from router.observability.request_log import append_request_log, append_verbose_request_log, flush_request_log
from router.route_algorithm.auto import AutoRouteAlgorithm
from router.utils.session import extract_session_id

logger = logging.getLogger(__name__)

# Compatibility alias: the loop state used to be a private class here.
_RetryState = RetryState


@dataclass
class _RouteAttemptResult:
    """Legacy result shape (kept for the facade's compatibility surface)."""

    response: Any = None
    should_retry: bool = False
    candidates: Any = None
    model: Any = None
    body: bytes | None = None


class ProxyService:
    def __init__(self, chooser=None):
        proxy_config = APP_CONFIG.get("proxy", {})
        lb_config = APP_CONFIG.get("load_balancer", {})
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
        self.client_disconnect_check_interval = float(proxy_config.get("client_disconnect_check_interval_seconds", 0.5))
        self.opencode_failure_delay = float(proxy_config.get("opencode_failure_delay_seconds", 30))
        self.circuit_breaker = CircuitBreakerService()
        self.vip_port = int(APP_CONFIG.get("server", {}).get("vip_port", 8008))

        # forwarding kernel wiring (one ProxyService instance serves exactly
        # one request). The loop policy values live on Dispatch / Rewrite from
        # here on; the properties below keep exposing them on the facade so
        # ``service.max_attempts_per_request = 0`` and friends keep steering
        # the kernel.
        self.server_ledger = RepositoryServerLedger()
        self.proxy = Proxy(
            {
                TargetKind.MIXED: PdMix(),
                TargetKind.PREFILLER: PdDisaggregation(),
                TargetKind.EXTERNAL: External(),
            },
            self.server_ledger,
        )
        self.rewrite = Rewrite(
            self,
            tokenizer_enabled=bool(APP_CONFIG.get("tokenizer", {}).get("enabled", False)),
        )
        self.dispatch = Dispatch(
            self, self.proxy, self.rewrite,
            servers=self.server_ledger,
            max_attempts_per_request=int(lb_config.get("max_attempts_per_request", 3)),
            context_overflow_output_fallbacks=[
                int(v) for v in proxy_config.get("context_overflow_output_fallbacks", [38528, 18528])
            ],
        )

    # ------------------------------------------------------------------
    # configuration owned by Dispatch / Rewrite, exposed here for callers
    # ------------------------------------------------------------------

    @property
    def max_attempts_per_request(self) -> int:
        return self.dispatch.max_attempts_per_request

    @max_attempts_per_request.setter
    def max_attempts_per_request(self, value: int) -> None:
        self.dispatch.max_attempts_per_request = int(value)

    @property
    def context_overflow_output_fallbacks(self) -> list[int]:
        return self.dispatch.context_overflow_output_fallbacks

    @context_overflow_output_fallbacks.setter
    def context_overflow_output_fallbacks(self, value: list[int]) -> None:
        self.dispatch.context_overflow_output_fallbacks = list(value)

    @property
    def vip_service(self):
        return self.dispatch.vip_service

    @vip_service.setter
    def vip_service(self, value) -> None:
        self.dispatch.vip_service = value

    @property
    def tokenizer_enabled(self) -> bool:
        return self.rewrite.tokenizer_enabled

    @tokenizer_enabled.setter
    def tokenizer_enabled(self, value: bool) -> None:
        self.rewrite.tokenizer_enabled = bool(value)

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
                after_finish=self.dispatch.after_finish,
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
            events.safe_append_request_log(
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

    # ==================================================================
    # thin delegates onto Dispatch / Rewrite (kept because tests call
    # them here; the logic lives in the kernel)
    # ==================================================================

    def _pd_holders_cached(self, model_id: int | None, vip: bool | None = None, min_context_window: int = 0) -> list:
        """Per-request ``list_pd_holders`` memo (owned by Dispatch)."""
        return self.dispatch.pd_holders_cached(model_id, vip=vip, min_context_window=min_context_window)

    def _candidates_for_request(self, path: str, model_id: int | None, vip: bool | None = None, min_context_window: int = 0):
        return self.dispatch.candidates_for_request(path, model_id, vip=vip, min_context_window=min_context_window)

    def select_candidates(self, path: str, model, is_vip_channel: bool, is_identity_vip: bool = False, min_context_window: int = 0):
        return self.dispatch.select_candidates(
            path, model, is_vip_channel, is_identity_vip=is_identity_vip, min_context_window=min_context_window
        )

    _select_candidates = select_candidates

    def count_tokens_after_selection(self, parsed, record, model) -> None:
        self.rewrite.count_tokens_after_selection(parsed, record, model)

    _count_tokens_after_selection = count_tokens_after_selection

    # ==================================================================
    # send seam + helpers (kept for the mixed path and the tests)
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

    def _maybe_delay_opencode_failure(self, user_agent: str | None, status_code: int) -> None:
        if self.opencode_failure_delay > 0 and OpencodeVersionService.should_delay_failure(user_agent, status_code):
            time.sleep(self.opencode_failure_delay)

    @staticmethod
    def _attach_response_close_hook(response, callback):
        return attach_response_close_hook(response, callback)

    @staticmethod
    def _load_chooser(path: str):
        try:
            module_name, class_name = path.rsplit(".", 1)
            chooser_class = getattr(importlib.import_module(module_name), class_name)
            return chooser_class()
        except (ImportError, AttributeError, ValueError, TypeError):
            return LeastConnectionServerChooser()


__all__ = ["ProxyService", "RetryState", "Target", "_RetryState", "_RouteAttemptResult"]
