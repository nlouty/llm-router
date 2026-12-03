"""Response finishing for the forwarding paths.

The pure helpers (response assembly, usage extraction, fake-success rule,
chat-path detection) live in ``router/forwarding/{contracts,domain,transport}`` (design doc
§3.11) and are re-exported here so existing callers and tests keep working.
The ``finish_*`` family below remains the single place that writes a request
record's terminal state; it is what ``RequestLedger`` wraps.
"""
from __future__ import annotations

import json

from router.forwarding.domain.body import is_chat_completions  # noqa: F401
from router.forwarding.transport.finish import (  # noqa: F401
    response_content_bytes,
    response_from_upstream,
    response_reason,
)
from router.forwarding.domain.usage import (  # noqa: F401
    find_json_usage,
    find_sse_usage,
    is_fake_success,
    parse_json_usage,
    parse_sse_usage,
    usage_counts as _usage_counts,
)
from router.repositories.models import ModelRepository
from router.repositories.requests import RequestRepository
from router.utils.headers import filter_response_headers  # noqa: F401


def router_result(context) -> str | None:
    return getattr(context, "router_result", None)


def find_stream_usage(chunks: list[bytes]) -> dict | None:
    return find_sse_usage(chunks)


def parse_stream_usage(chunks: list[bytes]) -> tuple[int, int, int]:
    return parse_sse_usage(chunks)


NON_UTF8_FAIL_REASON = "request body contains non-utf-8 bytes"


def request_non_utf8_fail_reason(body: bytes) -> str | None:
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        return NON_UTF8_FAIL_REASON
    return None


def extract_fail_reason(content: bytes, http_reason: str) -> str:
    """Extract the most specific failure reason from an upstream error body.

    Returns the server-provided detail when available (a JSON ``error.message``,
    a top-level ``message``/``detail``, or the raw body text). When the server
    responded with no body at all, returns ``"no detailed reason from server"``
    — this signals a real HTTP response was received (vs. a timeout/connection
    failure that never got one) but the server gave nothing to diagnose.
    """
    text = ""
    if content:
        try:
            text = content.decode("utf-8", "replace")
        except Exception:
            text = repr(content)
    if not text.strip():
        return "no detailed reason from server"
    try:
        data = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return text.strip()[:200]
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            msg = (error.get("message") or "").strip()
            err_type = (error.get("type") or "").strip()
            if msg:
                return f"{err_type}: {msg}" if err_type else msg
        elif isinstance(error, str) and error.strip():
            return error.strip()
        msg = data.get("message") or data.get("detail")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    return text.strip()[:200]


def ensure_model_after_success(model_name: str | None, status_code: int) -> int | None:
    if model_name and 200 <= status_code < 300:
        model, _ = ModelRepository.get_or_create(model_name)
        return model.id
    return None


def finish_no_candidates(record, reason: str, context, model) -> None:
    RequestRepository.finish(
        record,
        502,
        reason,
        model_id=model.id if model else None,
        attempt_count=0,
        router_result=router_result(context),
    )


def finish_upstream_error(
    record,
    status_code: int,
    fail_reason: str,
    target_pod_ip: str | None,
    model,
    attempts: int,
    context,
) -> None:
    RequestRepository.finish(
        record,
        status_code,
        fail_reason,
        0,
        0,
        target_pod_ip,
        model.id if model else None,
        attempt_count=attempts,
        router_result=router_result(context),
    )


def finish_normal_success(
    record,
    content: bytes,
    model,
    context,
    status_code: int,
    reason: str,
    target_pod_ip: str | None,
    attempts: int,
    ttft: int | None = None,
) -> None:
    input_tokens, output_tokens, cached_tokens = parse_json_usage(content)
    RequestRepository.finish(
        record,
        status_code,
        reason,
        input_tokens,
        output_tokens,
        target_pod_ip,
        model.id if model else None,
        attempt_count=attempts,
        final_prefix_cache=cached_tokens,
        router_result=router_result(context),
        ttft=ttft,
        success_note=request_non_utf8_fail_reason(getattr(context, "body", b"")),
    )


def finish_retry_failure(
    record,
    status: int,
    message: str,
    target_pod_ip: str | None,
    attempts: int,
    context,
) -> None:
    RequestRepository.finish(
        record,
        status,
        message,
        target_pod_ip=target_pod_ip,
        attempt_count=attempts,
        router_result=router_result(context),
    )


def finish_stream_success(
    record,
    status_code: int,
    reason: str,
    chunks: list[bytes],
    target_pod_ip: str | None,
    model_name: str | None,
    attempts: int,
    context,
    ttft: int | None = None,
) -> None:
    input_tokens, output_tokens, cached_tokens = parse_stream_usage(chunks)
    final_model_id = ensure_model_after_success(model_name, status_code)
    RequestRepository.finish(
        record,
        status_code,
        reason,
        input_tokens,
        output_tokens,
        target_pod_ip,
        final_model_id,
        attempt_count=attempts,
        final_prefix_cache=cached_tokens,
        router_result=router_result(context),
        ttft=ttft,
        success_note=request_non_utf8_fail_reason(getattr(context, "body", b"")),
    )


def finish_stream_total_timeout(record, target_pod_ip: str | None, attempts: int) -> None:
    RequestRepository.finish(
        record,
        504,
        "request timeout, please try again later",
        target_pod_ip=target_pod_ip,
        attempt_count=attempts,
    )


def finish_stream_client_disconnected(record, target_pod_ip: str | None, attempts: int) -> None:
    RequestRepository.finish(
        record,
        499,
        "Client Closed Request",
        target_pod_ip=target_pod_ip,
        task_status="agent_disconnected",
        attempt_count=attempts,
    )


def finish_stream_read_timeout(record, target_pod_ip: str | None, attempts: int, model, context) -> None:
    RequestRepository.finish(
        record,
        504,
        "request timeout, please try again later",
        target_pod_ip=target_pod_ip,
        attempt_count=attempts,
        model_id=model.id if model else None,
        router_result=router_result(context),
    )


def finish_stream_request_exception(
    record,
    message: str,
    target_pod_ip: str | None,
    attempts: int,
    model,
    context,
) -> None:
    RequestRepository.finish(
        record,
        502,
        message,
        target_pod_ip=target_pod_ip,
        attempt_count=attempts,
        model_id=model.id if model else None,
        router_result=router_result(context),
    )


def finish_client_closed(record) -> None:
    RequestRepository.finish(
        record,
        499,
        "Client Closed Request",
        task_status="agent_disconnected",
    )
