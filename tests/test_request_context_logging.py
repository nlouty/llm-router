import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from django.test import Client

from router.forwarding.attempt import AttemptStreamCallbacks
from router.forwarding.paths.external import _ExternalStreamCallbacks
from router.forwarding.paths.pd_disaggregation import _PdStreamCallbacks
from router.forwarding.transport.cancellable import CancellableUpstreamRequest
from router.models import Model, RequestRecord, Server
from router.observability import request_log as request_logger
from router.observability import events


@pytest.fixture(autouse=True)
def reset_request_logger_cache(monkeypatch):
    monkeypatch.setattr(request_logger, "_LOG_PATH_CACHE", None)
    request_logger._REQUEST_LOG_FILE_CACHE.clear()
    monkeypatch.setattr(request_logger, "_current_log_time", lambda: datetime(2026, 6, 8, 12, 34))


def _raw_log(tmp_path, request_id=777):
    request_logger.flush_request_log(request_id)
    files = list(tmp_path.rglob(f"{request_id}.log"))
    assert len(files) == 1, f"expected one log file, found {files}"
    return files[0].read_text(encoding="utf-8")


def _log_lines(tmp_path, request_id=777):
    # Lines are prefixed "[<timestamp>] " (issue #262); strip it before parsing.
    return [
        json.loads(line.partition("] ")[2])
        for line in _raw_log(tmp_path, request_id).splitlines()
        if line.strip()
    ]


def _events(tmp_path, request_id):
    """The JSON events of a real request's log, whose file also carries
    plain-text lines (the chooser's match-ratio note, tracebacks)."""
    events_ = []
    for line in _raw_log(tmp_path, request_id).splitlines():
        body = line.partition("] ")[2]
        if body.startswith("{"):
            events_.append(json.loads(body))
    return events_


def test_log_request_context_drops_messages_keeps_tools_and_options(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))
    body = {
        "model": "gpt",
        "messages": [{"role": "user", "content": "secret prompt"}],
        "tools": [{"type": "function", "function": {"name": "search"}}],
        "mcp_servers": ["weather"],
        "max_tokens": 128,
        "stream": True,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer secret-token",
        "Csb-Token": "csb-secret",
        "User-Agent": "opencode/1.0",
    }

    events.log_request_context(
        777, "POST", "/v1/chat/completions", headers, json.dumps(body).encode("utf-8")
    )

    payload = _log_lines(tmp_path)[0]
    assert payload["event"] == "request_context"
    assert payload["method"] == "POST"
    assert payload["url"] == "/v1/chat/completions"
    # messages removed entirely for privacy (issue #225)
    logged_body = json.loads(payload["request_body"])
    assert "messages" not in logged_body
    # but tools, mcp_servers, and other options are preserved
    assert logged_body["tools"] == body["tools"]
    assert logged_body["mcp_servers"] == body["mcp_servers"]
    assert logged_body["model"] == "gpt"
    assert logged_body["max_tokens"] == 128
    # secret headers redacted, others kept
    assert "Authorization" not in payload["request_headers"]
    assert "Csb-Token" not in payload["request_headers"]
    assert payload["request_headers"]["User-Agent"] == "opencode/1.0"


def test_log_request_context_handles_non_json_body(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))

    events.log_request_context(777, "POST", "/v1/x", {}, b"not-json-payload")

    body_str = _log_lines(tmp_path)[0]["request_body"]
    assert body_str == "not-json-payload"


def test_log_request_context_handles_empty_body(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))

    events.log_request_context(777, "POST", "/v1/x", {}, b"")

    assert _log_lines(tmp_path)[0]["request_body"] == ""


def test_log_error_detail_redacts_request_but_keeps_response(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))
    body = {"model": "gpt", "messages": [{"role": "user", "content": "hi"}], "tools": [1]}
    response = {"error": {"message": "context too long"}}

    events.log_error_detail(
        777, "POST", "http://upstream/v1/chat/completions",
        {"Authorization": "Bearer x", "Content-Type": "application/json"},
        json.dumps(body).encode("utf-8"), 400, json.dumps(response).encode("utf-8"),
    )

    lines = _log_lines(tmp_path)
    # request context is emitted as its own uniform event (issue #225)
    ctx = next(p for p in lines if p["event"] == "request_context")
    assert ctx["url"] == "http://upstream/v1/chat/completions"
    assert "messages" not in json.loads(ctx["request_body"])
    assert "Authorization" not in ctx["request_headers"]
    # the upstream_error event now carries only the response
    err = next(p for p in lines if p["event"] == "upstream_error")
    assert err["response_status"] == 400
    assert json.loads(err["response_body"]) == response
    assert "request_body" not in err


def test_log_request_context_for_derives_from_context(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))

    class _Ctx:
        request_id = 777
        method = "POST"
        path = "chat/completions/"
        headers = {"User-Agent": "x", "Authorization": "Bearer y"}
        body = b'{"messages": [{"role": "user", "content": "z"}], "tools": []}'

    events.log_request_context_for(_Ctx())

    payload = _log_lines(tmp_path)[0]
    assert payload["url"] == "/v1/chat/completions"
    assert "messages" not in json.loads(payload["request_body"])
    assert "Authorization" not in payload["request_headers"]


# --------------------------------------------------------------------------
# Issue #191: the stream reader's exception reaches the request log and the
# terminal fail_reason of every relay callbacks class
# --------------------------------------------------------------------------


def _stream_attempt():
    """The slice of ``Attempt`` the stream callbacks touch, with recorders
    for the breaker (``failures``) and the terminal write (``finishes``)."""
    failures, finishes = [], []
    selection = SimpleNamespace(
        request_id=777, method="POST", path="chat/completions",
        headers={"User-Agent": "x"}, body=b'{"model": "gpt"}',
    )
    attempt = SimpleNamespace(
        target=SimpleNamespace(key="http://upstream.example"),
        ttft_ms=7054,
        servers=SimpleNamespace(record_failure=failures.append),
        ledger=SimpleNamespace(finish_stream_request_exception=lambda message, *args: finishes.append((message, *args))),
        ctx=SimpleNamespace(
            request_id=777, selection=selection, model=None,
            state=SimpleNamespace(attempts=1, last_status=None, last_reason=None),
        ),
    )
    return attempt, failures, finishes


def test_stream_request_exception_is_logged_and_named_in_fail_reason(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))
    attempt, failures, finishes = _stream_attempt()
    callbacks = AttemptStreamCallbacks(attempt, status_code=200, reason="OK")

    exc = requests.exceptions.ChunkedEncodingError("broken chunk")
    callbacks.on_request_exception(exc)
    callbacks.finish_request_exception()

    lines = _log_lines(tmp_path)
    # The exception follows the request context instead of leaving it the last word.
    assert [p["event"] for p in lines] == ["request_context", "stream_request_exception"]
    assert lines[1] == {
        "event": "stream_request_exception", "request_id": 777,
        "error_type": "ChunkedEncodingError", "reason": "broken chunk", "ttft_ms": 7054,
    }
    # The rest of the failure path is unchanged: breaker failure, 502, one terminal write —
    # which now names the exception instead of repeating the status line.
    assert failures == [attempt.target]
    assert (attempt.ctx.state.last_status, attempt.ctx.state.last_reason) == (502, "Bad Gateway")
    assert finishes == [("stream ChunkedEncodingError: broken chunk", "http://upstream.example", 1, None, attempt.ctx.selection)]


def test_stream_request_exception_truncates_reasons(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))
    attempt, _, finishes = _stream_attempt()
    callbacks = AttemptStreamCallbacks(attempt, status_code=200, reason="OK")

    callbacks.on_request_exception(requests.exceptions.ConnectionError("x" * 5000))
    callbacks.finish_request_exception()

    assert len(_log_lines(tmp_path)[1]["reason"]) == 500          # the log keeps the detail ...
    assert len(finishes[0][0]) == 200                              # ... the column keeps its width
    assert finishes[0][0].startswith("stream ConnectionError: ")


def test_stream_request_exception_without_exception_keeps_generic_reason(tmp_path, monkeypatch):
    """The pre-issue call shape (no exception reported) still finishes the row."""
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))
    attempt, _, finishes = _stream_attempt()
    callbacks = AttemptStreamCallbacks(attempt, status_code=200, reason="OK")

    callbacks.on_request_exception()
    callbacks.finish_request_exception()

    assert [p["event"] for p in _log_lines(tmp_path)] == ["request_context"]
    assert finishes[0][0] == "502 Bad Gateway"


def test_stream_read_timeout_logs_the_exception_and_keeps_the_504(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))
    attempt, failures, _ = _stream_attempt()
    callbacks = AttemptStreamCallbacks(attempt, status_code=200, reason="OK")

    callbacks.on_read_timeout(requests.exceptions.ReadTimeout("Read timed out. (read timeout=300)"))

    lines = _log_lines(tmp_path)
    assert [p["event"] for p in lines] == ["request_context", "stream_read_timeout"]
    assert lines[1]["error_type"] == "ReadTimeout"
    assert failures == [attempt.target]
    assert (attempt.ctx.state.last_status, attempt.ctx.state.last_reason) == (504, "Gateway Timeout")


def test_unhandled_stream_exception_names_the_exception_in_fail_reason(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))
    attempt, _, finishes = _stream_attempt()
    callbacks = AttemptStreamCallbacks(attempt, status_code=200, reason="OK")

    callbacks.on_unhandled(RuntimeError("boom"))

    assert finishes[0][0] == "unhandled stream RuntimeError: boom"
    assert "proxy stream unhandled exception: unhandled stream RuntimeError: boom" in _raw_log(tmp_path)


def test_pd_and_external_stream_callbacks_accept_the_exception(tmp_path, monkeypatch):
    """PD counts the decoder and writes the row against the decoder's key;
    the external path counts the provider. Both log the exception."""
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))
    attempt, failures, finishes = _stream_attempt()
    exc = requests.exceptions.ConnectionError("reset by peer")

    pd_failures = []
    decoder = SimpleNamespace(key="http://decoder.example", base_url="http://decoder.example")
    pd_callbacks = _PdStreamCallbacks(
        SimpleNamespace(_failure=lambda a, target: pd_failures.append(target)), attempt, SimpleNamespace(vllm_id=None),
    )
    pd_callbacks.bind_decoder(decoder, "http://decoder.example")
    pd_callbacks.on_request_exception(exc)
    pd_callbacks.finish_request_exception()

    assert pd_failures == [decoder] and failures == []
    assert finishes[0][:2] == ("stream ConnectionError: reset by peer", "http://decoder.example")

    _ExternalStreamCallbacks(attempt, status_code=200, reason="OK").on_request_exception(exc)

    assert failures == [attempt.target]
    assert [p["event"] for p in _log_lines(tmp_path)] == ["request_context", "stream_request_exception", "stream_request_exception"]
    assert all(p["error_type"] == "ConnectionError" for p in _log_lines(tmp_path)[1:])


def _broken_stream_upstream():
    """A 200 stream that delivers one frame and then loses the connection —
    the shape of request 32496461 (issue #191)."""
    upstream = MagicMock()
    upstream.status_code = 200
    upstream.reason = "OK"
    upstream.headers = {"content-type": "text/event-stream"}
    upstream.content = b""

    def iter_content(chunk_size=8192):
        yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        raise requests.exceptions.ChunkedEncodingError("Connection broken: IncompleteRead(0 bytes read)")

    upstream.iter_content = iter_content
    upstream.close = lambda: None
    return upstream


def _patch_upstream(monkeypatch, handler):
    monkeypatch.setattr(CancellableUpstreamRequest, "request", handler)


def _post_stream(model_name):
    return Client().post(
        "/v1/chat/completions",
        data=json.dumps({"model": model_name, "stream": True, "messages": [{"role": "user", "content": "hi"}]}),
        content_type="application/json",
    )


@pytest.mark.django_db
def test_stream_broken_midway_names_the_exception_on_the_record(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))
    model = Model.objects.create(model_name="user-model", max_tokens=131072)
    server = Server.objects.create(model_id=model.id, base_url="http://fake.example", is_online=True)
    _patch_upstream(monkeypatch, lambda self, method, url, **kwargs: _broken_stream_upstream())

    response = _post_stream("user-model")
    streamed = b"".join(response.streaming_content)

    # The 200 status line had already gone out; the client gets the error frame.
    assert response.status_code == 200 and b'"server_error"' in streamed
    record = RequestRecord.objects.get(model_id=model.id)
    assert record.task_status == "failed" and record.status == "502 Bad Gateway"
    assert record.fail_reason.startswith("stream ChunkedEncodingError: ")
    assert "IncompleteRead" in record.fail_reason
    server.refresh_from_db()
    assert server.consecutive_failures == 1
    lines = _events(tmp_path, record.id)
    assert [p["event"] for p in lines][-2:] == ["request_context", "stream_request_exception"]
    assert lines[-1]["error_type"] == "ChunkedEncodingError"


@pytest.mark.django_db
def test_pd_stream_broken_midway_counts_the_decoder_and_names_the_exception(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))
    model = Model.objects.create(model_name="pd-model", max_tokens=131072)
    prefiller = Server.objects.create(
        model_id=model.id, base_url="http://p.example", is_online=True, role="prefiller", group_id="g1",
    )
    decoder = Server.objects.create(
        model_id=model.id, base_url="http://d.example", is_online=True, role="decoder", group_id="g1",
    )

    def fake_request(self, method, url, **kwargs):
        if "p.example" in url:
            resp = MagicMock()
            resp.status_code = 200
            resp.reason = "OK"
            resp.json.return_value = {
                "usage": {"prompt_tokens": 11, "completion_tokens": 1},
                "kv_transfer_params": {"remote_engine_id": "e1", "remote_host": "h", "remote_port": 1},
            }
            return resp
        return _broken_stream_upstream()

    _patch_upstream(monkeypatch, fake_request)

    response = _post_stream("pd-model")
    b"".join(response.streaming_content)

    # The decoder lost the stream; the prefiller did its job.
    decoder.refresh_from_db()
    assert decoder.consecutive_failures == 1
    prefiller.refresh_from_db()
    assert prefiller.consecutive_failures == 0
    record = RequestRecord.objects.get(model_id=model.id)
    assert record.task_status == "failed" and record.status == "502 Bad Gateway"
    assert record.fail_reason.startswith("stream ChunkedEncodingError: ")
    assert record.target_pod_ip.startswith("P: ") and "-- D: http://d.example" in record.target_pod_ip
    assert _events(tmp_path, record.id)[-1]["event"] == "stream_request_exception"
