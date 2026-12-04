"""Backwards-compatible re-export: lives in ``router/admission/parser.py`` (Phase D removes this shim)."""
from router.admission.parser import (  # noqa: F401
    ParsedRequest,
    RequestParser,
)

__all__ = ["ParsedRequest", "RequestParser"]
