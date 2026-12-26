import socket
import threading
import time

from router.forwarding.transport import relay as disconnect_module
from router.forwarding.transport.relay import ClientDisconnectTracker, DisconnectWatcher


class FakeTracker:
    def __init__(self):
        self.calls = 0

    def client_disconnected(self):
        self.calls += 1
        return self.calls >= 2


def test_disconnect_watcher_sets_event_and_calls_callback_once():
    tracker = FakeTracker()
    disconnect_event = threading.Event()
    stop_event = threading.Event()
    calls = []

    watcher = DisconnectWatcher(tracker, disconnect_event, stop_event, lambda: calls.append(None), interval=0.01)
    watcher.start()
    watcher.join(timeout=1)

    assert disconnect_event.is_set()
    assert calls == [None]


def test_disconnect_watcher_stop_event_exits_without_disconnect():
    tracker = FakeTracker()
    disconnect_event = threading.Event()
    stop_event = threading.Event()
    calls = []

    watcher = DisconnectWatcher(tracker, disconnect_event, stop_event, calls.append, interval=0.05)
    watcher.start()
    stop_event.set()
    watcher.join(timeout=1)

    assert not disconnect_event.is_set()
    assert calls == []


def test_client_disconnect_tracker_without_socket_returns_false():
    tracker = ClientDisconnectTracker(None)
    assert tracker.client_disconnected() is False


def test_client_disconnect_tracker_detects_closed_peer():
    client, peer = socket.socketpair()
    tracker = ClientDisconnectTracker(client)
    try:
        assert tracker.client_disconnected() is False
        peer.close()
        assert tracker.client_disconnected() is True
    finally:
        client.close()
        peer.close()


def test_client_disconnect_tracker_disables_itself_when_readiness_check_fails(monkeypatch):
    def out_of_range(sock):
        raise ValueError("filedescriptor out of range in select()")

    monkeypatch.setattr(disconnect_module, "_socket_readable", out_of_range)

    client, peer = socket.socketpair()
    try:
        tracker = ClientDisconnectTracker(client)
        assert tracker.client_disconnected() is False
        assert tracker.client_disconnected() is False
        assert tracker.sock is None
    finally:
        client.close()
        peer.close()


def test_disconnect_watcher_survives_readiness_failure(monkeypatch):
    def out_of_range(sock):
        raise ValueError("filedescriptor out of range in select()")

    monkeypatch.setattr(disconnect_module, "_socket_readable", out_of_range)

    client, peer = socket.socketpair()
    tracker = ClientDisconnectTracker(client)
    client.close()
    peer.close()

    disconnect_event = threading.Event()
    stop_event = threading.Event()
    watcher = DisconnectWatcher(tracker, disconnect_event, stop_event, interval=0.01)
    watcher.start()

    deadline = time.monotonic() + 2
    while tracker.sock is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert tracker.sock is None

    stop_event.set()
    watcher.join(timeout=1)

    assert not watcher.is_alive()
    assert not disconnect_event.is_set()


def test_scope_after_generation_done_does_not_cancel_upstream_but_bounds_the_drain(monkeypatch):
    """Issue #390: once the model finished, a client that leaves must not abort
    the upstream (relay_sse is reading the usage/[DONE] tail) — but only for
    TAIL_DRAIN_SECONDS, after which the upstream is cancelled anyway so a hung
    one cannot hold the attempt."""
    from unittest import mock

    from router.forwarding.transport import relay

    monkeypatch.setattr(relay, "TAIL_DRAIN_SECONDS", 0.05)
    client, peer = socket.socketpair()
    scope = relay.DisconnectScope(ClientDisconnectTracker(client), 0.01)
    scope.upstream_client.cancel = mock.Mock()
    try:
        scope.mark_generation_done()
        peer.close()                                   # the agent got its answer and left
        assert scope.disconnect_event.wait(timeout=1)
        scope.watcher.join(timeout=1)
        assert scope.upstream_client.cancel.call_count == 0   # grace period: not cancelled at once
        deadline = time.monotonic() + 2
        while scope.upstream_client.cancel.call_count == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert scope.upstream_client.cancel.call_count == 1   # ... and bounded
        scope.close()
    finally:
        scope.close()
        client.close()
        peer.close()


def test_scope_before_generation_done_still_cancels_upstream_at_once():
    from unittest import mock

    from router.forwarding.transport import relay

    client, peer = socket.socketpair()
    scope = relay.DisconnectScope(ClientDisconnectTracker(client), 0.01)
    scope.upstream_client.cancel = mock.Mock()
    try:
        peer.close()                                   # mid-generation: a real cancel
        assert scope.disconnect_event.wait(timeout=1)
        scope.watcher.join(timeout=1)
        assert scope.upstream_client.cancel.call_count == 1
        assert scope._drain_timer is None
    finally:
        scope.close()
        client.close()
        peer.close()
