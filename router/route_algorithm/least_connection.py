from __future__ import annotations

import json
import random
from typing import Any, Callable, Sequence

from router.load import effective_weight
from router.models import is_prefiller_role
from router.route_algorithm.base import ServerSelectionContext
from router.utils.target import (
    parse_server_target,
    plain_target,
    server_target,
    target_server_parts,
)
from router.observability.request_log import append_request_log

__all__ = ["effective_weight", "LeastConnectionServerChooser"]


class LeastConnectionServerChooser:
    def __init__(
        self,
        count_provider: Callable[[list[str]], dict[str, int]] | None = None,
        server_count_provider: Callable[[Sequence[Any]], dict[int, int]] | None = None,
    ):
        self.count_provider = count_provider
        self.server_count_provider = server_count_provider
        # Injectable "target_pod_ip of the session's previous request" lookup
        # (issue #381), called as ``(session, exclude_request_id)``. None ->
        # RequestRepository query.
        self.session_target_provider: Callable[[str, int | None], str | None] | None = None

    @classmethod
    def for_server_workload(cls) -> "LeastConnectionServerChooser":
        return cls(server_count_provider=cls._server_workload_counts)

    def choose(
        self,
        candidates: Sequence[Any],
        context: ServerSelectionContext,
        attempted_server_ids: set[int],
    ) -> Any | None:
        return self._choose_least_loaded(
            self.available_candidates(candidates, context, attempted_server_ids)
        )

    def available_candidates(
        self,
        candidates: Sequence[Any],
        context: ServerSelectionContext,
        attempted_server_ids: set[int],
    ) -> list[Any]:
        """Candidates an attempt may go to: everything not already attempted
        and — when the request asks for it (``retry_with_new_server``, issue
        #381) — not the server, or PD cluster, the session's previous request
        ran on.

        The harness exclusion is best effort: when it would leave nothing,
        the attempted-only set is returned so the request keeps its normal
        pick instead of failing.
        """
        attempted = attempted_server_ids or set()
        if not getattr(context, "retry_with_new_server", False):
            return [server for server in candidates if server.id not in attempted]
        avoided = self.previous_run_server_ids(candidates, context)
        available = [
            server for server in candidates
            if server.id not in attempted and server.id not in avoided
        ]
        honoured = bool(available)
        if not honoured:
            available = [server for server in candidates if server.id not in attempted]
        if context.request_id:
            append_request_log(context.request_id, json.dumps({
                "event": "harness_retry_new_server",
                "session": getattr(context, "session", None),
                "avoided_server_ids": sorted(avoided),
                "honoured": honoured,
                "available_count": len(available),
            }, ensure_ascii=False))
        return available

    def previous_run_server_ids(
        self, candidates: Sequence[Any], context: ServerSelectionContext
    ) -> set[int]:
        """Ids among ``candidates`` of the server — or of every member of the
        PD cluster — the session's previous request ran on (issue #381).

        The predecessor's ``requests.target_pod_ip`` names where it ran in one
        of three formats (``router/utils/target.py``): a plain or
        ``#s<id>``-qualified base_url, ``P: <prefiller>`` while a PD request
        is prefilling, and ``P: <prefiller> -- D: <decoder>`` once it decodes.
        Every server a target names is matched against the candidates: a
        qualified target by row id, a plain one by base_url (the legacy
        fallback: it cannot tell duplicated rows apart). A matched prefiller
        with a group_id takes its whole cluster along — the KV pool and the
        decoder pool are per cluster, so a sibling would reuse both — while a
        mixed or standalone server is skipped alone. Targets naming no
        candidate (an external route, a server not serving this model, a
        decoder, which is never a candidate) are ignored.
        """
        session = getattr(context, "session", None)
        if not isinstance(session, str) or not session:
            return set()
        if self.session_target_provider is not None:
            target = self.session_target_provider(session, context.request_id)
        else:
            from router.repositories.requests import RequestRepository

            target = RequestRepository.last_session_target(session, context.request_id)
        if not target:
            return set()
        by_id = {server.id: server for server in candidates}
        matched: list[Any] = []
        for part in target_server_parts(target):
            base_url, server_id = parse_server_target(part)
            if server_id is not None:
                server = by_id.get(server_id)
                if server is not None:
                    matched.append(server)
                continue
            matched.extend(server for server in candidates if plain_target(server) == base_url)
        avoided = {server.id for server in matched}
        clusters = {
            server.group_id
            for server in matched
            if getattr(server, "group_id", None) and is_prefiller_role(getattr(server, "role", None))
        }
        if clusters:
            avoided.update(
                server.id for server in candidates if getattr(server, "group_id", None) in clusters
            )
        return avoided

    def choose_least_loaded(
        self,
        candidates: Sequence[Any],
        attempted_server_ids: set[int] | None = None,
    ) -> Any | None:
        attempted_server_ids = attempted_server_ids or set()
        available = [server for server in candidates if server.id not in attempted_server_ids]
        return self._choose_least_loaded(available)

    def on_response(self, server: Any, context: ServerSelectionContext, status_code: int) -> None:
        return None

    def _choose_least_loaded(self, available: Sequence[Any]) -> Any | None:
        if not available:
            return None
        load_counts = self._load_counts(available)
        return self._pick_least_loaded(available, load_counts)

    @staticmethod
    def _normalized_load(server: Any, load_counts: dict[int, int]) -> float:
        return load_counts.get(server.id, 0) / effective_weight(server)

    @staticmethod
    def _pick_least_loaded(servers: Sequence[Any], load_counts: dict[int, int]) -> Any:
        if not servers:
            return None
        min_load = min(LeastConnectionServerChooser._normalized_load(s, load_counts) for s in servers)
        least_loaded = [
            server
            for server in servers
            if LeastConnectionServerChooser._normalized_load(server, load_counts) == min_load
        ]
        return random.choice(least_loaded)

    def _load_counts(self, available: Sequence[Any]) -> dict[int, int]:
        if self.server_count_provider:
            return self.server_count_provider(available)
        targets = {server.id: server_target(server) for server in available}
        processing_counts = self._count_processing(list(targets.values()))
        return {
            server.id: processing_counts.get(targets[server.id], 0)
            for server in available
        }

    @staticmethod
    def _server_workload_counts(servers: Sequence[Any]) -> dict[int, int]:
        return {
            server.id: int(getattr(server, "workload", 0) or 0)
            for server in servers
        }

    def _count_processing(self, targets: list[str]) -> dict[str, int]:
        if self.count_provider:
            return self.count_provider(targets)
        from router.repositories.requests import RequestRepository

        return RequestRepository.count_processing_by_targets(targets)
