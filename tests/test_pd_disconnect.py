"""Client-disconnect cancellation across every phase (issue #323).

A client that cancels mid-request (e.g. an opencode interrupt) must abort the
in-flight upstream request in every phase — single-node send, PD prefill, PD
decode, streaming — and finish the record as 499 agent_disconnected without
counting a circuit-breaker failure or scheduling a retry.
"""
from __future__ import annotations

import socket
import time
from unittest.mock import MagicMock

import pytest
import requests
from django.utils import timezone

from router.models import RequestRecord, Server
from router.repositories.servers import ServerRepository
from router.route_algorithm.base import ServerSelectionContext
from router.forwarding.transport.cancellable import CancellableUpstreamRequest
from router.forwarding.transport.relay import ClientDisconnectTracker, DisconnectScope
from router.forwarding.paths.pd_disaggregation import PdDisaggregation
from router.forwarding.contracts import Outcome
from router.forwarding.ledger import RequestLedger
from router.forwarding.facade import ProxyService
from tests.pd_helpers import RecordingLedger, make_pd_attempt, plan_for, silence_pd_side_effects


def _record(stream: bool = False):
    return RequestRecord.objects.create(
        user_ip_id=1, ip_id=None, send_time=timezone.now(),
        model_id=1, task_status="processing",
    )


def _context(record) -> ServerSelectionContext:
    return ServerSelectionContext(
        request_id=record.id, ip_id=None, model_id=1, model_name="m",
        path="chat/completions", method="POST", is_stream=False, body=b"{}",
    )


def _django_request(stream: bool = False):
    req = MagicMock()
    req.method = "POST"
    req.META = {"QUERY_STRING": ""}
    req.headers = {}
    req.body = b"{}"
    req.client_disconnect_tracker = None
    return req


def _scope() -> DisconnectScope:
    return DisconnectScope()


def _finish_499(record, status=499):
    record.status = status
    record.task_status = "agent_disconnected" if status == 499 else "success"
    record.end_time = timezone.now()
    record.save(update_fields=["status", "task_status", "end_time"])
    resp = MagicMock()
    resp.status_code = status
    return resp


def _prefill_response():
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {
        "usage": {
            "prompt_tokens": 11,
            "completion_tokens": 1,
            "prompt_tokens_details": {"cached_tokens": 0},
        },
        "kv_transfer_params": {"remote_engine_id": "e1", "remote_host": "h", "remote_port": 1},
    }
    return response


class _RecordingCircuitBreaker:
    def __init__(self):
        self.failures = []
        self.successes = []

    def record_failure(self, server):
        self.failures.append(server)

    def record_success(self, server):
        self.successes.append(server)


def _make_svc(monkeypatch, *, prefiller, record, context, stream=False, scope=None):
    """A native PD path + attempt wired to a recording ledger; the observer
    breaker keeps the legacy ``svc.circuit_breaker.failures`` assertions."""
    silence_pd_side_effects(monkeypatch)
    svc = PdDisaggregation(circuit_breaker=_RecordingCircuitBreaker())
    svc.prefill_timeout = (5.0, None)
    svc.recompute_max = 3
    ledger = RecordingLedger()
    _, attempt = make_pd_attempt(
        prefiller, record, context, service=svc, ledger=ledger, scope=scope or _scope(), stream=stream
    )
    return svc, attempt, ledger


@pytest.mark.django_db
class TestPrefillDisconnect:
    def test_prefill_abort_classified_as_client_closed(self, monkeypatch):
        prefiller = Server.objects.create(
            base_url="http://p.example", role="prefiller", group_id="g1"
        )
        record = _record()
        scope = _scope()
        svc, attempt, ledger = _make_svc(monkeypatch, prefiller=prefiller, record=record, context=_context(record), scope=scope)

        def cancelled_prefill(*args, **kwargs):
            scope.disconnect_event.set()
            raise requests.exceptions.ConnectionError("watcher aborted socket")

        monkeypatch.setattr(svc, "_do_prefill", cancelled_prefill)

        result = svc.send(attempt, b'{"messages":[]}')
        assert result.outcome is Outcome.CLIENT_CLOSED
        settled = attempt.settle(result)
        assert settled.response is not None
        assert settled.response.status_code == 499
        assert record.task_status == "agent_disconnected"
        assert ledger.released == [attempt.target]          # prefiller released
        assert svc.circuit_breaker.failures == []
        assert plan_for(result, attempt.target) is None

    def test_no_decode_dispatch_after_disconnect(self, monkeypatch):
        prefiller = Server.objects.create(
            base_url="http://p.example", role="prefiller", group_id="g1"
        )
        record = _record()
        scope = _scope()
        scope.disconnect_event.set()  # client cancelled during the prefill
        svc, attempt, _ = _make_svc(monkeypatch, prefiller=prefiller, record=record, context=_context(record), scope=scope)

        monkeypatch.setattr(
            svc, "_do_prefill",
            lambda *a, **k: (_prefill_response().json(), 11, 0),
        )
        dispatched = []
        monkeypatch.setattr(svc, "_normal_decode", lambda *a, **k: dispatched.append(a))

        result = svc.send(attempt, b'{"messages":[]}')
        settled = attempt.settle(result)
        assert settled.response is not None
        assert settled.response.status_code == 499
        assert dispatched == []
        assert record.task_status == "agent_disconnected"


@pytest.mark.django_db
class TestNormalDecodeDisconnect:
    def test_decode_abort_classified_as_client_closed(self, monkeypatch):
        prefiller = Server.objects.create(
            base_url="http://p.example", role="prefiller", group_id="g1"
        )
        decoder = Server.objects.create(
            base_url="http://d.example", role="decoder", group_id="g1"
        )
        record = _record()
        scope = _scope()
        svc, attempt, ledger = _make_svc(monkeypatch, prefiller=prefiller, record=record, context=_context(record), scope=scope)

        def cancelled_decode(*args, **kwargs):
            scope.disconnect_event.set()
            raise requests.exceptions.ConnectionError("watcher aborted socket")

        monkeypatch.setattr(svc, "_do_prefill", lambda *a, **k: ({}, 11, 0))
        monkeypatch.setattr(svc, "_post_decode", cancelled_decode)
        monkeypatch.setattr(
            ServerRepository, "pick_least_tokens_decoder",
            classmethod(lambda cls, group, attempted: decoder),
        )

        result = svc.send(attempt, b'{"messages":[]}')
        assert result.outcome is Outcome.CLIENT_CLOSED
        settled = attempt.settle(result)
        assert settled.response is not None
        assert settled.response.status_code == 499
        assert record.task_status == "agent_disconnected"
        assert [d for d, _ in ledger.released_decoders] == [decoder]
        assert svc.circuit_breaker.failures == []
        assert plan_for(result, attempt.target) is None


@pytest.mark.django_db
class TestStreamDecodeDisconnect:
    def test_mid_stream_abort_classified_as_client_disconnected(self, monkeypatch):
        prefiller = Server.objects.create(
            base_url="http://p.example", role="prefiller", group_id="g1"
        )
        decoder = Server.objects.create(
            base_url="http://d.example", role="decoder", group_id="g1"
        )
        record = _record(stream=True)
        scope = _scope()
        svc, attempt, ledger = _make_svc(
            monkeypatch, prefiller=prefiller, record=record, context=_context(record), scope=scope, stream=True
        )

        def fake_request(self_inner, method, url, **kwargs):
            upstream = MagicMock()
            upstream.status_code = 200

            def iter_content(chunk_size=8192):
                scope.disconnect_event.set()
                raise requests.exceptions.ConnectionError("watcher aborted socket")

            upstream.iter_content = iter_content
            return upstream

        monkeypatch.setattr(CancellableUpstreamRequest, "request", fake_request)
        monkeypatch.setattr(svc, "_do_prefill", lambda *a, **k: ({}, 11, 0))
        finished = {}
        monkeypatch.setattr(
            RequestLedger, "finish_stream_client_disconnected",
            lambda self, target, attempts: finished.update(
                status=499, task_status="agent_disconnected"
            ),
        )
        monkeypatch.setattr(
            ServerRepository, "pick_least_tokens_decoder",
            classmethod(lambda cls, group, attempted: decoder),
        )

        handoff = svc.open_stream(attempt, b'{"messages":[]}')
        assert list(handoff.iterator) == []
        assert finished == {"status": 499, "task_status": "agent_disconnected"}
        assert [d for d, _ in ledger.released_decoders] == [decoder]
        assert svc.circuit_breaker.failures == []
        # The generator owned the scope and closed it when streaming ended.
        assert scope.stop_event.is_set()

    def test_both_response_ids_are_on_the_row_when_the_client_goes_mid_stream(self, monkeypatch):
        # Issue #383: the prefill id was written at prefill completion, the
        # decode id with the stream's first frame — so the finished 499 row
        # still carries the full pair for the vllm-ascend logs.
        prefiller = Server.objects.create(
            base_url="http://p.example", role="prefiller", group_id="g1"
        )
        decoder = Server.objects.create(
            base_url="http://d.example", role="decoder", group_id="g1"
        )
        record = _record(stream=True)
        scope = _scope()
        svc, attempt, _ledger = _make_svc(
            monkeypatch, prefiller=prefiller, record=record, context=_context(record), scope=scope, stream=True
        )
        frame = b'data: {"id":"chatcmpl-decode","choices":[{"delta":{"content":"hi"}}]}\n\n'

        def fake_request(self_inner, method, url, **kwargs):
            upstream = MagicMock()
            upstream.status_code = 200

            def iter_content(chunk_size=8192):
                yield frame
                scope.disconnect_event.set()
                raise requests.exceptions.ConnectionError("watcher aborted socket")

            upstream.iter_content = iter_content
            return upstream

        monkeypatch.setattr(CancellableUpstreamRequest, "request", fake_request)
        monkeypatch.setattr(svc, "_do_prefill", lambda *a, **k: ({"id": "chatcmpl-prefill"}, 11, 0))
        monkeypatch.setattr(
            ServerRepository, "pick_least_tokens_decoder",
            classmethod(lambda cls, group, attempted: decoder),
        )

        handoff = svc.open_stream(attempt, b'{"messages":[]}')
        assert list(handoff.iterator) == [frame]

        record.refresh_from_db()
        assert record.task_status == "agent_disconnected"
        assert record.vllm_id == "P: chatcmpl-prefill -- D: chatcmpl-decode"


@pytest.mark.django_db
class TestSingleNodeStreamDisconnect:
    def test_mid_stream_abort_classified_as_client_disconnected(self, monkeypatch):
        import time as time_module
        from types import SimpleNamespace

        from django.http import StreamingHttpResponse

        from router.forwarding.attempt import Attempt
        from router.forwarding.contexts import DispatchPolicy, RequestContext, RetryState, Target
        from router.forwarding.transport import http
        from router.forwarding.transport.exchange import OpenedStream
        from router.forwarding.ledger import RepositoryServerLedger

        service = ProxyService()
        server = Server.objects.create(base_url="http://m.example", is_online=True)
        record = _record(stream=True)
        context = _context(record)
        scope = DisconnectScope()

        upstream = MagicMock()

        def iter_content(chunk_size=8192):
            scope.disconnect_event.set()
            raise requests.exceptions.ConnectionError("watcher aborted socket")

        upstream.iter_content = iter_content
        finished = {}
        monkeypatch.setattr(
            RequestLedger, "finish_stream_client_disconnected",
            lambda self, target, attempts: finished.update(
                status=499, task_status="agent_disconnected"
            ),
        )

        # The single-node stream relay: Proxy hands the client the iterator
        # produced by ``Attempt.handoff``; a transport error after the watcher
        # cancelled is a client disconnect, not an upstream failure (#323).
        target = Target.for_server(server)
        ctx = RequestContext(
            django_request=_django_request(stream=True), path="chat/completions", headers={}, user_agent=None,
            ip=None, identity=None, ip_id=None, user_ip_id=0, is_vip_channel=False, is_identity_vip=False,
            employee_no="", parsed=SimpleNamespace(stream=True, body=b"{}", data=None), model=None, record=record,
            ledger=RequestLedger(record), server_ledger=RepositoryServerLedger(), selection=context, served_as_vip=False,
            policy=DispatchPolicy.client(3), state=RetryState(), disconnect=scope,
            timeouts=http.Timeouts.from_service(service), maybe_delay_opencode=lambda ua, status: None,
        )
        attempt = Attempt(ctx, target, policy=0, servers=ctx.server_ledger)
        handoff = attempt.handoff(OpenedStream(200, "OK", {}, upstream, request_start=time_module.monotonic()))
        response = StreamingHttpResponse(handoff.iterator, status=200, content_type="text/event-stream")
        assert list(response.streaming_content) == []
        assert finished == {"status": 499, "task_status": "agent_disconnected"}
        assert scope.stop_event.is_set()


class TestScopeWiring:
    def test_scope_without_tracker_has_client_but_no_watcher(self):
        scope = DisconnectScope()
        assert scope.upstream_client is not None
        assert scope.watcher is None
        scope.close()
        assert scope.stop_event.is_set()

    def test_watcher_cancels_upstream_client_on_client_disconnect(self):
        client_sock, peer = socket.socketpair()
        tracker = ClientDisconnectTracker(client_sock)
        scope = DisconnectScope(tracker, check_interval=0.05)
        try:
            assert scope.watcher is not None
            peer.close()  # the client (agent) interrupts the request
            deadline = time.monotonic() + 2
            while not scope.disconnect_event.is_set() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert scope.disconnect_event.is_set()
            assert scope.upstream_client._controller.cancelled
        finally:
            scope.close()
            client_sock.close()
