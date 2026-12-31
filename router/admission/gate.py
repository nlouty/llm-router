"""① Admission gate — the whole pre-dispatch stage (design doc §2.1 / §3.3).

The stage is the ``admission`` package; the gate orchestrates the checks and
``AdmissionService`` (``checks.py``) is one step inside it.

Everything that decides whether a request may enter the forwarding pipeline
and prepares its record: path allow-list, body size, IP provisioning, identity,
apikey policy, VIP-port gate, permission chain, opencode block, the local
``GET /v1/models`` answer, parsing, model lookup, forced-session check, the
external-provider lookup by requested name (hook-1), the capacity checks
(internal requests only — external limits are the provider's, decisions
D6/D7), and the ``requests`` row.

Returns an ``HttpResponse`` for every denial (the ``create_blocked`` paths)
or an ``AdmittedRequest`` for ``Dispatch``.
"""
from __future__ import annotations

import logging
import traceback
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import RequestDataTooBig
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone

from router.config import APP_CONFIG
from router.forwarding.contexts import AdmittedRequest
from router.forwarding.ledger import RequestLedger
from router.models import ExternalModelMapping, Ips, Model
from router.repositories.ips import IPRepository
from router.repositories.models import ModelRepository
from router.repositories.requests import RequestRepository
from router.repositories.user_ips import UserIPRepository
from router.route_algorithm.auto import AutoRouteAlgorithm
from router.admission.checks import AdmissionService
from router.admission.cmdb import CMDBService
from router.admission.external_routes import ExternalRouteService
from router.admission.identity import IdentityService
from router.admission.opencode import OpencodeVersionService
from router.observability import events
from router.admission.parser import RequestParser
from router.observability.context import clear_request_id, set_request_id
from router.observability.request_log import flush_request_log
from router.utils.errors import error_response
from router.utils.session import extract_session_id
from router.utils.headers import request_zone

logger = logging.getLogger(__name__)
# Same topology the former views.proxy logger had: INFO and below go to the
# per-request file only; ERROR+ also reaches the main log; never propagates.

ALLOWED_V1_PATHS = {"chat/completions", "models", "embeddings"}


def client_ip(request) -> str:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "0.0.0.0")


def request_port(request) -> int | None:
    server_port = request.META.get("SERVER_PORT")
    if server_port is None:
        return None
    try:
        return int(server_port)
    except (TypeError, ValueError):
        return None


def configured_vip_port() -> int | None:
    try:
        return int(APP_CONFIG.get("server", {}).get("vip_port", 8008))
    except (TypeError, ValueError):
        return None


def parse_bind_port(bind: object) -> int | None:
    if not bind:
        return None
    bind_text = str(bind).strip()
    if bind_text.isdigit():
        return int(bind_text)
    if ":" not in bind_text:
        return None
    port_text = bind_text.rsplit(":", 1)[1].strip()
    try:
        return int(port_text)
    except (TypeError, ValueError):
        return None


def configured_normal_port() -> int | None:
    server_config = APP_CONFIG.get("server", {})
    try:
        return int(server_config["normal_port"])
    except (KeyError, TypeError, ValueError):
        return parse_bind_port(server_config.get("bind"))


def is_vip_channel(request) -> bool:
    vip_port = configured_vip_port()
    if vip_port is None:
        return False
    server_port = request_port(request)
    if server_port is None:
        return False
    return server_port == vip_port


def vip_port_closed_message(request) -> str:
    vip_port = request_port(request) or configured_vip_port()
    normal_port = configured_normal_port()
    return f"Port {vip_port} is closed, please use port {normal_port}"


def supported_models_message() -> str:
    """English suffix listing the models currently served (model_online_list)."""
    names = [model.model_name for model in ModelRepository.list_served()]
    supported = ", ".join(names) if names else "none"
    return f"Currently supported models: {supported}."


def models_capability_response(request, ip, identity, is_vip_channel: bool) -> JsonResponse:
    from router.admission.catalog import ModelCatalogService

    payload = ModelCatalogService().capabilities(
        ip=ip,
        is_vip_channel=is_vip_channel,
        employee_no=identity.employee_no if identity.has_employee else None,
        is_identity_vip=identity.is_vip,
    )
    return JsonResponse(payload)


def _external_reason(external_policy: ExternalModelMapping | None) -> str | None:
    """Why a request goes external: the provider is the model's only service
    (``primary``), or a forced rule matched."""
    if external_policy is None:
        return None
    return ExternalModelMapping.MODE_PRIMARY if external_policy.mode == ExternalModelMapping.MODE_PRIMARY else "forced"


@dataclass
class _GateProgress:
    """What the gate has established so far. The catch-all in ``admit`` records
    exactly this on an unhandled exception (a row, if an IP was resolved)."""

    user_agent: str
    zone: str
    ip: Ips | None = None
    model: Model | None = None
    parsed: Any = None
    identity: Any = None


@dataclass(frozen=True)
class _ResolvedModel:
    """What the request asks for once parsed and looked up, after the hook-1
    external-policy lookup (issue #373): ``external_policy`` is set when the
    request is certain to go to the provider."""

    parsed: Any
    model: Model | None
    is_auto: bool
    external_policy: ExternalModelMapping | None


class AdmissionGate:
    """``admit()`` mirrors the former ``views.proxy`` body up to the point
    where ``ProxyService.forward`` used to take over: the checks run in order,
    each answering with an ``HttpResponse`` (a blocked ``requests`` row) on
    denial, and the request is handed to ``Dispatch`` as an ``AdmittedRequest``
    when all of them pass."""

    def admit(self, request: HttpRequest, path: str, *, body: bytes | None = None) -> HttpResponse | AdmittedRequest:
        normalized_path = path.rstrip("/")
        if normalized_path not in ALLOWED_V1_PATHS:
            message = (
                f"The endpoint /v1/{normalized_path} is not implemented. "
                "Supported endpoints are /v1/chat/completions, /v1/models and /v1/embeddings."
            )
            return error_response(501, message, "not_implemented")

        gate = _GateProgress(user_agent=request.headers.get("User-Agent", ""), zone=request_zone(dict(request.headers)))
        body = self._read_body(request, body, gate)
        if isinstance(body, HttpResponse):
            return body
        try:
            return self._run_checks(request, path, normalized_path, body, gate)
        except Exception as exc:  # noqa: BLE001 — same catch-all as the former views.proxy
            self._unhandled(
                request, path, body, gate.user_agent, exc,
                ip=gate.ip, model=gate.model, parsed=gate.parsed, identity=gate.identity,
            )
            return error_response(502, "502 Bad Gateway", "server_error")

    def _run_checks(
        self, request: HttpRequest, path: str, normalized_path: str, body: bytes, gate: _GateProgress
    ) -> HttpResponse | AdmittedRequest:
        """The ordered checks after the body is read; see the module docstring for the list."""
        gate.ip = self._provision_ip(request)
        gate.identity = IdentityService.resolve(request, gate.ip)
        admission = AdmissionService()

        denied = self._check_apikey(gate.identity, admission, gate)
        if denied is not None:
            return denied
        vip_channel = is_vip_channel(request)
        # A valid apikey authorizes the request on its own; the client IP
        # is recorded but must not drive any admission decision.
        if not gate.identity.is_apikey:
            denied = self._check_ip_channel(request, gate, admission, vip_channel)
            if denied is not None:
                return denied
        denied = self._check_opencode_version(gate)
        if denied is not None:
            return denied

        # GET /v1/models is answered locally with the per-user, per-port
        # model capability payload instead of being proxied (issue #246).
        if normalized_path == "models" and request.method == "GET":
            return models_capability_response(request, gate.ip, gate.identity, vip_channel)

        resolved = self._resolve_model(request, path, normalized_path, body, gate, vip_channel)
        if isinstance(resolved, HttpResponse):
            return resolved
        if resolved.external_policy is None:
            # A ``backup`` model keeps the internal capacity checks; its
            # overflow is decided after them, at hook-2.
            denied = self._check_capacity(gate, resolved.is_auto, vip_channel, admission)
            if denied is not None:
                return denied
        return self._admitted(request, path, normalized_path, gate, vip_channel, resolved)

    @staticmethod
    def _read_body(request: HttpRequest, body: bytes | None, gate: _GateProgress) -> bytes | HttpResponse:
        """The caller's body when given, else the request's: 413 when it exceeds
        the size limit, 499 when it cannot be read at all."""
        if body is not None:
            return body
        try:
            return request.body
        except RequestDataTooBig:
            return AdmissionGate._block(413, "Request body exceeds the maximum allowed size", "request_too_large", gate)
        except Exception:  # noqa: BLE001
            return HttpResponse(status=499)

    @staticmethod
    def _provision_ip(request: HttpRequest) -> Ips:
        """The request IP's row, created on first sight. Only fetch user info via
        CMDB when it is enabled; in dummy mode the ips row created here is all
        the provisioning there is. The fetch is blocking on purpose: identity
        resolution below then sees the freshly inserted user_ips row, so
        admission verifies the department chain on the very first request from
        this IP. A CMDB failure degrades to that incomplete identity path
        (governed by admission.allow_when_user_info_missing)."""
        ip, created = IPRepository.get_or_create(client_ip(request))
        if created and APP_CONFIG.get("cmdb", {}).get("enabled", False):
            try:
                CMDBService().fetch_and_save_user(client_ip(request))
            except Exception:  # noqa: BLE001
                logger.exception("CMDB user fetch failed for first-time IP %s", client_ip(request))
        return ip

    def _check_apikey(self, identity, admission: AdmissionService, gate: _GateProgress) -> HttpResponse | None:
        """A presented key that exists but is no longer valid (is_valid = false)
        is refused outright rather than downgraded to IP-based admission. A key
        row with department_id = 0 was inserted by the whitelist bypass at
        registration (issue #337) — an active whitelist entry was its only
        authorization basis, so it is re-checked on every request and a stale
        key is revoked (row kept as a tombstone)."""
        if identity.invalid_apikey:
            return self._block(403, "API key is invalid or revoked", "invalid_apikey", gate)
        if identity.is_apikey and identity.department_id == 0 and not admission.verify_whitelist_apikey(identity):
            UserIPRepository.deactivate_by_id(identity.user_ip_id)
            logger.warning(
                "revoked whitelist-bypass apikey (user_ip_id=%s, employee_no=%s): no active whitelist entry",
                identity.user_ip_id,
                identity.employee_no,
            )
            return self._block(
                403, "API key is invalid or revoked", "invalid_apikey", gate, user_ip_id=identity.user_ip_id
            )
        return None

    def _check_ip_channel(
        self, request: HttpRequest, gate: _GateProgress, admission: AdmissionService, vip_channel: bool
    ) -> HttpResponse | None:
        """IP-based admission: the VIP port serves VIP IPs only, then the
        permission chain decides."""
        if vip_channel and not gate.ip.vip:
            return self._block(
                503, vip_port_closed_message(request), "service_unavailable", gate, user_ip_id=gate.identity.user_ip_id
            )
        permission = admission.check_permission(gate.identity)
        if not permission.allowed:
            return self._block(
                permission.status_code,
                permission.message or "Access denied, you do not have permission",
                permission.error_type or "permission_denied",
                gate,
                user_ip_id=gate.identity.user_ip_id,
            )
        return None

    def _check_opencode_version(self, gate: _GateProgress) -> HttpResponse | None:
        blocked, version = OpencodeVersionService.should_block(gate.user_agent)
        if blocked:
            message = (
                f"Your opencode version ({version}) is no longer supported. "
                "Please upgrade opencode to latest version."
            )
            return self._block(403, message, "version_too_old", gate, user_ip_id=gate.identity.user_ip_id)
        return None

    def _resolve_model(
        self, request: HttpRequest, path: str, normalized_path: str, body: bytes, gate: _GateProgress, vip_channel: bool
    ) -> _ResolvedModel | HttpResponse:
        """Parse the body, look the requested model up and apply the hook-1
        external policy; answers the unknown-model and deprecation errors (for
        requests not certain to go external)."""
        parser = RequestParser(int(APP_CONFIG.get("proxy", {}).get("default_max_tokens", 58528)))
        parsed = parser.parse(body, path, is_vip=vip_channel)
        gate.parsed = parsed
        input_model_name = parsed.model_name
        input_is_auto = ModelRepository.is_auto_model_name(input_model_name)
        model = None if input_is_auto else ModelRepository.get_by_name(input_model_name)
        gate.model = model
        is_auto = input_is_auto or ModelRepository.should_auto_select(model)

        external_policy = self._external_policy_for(
            request, normalized_path, input_model_name, input_is_auto, vip_channel, gate
        )
        if external_policy is not None:
            # The internal capacity checks are skipped: they govern internal
            # capacity, the provider enforces its own limits (decisions D6/D7).
            gate.model = model = ModelRepository.get_by_name(external_policy.internal_model_name)
            return _ResolvedModel(parsed, model, is_auto, external_policy)

        identity = gate.identity
        if input_model_name and not input_is_auto and model is None:
            message = f"Model {input_model_name} is not supported. {supported_models_message()}"
            return self._block(
                400, message, "invalid_request_error", gate, stream=parsed.stream, user_ip_id=identity.user_ip_id,
                estimate_tokens=parsed.estimated_full_body_tokens,
            )
        if model and model.deprecation and not vip_channel:
            return self._block(
                400, f"{model.deprecation} {supported_models_message()}", "invalid_request_error", gate,
                model_id=model.id,
                stream=parsed.stream, user_ip_id=identity.user_ip_id, estimate_tokens=parsed.estimated_full_body_tokens,
            )
        return _ResolvedModel(parsed, model, is_auto, None)

    @staticmethod
    def _external_policy_for(
        request: HttpRequest, normalized_path: str, input_model_name: str, input_is_auto: bool, vip_channel: bool,
        gate: _GateProgress,
    ) -> ExternalModelMapping | None:
        """Issue #373 (ex #287) hook-1: a concrete requested name whose external
        policy makes the request *certain* to go to the provider — ``primary``
        (the provider is the only service) or a forced rule — is marked here,
        before the unknown-model check so provider-only names work, and for
        every caller (no identity involved). VIP-port requests never go
        external. Issue #357: a forced-routing session is served by the routing
        model whatever model it names."""
        forced_session = AutoRouteAlgorithm.is_forced_routing_session(extract_session_id(dict(request.headers)))
        eligible = (
            input_model_name and not input_is_auto and not vip_channel
            and normalized_path == "chat/completions" and request.method == "POST"
            and not forced_session
        )
        if not eligible:
            return None
        return ExternalRouteService().skips_internal_checks(
            input_model_name,
            zone=gate.zone,
            employee_no=gate.identity.employee_no,
            department_id=gate.identity.department_id,
        )

    def _check_capacity(
        self, gate: _GateProgress, is_auto: bool, vip_channel: bool, admission: AdmissionService
    ) -> HttpResponse | None:
        """The internal capacity checks: max_tokens, then (normal port only)
        concurrency."""
        parsed, model, identity = gate.parsed, gate.model, gate.identity
        model_id = model.id if model else 0
        max_token_check = admission.check_max_tokens(parsed.max_tokens, model, is_auto=is_auto)
        if not max_token_check.allowed:
            return self._block(
                max_token_check.status_code,
                max_token_check.message or "invalid request",
                max_token_check.error_type or "invalid_request_error",
                gate,
                model_id=model_id,
                stream=parsed.stream,
                user_ip_id=identity.user_ip_id,
                estimate_tokens=parsed.estimated_full_body_tokens,
            )
        if vip_channel:
            return None
        concurrency = admission.check_concurrency(gate.ip, model, is_auto=is_auto, identity=identity)
        if not concurrency.allowed:
            return self._block(
                concurrency.status_code,
                concurrency.message or "concurrent limit exceeded",
                concurrency.error_type or "concurrent_limit_exceeded",
                gate,
                model_id=model_id,
                stream=parsed.stream,
                user_ip_id=identity.user_ip_id,
                estimate_tokens=parsed.estimated_full_body_tokens,
            )
        return None

    def _admitted(
        self, request: HttpRequest, path: str, normalized_path: str, gate: _GateProgress, vip_channel: bool,
        resolved: _ResolvedModel,
    ) -> AdmittedRequest:
        """Open the processing row and hand the request to Dispatch."""
        identity, parsed, model = gate.identity, gate.parsed, gate.model
        session = extract_session_id(dict(request.headers)) if normalized_path == "chat/completions" else None
        record = RequestLedger.create_processing(
            gate.ip.id,
            model.id if model else 0,
            parsed.stream,
            gate.user_agent,
            user_ip_id=identity.user_ip_id,
            estimate_tokens=parsed.estimated_full_body_tokens,
            session=session,
            zone=gate.zone,
        )
        return AdmittedRequest(
            django_request=request,
            path=path,
            identity=identity,
            ip=gate.ip,
            ip_id=gate.ip.id,
            user_ip_id=identity.user_ip_id,
            parsed=parsed,
            model=model,
            user_agent=gate.user_agent,
            is_vip_channel=vip_channel,
            is_identity_vip=identity.is_vip,
            is_auto=resolved.is_auto,
            employee_no=identity.employee_no,
            record=record,
            external_reason=_external_reason(resolved.external_policy),
        )

    @staticmethod
    def _block(
        status: int, message: str, error_type: str, gate: _GateProgress, *, model_id: int = 0,
        stream: bool | None = None, user_ip_id: int = 0, estimate_tokens: int = 0,
    ) -> HttpResponse:
        """Record the denial as a blocked ``requests`` row and build its error response."""
        RequestRepository.create_blocked(
            gate.ip.id if gate.ip else None,
            model_id,
            stream,
            gate.user_agent,
            status,
            message,
            user_ip_id=user_ip_id,
            estimate_tokens=estimate_tokens,
            zone=gate.zone,
        )
        return error_response(status, message, error_type)

    @staticmethod
    def _unhandled(request, path: str, body: bytes, user_agent: str, exc: BaseException, *, ip, model, parsed, identity) -> None:
        fail_reason = f"unhandled {type(exc).__name__}: {exc}"[:200]
        model_id = model.id if model else 0
        ip_id = ip.id if ip else None
        is_stream = parsed.stream if parsed else None
        estimate_tokens = parsed.estimated_full_body_tokens if parsed is not None else 0
        user_ip_id = identity.user_ip_id if identity is not None else 0
        record = RequestRepository.create_blocked(ip_id, model_id, is_stream, user_agent, 502, fail_reason, user_ip_id=user_ip_id, estimate_tokens=estimate_tokens, zone=request_zone(dict(request.headers)))
        # install_pd_handler routes records to the per-request file when a
        # request_id is in context. Emit the summary at ERROR so it also
        # reaches the main log (one line); emit the traceback at DEBUG so only
        # the per-request file records it.
        set_request_id(record.id)
        try:
            try:
                events.log_request_context(
                    record.id, request.method, f"/v1/{path.rstrip('/')}", dict(request.headers), body
                )
            except Exception:  # noqa: BLE001
                pass
            logger.error("proxy unhandled %s request_id=%s path=/v1/%s: %s", type(exc).__name__, record.id, path, str(exc)[:200])
            logger.debug("%s", traceback.format_exc())
        finally:
            flush_request_log(record.id)
            clear_request_id()


__all__ = [
    "ALLOWED_V1_PATHS",
    "AdmittedRequest",
    "Entrance",
    "client_ip",
    "configured_normal_port",
    "configured_vip_port",
    "is_vip_channel",
    "models_capability_response",
    "request_port",
    "vip_port_closed_message",
]
