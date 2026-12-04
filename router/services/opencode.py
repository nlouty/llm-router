"""Backwards-compatible re-export: lives in ``router/admission/opencode.py`` (Phase D removes this shim)."""
from router.admission.opencode import (  # noqa: F401
    OpencodeVersionService,
    OPENCODE_UA_RE,
)

__all__ = ["OpencodeVersionService", "OPENCODE_UA_RE"]
