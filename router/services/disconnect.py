"""Backwards-compatible re-export: disconnect tracking lives in
``router/forwarding/transport/relay.py`` (design doc §3.11)."""
from router.forwarding.transport.relay import (  # noqa: F401
    ClientDisconnectTracker,
    DisconnectScope,
    DisconnectWatcher,
    open_disconnect_scope,
)

__all__ = ["ClientDisconnectTracker", "DisconnectScope", "DisconnectWatcher", "open_disconnect_scope"]
