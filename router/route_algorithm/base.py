from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, Sequence


@dataclass
class ServerSelectionContext:
    request_id: int
    ip_id: int | None
    model_id: int | None
    model_name: str | None
    path: str
    method: str
    is_stream: bool
    body: bytes
    headers: dict | None = None
    origin_model_name: str | None = None
    auto_model_selection: bool = False
    prefix_cache: float = 0.0
    last_match: int | None = None
    # Server whose cache entry produced last_match (issue #362): the writer
    # of the winning scope's argmax entry, or the selected server itself when
    # no scope won. on_response removes that server's entry — and no other
    # server's — when the request is a consecutive cache miss.
    last_match_server_id: int | None = None
    router_result: str | None = None
    session: str | None = None
    # Parsed JSON of ``body`` when the request is a JSON object; populated once
    # by RequestParser and kept in sync with ``body`` by model resolution, so
    # downstream consumers avoid re-parsing the same bytes.
    body_data: dict | None = None
    # Fast parse-time token estimate of the full body (ParsedRequest.
    # estimated_full_body_tokens). 0 = unknown; drives the small-request
    # p-prefiller lane in the prefix-cache chooser.
    estimate_tokens: int = 0
    # Per-request cache of (body_bytes, prefix_text, prefix_hashes) computed by
    # the prefix-cache chooser so on_response reuses choose()'s hashing work.
    _prefix_cache_work: tuple | None = None


class ServerChooser(Protocol):
    def choose(
        self,
        candidates: Sequence[Any],
        context: ServerSelectionContext,
        attempted_server_ids: set[int],
    ) -> Any | None:
        ...
