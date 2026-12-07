"""Retry-policy tests for PD disaggregation and single-node paths.

Issue #198: a request must be retried on another server ONLY when the failure
is a connection failure (the request body never reached the upstream). A read
timeout means the connection was up and the server may have started processing,
so it must not retry — otherwise the original record's trace is lost when the
whole request is re-run on a new server.

Since the forwarding refactor (design doc D5) the PD path reports facts
(``PathResult``) and Dispatch decides; the retry assertions therefore go
through ``plan_for`` — the exact ``plan_eager`` call ``Attempt.settle`` makes.
"""
from __future__ import annotations

import json

import pytest
import requests
from django.utils import timezone

from router.forwarding.paths.pd_disaggregation import PdDisaggregation
from router.forwarding.contracts import Outcome, RetryHint
from router.models import RequestRecord, Server
from router.repositories.servers import ServerRepository
from router.route_algorithm.base import ServerSelectionContext
from router.forwarding.transport.cancellable import CancellableUpstreamRequest
from tests.pd_helpers import make_pd_attempt, plan_for, silence_pd_side_effects

BODY = b'{"messages":[]}'


def _record():
    return RequestRecord.objects.create(
        user_ip_id=1, ip_id=None, send_time=timezone.now(),
        model_id=1, task_status="processing",
    )


def _context(record, last_match=None):
    context = ServerSelectionContext(
        request_id=record.id, ip_id=None, model_id=1, model_name="m",
        path="chat/completions", method="POST", is_stream=False, body=b"{}",
    )
    context.last_match = last_match
    return context


def _wire_decoders(monkeypatch, decoders):
    it = iter(decoders)
    monkeypatch.setattr(
        ServerRepository, "pick_least_tokens_decoder",
        lambda group_id, attempted: next(it, None),
    )


@pytest.mark.django_db
class TestPrefillRetryPolicy:
    def _run(self, monkeypatch, exc):
        silence_pd_side_effects(monkeypatch)
        svc = PdDisaggregation()
        prefiller = Server.objects.create(
            base_url="http://p.example", role="prefiller", group_id="g1"
        )
        record = _record()
        svc, attempt = make_pd_attempt(prefiller, record, _context(record), service=svc)

        def fake_prefill(*args, **kwargs):
            raise exc

        monkeypatch.setattr(PdDisaggregation, "_do_prefill", fake_prefill)
        result = svc.send(attempt, BODY)
        return result, attempt

    def test_prefill_read_timeout_does_not_retry(self, monkeypatch):
        # The headline bug: a long prefill read-timeout must NOT retry.
        result, attempt = self._run(monkeypatch, requests.exceptions.ReadTimeout("slow"))
        assert result.outcome is Outcome.READ_TIMEOUT
        assert plan_for(result, attempt.target) is None
        assert attempt.ctx.state.last_status == 504

    def test_prefill_connection_error_retries(self, monkeypatch):
        result, attempt = self._run(monkeypatch, requests.ConnectionError("refused"))
        assert result.outcome is Outcome.CONNECT_FAILED
        assert plan_for(result, attempt.target).hint is RetryHint.NEXT_SERVER
        assert attempt.ctx.state.last_status == 502

    def test_prefill_other_request_exception_does_not_retry(self, monkeypatch):
        result, attempt = self._run(
            monkeypatch, requests.exceptions.ChunkedEncodingError("truncated")
        )
        assert result.outcome is Outcome.UPSTREAM_ABORTED
        assert plan_for(result, attempt.target) is None
        assert attempt.ctx.state.last_status == 502


@pytest.mark.django_db
class TestDecodeRetryPolicy:
    def _run(self, monkeypatch, post_decode_fn, decoder_count):
        silence_pd_side_effects(monkeypatch)
        svc = PdDisaggregation()
        decoders = [
            Server.objects.create(base_url=f"http://d{i}.example", role="decoder", group_id="g1")
            for i in range(decoder_count)
        ]
        _wire_decoders(monkeypatch, decoders)
        prefiller = Server.objects.create(
            base_url="http://p.example", role="prefiller", group_id="g1"
        )
        record = _record()
        svc, attempt = make_pd_attempt(prefiller, record, _context(record), service=svc)
        monkeypatch.setattr(svc, "_do_prefill", lambda *a, **k: ({}, 1, 0))
        monkeypatch.setattr(PdDisaggregation, "_post_decode", staticmethod(post_decode_fn))
        result = svc.send(attempt, BODY)
        return result, attempt

    def test_decode_read_timeout_does_not_retry(self, monkeypatch):
        def boom(*args, **kwargs):
            raise requests.exceptions.ReadTimeout("slow")

        result, attempt = self._run(monkeypatch, boom, 1)
        assert result.outcome is Outcome.READ_TIMEOUT
        assert plan_for(result, attempt.target) is None
        assert attempt.ctx.state.last_status == 504

    def test_decode_connection_error_retries(self, monkeypatch):
        def boom(*args, **kwargs):
            raise requests.ConnectionError("refused")

        result, attempt = self._run(monkeypatch, boom, 1)
        assert result.outcome is Outcome.CONNECT_FAILED
        assert plan_for(result, attempt.target).hint is RetryHint.NEXT_SERVER
        assert attempt.ctx.state.last_status == 502

    def test_decode_other_request_exception_does_not_retry(self, monkeypatch):
        def boom(*args, **kwargs):
            raise requests.exceptions.ChunkedEncodingError("truncated")

        result, attempt = self._run(monkeypatch, boom, 1)
        assert result.outcome is Outcome.UPSTREAM_ABORTED
        assert plan_for(result, attempt.target) is None
        assert attempt.ctx.state.last_status == 502

    def test_no_routable_decoder_does_not_retry(self, monkeypatch):
        silence_pd_side_effects(monkeypatch)
        monkeypatch.setattr(
            ServerRepository, "pick_least_tokens_decoder", lambda group_id, attempted: None
        )
        prefiller = Server.objects.create(
            base_url="http://p.example", role="prefiller", group_id="g1"
        )
        record = _record()
        svc, attempt = make_pd_attempt(prefiller, record, _context(record))
        monkeypatch.setattr(svc, "_do_prefill", lambda *a, **k: ({}, 1, 0))
        result = svc.send(attempt, BODY)
        assert result.outcome is Outcome.UPSTREAM_ABORTED
        assert plan_for(result, attempt.target) is None
        assert attempt.ctx.state.last_status == 502
        assert "no routable decoder" in attempt.ctx.state.last_reason

    def test_recompute_limit_exceeded_does_not_retry(self, monkeypatch):
        content = (
            b'{"choices":[{"message":{"content":""},"stop_reason":"recomputed"}],'
            b'"usage":{"prompt_tokens":1,"completion_tokens":0}}'
        )

        def always_recomputed(*args, **kwargs):
            resp = type("R", (), {"reason": "OK", "headers": {}})()
            return resp, content, 200

        svc = PdDisaggregation()
        svc.recompute_max = 1
        decoders = [
            Server.objects.create(base_url=f"http://d{i}.example", role="decoder", group_id="g1")
            for i in range(4)
        ]
        _wire_decoders(monkeypatch, decoders)
        prefiller = Server.objects.create(
            base_url="http://p.example", role="prefiller", group_id="g1"
        )
        record = _record()
        svc, attempt = make_pd_attempt(prefiller, record, _context(record), service=svc)
        monkeypatch.setattr(svc, "_do_prefill", lambda *a, **k: ({}, 1, 0))
        monkeypatch.setattr(PdDisaggregation, "_post_decode", staticmethod(always_recomputed))
        result = svc.send(attempt, BODY)
        assert result.outcome is Outcome.UPSTREAM_ABORTED
        assert result.fail_reason == "PD recompute limit exceeded"
        assert plan_for(result, attempt.target) is None
        assert attempt.ctx.state.last_status == 502


@pytest.mark.django_db
class TestDecodeRecordsPrefixContext:
    """Issue #208: the decode phase must forward prefix_cache/last_match to
    record_attempt. Previously it omitted them, so last_match (set during
    prefill) was clobbered back to NULL after decoding in PD clusters."""

    def _capture_record_attempt(self, monkeypatch):
        captured = []
        monkeypatch.setattr(
            "router.repositories.requests.RequestRepository.record_attempt",
            lambda *args, **kwargs: captured.append(args),
        )
        return captured

    def _wire_single_decoder(self, monkeypatch):
        decoder = Server.objects.create(
            base_url="http://d0.example", role="decoder", group_id="g1"
        )
        monkeypatch.setattr(
            ServerRepository, "pick_least_tokens_decoder",
            lambda group_id, attempted: decoder,
        )
        return decoder

    def test_normal_decode_forwards_last_match_to_record_attempt(self, monkeypatch):
        silence_pd_side_effects(monkeypatch)
        captured = self._capture_record_attempt(monkeypatch)
        self._wire_single_decoder(monkeypatch)

        def boom(*args, **kwargs):
            raise requests.ConnectionError("refused")

        svc = PdDisaggregation()
        monkeypatch.setattr(PdDisaggregation, "_post_decode", staticmethod(boom))
        prefiller = Server.objects.create(
            base_url="http://p.example", role="prefiller", group_id="g1"
        )
        record = _record()
        svc, attempt = make_pd_attempt(
            prefiller, record, _context(record, last_match=76543), service=svc
        )
        monkeypatch.setattr(svc, "_do_prefill", lambda *a, **k: ({}, 1, 0))

        svc.send(attempt, BODY)

        assert len(captured) == 1
        # Positional args: record, target_pod_ip, attempts, prefix_cache, last_match
        assert captured[0][4] == 76543

    def test_stream_decode_forwards_last_match_to_record_attempt(self, monkeypatch):
        silence_pd_side_effects(monkeypatch)
        captured = self._capture_record_attempt(monkeypatch)
        self._wire_single_decoder(monkeypatch)

        def boom(*args, **kwargs):
            raise requests.ConnectionError("refused")

        monkeypatch.setattr(CancellableUpstreamRequest, "request", boom)
        svc = PdDisaggregation()
        prefiller = Server.objects.create(
            base_url="http://p.example", role="prefiller", group_id="g1"
        )
        record = _record()
        svc, attempt = make_pd_attempt(
            prefiller, record, _context(record, last_match=76543), service=svc, stream=True
        )
        monkeypatch.setattr(svc, "_do_prefill", lambda *a, **k: ({}, 1, 0))

        handoff = svc.open_stream(attempt, BODY)
        gen = handoff.iterator
        try:
            # Runs up to the connection-error yield, past the record_attempt call.
            next(gen)
        except StopIteration:
            pass
        finally:
            gen.close()

        assert len(captured) == 1
        assert captured[0][4] == 76543


@pytest.mark.django_db
class TestDecodeErrorLogsBodyAndDetailedReason:
    """A decode 4xx must log the decoder's error body (``pd_decode_response``
    with ``response_body``) and record the extracted ``fail_reason`` — not a
    bare HTTP reason like "Bad Request" — for both streaming and non-streaming
    requests. Previously the streaming 4xx branch logged only ``pd_decoder_chosen``
    and discarded the body, leaving failures undiagnosable.
    """

    ERR_BODY = b'{"error":{"message":"kv transfer lookup failed","type":"val_error"}}'

    def _capture_logs(self, monkeypatch):
        events = []
        monkeypatch.setattr(
            "router.forwarding.paths.pd_disaggregation.append_request_log",
            lambda rid, msg: events.append(json.loads(msg)),
        )
        return events

    def _wire_decoder(self, monkeypatch):
        decoder = Server.objects.create(
            base_url="http://d0.example", role="decoder", group_id="g1"
        )
        monkeypatch.setattr(
            ServerRepository, "pick_least_tokens_decoder",
            lambda group_id, attempted: decoder,
        )
        return decoder

    def _prefiller(self):
        return Server.objects.create(
            base_url="http://p.example", role="prefiller", group_id="g1"
        )

    def test_stream_decode_4xx_logs_body_and_extracted_reason(self, monkeypatch):
        silence_pd_side_effects(monkeypatch)
        svc = PdDisaggregation()
        events = self._capture_logs(monkeypatch)
        self._wire_decoder(monkeypatch)

        class _FakeUpstream:
            status_code = 400
            reason = "Bad Request"
            content = TestDecodeErrorLogsBodyAndDetailedReason.ERR_BODY

            def close(self):
                pass

        monkeypatch.setattr(
            CancellableUpstreamRequest, "request",
            lambda *a, **k: _FakeUpstream(),
        )

        record = _record()
        svc, attempt = make_pd_attempt(self._prefiller(), record, _context(record), service=svc, stream=True)
        monkeypatch.setattr(svc, "_do_prefill", lambda *a, **k: ({}, 1, 0))

        handoff = svc.open_stream(attempt, BODY)
        gen = handoff.iterator
        try:
            list(gen)
        finally:
            gen.close()

        resp_events = [e for e in events if e.get("event") == "pd_decode_response"]
        assert len(resp_events) == 1
        assert resp_events[0]["status_code"] == 400
        assert resp_events[0]["is_error"] is True
        assert "kv transfer lookup failed" in resp_events[0]["response_body"]

        record.refresh_from_db()
        assert record.fail_reason == "val_error: kv transfer lookup failed"
        assert record.target_pod_ip.startswith("P: ")
        assert "-- D: http://d0.example" in record.target_pod_ip

    def test_normal_decode_4xx_logs_body_and_extracted_reason(self, monkeypatch):
        silence_pd_side_effects(monkeypatch)
        svc = PdDisaggregation()
        events = self._capture_logs(monkeypatch)
        self._wire_decoder(monkeypatch)

        resp = type("R", (), {"reason": "Bad Request", "headers": {}})()
        monkeypatch.setattr(
            PdDisaggregation, "_post_decode",
            staticmethod(lambda *a, **k: (resp, self.ERR_BODY, 400)),
        )

        record = _record()
        svc, attempt = make_pd_attempt(self._prefiller(), record, _context(record), service=svc)
        monkeypatch.setattr(svc, "_do_prefill", lambda *a, **k: ({}, 1, 0))

        result = svc.send(attempt, BODY)
        # Paths report; the attempt's settle() applies the terminal write.
        attempt.settle(result)

        resp_events = [e for e in events if e.get("event") == "pd_decode_response"]
        assert len(resp_events) == 1
        assert resp_events[0]["status_code"] == 400
        assert "kv transfer lookup failed" in resp_events[0]["response_body"]

        record.refresh_from_db()
        assert record.fail_reason == "val_error: kv transfer lookup failed"
        assert "-- D: http://d0.example" in record.target_pod_ip
