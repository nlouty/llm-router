import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler
from unittest import mock

import requests

from router.forwarding.transport.cancellable import CancellableUpstreamRequest


class SlowHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.request_seen.set()
        try:
            time.sleep(5)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.server.connection_closed.set()

    def log_message(self, format, *args):
        pass


class ChunkedSSEHandler(BaseHTTPRequestHandler):
    """A chunked SSE body that trickles for ~10s; the test cancels mid-stream."""

    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            for i in range(400):
                payload = f"data: {i}\n\n".encode()
                self.wfile.write(f"{len(payload):x}\r\n".encode() + payload + b"\r\n")
                self.wfile.flush()
                time.sleep(0.025)
            self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def log_message(self, format, *args):
        pass


class ThreadedHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def test_cancellable_upstream_cancel_interrupts_blocked_request():
    server = ThreadedHTTPServer(("127.0.0.1", 0), SlowHandler)
    server.request_seen = threading.Event()
    server.connection_closed = threading.Event()
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    client = CancellableUpstreamRequest()
    result = {}

    def make_request():
        try:
            client.request("GET", f"http://127.0.0.1:{server.server_address[1]}/", timeout=(1, 10)).content
        except requests.RequestException as exc:
            result["exception"] = exc

    request_thread = threading.Thread(target=make_request)
    request_thread.start()
    assert server.request_seen.wait(timeout=1)

    client.cancel()
    request_thread.join(timeout=2)

    server.shutdown()
    server.server_close()

    assert not request_thread.is_alive()
    assert isinstance(result.get("exception"), requests.RequestException)


def test_cancel_before_connect_surfaces_as_request_exception():
    """Regression: cancelling before the upstream connection exists used to
    leave http.client with sock=None at sendall() time, surfacing as a raw
    AttributeError ('NoneType' object has no attribute 'sendall') instead of
    a requests exception the router's retry/499 paths can handle."""
    server = ThreadedHTTPServer(("127.0.0.1", 0), SlowHandler)
    server.request_seen = threading.Event()
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        client = CancellableUpstreamRequest()
        client.cancel()
        try:
            client.request("GET", f"http://127.0.0.1:{server.server_address[1]}/", timeout=(1, 1))
        except requests.RequestException:
            pass
        else:
            raise AssertionError("cancel() before connect should abort the request with a RequestException")
    finally:
        server.shutdown()
        server.server_close()


def test_cancel_during_stream_read_surfaces_as_request_exception():
    """Issue #391: cancel() runs on the watcher thread while the relay thread
    is inside iter_content(). It must only interrupt the I/O — closing the
    response/session there used to null http.client's ``fp`` and surface as a
    bare AttributeError (booked as an unhandled 502) instead of a
    RequestException the relay classifies as CLIENT_CLOSED (499)."""
    server = ThreadedHTTPServer(("127.0.0.1", 0), ChunkedSSEHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    client = CancellableUpstreamRequest()
    result = {}
    first_chunk = threading.Event()

    def read_stream():
        try:
            response = client.request("GET", f"http://127.0.0.1:{server.server_address[1]}/", timeout=(1, 10))
            for _ in response.iter_content(chunk_size=8192):
                first_chunk.set()
                # relay_sse() yields each chunk to gunicorn before asking for
                # the next one: the reader is NOT inside readline() meanwhile.
                time.sleep(0.02)
            result["exception"] = None
        except BaseException as exc:  # noqa: BLE001 - the bug surfaced as a non-requests exception
            result["exception"] = exc

    reader = threading.Thread(target=read_stream)
    reader.start()
    try:
        assert first_chunk.wait(timeout=3)
        time.sleep(0.005)  # cancel while the reader is between two reads
        client.cancel()
        reader.join(timeout=5)
        assert not reader.is_alive()
        assert isinstance(result.get("exception"), requests.RequestException)
    finally:
        client.close()
        server.shutdown()
        server.server_close()


def test_cancel_only_interrupts_io_and_close_releases_the_response():
    """cancel() (watcher thread) must not touch the response/session the relay
    thread may still be reading; close() (owner thread) releases both."""
    client = CancellableUpstreamRequest()
    response, session = mock.Mock(), mock.Mock()
    client._response = response
    client._session = session

    client.cancel()
    assert client._controller.cancelled is True
    response.close.assert_not_called()
    session.close.assert_not_called()

    client.close()
    response.close.assert_called_once_with()
    session.close.assert_called_once_with()
    assert client._response is None
