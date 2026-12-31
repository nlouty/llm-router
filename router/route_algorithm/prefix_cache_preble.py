from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

import redis

from router.config import APP_CONFIG
from router.models import is_prefiller_role
from router.route_algorithm.base import ServerSelectionContext
from router.route_algorithm.least_connection import (
    LeastConnectionServerChooser,
    effective_weight,
)
from router.utils.target import plain_target, qualified_target
from router.observability.request_log import append_request_log

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@dataclass
class _PrefixMatch:
    best_match_ratio: float = 0.0
    cached_matches: list[Any] = field(default_factory=list)
    server_match_ratios: dict[int, float] = field(default_factory=dict)
    server_match_request_ids: dict[int, Any] = field(default_factory=dict)
    # Cluster-scoped view (issue #276): group_id -> max member ratio among
    # prefiller-role servers of SHARED-pool groups (the p/n split is deployed
    # in the group, so members transfer KV among themselves via RDMA).
    # Groups without a prefix-prefiller have no intra-cluster KV transfer
    # and never appear here: their members are standalone scopes.
    cluster_ratios: dict[str, float] = field(default_factory=dict)
    # group_id -> rid of the member entry that produced cluster_ratios' max
    # (issue #346): the request whose cached prefix the scope ratio refers to.
    cluster_request_ids: dict[str, Any] = field(default_factory=dict)
    # group_id -> id of the member entry that produced cluster_ratios' max:
    # the server the last_match request ran on. Under per-pool kv caches its
    # base_url anchors the p-prefiller tier's pool affinity.
    cluster_server_ids: dict[str, int] = field(default_factory=dict)
    # Ratio of the winning scope. Set only for cluster paths: the KV the chosen
    # placement can actually reuse, including RDMA pulls. None keeps the
    # selected server's own ratio (standalone/cold paths, pre-#276 semantics,
    # and #247 escapes that left the winning cluster — issue #346).
    scope_ratio: float | None = None
    # rid of the entry that produced scope_ratio; set alongside it so the
    # recorded (prefix_cache, last_match) pair describes one entry.
    scope_request_id: Any = None
    # ids of the members of the winning cluster that hold an entry on this
    # text (issue #362): the eviction targets when the request turns out to
    # be a consecutive cache miss. Set alongside scope_ratio; None outside
    # the scope paths.
    scope_server_ids: list[int] | None = None
    # "local" (the selected server holds the KV in its own DRAM) or "rdma"
    # (the KV is pulled from the cluster pool). None = no prefix reused.
    delivery: str | None = None
    # Server id a cached request was steered away from because that
    # n-prefiller had a new prefill in flight (busy-holder switch).
    switched_from: int | None = None
    # Pool-affinity bookkeeping for a p-prefiller pick: the origin server
    # (writer of the scope's argmax entry) whose base_url anchored the
    # pick, and the base_url prefix length the chosen p-prefiller shares
    # with it. None when the p-tier was not used.
    origin_server_id: int | None = None
    origin_prefix_len: int | None = None
    # True when a small partial/cold request took the p-prefiller lane
    # (PrefixCachePrebleServerChooser.SMALL_REQUEST_TOKEN_LIMIT) instead of
    # its regular partial/cold placement.
    small_request: bool = False
    # Position of the selected holder in the affinity order (issue #358):
    # 0 = the server that processed the conversation's latest turn. None when
    # no holder path placed the request (cold, small-request lane, escapes
    # that left every holder behind).
    holder_rank: int | None = None


# External provider keys share the prefix hashes with servers (issue #373):
# a successful external request records its ``external_routes`` row under a
# ``k<id>`` field next to the numeric server-id fields, so the conversation's
# next turn can be sent with the same key (the provider routes by prefix
# cache per API key). Server selection reads only its own id, so these fields
# never interfere with it.
EXTERNAL_KEY_FIELD_PREFIX = "k"
_EXTERNAL_KEY_FIELD_RE = re.compile(r"^k(\d+)$")


def external_key_field(key_id: Any) -> str:
    return f"{EXTERNAL_KEY_FIELD_PREFIX}{key_id}"


def parse_holder_field(field: Any) -> tuple[str | None, int | None]:
    """``("server", id)`` for a numeric server-id field, ``("key", id)`` for
    an external key field, ``(None, None)`` for anything else."""
    text = str(field)
    match = _EXTERNAL_KEY_FIELD_RE.match(text)
    if match:
        return "key", int(match.group(1))
    if text.isdigit():
        return "server", int(text)
    return None, None


def rid_order(rid: Any) -> float:
    """Recency key of a cache entry's request id. ``requests.id`` is an
    auto-increment primary key, so a larger id is a later request; an entry
    without a numeric id sorts as the oldest."""
    if isinstance(rid, bool) or not isinstance(rid, (int, float)):
        return -1.0
    return float(rid)


@dataclass(frozen=True)
class PrefixHolder:
    """Where the longest cached prefix of a request lives (issue #373).

    ``ratio`` is the matched character count over the request length at the
    best cached block (0: nothing cached). The hashes at that block name the
    holders: ``server_request_ids`` maps internal server ids and
    ``key_request_ids`` maps external provider key ids (``external_routes.
    id``) each to the request id that wrote its entry.
    """

    ratio: float = 0.0
    server_request_ids: dict[int, Any] = field(default_factory=dict)
    key_request_ids: dict[int, Any] = field(default_factory=dict)

    def latest(self) -> tuple[str, int] | None:
        """``("server" | "key", id)`` of the holder that wrote the most recent
        entry — the conversation's latest turn ran there (same recency key as
        the chooser's holder affinity, issue #358). None without a holder."""
        best: tuple[float, str, int] | None = None
        for kind, holders in (("server", self.server_request_ids), ("key", self.key_request_ids)):
            for holder_id, request_id in holders.items():
                order = rid_order(request_id)
                if best is None or order > best[0]:
                    best = (order, kind, holder_id)
        return (best[1], best[2]) if best is not None else None

    def key_entry(self, key_id: int | None) -> tuple[float, Any] | None:
        """``(ratio, request_id)`` of the entry ``key_id`` holds on this prefix
        — the pair an external placement with that key records on its row
        (``prefix_cache`` / ``last_match``, issue #373); None when the key
        holds nothing here. Holders are named at the best block only: every
        key there cached the same length, so its own ratio is ``self.ratio``,
        while a key whose entry is shorter (an earlier turn, after a key
        change) is not named and reads as holding nothing."""
        if key_id is None or key_id not in self.key_request_ids:
            return None
        return self.ratio, self.key_request_ids[key_id]


class PrefixCachePrebleServerChooser(LeastConnectionServerChooser):
    _redis_client: redis.Redis | None = None
    _client_lock = threading.Lock()
    _cache_key_namespace = "prefix_chars"

    # Requests whose parse-time token estimate (requests.estimate_tokens /
    # ServerSelectionContext.estimate_tokens) is below this limit share the
    # prefix-prefiller tier with cached traffic: their prefill is short by
    # construction, so they neither queue behind long new prefills on
    # n-prefillers nor block cached traffic for long.
    SMALL_REQUEST_TOKEN_LIMIT = 16 * 1024

    # Consecutive cache-miss eviction (issue #362). A successful request whose
    # predicted hit ratio (prefix_cache) exceeded the predicted threshold but
    # whose actual ratio (final_prefix_cache / input_token_cnt, upstream usage)
    # fell below the actual threshold is a misprediction. When the request that
    # wrote the matched entry (last_match) mispredicted the same way, the
    # winning scope demonstrably keeps losing this conversation's KV between
    # turns: its entries are removed so the next turn is routed as a
    # brand-new request instead of being steered back to it. One
    # misprediction alone is noise.
    EVICTION_PREDICTED_HIT_THRESHOLD = 0.9
    EVICTION_ACTUAL_HIT_THRESHOLD = 0.8

    def __init__(
        self,
        count_provider: Callable[[list[str]], dict[str, int]] | None = None,
        primary_match_threshold: float | None = None,
        secondary_match_threshold: float | None = None,
        max_prefix_chars: int | None = None,
        prefix_block_chars: int | None = None,
    ):
        super().__init__(count_provider)
        prefix_config = APP_CONFIG.get("prefix_cache", {})
        self.primary_match_threshold = self._float_setting(primary_match_threshold, prefix_config.get("primary_match_threshold"), 0.9)
        self.secondary_match_threshold = self._float_setting(secondary_match_threshold, prefix_config.get("secondary_match_threshold"), 0.5)
        self.max_prefix_chars = self._positive_int_setting(
            max_prefix_chars,
            prefix_config.get("max_prefix_chars"),
            2000000,
        )
        self.prefix_block_chars = self._positive_int_setting(
            prefix_block_chars,
            prefix_config.get("prefix_block_chars"),
            128,
        )
        # Injectable "new prefill in flight" counter per "P: {base_url}" target
        # (issue #276 busy-holder switch). None -> ServerRepository query.
        self.new_prefill_provider = None
        self._ensure_redis()

    def _ensure_redis(self):
        if PrefixCachePrebleServerChooser._redis_client is not None:
            return
        with PrefixCachePrebleServerChooser._client_lock:
            if PrefixCachePrebleServerChooser._redis_client is not None:
                return
            redis_cfg = APP_CONFIG.get("prefix_cache", {}).get("redis", {})
            try:
                PrefixCachePrebleServerChooser._redis_client = redis.Redis(
                    host=redis_cfg.get("host", "localhost"),
                    port=redis_cfg.get("port", 6379),
                    db=redis_cfg.get("db", 0),
                    password=redis_cfg.get("password"),
                    decode_responses=True,
                    socket_timeout=2.0,
                    socket_connect_timeout=2.0,
                )
            except Exception as e:
                logger.error("[PrefixCachePreble] Failed to connect to Redis: %s", e)

    def choose(
        self,
        candidates: Sequence[Any],
        context: ServerSelectionContext,
        attempted_server_ids: set[int],
    ) -> Any | None:
        available = self.available_candidates(candidates, context, attempted_server_ids)
        if not available:
            return None

        request_chars, prefix_data = self._prefix_work_for_context(context)
        if not request_chars or self._redis_client is None:
            # Unclassifiable request (no extractable prompt text / no Redis):
            # treat it as new so p-prefillers stay reserved (issue #276)
            # instead of taking it via plain least-loaded.
            self._clear_prefix_context(context)
            return self._choose_new(available)

        model_key = context.model_name or str(context.model_id or "")
        available_by_id = {server.id: server for server in available}
        if not prefix_data:
            self._clear_prefix_context(context)
            return self._choose_new(available)

        shared_groups = self._scope_shared_groups(available)
        match = self._probe_prefix_matches(
            model_key, prefix_data, request_chars, available_by_id, shared_groups
        )
        self._log_prefix_matches(model_key, available, match)
        selected = self._choose_from_prefix_match(
            available, match, shared_groups, small=self._is_small_request(context)
        )
        self._apply_selected_prefix_context(context, selected, match)

        if context.request_id:
            if match.best_match_ratio > 0:
                append_request_log(context.request_id, json.dumps({
                    "event": "prefix_cache_match",
                    "model_key": model_key,
                    "best_match_ratio": round(match.best_match_ratio, 4),
                    "best_cluster_ratio": round(max(match.cluster_ratios.values()), 4) if match.cluster_ratios else 0.0,
                    "cached_match_count": len(match.cached_matches) if match.cached_matches else 0,
                    "available_count": len(available),
                }, ensure_ascii=False))
            if selected is not None:
                match_ratio = match.server_match_ratios.get(selected.id, 0.0)
                if match.delivery == "local":
                    reason = "cache_hit"
                elif match.switched_from is not None:
                    reason = "rdma_switch"
                elif match.delivery == "rdma":
                    reason = "rdma_pull"
                elif match.small_request:
                    reason = "small_request"
                else:
                    reason = "least_loaded"
                append_request_log(context.request_id, json.dumps({
                    "event": "prefix_server_chosen",
                    "server_id": selected.id,
                    "base_url": selected.base_url,
                    "group_id": getattr(selected, "group_id", None),
                    "match_ratio": round(match_ratio, 4),
                    "cluster_ratio": round(match.scope_ratio, 4) if match.scope_ratio is not None else None,
                    "delivery": match.delivery,
                    "switched_from": match.switched_from,
                    "origin_server_id": match.origin_server_id,
                    "origin_prefix_len": match.origin_prefix_len,
                    "holder_rank": match.holder_rank,
                    "reason": reason,
                    "role": getattr(selected, "role", "mixed") or "mixed",
                }, ensure_ascii=False))

        return selected

    def _apply_selected_prefix_context(
        self,
        context: ServerSelectionContext,
        selected: Any,
        match: _PrefixMatch,
    ) -> None:
        if selected is None:
            self._clear_prefix_context(context)
            return
        # The recorded pair must describe ONE entry (issue #346): the winning
        # scope's argmax entry when the placement stays in the cluster (its KV
        # is what the placement actually reuses, via local DRAM or RDMA pull —
        # the scope ratio also doubles as the request's cached/new
        # classification for count_new_prefills_by_targets), otherwise the
        # selected server's own entry.
        context.prefix_cache = (
            match.scope_ratio
            if match.scope_ratio is not None
            else match.server_match_ratios.get(selected.id, 0.0)
        )
        context.last_match = (
            match.scope_request_id
            if match.scope_ratio is not None
            else match.server_match_request_ids.get(selected.id)
        )
        # The servers whose entries that pair relies on (issue #362): the
        # recorded pair and its writers stay in lockstep — the same
        # scope/standalone split decides both, and no entry means no writer.
        if context.last_match is None:
            context.matched_server_ids = ()
        elif match.scope_ratio is not None:
            context.matched_server_ids = (
                tuple(match.scope_server_ids) if match.scope_server_ids else (selected.id,)
            )
        else:
            context.matched_server_ids = (selected.id,)

    @staticmethod
    def _clear_prefix_context(context: ServerSelectionContext) -> None:
        context.prefix_cache = 0.0
        context.last_match = None
        context.matched_server_ids = ()

    def _cache_key(self, model_key: str, prefix_hash: str) -> str:
        return f"{self._cache_key_namespace}:{model_key}:{prefix_hash}"

    def _probe_prefix_matches(
        self,
        model_key: str,
        prefix_data: list[tuple[str, int]],
        request_chars: str,
        available_by_id: dict[int, Any],
        shared_groups: set[str],
    ) -> _PrefixMatch:
        """Find each available server's longest cached prefix via binary search.

        A successful request of length L writes a cache entry at every block
        boundary <= L with the same expiry, so for a fixed prefix text a
        server's entry validity is monotone in the block index: if block k is
        valid, every smaller block-multiple is valid too. The longest valid
        index per server is therefore found with ceil(log2(n)) probes instead
        of one HGETALL per block. All active servers share the same lattice
        and every binary search takes the same number of steps, so each round
        probes every unresolved server's midpoint in ONE pipeline.

        Semantics equal the old full scan for the routable set: per-server
        ratios, per-server originating request ids, primary (ratio > 0.9) and
        secondary (> 0.5) sets. The only divergence is best_match_ratio, which
        previously also counted entries of servers that are not currently
        available; it now reflects available servers only (it feeds the
        prefix_cache_match log event, not selection).
        """
        best = self._longest_cached_entries(model_key, prefix_data, list(available_by_id))
        return self._assemble_prefix_match(prefix_data, request_chars, available_by_id, shared_groups, best)

    def _longest_cached_entries(
        self, model_key: str, prefix_data: list[tuple[str, int]], server_ids: list[int]
    ) -> dict[int, tuple[int, dict]]:
        """Per server, the ``(block_index, entry)`` of its longest still-valid
        cached block; servers without any valid entry are absent."""
        now_ts = time.time()
        block_count = len(prefix_data)
        lower = {server_id: 0 for server_id in server_ids}
        upper = {server_id: block_count for server_id in server_ids}
        best: dict[int, tuple[int, dict]] = {}
        active = list(server_ids)
        while active:
            pipe = self._redis_client.pipeline(transaction=False)
            probes: list[tuple[int, int]] = []
            for server_id in active:
                mid = (lower[server_id] + upper[server_id]) // 2
                pipe.hgetall(self._cache_key(model_key, prefix_data[mid][0]))
                probes.append((server_id, mid))
            values = self._execute_probe_pipeline(pipe, len(probes))
            next_active: list[int] = []
            for (server_id, mid), value in zip(probes, values):
                entry = self._valid_server_entry(value, server_id, now_ts)
                if entry is not None:
                    lower[server_id] = mid + 1
                    best[server_id] = (mid, entry)
                else:
                    upper[server_id] = mid
                if lower[server_id] < upper[server_id]:
                    next_active.append(server_id)
            active = next_active
        return best

    def _assemble_prefix_match(
        self,
        prefix_data: list[tuple[str, int]],
        request_chars: str,
        available_by_id: dict[int, Any],
        shared_groups: set[str],
        best: dict[int, tuple[int, dict]],
    ) -> _PrefixMatch:
        """Turn each server's longest cached block into the match: per-server
        ratios and originating request ids, the per-cluster bests, and the
        primary (ratio > threshold) cached set."""
        match = _PrefixMatch()
        request_len = len(request_chars)
        for server_id, (index, entry) in best.items():
            match_ratio = prefix_data[index][1] / request_len
            match.server_match_ratios[server_id] = match_ratio
            match.server_match_request_ids[server_id] = entry.get("rid")
            if match_ratio > match.best_match_ratio:
                match.best_match_ratio = match_ratio
            server = available_by_id.get(server_id)
            if server is None:
                continue
            self._record_cluster_match(match, server, entry, match_ratio, shared_groups)
            if match_ratio > self.primary_match_threshold:
                match.cached_matches.append(server)
        return match

    def _record_cluster_match(
        self, match: _PrefixMatch, server: Any, entry: dict, match_ratio: float, shared_groups: set[str]
    ) -> None:
        """Keep the best ratio per shared PD group the server prefills for."""
        if not (
            is_prefiller_role(getattr(server, "role", None))
            and server.group_id
            and server.group_id in shared_groups
        ):
            return
        group = server.group_id
        best_ratio = match.cluster_ratios.get(group, 0.0)
        # An exact tie goes to the more recent entry (issue #358):
        # the origin is also the holder the cached-class walk ranks
        # first, so the p-tier pool affinity and the recorded pair
        # (issue #346) name the server that processed the last
        # request.
        if match_ratio > best_ratio or (
            match_ratio == best_ratio
            and self._rid_order(entry.get("rid"))
            > self._rid_order(match.cluster_request_ids.get(group))
        ):
            match.cluster_ratios[group] = match_ratio
            match.cluster_request_ids[group] = entry.get("rid")
            match.cluster_server_ids[group] = server.id

    def _execute_probe_pipeline(self, pipe, probe_count: int):
        try:
            return pipe.execute()
        except Exception as e:
            logger.error("[PrefixCachePreble] Redis HGETALL failed: %s", e)
            return [{} for _ in range(probe_count)]

    @staticmethod
    def _valid_server_entry(value, server_id: int, now_ts: float) -> dict | None:
        """Parse and validate one server's cached entry at a probed block.

        Returns the parsed entry dict when the server has a valid (unexpired)
        entry at that block, None otherwise (missing, malformed, or expired).
        """
        if not isinstance(value, dict):
            return None
        field_value = value.get(str(server_id))
        if field_value is None:
            return None
        try:
            entry = json.loads(field_value)
            if now_ts < float(entry.get("exp", 0)):
                return entry
        except (TypeError, ValueError):
            return None
        return None

    @staticmethod
    def _log_prefix_matches(model_key: str, available: Sequence[Any], match: _PrefixMatch) -> None:
        logger.info(
            "[PrefixCachePreble] match_ratio per server (model=%s, best=%.4f):",
            model_key, match.best_match_ratio,
        )
        for server in available:
            ratio = match.server_match_ratios.get(server.id, 0.0)
            logger.info(
                "  server_id=%-6d base_url=%-40s match_ratio=%.4f",
                server.id, server.base_url, ratio,
            )

    def _choose_from_prefix_match(
        self, available: Sequence[Any], match: _PrefixMatch, shared_groups: set[str],
        small: bool = False,
    ):
        """Cluster-scoped selection (issue #276).

        Scopes are shared-pool prefiller clusters (group_id -> max member
        ratio; the cluster's servers transfer KV among themselves, so any
        member can serve a cached/partial request via RDMA) and standalone
        servers (mixed servers, blank-group prefillers, and prefillers of
        groups without the p/n split — those clusters have no intra-cluster
        KV transfer, so each member only reuses its own DRAM). The best
        cluster ratio is compared against the best standalone ratio; the
        higher scope wins. Within a winning cluster the request class decides
        placement:

        - cached  (ratio > primary):   holders first — the one that processed
          the latest turn, n- or p-prefiller (issue #358) — then the
          busy-holder switch to a same-cluster p-prefiller and the
          cluster-first #247 escape. A busy holder with no same-cluster
          p-prefiller keeps the request only while below its #247 overload
          threshold.
        - partial (ratio > secondary): n-prefillers inside the cluster so the
          partial KV is pulled via RDMA instead of recomputed; #247 escape
          when the cluster is overloaded.
        - cold:                        strict n-prefiller isolation, globally.

        Small partial/cold requests (``small=True``) first take the
        p-prefiller lane (``_choose_small_p_tier``) so short prompts do not
        queue behind long new prefills on n-prefillers; cached-class requests
        keep holder-first placement, which is already the fastest path.
        """
        if small and not self._is_cached_class(available, match, shared_groups):
            selected = self._choose_small_p_tier(available)
            if selected is not None:
                match.small_request = True
                return selected
        scope_group = self._winning_scope(available, match, shared_groups)
        if scope_group is not None:
            return self._choose_within_cluster(available, match, scope_group, shared_groups)
        if self._best_standalone_ratio(available, match, shared_groups) > self.secondary_match_threshold:
            selected = self._choose_standalone(available, match)
            if selected is not None and (
                match.server_match_ratios.get(selected.id, 0.0)
                > self.primary_match_threshold
            ):
                # Standalone scopes have no RDMA: the selected server itself
                # holds the reused prefix in its own DRAM.
                match.delivery = "local"
            return selected
        return self._choose_new(available)

    @staticmethod
    def _server_role(server: Any) -> str:
        return getattr(server, "role", "mixed") or "mixed"

    @staticmethod
    def _is_cluster_prefiller(server: Any, shared_groups: set[str]) -> bool:
        """Prefiller-style server in a shared-pool cluster (issue #276).

        Shared pool is a deployment property of the group, not of this
        server: the group runs the p/n split (it has at least one
        ``prefix-prefiller``), which is the signal that its prefillers
        transfer KV among themselves. An all-``prefiller`` group has no
        intra-cluster KV transfer, so its members are standalone scopes."""
        return (
            is_prefiller_role(getattr(server, "role", None))
            and bool(getattr(server, "group_id", None))
            and server.group_id in shared_groups
        )

    def _scope_shared_groups(self, available: Sequence[Any]) -> set[str]:
        """Shared-pool groups relevant to this selection. Skipped entirely
        (no DB query) when no candidate is a grouped prefiller, so
        single-node pools never pay for the lookup."""
        if not any(
            is_prefiller_role(getattr(server, "role", None))
            and getattr(server, "group_id", None)
            for server in available
        ):
            return set()
        return self._shared_pool_groups()

    def _shared_pool_groups(self) -> set[str]:
        from router.repositories.servers import ServerRepository

        try:
            return ServerRepository.shared_pool_groups()
        except Exception as e:
            # Unknown composition must not assume RDMA: no shared pools means
            # every prefiller keeps its own KV (per-server affinity), the
            # safe degradation.
            logger.error("[PrefixCachePreble] shared-pool lookup failed: %s", e)
            return set()

    def _winning_scope(
        self, available: Sequence[Any], match: _PrefixMatch, shared_groups: set[str]
    ) -> str | None:
        """group_id of the winning cluster, or None when standalone/cold wins.

        Ties prefer the cluster: its KV is pullable by any member via RDMA.
        Clusters tied on the best ratio win randomly (issue #318): a fixed
        winner would keep the lowest-id cluster permanently busier.
        """
        if not match.cluster_ratios:
            return None
        best_ratio = max(match.cluster_ratios.values())
        if best_ratio <= self.secondary_match_threshold:
            return None
        if self._best_standalone_ratio(available, match, shared_groups) > best_ratio:
            return None
        return random.choice(
            [group for group, ratio in match.cluster_ratios.items() if ratio == best_ratio]
        )

    def _best_standalone_ratio(
        self, available: Sequence[Any], match: _PrefixMatch, shared_groups: set[str]
    ) -> float:
        return max(
            (
                match.server_match_ratios.get(server.id, 0.0)
                for server in available
                if not self._is_cluster_prefiller(server, shared_groups)
            ),
            default=0.0,
        )

    def _is_small_request(self, context: ServerSelectionContext) -> bool:
        """True when the parse-time estimate is a known, small token count
        (0 = uncountable/unknown body, never small — same convention as
        AutoRouteAlgorithm.should_route_small_request)."""
        estimate = int(getattr(context, "estimate_tokens", 0) or 0)
        return 0 < estimate < self.SMALL_REQUEST_TOKEN_LIMIT

    def _is_cached_class(
        self, available: Sequence[Any], match: _PrefixMatch, shared_groups: set[str]
    ) -> bool:
        """True when any scope's best ratio exceeds the primary threshold:
        holder-first placement (local DRAM) beats the small-request lane."""
        best_cluster = max(match.cluster_ratios.values(), default=0.0)
        return (
            best_cluster > self.primary_match_threshold
            or self._best_standalone_ratio(available, match, shared_groups)
            > self.primary_match_threshold
        )

    def _choose_small_p_tier(self, available: Sequence[Any]):
        """Least-loaded prefix-prefiller for a small partial/cold request.

        Small requests (< SMALL_REQUEST_TOKEN_LIMIT estimated tokens) are
        treated as cached-class traffic and placed on the p-tier so they do
        not queue behind long new prefills on n-prefillers. Ranks on the
        decode-floored effective view (candidates may span clusters) and
        skips #247-overloaded members. Returns None when the tier is empty,
        fully overloaded, or already attempted — callers then keep the
        pre-existing partial/cold placement.
        """
        own_loads, effective_loads = self._load_views(available)
        tier = [s for s in available if self._server_role(s) == "prefix-prefiller"]
        while tier:
            candidate = self._pick_least_loaded(tier, effective_loads)
            if not self._is_overloaded(candidate, own_loads, effective_loads):
                return candidate
            tier = [s for s in tier if s is not candidate]
        return None

    def _choose_within_cluster(
        self,
        available: Sequence[Any],
        match: _PrefixMatch,
        scope_group: str,
        shared_groups: set[str],
    ):
        group_servers = [
            server
            for server in available
            if self._is_cluster_prefiller(server, shared_groups)
            and server.group_id == scope_group
        ]
        match.scope_ratio = match.cluster_ratios[scope_group]
        match.scope_request_id = match.cluster_request_ids.get(scope_group)
        # Every member with an entry on this text shares the one pool the
        # placement draws its KV from: a pool that lost the KV makes all of
        # their claims equally stale. Evicting only the argmax writer left a
        # busy n-prefiller's older entry alive, and the conversation alternated
        # holder -> p-switch -> miss forever (#363 review).
        match.scope_server_ids = [
            server.id
            for server in group_servers
            if match.server_match_ratios.get(server.id, 0.0) > 0
        ]
        if match.scope_ratio > self.primary_match_threshold:
            origin = self._scope_origin_server(available, match, scope_group)
            selected = self._choose_cached(available, match, group_servers, origin)
        else:
            selected = self._choose_partial(available, group_servers)
        if selected is None:
            return None
        if not any(server is selected for server in group_servers):
            # The #247 escape ladder left the winning cluster: KV pools are
            # per-cluster, so this placement reuses none of the scope's KV.
            # Drop the scope state so the recorded (prefix_cache, last_match)
            # pair describes the selected server's own entry and the row
            # counts as a new prefill on it (issue #346).
            match.scope_ratio = None
            match.scope_request_id = None
            match.scope_server_ids = None
            match.delivery = None
            match.switched_from = None
            return selected
        # Local DRAM beats RDMA: delivery is "local" only when the selected
        # server itself holds the prefix.
        own_ratio = match.server_match_ratios.get(selected.id, 0.0)
        match.delivery = "local" if own_ratio > self.primary_match_threshold else "rdma"
        if match.switched_from == selected.id:
            # The escape ladder landed back on the busy holder (it is still
            # the least-loaded n-prefiller): not an actual switch.
            match.switched_from = None
        return selected

    def _choose_cached(
        self,
        available: Sequence[Any],
        match: _PrefixMatch,
        group_servers: list[Any],
        origin: Any | None,
    ):
        """Cached class: the holder that processed the conversation's latest
        turn keeps the request, served from its local DRAM (issue #358).

        Holders — n- and p-prefillers alike — are tried in affinity order
        (``_ordered_holders``) and the first one neither running a new
        prefill nor #247-overloaded takes the request. The order is
        role-agnostic: once a conversation's latest turn ran on a
        prefix-prefiller, that p-prefiller keeps the conversation over an
        idle n-prefiller holder; a p never counts as busy (it runs no new
        prefills) and sheds a conversation only when #247-overloaded. The
        n-to-p move stays where it was (issue #276): a busy n-prefiller
        holder switches the request to a same-cluster p-prefiller.

        Only when every holder is busy with a new prefill or overloaded does
        the #276 ladder run, anchored on the highest-affinity busy holder: it
        keeps the request while below its #247 threshold when the cluster has
        no p-prefiller, otherwise it is marked as switched away from and the
        cluster-first #247 escape takes over (p-prefillers, then
        n-prefillers, then global). Within-cluster comparisons rank on the
        prefill-side own load view (issue #339): the #331 decode floor is
        identical for every same-cluster prefiller, so it cancels here and
        only flattens the ranking.
        """
        own_loads, effective_loads = self._load_views(available)
        holders = self._ordered_holders(
            [
                server
                for server in group_servers
                if match.server_match_ratios.get(server.id, 0.0) > self.primary_match_threshold
            ],
            match,
            own_loads,
        )
        busy_ids = self._busy_new_prefill_ids(holders)
        busy_fallback: tuple[int, Any, bool] | None = None
        for index, holder in enumerate(holders):
            overloaded = self._is_overloaded(holder, own_loads, effective_loads)
            if holder.id not in busy_ids:
                if not overloaded:
                    match.holder_rank = index
                    return holder
                continue
            if busy_fallback is None:
                busy_fallback = (index, holder, overloaded)
        if busy_fallback is not None:
            index, holder, overloaded = busy_fallback
            if not any(self._server_role(s) == "prefix-prefiller" for s in group_servers):
                if not overloaded:
                    # Split disabled for this cluster: stay on the holder.
                    match.holder_rank = index
                    return holder
                logger.info(
                    "[PrefixCachePreble] holder server_id=%s overloaded with "
                    "no same-cluster p-prefiller; escaping globally",
                    holder.id,
                )
            else:
                match.switched_from = holder.id
                logger.info(
                    "[PrefixCachePreble] holder server_id=%s has a new prefill "
                    "in flight; switching to a same-cluster prefix-prefiller "
                    "sharing the longest base_url prefix with origin "
                    "server_id=%s",
                    holder.id,
                    getattr(origin, "id", None),
                )
        elif holders:
            logger.info(
                "[PrefixCachePreble] cached holder server_id=%s overloaded; "
                "escaping",
                holders[0].id,
            )
        return self._cached_escape(
            available, group_servers, own_loads, effective_loads, origin, match
        )

    def _cached_escape(
        self,
        available: Sequence[Any],
        group_servers: list[Any],
        own_loads: dict[int, float],
        effective_loads: dict[int, float],
        origin: Any | None,
        match: _PrefixMatch,
    ):
        """#247 escape for the cached class, cluster-first: same-cluster
        p-prefillers, then same-cluster n-prefillers, then non-p servers
        globally — a fresh prefill never lands on a p-prefiller while a live
        prefiller exists (issue #276). The p-tier ranks by kv-pool affinity:
        the longest base_url prefix shared with the origin (the writer of
        the scope's argmax entry — kv pools can be finer than the cluster,
        e.g. per-host pools, so only a p-prefiller in the origin's pool can
        pull its cached blocks), least-loaded among equal-prefix ties.
        Tiers rank on the prefill-side own load view (issue #339): the
        shared decode floor would flatten them into a tie that can land
        back on the busy holder."""
        for role in ("prefix-prefiller", "prefiller"):
            tier = [s for s in group_servers if self._server_role(s) == role]
            if not tier:
                continue
            if role == "prefix-prefiller":
                candidate = self._pick_pool_affine(tier, origin, own_loads)
            else:
                candidate = self._pick_least_loaded(tier, own_loads)
            if candidate is not None and not self._is_overloaded(
                candidate, own_loads, effective_loads
            ):
                if role == "prefix-prefiller" and origin is not None:
                    match.origin_server_id = origin.id
                    match.origin_prefix_len = self._common_prefix_len(
                        getattr(origin, "base_url", "") or "",
                        getattr(candidate, "base_url", "") or "",
                    )
                return candidate
        logger.info(
            "[PrefixCachePreble] cached cluster exhausted; falling back to "
            "least loaded server"
        )
        # Global fallback re-ranks on the decode-floored view (#331): a
        # decode-saturated cluster must not look idle against other scopes.
        return self._choose_new(available, effective_loads)

    @staticmethod
    def _scope_origin_server(
        available: Sequence[Any], match: _PrefixMatch, scope_group: str
    ) -> Any | None:
        """Server that wrote the winning scope's argmax cache entry: the
        request recorded as last_match ran on it, so when kv pools are
        finer than the cluster (e.g. per-host pools) its base_url anchors
        the p-prefiller tier's pool affinity."""
        origin_id = match.cluster_server_ids.get(scope_group)
        if origin_id is None:
            return None
        return next((server for server in available if server.id == origin_id), None)

    @staticmethod
    def _common_prefix_len(a: str, b: str) -> int:
        """Character length of the longest common prefix of two strings."""
        length = 0
        for ca, cb in zip(a, b):
            if ca != cb:
                break
            length += 1
        return length

    def _pick_pool_affine(
        self,
        tier: Sequence[Any],
        origin: Any | None,
        load_counts: dict[int, float],
    ) -> Any | None:
        """Least-loaded member of the p-tier sharing the longest base_url
        prefix with the origin server. Equal-prefix ties fall back to plain
        least-loaded, as does a missing origin (or a blank base_url) — the
        pre-existing cluster-wide behavior."""
        if not tier or origin is None:
            return self._pick_least_loaded(tier, load_counts)
        origin_url = getattr(origin, "base_url", "") or ""
        if not origin_url:
            return self._pick_least_loaded(tier, load_counts)
        prefix_lens = {
            server.id: self._common_prefix_len(
                origin_url, getattr(server, "base_url", "") or ""
            )
            for server in tier
        }
        best_len = max(prefix_lens.values())
        return self._pick_least_loaded(
            [server for server in tier if prefix_lens[server.id] == best_len],
            load_counts,
        )

    def _choose_partial(self, available: Sequence[Any], group_servers: list[Any]):
        """Partial class (secondary < ratio <= primary): new-style placement,
        but inside the argmax cluster so the partial KV is pulled via RDMA
        instead of recomputed on a server outside the pool. The #247 escape
        applies here too: an overloaded cluster sheds partials to the global
        least-loaded pool instead of queueing them behind its prefillers.
        The in-cluster n-prefiller ranks on the prefill-side own load view
        (issue #339), like the cached class."""
        own_loads, effective_loads = self._load_views(available)
        n_in_cluster = [s for s in group_servers if self._server_role(s) == "prefiller"]
        if n_in_cluster:
            candidate = self._pick_least_loaded(n_in_cluster, own_loads)
            if not self._is_overloaded(candidate, own_loads, effective_loads):
                return candidate
            logger.info(
                "[PrefixCachePreble] partial cluster overloaded; falling back "
                "to least loaded server"
            )
        return self._choose_new(available, effective_loads)

    def _choose_new(self, available: Sequence[Any], load_counts: dict[int, float] | None = None):
        """Cold/new class: p-prefillers are reserved for prefix-cached traffic
        and never take new requests, even when all n-prefillers are busy and
        the p-prefillers idle (issue #276) — the only exception is the
        small-request lane (SMALL_REQUEST_TOKEN_LIMIT), which routes short
        prompts onto the p-tier before this runs. Everything else —
        n-prefillers and mixed servers — competes on plain least-loaded. Also
        the escape target for unclassifiable and overload paths, so a fresh
        prefill never lands on a p-prefiller while a live prefiller exists."""
        if load_counts is None:
            load_counts = self._load_counts(available)
        non_p = [s for s in available if self._server_role(s) != "prefix-prefiller"]
        if non_p:
            return self._pick_least_loaded(non_p, load_counts)
        return self._pick_least_loaded(available, load_counts)

    def _choose_standalone(self, available: Sequence[Any], match: _PrefixMatch):
        """Server-based selection for scopes without the cluster split (mixed
        servers, blank-group prefillers, and prefillers of groups without the
        p/n split — no intra-cluster KV transfer, so only the holder's own
        DRAM can serve a cached/partial request). Holders are tried in
        affinity order (issue #358, ``_ordered_holders``) — the one that
        processed the latest request first, whatever its load — and the #247
        escape fires only once every holder is overloaded."""
        holders = match.cached_matches or [
            server for server in available
            if match.server_match_ratios.get(server.id, 0.0) > self.secondary_match_threshold
        ]
        if not holders:
            return self._choose_new(available)
        load_counts = self._load_counts(available)
        ordered = self._ordered_holders(holders, match, load_counts)
        for index, holder in enumerate(ordered):
            if not self._is_overloaded(holder, load_counts, load_counts):
                match.holder_rank = index
                return holder
        logger.info(
            "[PrefixCachePreble] cached server_id=%s overloaded; "
            "falling back to least loaded server",
            ordered[0].id,
        )
        # Escape over non-p servers only: p-prefillers hold none of this
        # standalone's KV, so landing there would be a full new prefill
        # on a reserved p-prefiller (issue #276).
        return self._choose_new(available, load_counts)

    @staticmethod
    def _rid_order(rid: Any) -> float:
        """Recency key of a cache entry's request id (see ``rid_order``)."""
        return rid_order(rid)

    def _ordered_holders(
        self,
        holders: Sequence[Any],
        match: _PrefixMatch,
        load_counts: dict[int, float],
    ) -> list[Any]:
        """Holders sorted by conversation affinity, not by load (issue #358).

        Switching a conversation to another server that holds the same
        prefix makes that server pull the KV it lacks from the one that
        served the latest turn (RDMA) — for long contexts that transfer
        costs far more than queueing on the latest holder. Order:

        1. longest matched prefix — the server that processed the
           conversation's latest turn;
        2. most recent entry (highest requests.id) — the server that
           processed the last request among equal-length holders;
        3. least loaded — only for holders indistinguishable by affinity.

        Role-agnostic on purpose: a prefix-prefiller that served the latest
        turn outranks an idle prefiller holder. Callers skip holders that
        cannot take the request, so this order is a preference, not a pin.
        """
        return sorted(
            holders,
            key=lambda server: (
                -match.server_match_ratios.get(server.id, 0.0),
                -self._rid_order(match.server_match_request_ids.get(server.id)),
                self._normalized_load(server, load_counts),
            ),
        )

    def _busy_new_prefill_ids(self, servers: Sequence[Any]) -> set[int]:
        """Ids of the n-prefillers among ``servers`` that already run a new
        (non-cached) prefill in flight — processing rows still in their
        prefill phase on the server with a dispatch-time classification <=
        the primary threshold — in one count query for the whole set.
        p-prefillers never qualify: they take no new requests."""
        targets: list[str] = []
        own_targets: dict[int, list[str]] = {}
        for server in servers:
            if self._server_role(server) != "prefiller":
                continue
            # Both target formats (issue #310): plain while the base_url is
            # unique, #s<id>-qualified once several active rows share it.
            # Asking for both keeps this DB-free for the provider path and
            # tolerant of the duplication-set TTL window.
            own = [f"P: {plain_target(server)}", f"P: {qualified_target(server)}"]
            own_targets[server.id] = own
            targets.extend(own)
        if not targets:
            return set()
        counts = self._new_prefill_counts(targets)
        return {
            server_id
            for server_id, own in own_targets.items()
            if any(counts.get(target, 0) > 0 for target in own)
        }

    def _new_prefill_counts(self, targets: list[str]) -> dict[str, int]:
        if self.new_prefill_provider is not None:
            return self.new_prefill_provider(targets)
        from router.repositories.servers import ServerRepository

        return ServerRepository.count_new_prefills_by_targets(
            targets, max_prefix_cache=self.primary_match_threshold
        )

    def _is_overloaded(
        self,
        server: Any,
        own_loads: dict[int, float],
        effective_loads: dict[int, float],
    ) -> bool:
        """#247 escape gate (issue #339).

        weight doubles as the server's suggested workload: escape cache
        affinity only when the affinity-matched server is at or above its
        weight AND a materially lighter server exists (load > 2x the
        lightest one). The condition holds on either load view:

        - own (prefill-side, no #331 decode floor): every same-cluster
          prefiller shares one floor, so on the effective view alone the
          lightest sibling is floored to ~the busy holder's load and the
          escape can never fire (issue #339: weight-4 prefillers at workload
          8-9 kept taking cached requests while siblings sat at 1).
        - effective (decode-floored): a decode-saturated cluster still sheds
          affinity when a materially lighter server exists elsewhere (#331).
        """
        weight = effective_weight(server)
        own = own_loads.get(server.id, 0)
        if own >= weight and own > min(own_loads.values(), default=0) * 2:
            return True
        effective = effective_loads.get(server.id, 0)
        return effective >= weight and effective > min(effective_loads.values(), default=0) * 2

    def on_response(self, server: Any, context: ServerSelectionContext, status_code: int) -> None:
        if not 200 <= status_code < 300 or self._redis_client is None:
            return
        # Reuse choose()'s extracted text and hashes for the same body instead
        # of re-parsing and re-hashing the whole request (Action 4).
        request_chars, prefix_data = self._prefix_work_for_context(context)
        if not request_chars or not prefix_data:
            return

        model_key = context.model_name or str(context.model_id or "")
        misses = self._consecutive_misprediction(context)
        if misses is not None:
            # Evict instead of writing: a fresh entry for the selected server
            # would steer the conversation's next turn right back here.
            self._evict_matched_entry(model_key, prefix_data, request_chars, context, misses)
            return
        raw_cache_time = getattr(server, "cache_time", 3600)
        cache_time = 3600 if raw_cache_time is None else int(raw_cache_time)
        self._write_prefix_entries(
            model_key, prefix_data, str(server.id), cache_time, context.request_id
        )

    def on_external_response(
        self, key: Any, context: ServerSelectionContext, status_code: int, model_name: str | None = None
    ) -> None:
        """Record a successful external request's key as the holder of the
        request's prefix (issue #373), under a ``k<id>`` field next to the
        server ids in the same hash. The provider routes by prefix cache per
        API key, so the conversation's next turn must go out with the same
        key; ``prefix_holder`` finds it again. ``model_name`` is the policy's
        router-facing name — the key the lookup uses; the selection's own
        model name is empty for a provider-only name. Internal selection
        never reads these fields (it looks up its own server id), and the
        #362 eviction removes only its own ids, so a key entry lives until it
        expires.
        """
        if not 200 <= status_code < 300 or self._redis_client is None:
            return
        key_id = getattr(key, "id", None)
        if key_id is None:
            return
        request_chars, prefix_data = self._prefix_work_for_context(context)
        if not request_chars or not prefix_data:
            return
        model_key = model_name or self._model_key(context)
        ttl = int(APP_CONFIG.get("external", {}).get("prefix_cache_ttl_seconds", 3600))
        self._write_prefix_entries(model_key, prefix_data, external_key_field(key_id), ttl, context.request_id)

    def _write_prefix_entries(
        self,
        model_key: str,
        prefix_data: list[tuple[str, int]],
        field: str,
        cache_time: int,
        request_id: Any,
    ) -> None:
        cache_time = 3600 if cache_time is None else int(cache_time)
        field_value = json.dumps({"exp": time.time() + cache_time, "rid": request_id})
        try:
            # transaction=False: same reason as the read probes — the write
            # batch is 2x the block count and must not run as one atomic
            # MULTI/EXEC block that freezes Redis for every other request.
            pipe = self._redis_client.pipeline(transaction=False)
            for prefix_hash, _ in prefix_data:
                key = self._cache_key(model_key, prefix_hash)
                pipe.hset(key, field, field_value)
                pipe.expire(key, cache_time)
            pipe.execute()
        except Exception as e:
            logger.error("[PrefixCachePreble] Redis HSET failed: %s", e)

    def _consecutive_misprediction(
        self, context: ServerSelectionContext
    ) -> tuple[tuple[float, float], tuple[float, float]] | None:
        """Issue #362: both this request and the one that wrote its matched
        entry (last_match) mispredicted — predicted hit ratio above
        EVICTION_PREDICTED_HIT_THRESHOLD, actual ratio (final_prefix_cache /
        input_token_cnt) below EVICTION_ACTUAL_HIT_THRESHOLD.

        Returns ``((predicted, actual) of this request, (predicted, actual)
        of last_match)`` when consecutive, else None. Cheap-to-expensive:
        the predicted gate is in-memory (cold and partial requests never
        touch the DB), this request's record is read before the previous
        one, and any undefined ratio — no last_match, unknown id, not a
        success, zero input tokens — counts as "not a misprediction".
        """
        if context.prefix_cache <= self.EVICTION_PREDICTED_HIT_THRESHOLD:
            return None
        last_match = context.last_match
        if last_match is None or last_match == context.request_id:
            return None
        from router.repositories.requests import RequestRepository

        current = RequestRepository.prefix_hit_outcome(context.request_id)
        if not self._is_misprediction(current):
            return None
        previous = RequestRepository.prefix_hit_outcome(last_match)
        if not self._is_misprediction(previous):
            return None
        return current, previous

    def _is_misprediction(self, outcome: tuple[float, float] | None) -> bool:
        if outcome is None:
            return False
        predicted, actual = outcome
        return (
            predicted > self.EVICTION_PREDICTED_HIT_THRESHOLD
            and actual < self.EVICTION_ACTUAL_HIT_THRESHOLD
        )

    def _evict_matched_entry(
        self,
        model_key: str,
        prefix_data: list[tuple[str, int]],
        request_chars: str,
        context: ServerSelectionContext,
        misses: tuple[tuple[float, float], tuple[float, float]],
    ) -> None:
        """Remove the winning scope's entries for the matched prefix instead
        of writing this request's entry (issue #362), so the conversation's
        next turn is routed as brand-new.

        Scope-wide, never key-wide — ``HDEL`` of the scope's fields, never
        ``DEL`` of the key: the first blocks (system prompt, tool
        definitions) are shared by every conversation of a client, and only
        this scope's entries misled this conversation; other servers' entries
        for the same blocks stay valid for their own conversations. Within
        the scope every member with an entry goes (``matched_server_ids``),
        not just the argmax writer: a shared-pool cluster draws the KV it
        reuses from one pool, so when both the holder and a p-switch target
        missed, every member's claim on this prefix is equally stale — and a
        surviving older entry (the busy n-prefiller's, say) would re-anchor
        the conversation on the very next turn (#363 review). Only blocks
        inside the matched prefix lose their fields, so a longer entry
        another conversation wrote on the same server is left alone, and
        each affected server keeps the monotonicity the read-side binary
        search assumes (no entry at any block of the matched prefix). The
        selected server's fresh entry is not written either (the caller
        returns before the HSET).
        """
        server_ids = context.matched_server_ids
        if not server_ids:
            # Cannot happen with a recorded last_match (its scope's holders
            # are always set alongside); if it ever does, say so instead of
            # dropping the write without a trace.
            logger.warning(
                "[PrefixCachePreble] consecutive cache miss request_id=%s names no "
                "scope holder; nothing evicted and no entry written",
                context.request_id,
            )
            return
        fields = [str(server_id) for server_id in server_ids]
        # prefix_cache is prefix_data[index][1] / len(request_chars) at the
        # winning block index (scope ratio on cluster paths); recover that
        # block count, with a slack for the round trip through the ratio.
        matched_chars = context.prefix_cache * len(request_chars) + 0.5
        try:
            pipe = self._redis_client.pipeline(transaction=False)
            for prefix_hash, char_len in prefix_data:
                if char_len <= matched_chars:
                    pipe.hdel(self._cache_key(model_key, prefix_hash), *fields)
            pipe.execute()
        except Exception as e:
            logger.error("[PrefixCachePreble] Redis HDEL failed: %s", e)
            return
        (predicted, actual), (prev_predicted, prev_actual) = misses
        logger.info(
            "[PrefixCachePreble] consecutive cache miss: request_id=%s predicted=%.4f "
            "actual=%.4f, last_match=%s predicted=%.4f actual=%.4f; removed server_ids=%s "
            "entries on the matched prefix (%d chars, model=%s) so the next turn is routed as new",
            context.request_id, predicted, actual, context.last_match,
            prev_predicted, prev_actual, list(server_ids), int(matched_chars), model_key,
        )
        if context.request_id:
            append_request_log(context.request_id, json.dumps({
                "event": "prefix_cache_evicted",
                "model_key": model_key,
                "server_ids": list(server_ids),
                "last_match": context.last_match,
                "predicted": round(predicted, 4),
                "actual": round(actual, 4),
                "last_match_predicted": round(prev_predicted, 4),
                "last_match_actual": round(prev_actual, 4),
            }, ensure_ascii=False))

    def _get_prefix_hashes(self, text: str) -> list[tuple[str, int]]:
        results = []
        h = hashlib.sha256()
        block_size = self.prefix_block_chars
        for i in range(0, len(text), block_size):
            block = text[i : i + block_size]
            if not block:
                break
            h.update(block.encode("utf-8"))
            results.append((h.hexdigest(), i + len(block)))
        
        # Ensure we always include the full text if not already included by block alignment
        if len(text) % block_size != 0:
            # This is slightly tricky with incremental hashing if we already updated it.
            # But the loop above already handles it!
            # If text length is 10 and block is 8:
            # i=0: block = text[0:8], i+len(block) = 8
            # i=8: block = text[8:10], i+len(block) = 10
            # So the full text IS included.
            pass
        return results

    def _log_connection_counts(self, available: Sequence[Any], load_counts: dict[int, int]) -> None:
        logger.info("[PrefixCachePreble] connection counts per server:")
        for server in available:
            count = load_counts.get(server.id, 0)
            logger.info(
                "  server_id=%-6d base_url=%-40s connections=%d",
                server.id, server.base_url, count,
            )

    def _load_counts(self, available: Sequence[Any]) -> dict[int, float]:
        """Effective (decode-floored) load view — see ``_load_views``."""
        return self._load_views(available)[1]

    def _load_views(
        self, available: Sequence[Any]
    ) -> tuple[dict[int, float], dict[int, float]]:
        """Both selection load views in one pass (issue #339).

        Returns ``(own_loads, effective_loads)``:

        - own: the prefill-side view. Mixed servers report their base
          workload; a prefiller reports its own ``workload`` with no decode
          floor. Within a cluster the floor is a constant offset (identical
          for every member after weight normalization), so it cancels in
          pairwise comparisons — the #247 escape gate and the within-cluster
          least-loaded ranking use this view, where the floor would only
          flatten siblings into one tie (issue #339).
        - effective: the #331 view. A prefiller reports the bottleneck of
          its two sides, prefill and decode — ``max(own workload,
          decoder_avg * own weight)`` — so the later ``/ weight``
          normalization (LeastConnectionServerChooser._normalized_load)
          yields ``max(own/weight, avg(D.workload/D.weight))``: each side
          normalized by its own capacity exactly once (#331). Used for
          cross-scope ranking (the global ``_choose_new`` fallback), where
          it keeps a decode-saturated cluster from looking idle. Decoders
          are never in the candidate set (they hold no prefix cache and are
          chosen later).
        """
        base = super()._load_counts(available)
        own_loads = dict(base)
        effective_loads = dict(base)
        prefillers = [s for s in available if is_prefiller_role(getattr(s, "role", None))]
        if not prefillers:
            return own_loads, effective_loads
        for server in prefillers:
            own_loads[server.id] = int(getattr(server, "workload", 0) or 0)
        decoder_avgs = self._cluster_decoder_avgs()
        floored = []
        for server in prefillers:
            floor = decoder_avgs.get(getattr(server, "group_id", None), 0)
            effective_loads[server.id] = max(
                own_loads[server.id], floor * effective_weight(server)
            )
            if effective_loads[server.id] != own_loads[server.id]:
                floored.append(server)
        if floored:
            # The workload column and the chooser's effective view diverge
            # here — exactly the #339 blind spot, so make it visible.
            logger.info(
                "[PrefixCachePreble] decode floor active: %s",
                ", ".join(
                    f"server_id={s.id} own={own_loads[s.id]} "
                    f"effective={effective_loads[s.id]}"
                    for s in floored
                ),
            )
        return own_loads, effective_loads

    @staticmethod
    def _cluster_decoder_avgs() -> dict[str, float]:
        from router.repositories.servers import ServerRepository

        return ServerRepository.cluster_decoder_avg_load(ServerRepository.list_all_online())

    def _prefix_chars_from_body(self, body: bytes) -> str:
        text = self._text_from_body(body)
        return text[: self.max_prefix_chars]

    def _tokens_from_body(self, body: bytes) -> str:
        return self._prefix_chars_from_body(body)

    def _prefix_work_for_context(
        self, context: ServerSelectionContext
    ) -> tuple[str, list[tuple[str, int]]]:
        """Extract and hash the prefix text for a request, exactly once.

        The (body, text, hashes) triple is cached on the context so
        on_response() — which runs after a possibly long stream on the same
        context — reuses choose()'s JSON parse and hash pass instead of
        repeating them. The body-bytes guard makes the cache safe across the
        retry loop: a rewritten body (model resolution, decode recompute)
        produces a cache miss and a fresh extraction.
        """
        cached = getattr(context, "_prefix_cache_work", None)
        if cached is not None and cached[0] == context.body:
            return cached[1], cached[2]
        request_chars = self._prefix_chars_for_context(context)
        prefix_data = self._get_prefix_hashes(request_chars) if request_chars else []
        context._prefix_cache_work = (context.body, request_chars, prefix_data)
        return request_chars, prefix_data

    def _prefix_chars_for_context(self, context: ServerSelectionContext) -> str:
        body_data = getattr(context, "body_data", None)
        if isinstance(body_data, dict):
            text = self._text_from_body(context.body, body_data)
        else:
            text = self._text_from_body(context.body)
        return text[: self.max_prefix_chars]

    @staticmethod
    def _text_from_body(body: bytes, parsed_data: dict | None = None) -> str:
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            return ""
        if isinstance(parsed_data, dict):
            rendered = PrefixCachePrebleServerChooser._text_from_data(parsed_data)
            return rendered if rendered is not None else text
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return text
        if not isinstance(data, dict):
            return text
        rendered = PrefixCachePrebleServerChooser._text_from_data(data)
        return rendered if rendered is not None else text

    @staticmethod
    def _text_from_data(data: dict) -> str | None:
        """Render the prompt text from an already-parsed JSON object.

        Returns None when the object renders no section (callers fall back to
        the raw body text, preserving the pre-existing behavior).
        """
        # Section order mirrors how serving-side chat templates lay out the
        # rendered prompt (GLM-5.2 / DeepSeek-V4-Flash / Qwen3.6): generation
        # options, then tool definitions, then the messages. vLLM prefix-cache
        # blocks are chained from token 0, so any drift the template renders
        # but this text omits produces a false high match ratio.
        sections = []
        options = {
            key: data[key]
            for key in ("reasoning_effort", "response_format", "chat_template_kwargs")
            if key in data
        }
        if options:
            sections.append("options: " + json.dumps(options, ensure_ascii=False))

        tools = data.get("tools")
        if isinstance(tools, list) and tools:
            tool_lines = [
                json.dumps(tool, ensure_ascii=False) if isinstance(tool, dict) else str(tool)
                for tool in tools
            ]
            sections.append("tools:\n" + "\n".join(tool_lines))

        messages = data.get("messages")
        if isinstance(messages, list):
            parts = []
            for message in messages:
                if not isinstance(message, dict):
                    continue
                role = message.get("role") or ""
                content = PrefixCachePrebleServerChooser._message_content_text(message.get("content"))
                tool_calls = PrefixCachePrebleServerChooser._tool_calls_text(message.get("tool_calls"))
                turn_text = content + tool_calls
                if turn_text:
                    parts.append(f"{role}: {turn_text}" if role else turn_text)
            if parts:
                sections.append("\n".join(parts))

        if sections:
            return "\n".join(sections)

        prompt = data.get("prompt")
        if isinstance(prompt, str):
            return prompt
        if isinstance(prompt, list):
            return "\n".join(item for item in prompt if isinstance(item, str))
        return None

    @staticmethod
    def _message_content_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict) and item.get("type"):
                    # Non-text parts (images, audio, ...) still change the
                    # rendered prompt via template placeholders or reminders.
                    parts.append(f"<part:{item['type']}>")
            return "\n".join(parts)
        return ""

    @staticmethod
    def _tool_calls_text(tool_calls: Any) -> str:
        if not isinstance(tool_calls, list) or not tool_calls:
            return ""
        parts = []
        for tool_call in tool_calls:
            if not isinstance(tool_call, dict):
                continue
            function = tool_call.get("function")
            if not isinstance(function, dict):
                function = tool_call
            name = function.get("name") or ""
            arguments = function.get("arguments")
            if isinstance(arguments, dict):
                args_text = json.dumps(arguments, ensure_ascii=False)
            elif isinstance(arguments, str):
                args_text = arguments
            else:
                args_text = ""
            if name or args_text:
                parts.append(f"<tool_call>{name}({args_text})")
        return "".join(parts)

    @staticmethod
    def _float_setting(*values) -> float:
        default = float(values[-1])
        for value in values[:-1]:
            if value is None:
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
        return default

    @staticmethod
    def _int_setting(*values) -> int:
        default = int(values[-1])
        for value in values[:-1]:
            if value is None:
                continue
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
        return default

    @staticmethod
    def _positive_int_setting(*values) -> int:
        setting = PrefixCachePrebleServerChooser._int_setting(*values)
        return max(setting, 1)

    def get_all_model_prefix_ratios(self, body: bytes, model_names: list[str]) -> dict[str, float]:
        request_chars = self._prefix_chars_from_body(body)
        if not request_chars or self._redis_client is None or not model_names:
            return {name: 0.0 for name in model_names}

        prefix_data = self._get_prefix_hashes(request_chars)
        if not prefix_data:
            return {name: 0.0 for name in model_names}

        results = {name: 0.0 for name in model_names}
        best_index = self._best_block_indexes(model_names, prefix_data, request_chars)
        for name, index in best_index.items():
            if index >= 0:
                results[name] = prefix_data[index][1] / len(request_chars)
        return results

    def _best_block_indexes(
        self, model_keys: Sequence[str], prefix_data: list[tuple[str, int]], request_chars: str
    ) -> dict[str, int]:
        """Per model key, the index of the longest prefix block whose hash
        holds any valid entry — server or external key (issue #373).

        Any valid entry at block k implies entries at every smaller
        block-multiple (a successful request writes every block up to its
        length with the same expiry), so log2(n) probes per model replace one
        HGETALL per block. All models share the lattice, so one pipeline per
        round covers every unresolved model. -1 when nothing is cached.
        """
        results = {name: -1 for name in model_keys}
        if not model_keys:
            return results
        now_ts = time.time()
        block_count = len(prefix_data)
        lower = {name: 0 for name in model_keys}
        upper = {name: block_count for name in model_keys}
        active = list(model_keys)
        while active:
            pipe = self._redis_client.pipeline(transaction=False)
            probes: list[tuple[str, int]] = []
            for name in active:
                mid = (lower[name] + upper[name]) // 2
                pipe.hgetall(self._cache_key(name, prefix_data[mid][0]))
                probes.append((name, mid))
            values = self._execute_probe_pipeline(pipe, len(probes))
            next_active: list[str] = []
            for (name, mid), value in zip(probes, values):
                if PrefixCachePrebleServerChooser._has_valid_cached_server(value, now_ts):
                    lower[name] = mid + 1
                    results[name] = mid
                else:
                    upper[name] = mid
                if lower[name] < upper[name]:
                    next_active.append(name)
            active = next_active
        return results

    def _model_key(self, context: ServerSelectionContext) -> str:
        return context.model_name or str(context.model_id or "")

    def prefix_holder(self, context: ServerSelectionContext, model_name: str | None = None) -> PrefixHolder:
        """The longest cached prefix of ``context``'s body for ``model_name``
        (default: the selection's model) across every holder kind (issue #373).

        Uses the same block lattice and binary search as the per-model ratios
        and reads the winning block's hash once to name its holders: numeric
        fields are servers, ``k<id>`` fields external provider keys. The
        external policy decision follows the holder that wrote the most
        recent entry (``PrefixHolder.latest``): the conversation's latest turn
        ran there, so its prefix cache is there. Reuses — and caches — the
        context's prefix work, so the chooser's own probe for an internal
        decision does not rehash the body.
        """
        request_chars, prefix_data = self._prefix_work_for_context(context)
        if not request_chars or not prefix_data or self._redis_client is None:
            return PrefixHolder()
        model_key = model_name or self._model_key(context)
        now_ts = time.time()
        best = self._best_block_indexes([model_key], prefix_data, request_chars)[model_key]
        if best < 0:
            return PrefixHolder()
        value = self._redis_client.hgetall(self._cache_key(model_key, prefix_data[best][0]))
        holder = PrefixHolder(ratio=prefix_data[best][1] / len(request_chars))
        if not isinstance(value, dict):
            return holder
        for field, raw in value.items():
            entry = self._valid_entry(raw, now_ts)
            if entry is None:
                continue
            kind, holder_id = parse_holder_field(field)
            if kind == "server":
                holder.server_request_ids[holder_id] = entry.get("rid")
            elif kind == "key":
                holder.key_request_ids[holder_id] = entry.get("rid")
        return holder

    @staticmethod
    def _valid_entry(field_value: Any, now_ts: float) -> dict | None:
        """One parsed, unexpired cache entry (``{"exp": ..., "rid": ...}``), or
        None for a missing, malformed or expired value."""
        if not isinstance(field_value, (str, bytes)):
            return None
        try:
            entry = json.loads(field_value)
            if now_ts < float(entry.get("exp", 0)):
                return entry
        except (AttributeError, TypeError, ValueError):
            return None
        return None

    @staticmethod
    def _has_valid_cached_server(servers_data: dict[str, str], now_ts: float) -> bool:
        for field_value in servers_data.values():
            if PrefixCachePrebleServerChooser._valid_entry(field_value, now_ts) is not None:
                return True
        return False
