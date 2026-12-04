"""``Exchange`` — one round trip to one upstream (design doc §3.11 / D14).

The single primitive every path composes: pd-mix makes one exchange, PD makes
two (prefill, decode), external makes one. It builds the URL, calls the
``send`` seam with the leg's explicit timeout, and classifies transport
errors into ``Outcome`` values. It never writes a record — bookkeeping is the
attempt's job, decisions are Dispatch's.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Mapping

import requests

from router.forwarding.contracts import Outcome
from router.forwarding.transport.http import Send, build_url, is_connection_failure


@dataclass
class EagerResult:
    """One eager (non-streaming) exchange: facts only."""

    outcome: Outcome
    status_code: int | None = None
    reason: str = ""
    content: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)
    exc: BaseException | None = None
    upstream: Any = None

    @property
    def ok(self) -> bool:
        return self.outcome is Outcome.SUCCEEDED

    @property
    def failed(self) -> bool:
        return self.outcome is not Outcome.SUCCEEDED

    def json(self) -> dict | None:
        """The response body as a JSON object, or None (never raises)."""
        try:
            data = self.upstream.json() if self.upstream is not None else None
        except Exception:  # noqa: BLE001
            data = None
        return data if isinstance(data, dict) else None


@dataclass
class OpenedStream:
    """A streaming exchange whose status line arrived with < 400."""

    status_code: int
    reason: str
    headers: Mapping[str, str]
    upstream: Any
    request_start: float


def _drain(upstream) -> bytes:
    try:
        content = upstream.content
    except Exception:  # noqa: BLE001
        return b""
    if isinstance(content, str):
        return content.encode("utf-8", errors="replace")
    return bytes(content) if content is not None else b""


def _headers(upstream) -> dict[str, str]:
    try:
        return dict(upstream.headers)
    except Exception:  # noqa: BLE001
        return {}


class Exchange:
    def __init__(self, *, django_request: Any, path: str, headers: dict[str, str], target: Any, send: Send, client: Any):
        self.django_request = django_request
        self.path = path
        self.headers = headers
        self.target = target
        self.send = send
        self.client = client

    # ------------------------------------------------------------------

    def url(self, query: str | None = None) -> str:
        if query is None:
            query = (getattr(self.django_request, "META", {}) or {}).get("QUERY_STRING", "")
        return build_url(self.target.base_url, self.path, query)

    def eager(self, body: bytes, *, timeout, query: str | None = None) -> EagerResult:
        """POST (or the request's method) and read the whole response."""
        try:
            upstream = self.send(
                self.django_request, self.target.server, self.url(query), self.headers, body, False, self.client, timeout
            )
        except requests.exceptions.ReadTimeout as exc:
            return EagerResult(Outcome.READ_TIMEOUT, exc=exc)
        except requests.RequestException as exc:
            kind = Outcome.CONNECT_FAILED if is_connection_failure(exc) else Outcome.UPSTREAM_ABORTED
            return EagerResult(kind, exc=exc)
        status_code = int(getattr(upstream, "status_code", 0) or 0)
        reason = getattr(upstream, "reason", "") or ""
        if status_code >= 400:
            return EagerResult(Outcome.UPSTREAM_REJECTED, status_code, reason, _drain(upstream), _headers(upstream), upstream=upstream)
        return EagerResult(Outcome.SUCCEEDED, status_code, reason, _drain(upstream), _headers(upstream), upstream=upstream)

    def open_stream(self, body: bytes, *, timeout, query: str | None = None) -> OpenedStream | EagerResult:
        """Open a streaming response and stop at the status line. >= 400 is
        drained and returned as an eager rejection (so Proxy treats it like a
        non-stream failure — retry / pass-through — instead of emitting an
        SSE error frame); < 400 returns an ``OpenedStream`` for the relay."""
        try:
            upstream = self.send(
                self.django_request, self.target.server, self.url(query), self.headers, body, True, self.client, timeout
            )
        except requests.exceptions.ReadTimeout as exc:
            return EagerResult(Outcome.READ_TIMEOUT, exc=exc)
        except requests.RequestException as exc:
            kind = Outcome.CONNECT_FAILED if is_connection_failure(exc) else Outcome.UPSTREAM_ABORTED
            return EagerResult(kind, exc=exc)
        status_code = int(getattr(upstream, "status_code", 0) or 0)
        reason = getattr(upstream, "reason", "") or ""
        if status_code >= 400:
            content = _drain(upstream)
            try:
                upstream.close()
            except Exception:  # noqa: BLE001
                pass
            return EagerResult(Outcome.UPSTREAM_REJECTED, status_code, reason, content, _headers(upstream))
        return OpenedStream(status_code, reason, _headers(upstream), upstream, request_start=time.monotonic())
