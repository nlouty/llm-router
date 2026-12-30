"""Request context and target contracts (design doc §3.2).

``RequestContext`` is the single state carrier handed from Dispatch to Proxy
to the paths. It replaces the six fragments that used to travel as loose
parameters (``ServerSelectionContext`` request-side fields, ``ParsedRequest``,
``RequestIdentity``, the private ``_RetryState``, the disconnect scope and the
``record``), and it is the one authoritative home of the request body
(``ctx.body`` / ``ctx.rewrite_body``) — today the body had four
representations that could drift apart.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable

from django.http import HttpRequest

from router.config import APP_CONFIG
from router.forwarding.transport import http
from router.forwarding.domain.body import load_json_object
from router.forwarding.contracts import Outcome, RetryPolicy, SuccessPolicy, TargetKind
from router.forwarding.ledger import ProviderBreaker, RequestLedger, RequestServerLedger, ServerLedger
from router.forwarding.transport.relay import DisconnectScope
from router.models import Ips, Model, RequestRecord
from router.route_algorithm.base import ServerSelectionContext
from router.utils.headers import filter_request_headers
from router.utils.target import external_key_target, server_target

if TYPE_CHECKING:  # pragma: no cover - typing only
    # Annotation-only: importing ``router.admission`` from here would run the
    # admission package's ``__init__`` (→ gate → this module) mid-initialisation.
    from router.admission.identity import RequestIdentity
    from router.admission.parser import ParsedRequest

KV_TRANSFER_FAIL_TAG = " -- KV_TRANS_FAIL"


class RequestKind(Enum):
    CLIENT = "client"
    ROUTING_PROBE = "routing_probe"   # the routing-LLM call made by auto routing (ip_id=0, "llm-choosing")


@dataclass(frozen=True)
class DispatchPolicy:
    kind: RequestKind = RequestKind.CLIENT
    skip_rewrite: bool = False                 # ROUTING_PROBE: True ⇒ auto routing is never re-entered
    deadline: float | None = None              # time.monotonic() timestamp; ROUTING_PROBE: required
    max_attempts: int = 3

    @classmethod
    def client(cls, max_attempts: int) -> "DispatchPolicy":
        return cls(RequestKind.CLIENT, False, None, max_attempts)

    @classmethod
    def routing_probe(cls, deadline: float, max_attempts: int) -> "DispatchPolicy":
        return cls(RequestKind.ROUTING_PROBE, True, deadline, max_attempts)


@dataclass
class RetryState:
    """Loop state owned by Dispatch (public successor of the private ``_RetryState``;
    field names kept so existing callers and tests keep working)."""

    attempted_server_ids: set[int] = field(default_factory=set)
    attempts: int = 0
    last_server: Any = None
    last_status: int = 502
    last_reason: str = "Bad Gateway"
    last_target_pod_ip: str | None = None
    last_upstream: Any = None
    last_content: bytes = b""
    last_fail_reason: str | None = None
    overflow_reduction_index: int = 0
    last_outcome: Outcome | None = None
    transport_fail_reason: str | None = None   # a path may word the synthesized transport failure (external provider)


_RetryState = RetryState  # compatibility alias (tests import the private name)


@dataclass(frozen=True)
class Target:
    """One attempt's destination plus its capabilities (design §3.2).

    ``key`` is the exact string written to ``requests.target_pod_ip`` — the
    DB protocol that ``count_new_prefills_by_targets`` / ``recalculate_workload``
    parse back — so the factory methods reproduce today's three server formats
    byte for byte; an external target names the provider key that served the
    request (``<base_url>#k<id>``).
    """

    kind: TargetKind
    key: str
    base_url: str
    server: Any = None                 # MIXED / PREFILLER / DECODER: the servers row
    route: Any = None                  # EXTERNAL: the external_routes row — the provider API key used
    mapping: Any = None                # EXTERNAL: the external_model_mappings row (the model's policy)
    holder: Any = None                 # EXTERNAL: the chooser's PrefixHolder the key was chosen with (issue #373)
    context_window: int | None = None
    group_id: str | None = None
    model_id: int | None = None
    workload: bool = True              # reserve/release servers.workload (external: external_routes.workload) around the attempt
    retry: RetryPolicy = RetryPolicy.CONNECT_ONLY
    breaker: Any = None                # Breaker | None (None ⇒ ServerBreaker(server) via the ledger)
    success_policy: SuccessPolicy = SuccessPolicy.IMMEDIATE
    router_result: str | None = None   # EXTERNAL: "external:<provider>:<internal>" (admission buckets / #308 stats rely on it)

    @property
    def id(self) -> int | None:
        return getattr(self.server, "id", None)

    @property
    def role(self) -> str:
        return (getattr(self.server, "role", "mixed") or "mixed")

    # -- factories -----------------------------------------------------------

    @classmethod
    def for_server(cls, server: Any) -> "Target":
        role = (getattr(server, "role", "mixed") or "mixed")
        kind = TargetKind.PREFILLER if role in ("prefiller", "prefix-prefiller") else TargetKind.MIXED
        if kind is TargetKind.PREFILLER:
            return cls.prefiller(server)
        return cls(
            TargetKind.MIXED,
            server_target(server),
            server.base_url,
            server=server,
            context_window=getattr(server, "context_window", None),
            group_id=getattr(server, "group_id", None),
            model_id=getattr(server, "model_id", None),
        )

    @classmethod
    def prefiller(cls, server: Any) -> "Target":
        return cls(
            TargetKind.PREFILLER,
            f"P: {server_target(server)}",
            server.base_url,
            server=server,
            context_window=getattr(server, "context_window", None),
            group_id=getattr(server, "group_id", None),
            model_id=getattr(server, "model_id", None),
            success_policy=SuccessPolicy.DEFERRED_TO_ATTEMPT,
        )

    @classmethod
    def decoder(cls, decoder: Any, prefiller_key: str, recompute: bool) -> "Target":
        key = f"{prefiller_key} -- D: {server_target(decoder)}" + (KV_TRANSFER_FAIL_TAG if recompute else "")
        return cls(
            TargetKind.DECODER,
            key,
            decoder.base_url,
            server=decoder,
            context_window=getattr(decoder, "context_window", None),
            group_id=getattr(decoder, "group_id", None),
            model_id=getattr(decoder, "model_id", None),
        )

    @classmethod
    def external(cls, key: Any, policy: Any, model_id: int | None, holder: Any = None) -> "Target":
        """``key``: the ``external_routes`` row (one provider API key);
        ``policy``: the ``external_model_mappings`` row; ``holder``: the
        chooser's ``PrefixHolder`` the key was chosen with (None when nothing
        was cached or read). ``key`` of the target is ``<base_url>#k<id>`` so
        the request row names the key that served it (workload accounting,
        stale cleanup)."""
        from types import SimpleNamespace

        # A server-shaped stand-in so ``build_upstream_headers`` swaps the
        # client credential for the provider key (id=None ⇒ never counted as
        # a servers row: the ledger reserves the *key's* workload instead).
        stand_in = SimpleNamespace(
            id=None, base_url=key.base_url, model_id=model_id, weight=1, role="external",
            api_key=key.api_key, csb_token=None, context_window=None, group_id=None,
        )
        return cls(
            TargetKind.EXTERNAL,
            external_key_target(key),
            key.base_url,
            server=stand_in,
            route=key,
            mapping=policy,
            holder=holder,
            model_id=model_id,
            workload=True,
            retry=RetryPolicy.NEVER,
            breaker=ProviderBreaker(key),
            router_result=f"external:{key.name}:{policy.internal_model_name}"[:300],
        )


@dataclass(frozen=True)
class AdmittedRequest:
    """① → ②: a request that passed admission (design §3.3). ``record`` is the
    ``requests`` row created by Entrance; ``external_reason`` is set when the
    request is certain to go to an external provider (hook-1)."""

    django_request: HttpRequest
    path: str
    identity: RequestIdentity | None
    ip: Ips | None
    ip_id: int | None
    user_ip_id: int
    parsed: ParsedRequest
    model: Model | None
    user_agent: str | None
    is_vip_channel: bool
    is_identity_vip: bool
    is_auto: bool
    employee_no: str
    record: RequestRecord
    # Set by admission (hook-1) when the request is certain to go external
    # (``primary`` / ``forced``): the internal capacity checks were skipped.
    # Dispatch's hook-2 then builds the target.
    external_reason: str | None = None


@dataclass
class RequestContext:
    """② → ③ → ④: the one request-state carrier."""

    django_request: HttpRequest
    path: str                                   # raw /v1 sub-path, e.g. "chat/completions"
    headers: dict[str, str]                     # filtered client headers (built once)
    user_agent: str | None
    ip: Ips | None
    identity: RequestIdentity | None
    ip_id: int | None
    user_ip_id: int
    is_vip_channel: bool
    is_identity_vip: bool
    employee_no: str
    parsed: ParsedRequest
    model: Any                                  # resolved model (mutated by rewrite)
    record: RequestRecord
    ledger: RequestLedger
    server_ledger: ServerLedger
    selection: ServerSelectionContext | None
    served_as_vip: bool
    policy: DispatchPolicy
    state: RetryState
    disconnect: DisconnectScope
    timeouts: http.Timeouts
    target_override: Target | None = None
    external_reason: str | None = None    # why an external target was chosen (hook-1 intent, refined by hook-2)
    legacy_send: Callable[..., Any] | None = None   # transitional: ProxyService._perform_request
    candidate_cache: dict = field(default_factory=dict)
    candidates: list = field(default_factory=list)
    active_chooser: Any = None
    chooser: Any = None                             # the configured chooser (on_response hook)
    maybe_delay_opencode: Callable[[Any, int], None] | None = None   # opencode backpressure (facade seam)
    after_finish: Callable[[bool, Any], None] | None = None   # VIP scale-down after a terminal state
    first_chunk_at: Any = None
    ttft_ms: int | None = None

    def effective_chooser(self) -> Any:
        return self.active_chooser or self.chooser

    # -- derived ---------------------------------------------------------------

    @property
    def normalized_path(self) -> str:
        return self.path.rstrip("/")

    @property
    def router_result(self) -> str | None:
        """The routing decision string. External targets carry their own
        (``external:<provider>:<internal>``) and it wins over the selection
        context's auto decision: the record must say where the request went."""
        if self.target_override is not None and self.target_override.router_result:
            return self.target_override.router_result
        return getattr(self.selection, "router_result", None) if self.selection is not None else None

    @property
    def body(self) -> bytes:
        return self.parsed.body

    @property
    def is_stream(self) -> bool:
        return bool(self.parsed.stream)

    @property
    def is_chat(self) -> bool:
        return self.normalized_path == "chat/completions"

    @property
    def request_id(self) -> int:
        return self.record.id

    @property
    def method(self) -> str:
        return getattr(self.django_request, "method", "POST") or "POST"

    @property
    def query_string(self) -> str:
        return (getattr(self.django_request, "META", {}) or {}).get("QUERY_STRING", "")

    @property
    def model_id(self) -> int | None:
        return getattr(self.model, "id", None)

    @property
    def model_name(self) -> str | None:
        return getattr(self.model, "model_name", None)

    @property
    def tracker(self) -> Any:
        return getattr(self.django_request, "client_disconnect_tracker", None)

    def client_disconnected(self) -> bool:
        tracker = self.tracker
        return bool(tracker and tracker.client_disconnected())

    def rewrite_body(self, body: bytes) -> None:
        """Single source of truth for the request body: every representation
        (parsed.body, parsed.data, selection.body / body_data) is updated."""
        self.parsed.body = body
        data = load_json_object(body)
        if data is not None:
            self.parsed.data = data
        if self.selection is not None:
            self.selection.body = body
            if data is not None:
                self.selection.body_data = data

    # -- deadlines -------------------------------------------------------------

    def effective_deadline(self) -> float | None:
        """The absolute deadline of a routing probe (``DispatchPolicy.ROUTING_PROBE``),
        the one request kind that carries a budget of its own. Client requests
        have none here: their budget is the per-leg socket timeouts."""
        return self.policy.deadline

    def deadline_reached(self) -> bool:
        deadline = self.effective_deadline()
        return deadline is not None and time.monotonic() >= deadline

    # -- timeouts per leg (today's policies, expressed once) ---------------------

    def mixed_eager_timeout(self):
        return http.deadline_timeout(self.timeouts.normal, self.effective_deadline())

    def prefill_timeout(self):
        return http.deadline_timeout(self.timeouts.prefill, self.effective_deadline())

    def decode_eager_timeout(self):
        return http.deadline_timeout(self.timeouts.normal, self.effective_deadline())

    def external_eager_timeout(self):
        return self.timeouts.normal

    @property
    def stream_timeout(self):
        return self.timeouts.stream

    # -- send seam ----------------------------------------------------------------

    def send_for(self, target: Target) -> Callable[..., Any]:
        """Mixed targets go through the legacy ``_perform_request`` seam while
        it exists (the method the existing tests monkeypatch); every other
        target uses the shared send. Both take the leg's explicit ``timeout``
        — already clamped to a routing probe's deadline by the context."""
        if target.kind is TargetKind.MIXED and self.legacy_send is not None:
            return self.legacy_send
        return http.send

    # -- construction -------------------------------------------------------------

    @classmethod
    def from_admitted(cls, admitted: AdmittedRequest, *, policy: DispatchPolicy, server_ledger: ServerLedger,
                      selection: ServerSelectionContext | None = None,
                      served_as_vip: bool = False, legacy_send: Callable[..., Any] | None = None,
                      timeouts: http.Timeouts | None = None, disconnect: DisconnectScope | None = None,
                      chooser: Any = None, maybe_delay_opencode: Callable[[Any, int], None] | None = None,
                      after_finish: Callable[[bool, Any], None] | None = None) -> "RequestContext":
        headers = filter_request_headers(dict(admitted.django_request.headers), admitted.django_request.method)
        return cls(
            django_request=admitted.django_request,
            path=admitted.path,
            headers=headers,
            user_agent=admitted.user_agent,
            ip=admitted.ip,
            identity=admitted.identity,
            ip_id=admitted.ip_id if admitted.ip_id is not None else getattr(admitted.ip, "id", None),
            user_ip_id=admitted.user_ip_id or 0,
            is_vip_channel=admitted.is_vip_channel,
            is_identity_vip=admitted.is_identity_vip,
            employee_no=admitted.employee_no,
            parsed=admitted.parsed,
            model=admitted.model,
            record=admitted.record,
            ledger=RequestLedger(admitted.record),
            # The request's view of the server ledger knows the request kind:
            # a routing probe's failures never count toward the breaker (D11).
            server_ledger=RequestServerLedger(server_ledger, probe=policy.kind is RequestKind.ROUTING_PROBE),
            selection=selection,
            served_as_vip=served_as_vip,
            policy=policy,
            state=RetryState(),
            disconnect=disconnect or http_open_scope(admitted.django_request),
            timeouts=timeouts or http.Timeouts.from_config(),
            external_reason=admitted.external_reason,
            legacy_send=legacy_send,
            chooser=chooser,
            maybe_delay_opencode=maybe_delay_opencode,
            after_finish=after_finish,
        )


def http_open_scope(django_request) -> DisconnectScope:
    from router.forwarding.transport.relay import open_disconnect_scope

    return open_disconnect_scope(django_request)


__all__ = [
    "AdmittedRequest",
    "DispatchPolicy",
    "KV_TRANSFER_FAIL_TAG",
    "RequestContext",
    "RequestKind",
    "RetryState",
    "Target",
    "_RetryState",
]
