"""Contract tests for the shared forwarding layer (design doc §6.1–6.2).

These run against fakes only: a fake upstream iterator for the SSE relay, a
fake ``send`` for the exchange, and a recording ``StreamCallbacks``. They pin
the lifecycle every path will inherit when it switches to the shared layer.
"""
from __future__ import annotations

import requests
import pytest

from router.forwarding.transport import http, relay
from router.forwarding.domain import outcomes
from router.forwarding.contracts import Outcome, RetryHint, RetryPolicy
from router.forwarding.transport.exchange import EagerResult, Exchange, OpenedStream


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

class _FakeUpstream:
    def __init__(self, chunks=None, error=None, status_code=200, reason="OK", content=b""):
        self._chunks = list(chunks or [])
        self._error = error
        self.status_code = status_code
        self.reason = reason
        self.headers = {"x-upstream": "1"}
        self.content = content
        self.closed = False

    def iter_content(self, chunk_size=8192):
        for chunk in self._chunks:
            yield chunk
        if self._error is not None:
            raise self._error

    def close(self):
        self.closed = True


class _Recorder:
    """Implements relay.StreamCallbacks and records the call order."""

    def __init__(self):
        self.calls: list[str] = []
        self.usage = ...
        self.response_ids: list[str] = []
        self.unhandled: BaseException | None = None
        self.client_left: dict | None = None
        self.read_timeout_exc: BaseException | None = None
        self.request_exc: BaseException | None = None

    def on_first_chunk(self): self.calls.append("first_chunk")
    def on_response_id(self, response_id): self.calls.append("response_id"); self.response_ids.append(response_id)
    def on_success(self, usage): self.calls.append("success"); self.usage = usage
    def on_total_timeout(self): self.calls.append("total_timeout")
    def finish_total_timeout(self): self.calls.append("finish_total_timeout")
    def on_client_closed(self): self.calls.append("client_closed")
    def on_client_left(self, *, generation_done, done_seen, chunks_forwarded, bytes_forwarded):
        self.calls.append("client_left")
        self.client_left = dict(generation_done=generation_done, done_seen=done_seen,
                                chunks_forwarded=chunks_forwarded, bytes_forwarded=bytes_forwarded)
    def on_read_timeout(self, exc=None): self.calls.append("read_timeout"); self.read_timeout_exc = exc
    def finish_read_timeout(self): self.calls.append("finish_read_timeout")
    def on_request_exception(self, exc=None): self.calls.append("request_exception"); self.request_exc = exc
    def finish_request_exception(self): self.calls.append("finish_request_exception")
    def on_unhandled(self, exc): self.calls.append("unhandled"); self.unhandled = exc
    def on_release(self): self.calls.append("release")
    def on_stream_done(self): self.calls.append("stream_done")


def _run_relay(upstream, *, client_gone=lambda: False, scope_gone=lambda: False, tap=None):
    rec = _Recorder()
    gen = relay.relay_sse(
        upstream,
        request_start=relay.time.monotonic(),
        total_timeout=3600,
        client_disconnected=client_gone,
        scope_disconnected=scope_gone,
        callbacks=rec,
        tap=tap,
    )
    frames = list(gen)  # exhausts the generator; the return value is lost here
    return frames, rec


def _run_relay_result(upstream, **kw):
    rec = _Recorder()
    frames = []

    def drained():
        result = yield from relay.relay_sse(
            upstream,
            request_start=relay.time.monotonic(),
            total_timeout=kw.get("total_timeout", 3600),
            client_disconnected=kw.get("client_gone", lambda: False),
            scope_disconnected=kw.get("scope_gone", lambda: False),
            callbacks=rec,
            tap=kw.get("tap"),
            mark_generation_done=kw.get("mark_generation_done"),
        )
        return result

    gen = drained()
    try:
        while True:
            frames.append(next(gen))
    except StopIteration as stop:
        return frames, rec, stop.value


class _Tap:
    def __init__(self, abort_on=None):
        self.aborted = False
        self._abort_on = abort_on

    def on_chunk(self, chunk):
        if chunk == self._abort_on:
            self.aborted = True
            return None
        return chunk + b"!"


# --------------------------------------------------------------------------
# http
# --------------------------------------------------------------------------

def test_build_url_appends_path_and_query():
    assert http.build_url("http://h:1/v1/", "chat/completions", "") == "http://h:1/v1/chat/completions"
    assert http.build_url("http://h:1", "models", "a=1") == "http://h:1/models?a=1"
    assert http.build_url("http://h:1/v1?b=2", "models", "a=1") == "http://h:1/v1?b=2/models&a=1"


def test_deadline_timeout_clamps_to_remaining_budget(monkeypatch):
    base = (5.0, 3660.0)
    assert http.deadline_timeout(base, None) == base
    monkeypatch.setattr(http.time, "monotonic", lambda: 100.0)
    assert http.deadline_timeout(base, 110.0) == (5.0, 10.0)
    assert http.deadline_timeout(base, 102.0) == (2.0, 2.0)
    assert http.deadline_timeout(base, 100.0) == (0.001, 0.001)
    # prefill has no read timeout: only the connect side is clamped
    assert http.deadline_timeout((5.0, None), 103.0) == (3.0, 3.0)


def test_is_connection_failure_only_for_connection_errors():
    assert http.is_connection_failure(requests.exceptions.ConnectionError("refused"))
    assert http.is_connection_failure(requests.exceptions.ConnectTimeout("slow"))
    assert not http.is_connection_failure(requests.exceptions.ReadTimeout("slow"))
    assert not http.is_connection_failure(requests.exceptions.Timeout("x"))


# --------------------------------------------------------------------------
# outcomes
# --------------------------------------------------------------------------

def test_plan_eager_success_and_terminal_failures():
    class T:  # minimal target
        retry = RetryPolicy.CONNECT_ONLY
        context_window = None
    assert outcomes.plan_eager(outcomes.EagerFacts(Outcome.SUCCEEDED), policy=7, target=T()) == (Outcome.SUCCEEDED, None, None, None)
    assert outcomes.plan_eager(outcomes.EagerFacts(Outcome.READ_TIMEOUT), policy=7, target=T()) == (Outcome.READ_TIMEOUT, None, None, None)
    assert outcomes.plan_eager(outcomes.EagerFacts(Outcome.UPSTREAM_ABORTED), policy=7, target=T()) == (Outcome.UPSTREAM_ABORTED, None, None, None)


def test_plan_eager_connect_failure_retries_unless_never_or_policy_off():
    class T:
        retry = RetryPolicy.CONNECT_ONLY
        context_window = None
    class Never:
        retry = RetryPolicy.NEVER
        context_window = None
    facts = outcomes.EagerFacts(Outcome.CONNECT_FAILED)
    assert outcomes.plan_eager(facts, policy=outcomes.FailurePolicy.RETRY_ON_CONNECT, target=T())[1].hint is RetryHint.NEXT_SERVER
    assert outcomes.plan_eager(facts, policy=outcomes.FailurePolicy.RETRY_ON_CONNECT, target=Never())[1] is None
    assert outcomes.plan_eager(facts, policy=outcomes.FailurePolicy.NEVER_RETRY, target=T())[1] is None


def test_plan_eager_rejected_captures_upstream_error_and_detects_overflow():
    class T:
        retry = RetryPolicy.CONNECT_ONLY
        context_window = 32768

    overflow = outcomes.EagerFacts(Outcome.UPSTREAM_REJECTED, 400, "Bad Request", b'{"error":{"message":"exceeds context 32768"}}', {"a": "b"})
    outcome, retry, err, reason = outcomes.plan_eager(overflow, policy=outcomes.FailurePolicy.OVERFLOW_TO_DISPATCH, target=T())
    assert outcome is Outcome.UPSTREAM_REJECTED
    assert retry == outcomes.RetryPlan(RetryHint.CONTEXT_OVERFLOW, 32768)
    assert err.status_code == 400 and err.content.startswith(b"{") and err.headers == {"a": "b"}
    assert reason == "exceeds context 32768"

    server_error = outcomes.EagerFacts(Outcome.UPSTREAM_REJECTED, 503, "Service Unavailable", b"busy")
    outcome, retry, err, reason = outcomes.plan_eager(server_error, policy=7, target=T())
    assert retry is None and err.status_code == 503 and reason == "busy"


def test_extract_fail_reason_shapes():
    assert outcomes.extract_fail_reason(b"", "") == "no detailed reason from server"
    assert outcomes.extract_fail_reason(b'{"error":{"message":"m","type":"t"}}', "") == "t: m"
    assert outcomes.extract_fail_reason(b'{"detail":"d"}', "") == "d"
    assert outcomes.extract_fail_reason(b"plain text", "") == "plain text"


# --------------------------------------------------------------------------
# exchange
# --------------------------------------------------------------------------

class _Req:
    method = "POST"
    META = {"QUERY_STRING": ""}


class _Target:
    base_url = "http://up.example/v1"
    server = None


def test_exchange_eager_success_passes_leg_timeout_to_send():
    calls = []

    def send(req, server, url, headers, body, is_stream, client, timeout):
        calls.append((url, body, is_stream, timeout))
        return _FakeUpstream(content=b'{"ok":1}', status_code=200)

    ex = Exchange(django_request=_Req(), path="chat/completions", headers={}, target=_Target(), send=send, client=None)
    result = ex.eager(b"{}", timeout=(5, 10))
    assert result.ok and result.content == b'{"ok":1}' and result.headers == {"x-upstream": "1"}
    assert calls == [("http://up.example/v1/chat/completions", b"{}", False, (5, 10))]
    # the query string comes from the request unless overridden
    _Req.META = {"QUERY_STRING": "q=1"}
    try:
        ex.eager(b"{}", timeout=(5, 10), query="override=1")
        assert calls[-1][0].endswith("?override=1")
        ex.eager(b"{}", timeout=(5, 10))
        assert calls[-1][0].endswith("?q=1")
    finally:
        _Req.META = {"QUERY_STRING": ""}


def test_exchange_eager_rejected_and_transport_errors():
    ex = Exchange(django_request=_Req(), path="chat/completions", headers={}, target=_Target(),
                  send=lambda *a: _FakeUpstream(content=b"boom", status_code=500, reason="Internal Server Error"), client=None)
    rejected = ex.eager(b"{}", timeout=(5, 5))
    assert rejected.outcome is Outcome.UPSTREAM_REJECTED and rejected.status_code == 500 and rejected.content == b"boom"

    def refused(*a):
        raise requests.exceptions.ConnectionError("refused")
    ex.send = refused
    assert ex.eager(b"{}", timeout=(5, 5)).outcome is Outcome.CONNECT_FAILED

    def slow(*a):
        raise requests.exceptions.ReadTimeout("slow")
    ex.send = slow
    assert ex.eager(b"{}", timeout=(5, 5)).outcome is Outcome.READ_TIMEOUT

    def broken(*a):
        raise requests.exceptions.ChunkedEncodingError("broken")
    ex.send = broken
    assert ex.eager(b"{}", timeout=(5, 5)).outcome is Outcome.UPSTREAM_ABORTED


def test_exchange_open_stream_drains_rejection_and_opens_success():
    upstream = _FakeUpstream(chunks=[b"data: a\n\n"], status_code=200)
    ex = Exchange(django_request=_Req(), path="chat/completions", headers={}, target=_Target(),
                  send=lambda *a: upstream, client=None)
    opened = ex.open_stream(b"{}", timeout=(30, 3660))
    assert isinstance(opened, OpenedStream) and opened.status_code == 200 and opened.upstream is upstream

    bad = _FakeUpstream(content=b'{"error":"x"}', status_code=400, reason="Bad Request")
    ex.send = lambda *a: bad
    rejected = ex.open_stream(b"{}", timeout=(30, 3660))
    assert isinstance(rejected, EagerResult) and rejected.outcome is Outcome.UPSTREAM_REJECTED
    assert rejected.content == b'{"error":"x"}' and bad.closed is True


# --------------------------------------------------------------------------
# relay
# --------------------------------------------------------------------------

def test_relay_completed_yields_chunks_in_order_and_runs_lifecycle():
    upstream = _FakeUpstream(chunks=[b"a", b"b", b""])
    frames, rec, result = _run_relay_result(upstream)
    assert frames == [b"a", b"b"]
    assert result.outcome is relay.RelayOutcome.COMPLETED and result.chunks == [b"a", b"b"]
    assert result.usage is None
    assert rec.calls == ["first_chunk", "success", "release", "stream_done"]
    assert upstream.closed is True


def test_relay_extracts_usage_without_retaining_the_full_stream():
    upstream = _FakeUpstream(chunks=[
        b'data: {"choices":[{"delta":{"content":"he"}}]}\n\n',
        b'data: {"choices":[{"delta":{"content":"llo"}}]}\n\n',
        b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2}}\n\n',
        b"data: [DONE]\n\n",
    ])
    frames, rec, result = _run_relay_result(upstream)
    assert frames[0].startswith(b"data: ")          # forwarded bytes are untouched
    assert result.outcome is relay.RelayOutcome.COMPLETED
    assert result.usage == {"prompt_tokens": 5, "completion_tokens": 2}
    assert rec.usage == {"prompt_tokens": 5, "completion_tokens": 2}
    assert rec.calls == ["first_chunk", "success", "release", "stream_done"]


def test_relay_chunk_tail_is_bounded_for_large_streams():
    # 20 * 8 KiB = 160 KiB, larger than the 64 KiB diagnostic tail.
    upstream = _FakeUpstream(
        chunks=[b"x" * 8192 + b"\n\n" for _ in range(20)]
        + [b'data: {"usage":{"prompt_tokens":1,"completion_tokens":2}}\n\n']
    )
    _frames, _rec, result = _run_relay_result(upstream)
    assert result.outcome is relay.RelayOutcome.COMPLETED
    assert result.chunks_truncated is True
    assert sum(len(chunk) for chunk in result.chunks) <= relay._RELAY_CHUNK_TAIL_BYTES + 8192
    assert result.usage == {"prompt_tokens": 1, "completion_tokens": 2}


def test_relay_client_disconnect_mid_stream_finishes_499_without_frames():
    upstream = _FakeUpstream(chunks=[b"a", b"b"])
    frames, rec, result = _run_relay_result(upstream, client_gone=lambda: True)
    assert frames == [] and result.outcome is relay.RelayOutcome.CLIENT_CLOSED
    assert rec.calls == ["client_left", "client_closed", "release", "stream_done"]
    assert rec.client_left == {"generation_done": False, "done_seen": False, "chunks_forwarded": 0, "bytes_forwarded": 0}
    assert upstream.closed is True


def test_relay_read_timeout_emits_timeout_frame_then_finishes():
    upstream = _FakeUpstream(chunks=[b"a"], error=requests.exceptions.ReadTimeout("slow"))
    frames, rec, result = _run_relay_result(upstream)
    assert frames[0] == b"a"                           # the chunk delivered before the timeout
    assert frames[-1].startswith(b"data: ") and b"gateway_timeout_error" in frames[-1]
    assert result.outcome is relay.RelayOutcome.READ_TIMEOUT
    assert rec.calls == ["first_chunk", "read_timeout", "finish_read_timeout", "release", "stream_done"]
    # Issue #191: the reader's exception reaches the attempt, not just the outcome
    assert rec.read_timeout_exc is upstream._error


def test_relay_read_timeout_after_watcher_cancel_is_client_closed():
    upstream = _FakeUpstream(chunks=[b"a"], error=requests.exceptions.ReadTimeout("cancelled"))
    frames, rec, result = _run_relay_result(upstream, scope_gone=lambda: True)
    assert frames == [b"a"] and result.outcome is relay.RelayOutcome.CLIENT_CLOSED   # no terminal frame for a gone client
    assert "client_closed" in rec.calls and "read_timeout" not in rec.calls


def test_relay_request_exception_emits_502_frame():
    upstream = _FakeUpstream(chunks=[b"a"], error=requests.exceptions.ChunkedEncodingError("broken"))
    frames, rec, result = _run_relay_result(upstream)
    assert b'"server_error"' in frames[-1]
    assert result.outcome is relay.RelayOutcome.REQUEST_EXCEPTION
    assert rec.calls == ["first_chunk", "request_exception", "finish_request_exception", "release", "stream_done"]
    # Issue #191: the reader's exception reaches the attempt, not just the outcome
    assert rec.request_exc is upstream._error


def test_relay_total_timeout(monkeypatch):
    clock = {"t": 100.0}
    monkeypatch.setattr(relay.time, "monotonic", lambda: clock["t"])
    upstream = _FakeUpstream(chunks=[b"a", b"b"])
    frames = []
    rec = _Recorder()

    def gen():
        result = yield from relay.relay_sse(
            upstream, request_start=100.0, total_timeout=10.0,
            client_disconnected=lambda: False, scope_disconnected=lambda: False, callbacks=rec,
        )
        return result

    g = gen()
    assert next(g) == b"a"
    clock["t"] = 200.0  # past the deadline before the next chunk
    frames.append(next(g))
    with pytest.raises(StopIteration) as stop:
        next(g)
    assert b"gateway_timeout_error" in frames[0]
    assert stop.value.value.outcome is relay.RelayOutcome.TOTAL_TIMEOUT
    assert rec.calls == ["first_chunk", "total_timeout", "finish_total_timeout", "release", "stream_done"]


def test_relay_unhandled_exception_emits_502_and_reports():
    upstream = _FakeUpstream(chunks=[b"a"], error=ValueError("bug"))
    frames, rec, result = _run_relay_result(upstream)
    assert b'"server_error"' in frames[-1]
    assert result.outcome is relay.RelayOutcome.UNHANDLED
    assert rec.calls == ["first_chunk", "unhandled", "release", "stream_done"]
    # The exception object itself reaches the callback (it carries the traceback to the request log).
    assert isinstance(rec.unhandled, ValueError) and str(rec.unhandled) == "bug"


def test_relay_non_requests_exception_after_watcher_cancel_is_client_closed():
    """Issue #391: when the scope is disconnected, an exception that is not a
    RequestException (the old cancel() race surfaced as AttributeError) is a
    symptom of the cancellation, not an unhandled 502."""
    upstream = _FakeUpstream(chunks=[b"a"], error=AttributeError("'NoneType' object has no attribute 'readline'"))
    frames, rec, result = _run_relay_result(upstream, scope_gone=lambda: True)
    assert frames == [b"a"] and result.outcome is relay.RelayOutcome.CLIENT_CLOSED
    assert rec.calls == ["first_chunk", "client_left", "client_closed", "release", "stream_done"]
    assert rec.unhandled is None and upstream.closed is True


# -- issue #390: a client that leaves AFTER the model finished is not a cancel --

_CONTENT = b'data: {"id":"c1","choices":[{"delta":{"content":"hel"}}]}\n\n'
_FINISH = b'data: {"id":"c1","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
_USAGE = b'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2}}\n\n'
_DONE = b"data: [DONE]\n\n"


class _RecordingTap:
    """Sees exactly the chunks the relay accounted for, drain included."""

    aborted = False

    def __init__(self):
        self.fed = []

    def on_chunk(self, chunk):
        self.fed.append(chunk)
        return chunk


def _gone_after(n: int):
    """client_disconnected() that turns True once ``n`` chunks were checked."""
    seen = {"n": 0}

    def gone():
        seen["n"] += 1
        return seen["n"] > n
    return gone


def test_relay_client_leaving_after_finish_reason_completes_with_usage_and_delivers_nothing_more():
    """The agent got the answer (content + finish_reason) and closed before the
    usage/[DONE] frames arrived. The per-chunk disconnect check used to book
    that as 499; now nothing more is written to the dead socket, the tail is
    read for the record and the stream completes as 200 with the usage."""
    marks = []
    frames, rec, result = _run_relay_result(
        _FakeUpstream(chunks=[_CONTENT, _FINISH, _USAGE, _DONE]),
        client_gone=_gone_after(2),                       # gone by the time _USAGE arrives
        mark_generation_done=lambda: marks.append(1),
    )
    assert frames == [_CONTENT, _FINISH]
    assert result.outcome is relay.RelayOutcome.COMPLETED
    assert result.usage == {"prompt_tokens": 3, "completion_tokens": 2}
    assert rec.calls == ["first_chunk", "response_id", "client_left", "success", "release", "stream_done"]
    assert rec.client_left == {"generation_done": True, "done_seen": False,
                               "chunks_forwarded": 2, "bytes_forwarded": len(_CONTENT) + len(_FINISH)}
    assert marks == [1]


def test_relay_client_leaving_after_done_with_a_failing_tail_read_is_completed():
    """Scenario B of #390: the client closes right after [DONE] and the read of
    the chunked terminator fails (the watcher's cancel, a timeout on the
    tail). With the scope disconnected that used to end as 499 — the stream
    had in fact been delivered completely."""
    upstream = _FakeUpstream(chunks=[_CONTENT, _FINISH, _USAGE, _DONE],
                             error=requests.exceptions.ChunkedEncodingError("Response ended prematurely"))
    frames, rec, result = _run_relay_result(upstream, scope_gone=lambda: True, mark_generation_done=lambda: None)
    assert frames == [_CONTENT, _FINISH, _USAGE, _DONE]
    assert result.outcome is relay.RelayOutcome.COMPLETED
    assert rec.calls == ["first_chunk", "response_id", "client_left", "success", "release", "stream_done"]
    assert rec.client_left["generation_done"] is True and rec.client_left["done_seen"] is True
    assert "request_exception" not in rec.calls and rec.unhandled is None


def test_relay_tail_drain_is_bounded(monkeypatch):
    """After the client left post-finish the relay keeps reading only for
    TAIL_DRAIN_SECONDS: a hung upstream must not hold the attempt. Works
    without a mark_generation_done callable too."""
    monkeypatch.setattr(relay, "TAIL_DRAIN_SECONDS", 0.0)
    tap = _RecordingTap()
    frames, rec, result = _run_relay_result(
        _FakeUpstream(chunks=[_CONTENT, _FINISH, _USAGE, _DONE]), client_gone=_gone_after(2), tap=tap,
    )
    assert frames == [_CONTENT, _FINISH] and result.outcome is relay.RelayOutcome.COMPLETED
    assert tap.fed == [_CONTENT, _FINISH, _USAGE]          # the budget was 0: [DONE] is not accounted
    assert result.usage == {"prompt_tokens": 3, "completion_tokens": 2}
    assert rec.calls == ["first_chunk", "response_id", "client_left", "success", "release", "stream_done"]


def test_relay_marks_generation_done_once_and_keeps_streaming_to_a_live_client():
    marks = []
    frames, rec, result = _run_relay_result(
        _FakeUpstream(chunks=[_CONTENT, _FINISH, _USAGE, _DONE]), mark_generation_done=lambda: marks.append(1),
    )
    assert frames == [_CONTENT, _FINISH, _USAGE, _DONE]    # a live client still gets the whole tail
    assert result.outcome is relay.RelayOutcome.COMPLETED and marks == [1]
    assert rec.client_left is None


def test_relay_tap_rewrites_and_abort_returns_tapped_without_finish():
    tap = _Tap(abort_on=b"stop")
    upstream = _FakeUpstream(chunks=[b"a", b"stop", b"c"])
    frames, rec, result = _run_relay_result(upstream, tap=tap)
    assert frames == [b"a!"]              # rewritten; the aborting chunk is swallowed; nothing after it
    assert result.outcome is relay.RelayOutcome.TAPPED
    assert tap.aborted is True
    assert rec.calls == ["first_chunk", "release", "stream_done"]   # no success/finish


# --------------------------------------------------------------------------
# relay: the response id (issue #383)
# --------------------------------------------------------------------------

def test_relay_announces_the_first_response_id_once_before_forwarding_its_frame():
    upstream = _FakeUpstream(chunks=[
        b'data: {"id":"chatcmpl-a","choices":[{"delta":{"content":"he"}}]}\n\n',
        b'data: {"id":"chatcmpl-a","choices":[{"delta":{"content":"llo"}}]}\n\n',
        b'data: {"id":"chatcmpl-b","choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2}}\n\n',
        b"data: [DONE]\n\n",
    ])
    frames, rec, result = _run_relay_result(upstream)
    assert result.outcome is relay.RelayOutcome.COMPLETED
    # announced right after the first chunk was seen, before success
    assert rec.calls == ["first_chunk", "response_id", "success", "release", "stream_done"]
    assert rec.response_ids == ["chatcmpl-a"]          # the first frame's id, once


def test_relay_response_id_from_a_split_frame_is_on_record_before_a_client_disconnect():
    frame = b'data: {"id":"chatcmpl-split","choices":[{"delta":{"content":"x"}}]}\n\n'
    upstream = _FakeUpstream(chunks=[frame[:20], frame[20:], b"x"])
    polls = {"n": 0}

    def client_gone():
        polls["n"] += 1
        return polls["n"] >= 3       # gone before the third chunk

    frames, rec, result = _run_relay_result(upstream, client_gone=client_gone)
    assert b"".join(frames) == frame                  # both pieces went out untouched
    assert result.outcome is relay.RelayOutcome.CLIENT_CLOSED
    assert rec.calls == ["first_chunk", "response_id", "client_left", "client_closed", "release", "stream_done"]
    assert rec.response_ids == ["chatcmpl-split"]


def test_relay_response_id_precedes_a_tap_abort_on_the_same_frame():
    recomputed = b'data: {"id":"chatcmpl-r","choices":[{"message":{"content":"ab"},"stop_reason":"recomputed"}]}\n\n'
    upstream = _FakeUpstream(chunks=[recomputed])
    frames, rec, result = _run_relay_result(upstream, tap=_Tap(abort_on=recomputed))
    assert frames == [] and result.outcome is relay.RelayOutcome.TAPPED
    assert rec.calls == ["first_chunk", "response_id", "release", "stream_done"]
    assert rec.response_ids == ["chatcmpl-r"]


def test_relay_without_a_response_id_never_announces_one():
    upstream = _FakeUpstream(chunks=[b'data: {"choices":[]}\n\n', b"data: [DONE]\n\n"])
    _frames, rec, _result = _run_relay_result(upstream)
    assert rec.response_ids == [] and "response_id" not in rec.calls


def test_disconnect_scope_hand_off_flag_and_idempotent_close():
    scope = relay.DisconnectScope()
    assert scope.handed_off is False
    scope.hand_off()
    assert scope.handed_off is True
    scope.close()
    scope.close()
    assert scope.upstream_client is not None
