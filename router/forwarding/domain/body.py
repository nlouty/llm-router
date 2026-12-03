"""OpenAI-compatible request-body codec (design doc §3.11 ``shared/body.py``).

Single home for every rule about the request body so the forwarding layers
stop re-implementing them:

* which generation-limit field vLLM honours (``max_completion_tokens`` wins
  over ``max_tokens``) — previously written five times;
* ``chat/completions`` path detection — previously six times;
* model rewrite (auto routing, external mapping), output-budget stepping,
  PD prefill/decode body construction and the recompute extension;
* log redaction (drop ``messages``, keep tools/options, issue #225).

All functions are pure; none performs I/O.
"""
from __future__ import annotations

import json
from typing import Any


def is_chat_completions(path: str | None) -> bool:
    return bool(path) and path.rstrip("/").lower() == "chat/completions"


def safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def load_json_object(body: bytes) -> dict | None:
    """The body as a JSON object, or None when it is not one."""
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def effective_token_key(data: dict) -> str:
    """The generation-limit field the upstream will honour (vLLM semantics:
    ``max_completion_tokens`` takes precedence over ``max_tokens``)."""
    return "max_completion_tokens" if safe_int(data.get("max_completion_tokens")) is not None else "max_tokens"


def effective_output_limit(body: bytes) -> int | None:
    """The generation limit the upstream will honour for this body."""
    data = load_json_object(body)
    if data is None:
        return None
    return safe_int(data.get(effective_token_key(data)))


def set_output_limit(body: bytes, value: int) -> bytes | None:
    """Body copy with the generation limit lowered to ``value`` in the field
    the upstream honours. None when the body is not a JSON object."""
    data = load_json_object(body)
    if data is None:
        return None
    data[effective_token_key(data)] = value
    return dumps(data)


def dumps(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def disable_thinking(body_data: dict) -> None:
    chat_template_kwargs = body_data.get("chat_template_kwargs")
    if not isinstance(chat_template_kwargs, dict):
        chat_template_kwargs = {}
    chat_template_kwargs["enable_thinking"] = False
    body_data["chat_template_kwargs"] = chat_template_kwargs


def rewrite_model(
    parsed_data: dict | None,
    body: bytes,
    model_name: str,
    disable_thinking_flag: bool = False,
) -> tuple[bytes, dict]:
    """Rewrite the body with ``model_name``, reusing already-parsed JSON.

    Returns ``(new_body, body_data)``; ``body_data`` is the parsed object
    matching ``new_body`` so callers keep their parsed copy in sync without
    re-parsing. Mutates ``parsed_data`` in place when provided.
    """
    if isinstance(parsed_data, dict):
        body_data = parsed_data
    else:
        body_data = json.loads(body.decode("utf-8"))
    body_data["model"] = model_name
    if disable_thinking_flag:
        disable_thinking(body_data)
    return dumps(body_data), body_data


# --------------------------------------------------------------------------
# PD disaggregation bodies (moved from services/proxy_pd_forward.py)
# --------------------------------------------------------------------------

def build_prefill_body(body: bytes) -> bytes:
    """Build the prefill-only request: max_tokens=1, non-stream, do_remote_decode."""
    data = load_json_object(body)
    if data is None:
        data = {}
    data["kv_transfer_params"] = {
        "do_remote_decode": True,
        "do_remote_prefill": False,
        "remote_engine_id": None,
        "remote_block_ids": None,
        "remote_host": None,
        "remote_port": None,
    }
    data["stream"] = False
    data["max_tokens"] = 1
    data["min_tokens"] = 1
    if "max_completion_tokens" in data:
        data["max_completion_tokens"] = 1
    data.pop("stream_options", None)
    return dumps(data)


def build_decode_body(body: bytes, kv_transfer_params: dict) -> bytes:
    """Inject prefiller-returned kv_transfer_params into the original request."""
    data = load_json_object(body)
    if data is None:
        data = {}
    if kv_transfer_params:
        data["kv_transfer_params"] = kv_transfer_params
    return dumps(data)


def extend_decode_body(body: bytes, generated_content: str) -> bytes:
    """Append already-generated content to the prompt for a re-prefill handoff."""
    data = load_json_object(body)
    if data is None:
        return body
    messages = data.get("messages")
    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
        base = messages[0].get("content", "") or ""
        messages[0]["content"] = (base + generated_content) if base else generated_content
    else:
        prompt = data.get("prompt", "") or ""
        data["prompt"] = (prompt + generated_content) if prompt else generated_content
    return dumps(data)


def extend_for_recompute(
    body: bytes,
    generated: str,
    origin_max_tokens: int | None,
    completion_tokens: int,
    recompute_count: int,
) -> bytes:
    """Re-prefill body: generated text appended and the generation limit
    reduced by what has already been produced (+1 per recompute round)."""
    body = extend_decode_body(body, generated)
    data = load_json_object(body)
    if data is None:
        return body
    if origin_max_tokens is not None:
        data[effective_token_key(data)] = max(1, origin_max_tokens - completion_tokens + recompute_count)
    return dumps(data)


# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------

def redact_for_log(body) -> str:
    """Decode a request body for logging, dropping ``messages`` for privacy
    while keeping tools, mcp servers, and all other options (issue #225)."""
    try:
        text = body.decode("utf-8") if body else ""
    except (UnicodeDecodeError, AttributeError):
        return repr(body)[:2000]
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return text[:5000]
    if isinstance(data, dict):
        data.pop("messages", None)
        text = json.dumps(data, ensure_ascii=False)
    return text[:5000]
