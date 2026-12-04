"""Backwards-compatible re-export: lives in ``router/admission/external_routes.py`` (Phase D removes this shim)."""
from router.admission.external_routes import (  # noqa: F401
    ExternalRouteService,
)

__all__ = ["ExternalRouteService"]
