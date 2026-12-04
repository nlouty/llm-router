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
from enum import Enum
from dataclasses import dataclass, field
from typing import Callable, Iterator, Protocol

import requests

from router.config import APP_CONFIG
from router.forwarding.transport.finish import sse_error_frame, timeout_sse_event
from router.forwarding.transport.cancellable import CancellableUpstreamRequest

logger = logging.getLogger(__name__)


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
    """

    def __init__(self, tracker: ClientDisconnectTracker | None = None, check_interval: float = 0.5):
        self.disconnect_event = threading.Event()
        self.stop_event = threading.Event()
        self.upstream_client = CancellableUpstreamRequest()
        self.watcher: DisconnectWatcher | None = None
        self.handed_off = False
        if tracker is not None:
            self.watcher = DisconnectWatcher(
                tracker,
                self.disconnect_event,
                self.stop_event,
                self.upstream_client.cancel,
                check_interval,
            )
            self.watcher.start()

    @property
    def client_disconnected(self) -> bool:
        return self.disconnect_event.is_set()

    @property
    def disconnected(self) -> bool:
        return self.disconnect_event.is_set()

    def hand_off(self) -> None:
        """Transfer ownership (and the duty to close) to the streaming generator."""
        self.handed_off = True

    def close(self) -> None:
        self.stop_event.set()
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
    chunks: list[bytes] = field(default_factory=list)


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
    told about the first chunk and computes the latency from ``send_time``."""

    def on_first_chunk(self) -> None: ...
    def on_success(self, chunks: list[bytes]) -> None: ...
    def on_total_timeout(self) -> None: ...
    def finish_total_timeout(self) -> None: ...
    def on_client_closed(self) -> None: ...
    def on_read_timeout(self) -> None: ...
    def finish_read_timeout(self) -> None: ...
    def on_request_exception(self) -> None: ...
    def finish_request_exception(self) -> None: ...
    def on_unhandled(self, exc: BaseException) -> None: ...
    def on_release(self) -> None: ...        # workload / decoder release — before upstream.close()
    def on_stream_done(self) -> None: ...    # VIP scale-down, scope close, log flush


def relay_sse(
    upstream,
    *,
    request_start: float,
    total_timeout: float,
    client_disconnected: Callable[[], bool],
    scope_disconnected: Callable[[], bool],
    callbacks: StreamCallbacks,
    tap: ChunkTap | None = None,
) -> Iterator[bytes]:
    """Yield upstream SSE chunks to the client with the shared lifecycle.

    The caller ``yield from``s this generator inside its own
    ``StreamingHttpResponse`` iterator; the generator returns a
    ``RelayResult`` (the value of the ``yield from`` expression).
    """
    chunks: list[bytes] = []
    try:
        deadline = request_start + total_timeout
        for chunk in upstream.iter_content(chunk_size=8192):
            if time.monotonic() > deadline:
                callbacks.on_total_timeout()
                yield timeout_sse_event()
                callbacks.finish_total_timeout()
                return RelayResult(RelayOutcome.TOTAL_TIMEOUT, chunks)
            if client_disconnected():
                callbacks.on_client_closed()
                return RelayResult(RelayOutcome.CLIENT_CLOSED, chunks)
            if chunk:
                if not chunks:
                    callbacks.on_first_chunk()
                chunks.append(chunk)
                forwarded = tap.on_chunk(chunk) if tap is not None else chunk
                if forwarded is not None:
                    yield forwarded
                if tap is not None and tap.aborted:
                    return RelayResult(RelayOutcome.TAPPED, chunks)
        callbacks.on_success(chunks)
        return RelayResult(RelayOutcome.COMPLETED, chunks)
    except requests.exceptions.ReadTimeout:
        if scope_disconnected():
            # The watcher aborted the upstream after the client cancelled —
            # not an upstream failure (issue #323).
            callbacks.on_client_closed()
            return RelayResult(RelayOutcome.CLIENT_CLOSED, chunks)
        callbacks.on_read_timeout()
        yield timeout_sse_event()
        callbacks.finish_read_timeout()
        return RelayResult(RelayOutcome.READ_TIMEOUT, chunks)
    except requests.RequestException:
        if scope_disconnected():
            callbacks.on_client_closed()
            return RelayResult(RelayOutcome.CLIENT_CLOSED, chunks)
        callbacks.on_request_exception()
        yield sse_error_frame("502 Bad Gateway", "server_error")
        callbacks.finish_request_exception()
        return RelayResult(RelayOutcome.REQUEST_EXCEPTION, chunks)
    except Exception as exc:  # noqa: BLE001 - Scenario-2 guard
        callbacks.on_unhandled(exc)
        try:
            yield sse_error_frame("502 Bad Gateway", "server_error")
        except Exception:  # noqa: BLE001
            pass
        return RelayResult(RelayOutcome.UNHANDLED, chunks)
    finally:
        # Release before closing the upstream: a close() that raises on a
        # broken connection must not skip the release, and finish_* has
        # already run so cleanup_stale cannot reclaim the row.
        callbacks.on_release()
        try:
            upstream.close()
        except Exception:  # noqa: BLE001
            pass
        callbacks.on_stream_done()
