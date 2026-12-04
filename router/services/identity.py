"""Backwards-compatible re-export: lives in ``router/admission/identity.py`` (Phase D removes this shim)."""
from router.admission.identity import (  # noqa: F401
    IdentityService,
    RequestIdentity,
    _extract_bearer,
)

__all__ = ["IdentityService", "RequestIdentity", "_extract_bearer"]
