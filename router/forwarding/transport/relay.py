"""Client-disconnect detection + the SSE relay shared by every streaming path.

``DisconnectScope`` moved here from ``services/disconnect.py`` (that module
re-exports it). ``relay_sse`` is the single streaming skeleton that used to
exist three times (``ProxyService._stream_success``, ``PDForwardService.
_stream_decode`` and ``ExternalProxyService._stream_success``): deadline,
client-disconnect polling, first-chunk notification, the three exception
classes and the release/close/flush ordering are implemented once; paths plug
in through ``StreamCallbacks`` and an optional ``ChunkTap`` (design doc §3.11).
"""
from __future__ import annotations

import logging
import select
import socket
import threading
import time
from collections import deque
from enum import Enum
from dataclasses import dataclass, field
from typing import Callable, Iterator, Protocol

import requests

from router.config import APP_CONFIG
from router.forwarding.domain.usage import SseUsageAccumulator
from router.forwarding.transport.finish import close_quietly, sse_error_frame, timeout_sse_event
from router.forwarding.transport.cancellable import CancellableUpstreamRequest

logger = logging.getLogger(__name__)

# How long relay_sse keeps reading the upstream once the client has left AFTER
# the model finished (issue #390). Only the usage/[DONE] tail is still in
# flight at that point, so this is generous; the bound exists so a hung
# upstream cannot hold the attempt's workload reservation until the read
# timeout. DisconnectScope arms the same bound against its watcher.
TAIL_DRAIN_SECONDS = 5.0


# --------------------------------------------------------------------------
# Disconnect scope (moved from services/disconnect.py, unchanged semantics)
# --------------------------------------------------------------------------

def _socket_readable(sock) -> bool:
    # select.select() raises "filedescriptor out of range in select()" once an
    # fd exceeds FD_SETSIZE (1024 on Linux), which happens routinely in
    # long-lived gunicorn workers. poll() has no such limit.
    if hasattr(select, "poll"):
        poller = select.poll()
        poller.register(sock, select.POLLIN)
        return bool(poller.poll(0))
    readable, _, _ = select.select([sock], [], [], 0)
    return bool(readable)


class ClientDisconnectTracker:
    def __init__(self, sock=None):
        self.sock = sock
        self._disconnected = False

    def client_disconnected(self) -> bool:
        if self._disconnected or self.sock is None:
            return self._disconnected
        try:
            if not _socket_readable(self.sock):
                return False
            data = self.sock.recv(1, socket.MSG_PEEK)
            if data == b"":
                self._disconnected = True
        except ValueError:
            # The socket cannot be checked for readiness (e.g. its fd is out
            # of range or already closed). That is not evidence of a client
            # disconnect, so disable tracking instead of guessing either way.
            self.sock = None
        except (ConnectionResetError, BrokenPipeError, OSError):
            self._disconnected = True
        return self._disconnected


class DisconnectWatcher(threading.Thread):
    def __init__(
        self,
        tracker: ClientDisconnectTracker,
        disconnect_event: threading.Event,
        stop_event: threading.Event | float | None = None,
        on_disconnect=None,
        interval: float = 0.5,
    ):
        super().__init__(daemon=True)
        if isinstance(stop_event, (int, float)):
            interval = float(stop_event)
            stop_event = None
        self.tracker = tracker
        self.disconnect_event = disconnect_event
        self.stop_event = stop_event or disconnect_event
        self.on_disconnect = on_disconnect
        self.interval = interval

    def run(self) -> None:
        while not self.stop_event.is_set():
            if self.tracker.client_disconnected():
                self.disconnect_event.set()
                if self.on_disconnect:
                    try:
                        self.on_disconnect()
                    except Exception:
                        pass
                return
            time.sleep(self.interval)


class DisconnectScope:
    """Per-request disconnect detection + upstream cancellation (issue #323).

    Bundles the client-disconnect event with a cancellable upstream client so
    that a client cancelling mid-request (e.g. an opencode interrupt) aborts
    the in-flight upstream request in EVERY phase — single-node send, PD
    prefill, PD decode, and streaming, where the SSE generator can block for
    minutes on a silent upstream with no chunk to run a per-chunk check on.

    Eager (non-streaming) paths close the scope as soon as the response is
    complete; streaming responses hand ownership to the SSE generator, which
    closes it in its finally. close() is idempotent.

    ``mark_generation_done()`` is set by ``relay_sse`` once the model has
    finished (a ``finish_reason`` frame, issue #390): from then on a client
    that leaves no longer cancels the upstream — the relay is reading the
    usage/[DONE] tail to finish the record as a success. The disconnect
    event is still set, so the relay knows nobody is listening any more.
    """

    def __init__(self, tracker: ClientDisconnectTracker | None = None, check_interval: float = 0.5):
        self.disconnect_event = threading.Event()
        self.stop_event = threading.Event()
        self.generation_done = threading.Event()
        self._drain_timer: threading.Timer | None = None
        self.upstream_client = CancellableUpstreamRequest()
        self.watcher: DisconnectWatcher | None = None
        self.handed_off = False
        if tracker is not None:
            self.watcher = DisconnectWatcher(
                tracker,
                self.disconnect_event,
                self.stop_event,
                self._on_client_disconnect,
                check_interval,
            )
            self.watcher.start()

    @property
    def client_disconnected(self) -> bool:
        return self.disconnect_event.is_set()

    @property
    def disconnected(self) -> bool:
        return self.disconnect_event.is_set()

    def mark_generation_done(self) -> None:
        """The model finished; a client leaving from here on is not a cancel."""
        self.generation_done.set()

    def _on_client_disconnect(self) -> None:
        if not self.generation_done.is_set():
            self.upstream_client.cancel()
            return
        # Issue #390: the model finished, so let relay_sse read the usage/[DONE]
        # tail and finish the record as a success — but only for a bounded
        # time: a hung upstream must not hold the attempt (workload
        # reservation, connection) until the read timeout.
        self._drain_timer = threading.Timer(TAIL_DRAIN_SECONDS, self.upstream_client.cancel)
        self._drain_timer.daemon = True
        self._drain_timer.start()

    def hand_off(self) -> None:
        """Transfer ownership (and the duty to close) to the streaming generator."""
        self.handed_off = True

    def close(self) -> None:
        self.stop_event.set()
        if self._drain_timer is not None:
            self._drain_timer.cancel()
        self.upstream_client.close()
        if self.watcher is not None:
            self.watcher.join(timeout=0.1)


def config_disconnect_interval() -> float:
    return float(APP_CONFIG.get("proxy", {}).get("client_disconnect_check_interval_seconds", 0.5))


def open_disconnect_scope(django_request, check_interval: float | None = None) -> DisconnectScope:
    """Issue #323: streams get the cancellable client + watcher too — a
    client that cancels must abort the in-flight upstream request in
    every phase (single-node send, PD prefill, PD decode), including
    while the SSE generator blocks on a silent upstream between chunks.
    Requests without a tracker (internal llm-choosing calls) get the
    client but no watcher."""
    if check_interval is None:
        check_interval = config_disconnect_interval()
    return DisconnectScope(
        getattr(django_request, "client_disconnect_tracker", None),
        check_interval,
    )


# --------------------------------------------------------------------------
# SSE relay
# --------------------------------------------------------------------------

class RelayOutcome(Enum):
    COMPLETED = "completed"              # upstream finished normally; on_success ran
    TOTAL_TIMEOUT = "total_timeout"      # absolute stream deadline exceeded
    CLIENT_CLOSED = "client_closed"      # client disconnected mid-stream
    READ_TIMEOUT = "read_timeout"
    REQUEST_EXCEPTION = "request_exception"
    UNHANDLED = "unhandled"              # non-requests exception
    TAPPED = "tapped"                    # the tap aborted the stream (PD recompute); no finish ran


@dataclass
class RelayResult:
    outcome: RelayOutcome
    # The last usage object seen in the stream (issue #378). Replaces the
    # full chunk list that used to be retained until the stream ended.
    usage: dict | None = None
    # Bounded tail kept for diagnostics/backwards compatibility. This is NOT
    # the full stream: ``chunks_truncated`` says whether older chunks were
    # dropped. Product code uses ``usage`` for token accounting.
    chunks: list[bytes] = field(default_factory=list)
    chunks_truncated: bool = False


# Keep only the last 64 KiB of chunks for diagnostics. The full stream used
# to stay in memory for the whole request, which with hundreds of concurrent
# SSE streams was the dominant worker-memory cost.
_RELAY_CHUNK_TAIL_BYTES = 64 * 1024


class _BoundedChunkBuffer:
    """Keep the last ``max_bytes`` of chunks, dropping from the front."""

    def __init__(self, max_bytes: int = _RELAY_CHUNK_TAIL_BYTES) -> None:
        self.max_bytes = max_bytes
        self._chunks: deque[bytes] = deque()
        self._bytes = 0
        self.truncated = False

    def append(self, chunk: bytes) -> None:
        self._chunks.append(chunk)
        self._bytes += len(chunk)
        while self._chunks and self._bytes > self.max_bytes:
            self._bytes -= len(self._chunks.popleft())
            self.truncated = True

    @property
    def chunks(self) -> list[bytes]:
        return list(self._chunks)


def _relay_result(
    outcome: RelayOutcome,
    usage_parser: SseUsageAccumulator,
    tail: _BoundedChunkBuffer,
) -> RelayResult:
    return RelayResult(outcome, usage_parser.flush(), tail.chunks, tail.truncated)


class ChunkTap(Protocol):
    """Per-chunk hook. Return the (possibly rewritten) chunk to forward, or
    ``None`` to swallow it. Set ``aborted`` to make the relay return
    ``RelayOutcome.TAPPED`` without finishing the attempt."""

    aborted: bool

    def on_chunk(self, chunk: bytes) -> bytes | None: ...


class StreamCallbacks(Protocol):
    """What the relay needs from the attempt when the stream reaches an outcome.

    ``on_*`` runs before the terminal frame is yielded (breaker accounting,
    request-context log); ``finish_*`` runs after it (terminal record write).
    The split preserves today's ordering: the client sees the frame, then the
    record is finished. ``on_client_closed`` finishes inline because no frame
    is sent to a client that is gone. TTFT is the attempt's concern: it is
    told about the first chunk and computes the latency from ``send_time``.
    ``on_response_id`` runs once per relay, with the ``id`` of the first
    ``data:`` frame that carried one (issue #383), before that frame is
    forwarded — so the id is on the row whatever happens to the stream next.
    ``on_read_timeout`` / ``on_request_exception`` receive the reader's
    exception (issue #191): the attempt logs it and names it in the terminal
    ``fail_reason``, so a bare 502/504 can be told apart from the router's
    own records. ``None`` is the pre-issue call shape and keeps the generic
    reason."""

    def on_first_chunk(self) -> None: ...
    def on_response_id(self, response_id: str) -> None: ...
    def on_success(self, usage: dict | None) -> None: ...
    def on_total_timeout(self) -> None: ...
    def finish_total_timeout(self) -> None: ...
    def on_client_closed(self) -> None: ...
    def on_read_timeout(self, exc: BaseException | None = None) -> None: ...
    def finish_read_timeout(self) -> None: ...
    def on_request_exception(self, exc: BaseException | None = None) -> None: ...
    def finish_request_exception(self) -> None: ...
    def on_unhandled(self, exc: BaseException) -> None: ...
    def on_release(self) -> None: ...        # workload / decoder release — before upstream.close()
    def on_stream_done(self) -> None: ...    # VIP scale-down, scope close, log flush
    # Issue #390: the client went away while the stream was relayed — with what
    # delivered. Runs before on_client_closed (client left before the model
    # finished → 499) or before on_success (left after it → 200); never both.
    def on_client_left(self, *, generation_done: bool, done_seen: bool, chunks_forwarded: int, bytes_forwarded: int) -> None: ...


class _RelaySession:
    """The state one ``relay_sse`` run mutates: usage/tail accounting, the
    delivery counters, and the client-left / drain bookkeeping (issue #390).
    The generator keeps the ``yield`` s; everything that only decides or
    records lives here."""

    def __init__(self, callbacks: StreamCallbacks, scope_disconnected: Callable[[], bool],
                 mark_generation_done: Callable[[], None] | None):
        self.callbacks = callbacks
        self.scope_disconnected = scope_disconnected
        self.mark_generation_done = mark_generation_done
        self.usage_parser = SseUsageAccumulator()
        self.tail = _BoundedChunkBuffer()
        self.first_chunk_seen = False
        self.response_id_announced = False
        self.generation_done = False
        self.draining = False      # client left after generation_done: keep accounting, deliver nothing
        self.drain_deadline = 0.0
        self.chunks_forwarded = 0
        self.bytes_forwarded = 0

    # -- results ---------------------------------------------------------

    def result(self, outcome: RelayOutcome) -> RelayResult:
        return _relay_result(outcome, self.usage_parser, self.tail)

    def complete(self) -> RelayResult:
        usage = self.usage_parser.flush()
        self.callbacks.on_success(usage)
        return RelayResult(RelayOutcome.COMPLETED, usage, self.tail.chunks, self.tail.truncated)

    def report_client_left(self) -> None:
        self.callbacks.on_client_left(
            generation_done=self.generation_done, done_seen=self.usage_parser.done_seen,
            chunks_forwarded=self.chunks_forwarded, bytes_forwarded=self.bytes_forwarded,
        )

    # -- loop-top checks (one per chunk) ----------------------------------

    def stop_draining(self) -> bool:
        return self.draining and time.monotonic() > self.drain_deadline

    def timed_out(self, deadline: float) -> bool:
        return not self.draining and time.monotonic() > deadline

    def client_gone(self, client_disconnected: Callable[[], bool], deadline: float) -> RelayResult | None:
        """The client left: report it. ``CLIENT_CLOSED`` when the model had not
        finished yet; otherwise switch to draining (deliver nothing, keep
        accounting for the tail) and return ``None`` to keep reading."""
        if self.draining or not client_disconnected():
            return None
        self.report_client_left()
        if not self.generation_done:
            self.callbacks.on_client_closed()
            return self.result(RelayOutcome.CLIENT_CLOSED)
        # The answer is delivered; only accounting frames remain. Stop
        # delivering (writing to the dead socket would fail in gunicorn
        # and skip the terminal write) and read them for the record.
        self.draining = True
        self.drain_deadline = min(time.monotonic() + TAIL_DRAIN_SECONDS, deadline)
        return None

    # -- per-chunk accounting ---------------------------------------------

    def feed(self, chunk: bytes) -> None:
        """Account one pre-tap chunk: the old implementation collected chunks
        before the tap rewrote them, and usage accounting (including
        cached_tokens) must keep seeing those bytes."""
        if not self.first_chunk_seen:
            self.first_chunk_seen = True
            self.callbacks.on_first_chunk()
        self.usage_parser.feed(chunk)
        self.tail.append(chunk)
        if not self.generation_done and self.usage_parser.generation_done:
            self.generation_done = True
            if self.mark_generation_done is not None:
                self.mark_generation_done()

    def response_id_to_announce(self) -> str | None:
        """The id of the first frame naming the response, once. It is announced
        before the frame is forwarded (and before a tap may abort on it), so
        the id reaches the row even if this very frame ends the stream."""
        response_id = self.usage_parser.response_id
        if response_id and not self.response_id_announced:
            self.response_id_announced = True
            return response_id
        return None

    def note_forwarded(self, forwarded: bytes) -> None:
        self.chunks_forwarded += 1
        self.bytes_forwarded += len(forwarded)

    # -- reader exceptions ------------------------------------------------

    def left_after_finish(self) -> bool:
        """The reader raised while the client was gone after the model had
        finished (the watcher's bounded cancel, a timeout on the tail, ...):
        the stream is complete as far as the client is concerned."""
        if self.draining:
            return True
        if self.generation_done and self.scope_disconnected():
            self.report_client_left()
            self.draining = True
            return True
        return False

    def client_closed_result(self, exc: Exception) -> RelayResult | None:
        """The reader raised: ``None`` when the client is still there (a real
        failure to report below); otherwise the terminal result for a client
        that left — ``COMPLETED`` when it left after the model finished,
        ``CLIENT_CLOSED`` before that."""
        if self.left_after_finish():
            return self.complete()
        if not self.scope_disconnected():
            return None
        if not isinstance(exc, requests.RequestException):
            # Issue #391: the watcher aborted the upstream after the client
            # left; whatever the reader raised on the way out is a symptom of
            # that cancellation, not a router fault. Like the transport
            # errors above it ends as CLIENT_CLOSED, never as an unhandled 502.
            logger.warning("stream exception after client disconnect, recorded as client_closed", exc_info=exc)
        self.report_client_left()
        self.callbacks.on_client_closed()
        return self.result(RelayOutcome.CLIENT_CLOSED)

    def failure(self, exc: Exception) -> Iterator[bytes]:
        """Terminal handling of a reader exception for a client that is still
        there: yields the client-facing SSE frame, records the outcome and
        returns the relay result (``ReadTimeout`` → 504-style timeout event,
        other transport errors → 502 frame, anything else → unhandled 502)."""
        closed = self.client_closed_result(exc)
        if closed is not None:
            return closed
        if isinstance(exc, requests.exceptions.ReadTimeout):
            self.callbacks.on_read_timeout(exc)
            yield timeout_sse_event()
            self.callbacks.finish_read_timeout()
            return self.result(RelayOutcome.READ_TIMEOUT)
        if isinstance(exc, requests.RequestException):
            # Issue #191: the exception goes to the attempt — the request log
            # and the terminal fail_reason name it (ELB reset, truncated
            # chunk, decode error, a read timeout that requests wraps as
            # ConnectionError, ...).
            self.callbacks.on_request_exception(exc)
            yield sse_error_frame("502 Bad Gateway", "server_error")
            self.callbacks.finish_request_exception()
            return self.result(RelayOutcome.REQUEST_EXCEPTION)
        self.callbacks.on_unhandled(exc)
        try:
            yield sse_error_frame("502 Bad Gateway", "server_error")
        except Exception:  # noqa: BLE001
            pass
        return self.result(RelayOutcome.UNHANDLED)


def relay_sse(
    upstream,
    *,
    request_start: float,
    total_timeout: float,
    client_disconnected: Callable[[], bool],
    scope_disconnected: Callable[[], bool],
    callbacks: StreamCallbacks,
    tap: ChunkTap | None = None,
    mark_generation_done: Callable[[], None] | None = None,
) -> Iterator[bytes]:
    """Yield upstream SSE chunks to the client with the shared lifecycle.

    The caller ``yield from``s this generator inside its own
    ``StreamingHttpResponse`` iterator; the generator returns a
    ``RelayResult`` (the value of the ``yield from`` expression).

    Issue #390: a client that leaves AFTER the model finished (a frame carried
    ``finish_reason`` or ``[DONE]``) already has the answer. The relay then
    delivers nothing more, reads the remaining usage/[DONE] frames for the
    record and finishes as COMPLETED. Only a client that leaves before that is
    a CLIENT_CLOSED. ``mark_generation_done`` (the scope's) keeps the watcher
    from cancelling the upstream once the model has finished, so the tail can
    actually be read; the scope bounds that grace period.
    """
    session = _RelaySession(callbacks, scope_disconnected, mark_generation_done)

    def deliver(chunk: bytes) -> Iterator[bytes]:
        """Account one chunk and yield what the tap lets through (nothing
        while draining)."""
        session.feed(chunk)
        response_id = session.response_id_to_announce()
        if response_id is not None:
            callbacks.on_response_id(response_id)
        forwarded = tap.on_chunk(chunk) if tap is not None else chunk
        if forwarded is not None and not session.draining:
            session.note_forwarded(forwarded)
            yield forwarded

    try:
        deadline = request_start + total_timeout
        for chunk in upstream.iter_content(chunk_size=8192):
            if session.stop_draining():
                break
            if session.timed_out(deadline):
                callbacks.on_total_timeout()
                yield timeout_sse_event()
                callbacks.finish_total_timeout()
                return session.result(RelayOutcome.TOTAL_TIMEOUT)
            closed = session.client_gone(client_disconnected, deadline)
            if closed is not None:
                return closed
            if chunk:
                yield from deliver(chunk)
                if tap is not None and tap.aborted:
                    return session.result(RelayOutcome.TAPPED)
        return session.complete()
    # ReadTimeout, then any other RequestException, then anything else: the
    # same three cases the former sibling handlers told apart, decided in
    # _RelaySession.failure. Scenario-2 guard included.
    except Exception as exc:  # noqa: BLE001
        return (yield from session.failure(exc))
    finally:
        # Release before closing the upstream: a close() that raises on a
        # broken connection must not skip the release, and finish_* has
        # already run so cleanup_stale cannot reclaim the row.
        callbacks.on_release()
        close_quietly(upstream)
        callbacks.on_stream_done()
