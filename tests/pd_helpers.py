"""Helpers to drive the native PD path (``PdDisaggregation``) with a real
``RequestContext`` / ``Attempt`` and a recording ``ServerLedger`` (design doc
§6: paths report facts, Dispatch decides — so retry assertions go through
``plan_eager``)."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from router.forwarding.attempt import Attempt
from router.forwarding.contexts import DispatchPolicy, RequestContext, RetryState, Target
from router.forwarding.paths.pd_disaggregation import PD_POLICY, PdDisaggregation
from router.forwarding.transport import http
from router.forwarding.contracts import PathResult, RetryPlan
from router.forwarding.ledger import RequestLedger
from router.forwarding.domain.outcomes import EagerFacts, plan_eager
from router.forwarding.transport.relay import DisconnectScope
from router.repositories.servers import ServerRepository


class RecordingLedger:
    """``ServerLedger`` test double: records every accounting call."""

    def __init__(self):
        self.failures: list[Any] = []
        self.successes: list[Any] = []
        self.reserved: list[Any] = []
        self.released: list[Any] = []
        self.reserved_decoders: list[tuple[Any, float]] = []
        self.released_decoders: list[tuple[Any, float]] = []

    def reserve(self, target):
        self.reserved.append(target)

    def release(self, target):
        self.released.append(target)

    def reserve_decoder(self, decoder, prompt_tokens):
        self.reserved_decoders.append((decoder, prompt_tokens))

    def release_decoder(self, decoder, prompt_tokens):
        self.released_decoders.append((decoder, prompt_tokens))

    def pick_decoder(self, group_id, attempted_ids):
        return ServerRepository.pick_least_tokens_decoder(group_id, attempted_ids)

    def record_success(self, node):
        self.successes.append(node.server if hasattr(node, "server") else node)

    def record_failure(self, node):
        self.failures.append(node.server if hasattr(node, "server") else node)


def django_request(stream: bool = False) -> MagicMock:
    req = MagicMock()
    req.method = "POST"
    req.headers = {}
    req.body = b"{}"
    req.META = {"QUERY_STRING": ""}
    req.client_disconnect_tracker = None
    return req


def silence_pd_side_effects(monkeypatch) -> None:
    """No DB counters, no file logs in these unit tests."""
    for name in ("increment_workload", "reserve_active_tokens", "release_active_tokens", "decrement_workload"):
        monkeypatch.setattr(ServerRepository, name, lambda *a, **k: None)
    monkeypatch.setattr("router.repositories.requests.RequestRepository.record_attempt", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr("router.repositories.requests.RequestRepository.record_model_choosing_latency", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr("router.forwarding.paths.pd_disaggregation.append_request_log", lambda *a, **k: None)


def make_pd_attempt(
    prefiller,
    record,
    context,
    *,
    service: PdDisaggregation | None = None,
    ledger: RecordingLedger | None = None,
    scope: DisconnectScope | None = None,
    stream: bool = False,
    body: bytes = b'{"messages":[]}',
) -> tuple[PdDisaggregation, Attempt]:
    """A ``PdDisaggregation`` and an ``Attempt`` whose target is ``prefiller``.

    ``Attempt.begin`` is deliberately NOT run: these tests exercise the
    path's own bookkeeping (the decoder leg), exactly like the legacy tests
    that called ``_normal_decode`` / ``_stream_decode`` directly."""
    service = service or PdDisaggregation()
    scope = scope or DisconnectScope()
    ctx = RequestContext(
        django_request=django_request(stream),
        path="chat/completions",
        headers={},
        user_agent=None,
        ip=None,
        identity=None,
        ip_id=None,
        user_ip_id=1,
        is_vip_channel=False,
        is_identity_vip=False,
        employee_no="",
        parsed=SimpleNamespace(stream=stream, body=body, data={"messages": []}),
        model=None,
        record=record,
        ledger=RequestLedger(record),
        server_ledger=ledger or RecordingLedger(),
        selection=context,
        served_as_vip=False,
        policy=DispatchPolicy.client(3),
        state=RetryState(),
        disconnect=scope,
        timeouts=http.Timeouts.from_config(),
        maybe_delay_opencode=lambda ua, status: None,
    )
    attempt = Attempt(ctx, Target.prefiller(prefiller), policy=service.policy, servers=ctx.server_ledger)
    return service, attempt


def plan_for(result: PathResult, target) -> RetryPlan | None:
    """The retry decision Dispatch would take for ``result`` (what the legacy
    ``_RouteAttemptResult.should_retry`` expressed)."""
    facts = EagerFacts(
        result.outcome, result.status_code, result.reason, result.content, result.headers,
        allow_overflow_retry=result.allow_overflow_retry,
        allow_output_reduction=result.allow_output_reduction,
    )
    return plan_eager(facts, policy=PD_POLICY, target=target)[1]


__all__ = [
    "PD_POLICY",
    "RecordingLedger",
    "django_request",
    "make_pd_attempt",
    "plan_for",
    "silence_pd_side_effects",
]
