"""Backwards-compatible re-export: the cancellable upstream client lives in
``router/forwarding/transport/cancellable.py`` (design doc §3.11)."""
from router.forwarding.transport.cancellable import (  # noqa: F401
    CancellableHTTPAdapter,
    CancellableHTTPConnection,
    CancellableHTTPConnectionPool,
    CancellableHTTPSConnection,
    CancellableHTTPSConnectionPool,
    CancellablePoolManager,
    CancellableUpstreamRequest,
    UpstreamCancellationController,
    _shutdown_socket,
)

__all__ = [
    "CancellableHTTPAdapter",
    "CancellableHTTPConnection",
    "CancellableHTTPConnectionPool",
    "CancellableHTTPSConnection",
    "CancellableHTTPSConnectionPool",
    "CancellablePoolManager",
    "CancellableUpstreamRequest",
    "UpstreamCancellationController",
]
