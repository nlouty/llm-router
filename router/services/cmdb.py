"""Backwards-compatible re-export: lives in ``router/admission/cmdb.py`` (Phase D removes this shim)."""
from router.admission.cmdb import (  # noqa: F401
    CMDBService,
)

__all__ = ["CMDBService"]
