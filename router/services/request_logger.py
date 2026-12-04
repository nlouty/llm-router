"""Backwards-compatible re-export: per-request log files live in
``router/observability/request_log.py``. Tests that monkeypatch module
globals (``_LOG_PATH_CACHE``, ``_current_log_time``, ``BASE_DIR``) must import
the implementation module, not this shim."""
from router.observability.request_log import (  # noqa: F401
    append_request_log,
    append_verbose_request_log,
    clear_request_log_buffers,
    flush_request_log,
    verbose_request_logging_enabled,
)

__all__ = [
    "append_request_log", "append_verbose_request_log", "clear_request_log_buffers",
    "flush_request_log", "verbose_request_logging_enabled",
]
