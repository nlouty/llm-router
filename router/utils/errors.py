"""Backwards-compatible re-export: error payloads and SSE error frames live
in ``router/forwarding/transport/finish.py`` (design doc §3.11)."""
from router.forwarding.transport.finish import (  # noqa: F401
    error_payload,
    error_response,
    sse_error_frame,
    timeout_sse_event,
)

__all__ = ["error_payload", "error_response", "sse_error_frame", "timeout_sse_event"]
