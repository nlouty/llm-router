"""Token-usage extraction and rewriting (design doc §3.11 ``shared/usage.py``).

Replaces three copies of the same parser (``proxy_response._usage_counts``,
``utils.sse.parse_sse_usage`` and the former PD forward service's ``_parse_usage``) and the
PD cached-token rewrite helpers.
"""
from __future__ import annotations

import codecs
import json
from typing import Iterator, Sequence

from router.forwarding.domain.body import is_chat_completions, load_json_object
from router.forwarding.contracts import Usage


# ``str.splitlines()`` boundaries. ``\r\n`` is covered by ``\n`` (and ``\r``).
_LINE_BOUNDARIES = (
    "\n",
    "\r",
    "\v",
    "\f",
    "\x1c",
    "\x1d",
    "\x1e",
    "\x85",
    "\u2028",
    "\u2029",
)


def sse_data_payload(line: str) -> str | None:
    """The payload of an SSE ``data:`` line, stripped; ``None`` for any other
    line and for an empty payload."""
    stripped = line.strip()
    if not stripped.startswith("data:"):
        return None
    return stripped[len("data:"):].strip() or None


def iter_sse_data_objects(text: str) -> Iterator[dict]:
    """The JSON objects carried by the ``data:`` lines of ``text``; the
    ``[DONE]`` sentinel, non-JSON and non-object payloads are skipped."""
    for line in text.splitlines():
        payload = sse_data_payload(line)
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            yield obj


class SseUsageAccumulator:
    """Incremental equivalent of :func:`find_sse_usage`.

    The relay used to keep every upstream chunk for the whole stream and
    re-join/decode it twice at the end just to find the trailing ``usage``
    object. This accumulator consumes chunks as they arrive, keeps only the
    last complete ``data:`` line that carried a usage object, and therefore
    uses memory bounded by the longest *line*, not the stream.

    Equivalence with ``find_sse_usage(b"".join(chunks))`` is enforced by
    tests that split the same payload at every byte boundary.
    """

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("ignore")
        self._carry = ""
        self._usage: dict | None = None
        self._response_id: str | None = None
        self._finish_reason_seen = False
        self._done_seen = False
        self._finalized = False

    def feed(self, chunk: bytes) -> None:
        """Consume one upstream chunk (pre-tap, exactly as forwarded)."""
        text = self._decoder.decode(chunk)
        if not text:
            return
        data = self._carry + text
        lines = data.splitlines(keepends=True)
        if lines and not lines[-1].endswith(_LINE_BOUNDARIES):
            # The chunk ended mid-line: keep the partial line for the next
            # chunk, exactly as joining the chunks first would have done.
            self._carry = lines[-1]
            lines = lines[:-1]
        else:
            self._carry = ""
        for line in lines:
            self._scan_line(line)

    def flush(self) -> dict | None:
        """Decode any final bytes, scan the last (unterminated) line and
        return the last usage object seen. Idempotent."""
        if self._finalized:
            return self._usage
        self._finalized = True
        tail = self._decoder.decode(b"", final=True)
        data = self._carry + tail
        self._carry = ""
        for line in data.splitlines(keepends=True):
            self._scan_line(line)
        return self._usage

    @property
    def usage(self) -> dict | None:
        """The last usage object seen so far (without finalizing)."""
        return self._usage

    @property
    def response_id(self) -> str | None:
        """The ``id`` of the first ``data:`` frame that carried one (issue
        #383) — known as soon as the stream's first frame arrived, whatever
        happens to the stream afterwards. None while no frame carried an id."""
        return self._response_id

    @property
    def finish_reason_seen(self) -> bool:
        """A frame carried a choice with a non-null ``finish_reason``."""
        return self._finish_reason_seen

    @property
    def done_seen(self) -> bool:
        """The ``data: [DONE]`` sentinel arrived."""
        return self._done_seen

    @property
    def generation_done(self) -> bool:
        """The model has finished generating (issue #390): a frame carried a
        ``finish_reason`` or the ``[DONE]`` sentinel. Everything after it is
        accounting (usage) and framing, not content."""
        return self._finish_reason_seen or self._done_seen

    def _scan_line(self, line: str) -> None:
        payload = sse_data_payload(line)
        if payload is None:
            return
        if payload == "[DONE]":
            self._done_seen = True
            return
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            return
        if not isinstance(obj, dict):
            return
        if self._response_id is None:
            self._response_id = response_id_of(obj)
        if isinstance(obj.get("usage"), dict):
            self._usage = obj["usage"]
        choices = obj.get("choices")
        if not self._finish_reason_seen and isinstance(choices, list) and any(
            isinstance(choice, dict) and choice.get("finish_reason") is not None for choice in choices
        ):
            self._finish_reason_seen = True


def response_id_of(data: dict | None) -> str | None:
    """The upstream response ``id`` of a parsed JSON body (issue #383): a
    non-empty string, else None. Every vllm-ascend response carries one; it
    is the handle for tracing the request on the vllm-ascend side."""
    value = (data or {}).get("id")
    if isinstance(value, str) and value:
        return value
    return None


def find_json_id(content: bytes) -> str | None:
    """The ``id`` of a JSON response body, or None when the body is not a
    JSON object or carries no usable id (error bodies never do)."""
    return response_id_of(load_json_object(content))


def usage_counts(usage: dict | None) -> tuple[int, int, int]:
    """``(prompt_tokens, completion_tokens, cached_tokens)`` from a usage dict."""
    if not usage:
        return 0, 0, 0
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    details = usage.get("prompt_tokens_details")
    cached_tokens = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
    return prompt_tokens, completion_tokens, cached_tokens


def find_json_usage(content: bytes) -> dict | None:
    """The ``usage`` object of a JSON response body, or None when the body is
    not JSON or carries no usage (issue #353: absent is not the same as 0)."""
    data = load_json_object(content)
    usage = data.get("usage") if isinstance(data, dict) else None
    return usage if isinstance(usage, dict) else None


def find_sse_usage(chunks: bytes | Sequence[bytes] | str) -> dict | None:
    """The last ``usage`` object carried by an SSE stream, or None when no
    data frame contained one (issue #353 needs "reported zero output tokens"
    distinguishable from "no usage frame at all")."""
    if isinstance(chunks, (list, tuple)):
        raw = b"".join(chunks).decode("utf-8", errors="ignore")
    elif isinstance(chunks, bytes):
        raw = chunks.decode("utf-8", errors="ignore")
    else:
        raw = chunks

    for line in reversed(raw.splitlines()):
        data = sse_data_payload(line)
        if not data or data == "[DONE]":
            continue
        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
            return obj["usage"]
    return None


def parse_json_usage(content: bytes) -> tuple[int, int, int]:
    return usage_counts(find_json_usage(content))


def parse_sse_usage(chunks: bytes | Sequence[bytes] | str) -> tuple[int, int, int]:
    return usage_counts(find_sse_usage(chunks))


def usage_from_json(content: bytes) -> Usage:
    usage = find_json_usage(content)
    if usage is None:
        return Usage()
    prompt, completion, cached = usage_counts(usage)
    return Usage(prompt, completion, cached, reported=True)


def usage_and_id_from_json(content: bytes) -> tuple[Usage, str | None]:
    """``(usage, response id)`` of a JSON response body in one parse (the
    eager paths fill both ``AttemptDetails`` fields from the same body)."""
    data = load_json_object(content)
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return Usage(), response_id_of(data)
    prompt, completion, cached = usage_counts(usage)
    return Usage(prompt, completion, cached, reported=True), response_id_of(data)


def usage_from_sse(chunks: bytes | Sequence[bytes] | str) -> Usage:
    usage = find_sse_usage(chunks)
    if usage is None:
        return Usage()
    prompt, completion, cached = usage_counts(usage)
    return Usage(prompt, completion, cached, reported=True)


def is_fake_success(path: str | None, usage: dict | None) -> bool:
    """Issue #353: a 2xx chat completion whose usage reports zero output
    tokens. The server produced nothing, so the attempt counts as a failure
    toward the circuit breaker; repeated offenders open their circuit.

    Only an explicitly reported 0 counts: responses without a usage object
    and usages without a ``completion_tokens`` key (embeddings, /v1/models,
    streams whose server ignored include_usage) are not evaluable and stay
    successes."""
    if not is_chat_completions(path) or not isinstance(usage, dict):
        return False
    if "completion_tokens" not in usage:
        return False
    try:
        return int(usage.get("completion_tokens") or 0) == 0
    except (TypeError, ValueError):
        return False


# --------------------------------------------------------------------------
# cached_tokens rewriting (moved from the former PD forward service)
# --------------------------------------------------------------------------

def _rewrite_usage_cached_tokens(usage: dict, cached_tokens: int) -> None:
    usage["cached_tokens"] = cached_tokens
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict):
        details["cached_tokens"] = cached_tokens
    else:
        usage["prompt_tokens_details"] = {"cached_tokens": cached_tokens}


def rewrite_json_cached_tokens(content: bytes, cached_tokens: int) -> bytes:
    """Rewrite cached_tokens in a JSON usage body to the prefiller's value.

    In disaggregated mode the decoder's reported cached_tokens does not reflect
    a real prefix hit (the KV was transferred, not recomputed). The prefiller's
    cached_tokens is authoritative, so the client-visible response is rewritten
    to match. Both the top-level ``usage.cached_tokens`` and the nested
    ``usage.prompt_tokens_details.cached_tokens`` are updated where present.
    Returns the original content unchanged if it is not valid JSON with usage.
    """
    data = load_json_object(content)
    if data is None:
        return content
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return content
    _rewrite_usage_cached_tokens(usage, cached_tokens)
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def rewrite_sse_cached_tokens(chunks: list[bytes], cached_tokens: int) -> list[bytes]:
    """Rewrite cached_tokens in the final SSE usage chunk to the prefiller's value.

    SSE usage is reported in a trailing ``data: {..usage..}`` event. This scans
    only the usage-bearing events (mirrors find_sse_usage) and rewrites the
    same fields as ``rewrite_json_cached_tokens``. Non-usage frames are passed
    through verbatim so token deltas/choices are untouched.
    """
    return [rewrite_sse_chunk_cached_tokens(chunk, cached_tokens) for chunk in chunks]


def rewrite_sse_chunk_cached_tokens(chunk: bytes, cached_tokens: int) -> bytes:
    """Rewrite cached_tokens in a single SSE chunk (usage frames only).

    Chunks without a usage frame are returned unchanged, so this is safe to call
    on every streamed chunk in flight.
    """
    try:
        text = chunk.decode("utf-8")
    except UnicodeDecodeError:
        return chunk
    if '"usage"' not in text:
        return chunk
    return rewrite_sse_text_cached_tokens(text, cached_tokens).encode("utf-8")


def rewrite_sse_text_cached_tokens(text: str, cached_tokens: int) -> str:
    """Rewrite cached_tokens in every usage-bearing SSE data line of ``text``."""
    out_lines = []
    for line in text.splitlines(keepends=True):
        payload = sse_data_payload(line)
        if not payload or payload == "[DONE]":
            out_lines.append(line)
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            out_lines.append(line)
            continue
        if not isinstance(obj, dict) or not isinstance(obj.get("usage"), dict):
            out_lines.append(line)
            continue
        _rewrite_usage_cached_tokens(obj["usage"], cached_tokens)
        prefix = line[: len(line) - len(line.lstrip())]
        suffix = "\n" if line.endswith("\n") else ""
        out_lines.append(f"{prefix}data: {json.dumps(obj, ensure_ascii=False)}{suffix}")
    return "".join(out_lines)


# Names kept for callers that used the private spelling.
_rewrite_sse_text_cached_tokens = rewrite_sse_text_cached_tokens
