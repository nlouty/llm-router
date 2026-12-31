"""Response assembly shared by every forwarding path (design doc §3.11 ``shared/finish.py``).

Pure helpers that turn an upstream response or an error into the Django
response handed to the client, plus the response ``close()`` hook used to run
the chooser's ``on_response`` after the client has received everything.
"""
from __future__ import annotations

import json

from django.http import HttpResponse, JsonResponse

from router.utils.headers import filter_response_headers


def close_quietly(upstream) -> None:
    """Close an upstream response; a close() that raises on a broken connection
    must not mask the outcome that led here."""
    try:
        upstream.close()
    except Exception:  # noqa: BLE001
        pass


def error_payload(message: str, error_type: str, code: str | None = None) -> dict:
    return {"error": {"message": message, "type": error_type, "code": code}}


def error_response(status: int, message: str, error_type: str, code: str | None = None) -> JsonResponse:
    return JsonResponse(error_payload(message, error_type, code), status=status)


def timeout_sse_event() -> bytes:
    payload = error_payload("request timeout, please try again later", "gateway_timeout_error")
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode("utf-8")


def sse_error_frame(message: str, error_type: str = "server_error", code: str | None = None) -> bytes:
    """A terminal ``data: {error}`` frame followed by ``[DONE]`` — the one
    spelling of the SSE error frame that used to be typed nine times."""
    payload = error_payload(message, error_type, code)
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode("utf-8")


def response_content_bytes(response) -> bytes:
    content = getattr(response, "content", b"")
    if isinstance(content, str):
        return content.encode("utf-8", errors="replace")
    if isinstance(content, (bytes, bytearray)):
        return bytes(content)
    text = getattr(response, "text", "")
    if isinstance(text, str):
        return text.encode("utf-8", errors="replace")
    return b""


def response_reason(response) -> str:
    reason = getattr(response, "reason", "")
    if isinstance(reason, str):
        return reason
    text = getattr(response, "text", "")
    return text if isinstance(text, str) else ""


def response_from_upstream(upstream, content: bytes, status_code: int) -> HttpResponse:
    return response_from_headers(upstream, content, status_code, getattr(upstream, "headers", {}))


def response_from_headers(upstream, content: bytes, status_code: int, headers) -> HttpResponse:
    """Pass an upstream response through to the client with hop-by-hop /
    length / encoding headers stripped."""
    response = HttpResponse(content, status=status_code)
    for key, value in filter_response_headers(dict(headers or {})).items():
        response[key] = value
    return response


def attach_response_close_hook(response, callback):
    """Run *callback* once the WSGI server has finished sending *response*.

    Django's WSGIHandler hands the response back to the WSGI server;
    gunicorn (sync and gthread workers) writes every chunk to the client
    socket and then calls ``respiter.close()`` in a finally, so the
    callback runs strictly after the response has been delivered — the
    request thread pays the (Redis) write cost only after the user already
    received the response, with no extra threads or queues involved.
    """
    original_close = response.close

    def close_with_callback():
        try:
            original_close()
        finally:
            callback()

    response.close = close_with_callback
    return response
