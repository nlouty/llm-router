from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

from router.forwarding.domain.body import (
    effective_token_key,
    is_chat_completions,
    safe_int,
)
from router.utils.token_count import fast_estimate_tokens


@dataclass
class ParsedRequest:
    body: bytes
    model_name: str | None
    stream: bool
    max_tokens: int | None
    is_json: bool
    estimated_full_body_tokens: int = 0
    tokenizer_latency_ms: int = 0
    tokenizer_error: str | None = None
    # Parsed JSON object of the request (None for non-JSON bodies). Kept so the
    # routing pipeline parses each request body exactly once.
    data: dict | None = None


class RequestParser:
    def __init__(self, default_max_tokens: int = 58528):
        self.default_max_tokens = default_max_tokens

    def parse(self, body: bytes, path: str = "", *, is_vip: bool = False) -> ParsedRequest:
        if not body:
            return ParsedRequest(body=body, model_name=None, stream=False, max_tokens=None, is_json=False)
        try:
            body_str = body.decode("utf-8")
            data = json.loads(body_str)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return ParsedRequest(body=body, model_name=None, stream=False, max_tokens=None, is_json=False)

        if not isinstance(data, dict):
            return ParsedRequest(body=body, model_name=None, stream=False, max_tokens=None, is_json=True)
        stream = bool(data.get("stream"))

        # vLLM resolves max_tokens and max_completion_tokens into one effective
        # generation limit, with max_completion_tokens taking precedence. The
        # router must govern the same field the server will actually honor, so
        # admission, body defaults and PD decode budgets all follow vLLM
        # (single implementation: forwarding.body.effective_token_key).
        effective_token_key_name = effective_token_key(data)

        # max_tokens and stream_options are chat-completions parameters, so only
        # inject these defaults there.
        if self._is_chat_completions_path(path):
            if stream:
                options = data.get("stream_options")
                if not isinstance(options, dict):
                    options = {}
                options["include_usage"] = True
                data["stream_options"] = options

            if data.get(effective_token_key_name) is None:
                data[effective_token_key_name] = self.default_max_tokens
            elif not is_vip:
                existing = self._safe_int(data.get(effective_token_key_name))
                if existing is not None and existing < self.default_max_tokens:
                    data[effective_token_key_name] = self.default_max_tokens

            # Mirror the effective budget into both aliases. vLLM gives
            # max_completion_tokens precedence, but an upstream that only
            # checks the context limit against max_completion_tokens clamps
            # max_tokens to its remaining context instead of returning the
            # overflow 400 the larger-window retry keys on. With the same
            # value on both fields, either alias enforces the budget and the
            # server can reject an oversized request instead of truncating it.
            limit = self._safe_int(data.get(effective_token_key_name))
            if limit is not None:
                data["max_tokens"] = limit
                data["max_completion_tokens"] = limit

        max_tokens = self._safe_int(data.get(effective_token_key_name))

        model_name = data.get("model") if isinstance(data.get("model"), str) else None
        # Fast estimate (no model needed) gives a value for the estimate_tokens
        # column and small-request routing at parse time. The slow, real
        # tokenizer runs later in ProxyService after a model is selected and only
        # when tokenizer.enabled is on.
        estimated_full_body_tokens = fast_estimate_tokens(body_str)

        new_body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return ParsedRequest(
            body=new_body,
            model_name=model_name,
            stream=stream,
            max_tokens=max_tokens,
            is_json=True,
            estimated_full_body_tokens=estimated_full_body_tokens,
            data=data,
        )

    @staticmethod
    def _is_chat_completions_path(path: str) -> bool:
        return is_chat_completions(path)

    @staticmethod
    def _safe_int(value: Any) -> int | None:
        return safe_int(value)
