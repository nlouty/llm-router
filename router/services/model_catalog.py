"""Backwards-compatible re-export: lives in ``router/admission/catalog.py`` (Phase D removes this shim)."""
from router.admission.catalog import (  # noqa: F401
    ModelCatalogService,
)

__all__ = ["ModelCatalogService"]
