"""Backwards-compatible re-export: the request-id context lives in
``router/observability/context.py``."""
from router.observability.context import (  # noqa: F401
    clear_llm_choosing_deadline,
    clear_request_id,
    get_llm_choosing_deadline,
    get_request_id,
    set_llm_choosing_deadline,
    set_request_id,
)

__all__ = [
    "clear_llm_choosing_deadline", "clear_request_id", "get_llm_choosing_deadline",
    "get_request_id", "set_llm_choosing_deadline", "set_request_id",
]
