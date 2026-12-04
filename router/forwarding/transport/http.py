"""Upstream HTTP plumbing shared by every forwarding path (design doc §3.11 ``shared/http.py``).

One place for URL building, connection-failure classification, deadline
clamping and the actual send. ``ProxyService._build_url`` / ``_handle_normal``
/ ``_handle_stream`` / ``_is_connection_failure`` / ``_deadline_timeout`` and
the copies in the former ``external_proxy.py`` / ``proxy_pd_forward.py`` all collapse into this module.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

import requests

from router.config import APP_CONFIG
from router.forwarding.domain.outcomes import is_connection_failure  # noqa: F401  (defined in the domain layer)
from router.utils.headers import build_upstream_headers


def build_url(base_url: str, path: str, query_string: str) -> str:
    url = base_url.rstrip("/") + "/" + path
    if query_string:
        separator = "&" if "?" in url else "?"
        url = f"{url}{separator}{query_string}"
    return url


def deadline_timeout(base: tuple[float | None, float | None], deadline: float | None) -> tuple[float | None, float | None]:
    """Clamp (connect, read) socket timeouts to the remaining budget before
    ``deadline`` (a ``time.monotonic()`` timestamp). ``None`` keeps ``base``.

    When the read timeout fires, urllib3 drops the connection instead of
    returning it to the pool, so the upstream is disconnected at the deadline
    rather than after the normal read timeout."""
    if deadline is None:
        return base
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        remaining = 0.001
    connect = base[0]
    if connect is not None:
        connect = min(connect, remaining)
    return (connect, remaining)


@dataclass(frozen=True)
class Timeouts:
    """Socket timeout plan, read once from ``proxy.*`` / ``pd.*`` config."""

    normal_connect: float
    normal_read: float
    stream_connect: float
    stream_read: float
    stream_total: float
    prefill_connect: float

    @classmethod
    def from_config(cls) -> "Timeouts":
        proxy_config = APP_CONFIG.get("proxy", {})
        pd_config = APP_CONFIG.get("pd", {})
        return cls(
            normal_connect=float(proxy_config.get("normal_connect_timeout_seconds", 5)),
            normal_read=float(proxy_config.get("normal_read_timeout_seconds", 3660)),
            stream_connect=float(proxy_config.get("stream_connect_timeout_seconds", 30)),
            stream_read=float(proxy_config.get("stream_read_timeout_seconds", 3660)),
            stream_total=float(proxy_config.get("stream_total_timeout_seconds", 3660)),
            prefill_connect=float(pd_config.get("prefill_connect_timeout_seconds", 5)),
        )

    @classmethod
    def from_service(cls, service: Any) -> "Timeouts":
        """Derive from a ``ProxyService`` instance's attributes so callers and
        tests that override ``service.normal_timeout`` and friends keep
        controlling the per-leg timeouts."""
        proxy_config = APP_CONFIG.get("proxy", {})
        pd_config = APP_CONFIG.get("pd", {})
        normal = tuple(getattr(service, "normal_timeout", None) or (5, 3660))
        stream = tuple(getattr(service, "stream_timeout", None) or (30, 3660))
        return cls(
            normal_connect=float(normal[0] if normal[0] is not None else proxy_config.get("normal_connect_timeout_seconds", 5)),
            normal_read=float(normal[1] if normal[1] is not None else proxy_config.get("normal_read_timeout_seconds", 3660)),
            stream_connect=float(stream[0] if stream[0] is not None else proxy_config.get("stream_connect_timeout_seconds", 30)),
            stream_read=float(stream[1] if stream[1] is not None else proxy_config.get("stream_read_timeout_seconds", 3660)),
            stream_total=float(getattr(service, "stream_total_timeout", None) or proxy_config.get("stream_total_timeout_seconds", 3660)),
            prefill_connect=float(pd_config.get("prefill_connect_timeout_seconds", 5)),
        )

    @property
    def normal(self) -> tuple[float, float]:
        return (self.normal_connect, self.normal_read)

    @property
    def stream(self) -> tuple[float, float]:
        return (self.stream_connect, self.stream_read)

    @property
    def prefill(self) -> tuple[float, None]:
        # No prefill read timeout (issue #323): a fixed cap killed requests
        # that were merely queued long. Prefill waits as long as the
        # prefiller needs; the connect timeout still applies.
        return (self.prefill_connect, None)


# Type of the single send seam. ``timeout`` is always explicit so each leg
# (mixed / prefill / decode / external) keeps its own policy.
Send = Callable[..., Any]


def send(
    django_request,
    server: Any,
    upstream_url: str,
    headers: dict[str, str],
    body: bytes | None,
    is_stream: bool,
    upstream_client,
    timeout: tuple[float | None, float | None],
):
    """Build per-server headers and perform ONE upstream call through the
    cancellable client. GET/HEAD carry no body."""
    req_headers = build_upstream_headers(headers, server)
    method = getattr(django_request, "method", "POST") or "POST"
    data = body if (is_stream or method.upper() not in {"GET", "HEAD"}) else None
    return upstream_client.request(method, upstream_url, headers=req_headers, data=data, timeout=timeout)


class LegacySend:
    """Transitional adapter: routes the mixed path through
    ``ProxyService._perform_request`` (the method the existing tests
    monkeypatch) which computes its own timeout from ``is_stream``."""

    def __init__(self, legacy: Callable[..., Any]):
        self._legacy = legacy

    def __call__(self, django_request, server, upstream_url, headers, body, is_stream, upstream_client, timeout):
        return self._legacy(django_request, server, upstream_url, headers, body, is_stream, upstream_client)
