"""Backwards-compatible re-export: lives in ``router/admission/checks.py`` (Phase D removes this shim)."""
from router.admission.checks import (  # noqa: F401
    AdmissionResult,
    AdmissionService,
)

__all__ = ["AdmissionResult", "AdmissionService"]
