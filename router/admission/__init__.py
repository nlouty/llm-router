"""Admission — everything that decides whether a request may enter the
forwarding pipeline, and the identity that decision is based on.

    admit(request, path) -> HttpResponse | AdmittedRequest      # the whole stage (gate.py)
    AdmissionService / AdmissionResult                          # the checks (checks.py)
    IdentityService / RequestIdentity                          # identity resolution
    RequestParser / ParsedRequest                              # mutating admission (defaults)
    CMDBService                                                # identity provisioning source
    ExternalRouteService · ModelCatalogService · OpencodeVersionService

Layering: may import repositories / observability / utils / config / models and
``forwarding.contracts`` + ``forwarding.ledger`` (record creation); never the
forwarding kernel (dispatch / proxy / attempt / paths) or ``api``.
"""
from router.admission.checks import AdmissionResult, AdmissionService  # noqa: F401
from router.admission.gate import (  # noqa: F401
    ALLOWED_V1_PATHS,
    AdmissionGate,
    client_ip,
    configured_normal_port,
    configured_vip_port,
    is_vip_channel,
    models_capability_response,
    parse_bind_port,
    request_port,
    vip_port_closed_message,
)


def admit(request, path: str, *, body: bytes | None = None):
    """Run the admission stage: an ``HttpResponse`` for every denial, an
    ``AdmittedRequest`` for ``Dispatch``."""
    return AdmissionGate().admit(request, path, body=body)


__all__ = [
    "ALLOWED_V1_PATHS",
    "AdmissionGate",
    "AdmissionResult",
    "AdmissionService",
    "admit",
    "client_ip",
    "configured_normal_port",
    "configured_vip_port",
    "is_vip_channel",
    "models_capability_response",
    "parse_bind_port",
    "request_port",
    "vip_port_closed_message",
]
