from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from datetime import timedelta

from django.db.models import Count, F, Q, Value
from django.db.models.functions import Greatest, Least
from django.utils import timezone

from router.config import APP_CONFIG
from router.load import effective_weight, decoder_node_key, group_by_node, node_token_load
from router.models import Server, is_prefiller_role
from router.observability.context import get_request_id
from router.observability.request_log import append_request_log
from router.utils.target import (
    PD_PREFILL_PREFIX,
    parse_pd_decode_target,
    parse_pd_prefill_target,
    parse_server_target,
    server_target,
)

# Arbitrary key for the workload-recalculation advisory lock. Only one
# corrector run may hold it at a time so concurrent runs serialize.
_ADVISORY_LOCK_KEY = 8723461

# active_tokens drift below this is float noise, not real drift.
_TOKENS_EPSILON = 1e-6


@dataclass
class _InFlightBuckets:
    """In-flight request counts keyed by the owning server's target string."""

    plain_counts: dict[str, int] = field(default_factory=dict)    # full target string -> count
    prefill_counts: dict[str, int] = field(default_factory=dict)  # prefiller part -> count
    decode_counts: dict[str, int] = field(default_factory=dict)   # decoder part -> count
    decode_tokens: dict[str, float] = field(default_factory=dict)  # decoder part -> input_token_cnt sum


def _in_flight_buckets(qs) -> _InFlightBuckets:
    """Count the in-flight rows per phase bucket. An unbucketed ``"P: "``-prefixed
    row is inside a PD phase transition: dispatch flips task_status before the
    target is rewritten (decode start) or releases the prefiller/decoder while
    the old target lingers (inter-phase, KV-transfer recompute). No server owns
    the row in any of those windows, so it is skipped."""
    buckets = _InFlightBuckets()
    for row in qs.values("target_pod_ip", "task_status", "input_token_cnt"):
        target = row["target_pod_ip"] or ""
        if row["task_status"] == "prefilling":
            part = parse_pd_prefill_target(target)
            if part is not None:
                buckets.prefill_counts[part] = buckets.prefill_counts.get(part, 0) + 1
                continue
        elif row["task_status"] == "decoding":
            part = parse_pd_decode_target(target)
            if part is not None:
                buckets.decode_counts[part] = buckets.decode_counts.get(part, 0) + 1
                buckets.decode_tokens[part] = buckets.decode_tokens.get(part, 0.0) + float(row["input_token_cnt"] or 0)
                continue
        if target.startswith(PD_PREFILL_PREFIX):
            continue
        buckets.plain_counts[target] = buckets.plain_counts.get(target, 0) + 1
    return buckets


class _ServerIndex:
    """Resolves a target part (``base_url`` with an optional ``#s<id>`` suffix) to
    the active server rows owning it: the suffix names the row, a plain base_url
    attributes to every active row on that base_url."""

    def __init__(self, servers: list[Server]):
        self.by_id = {server.id: server for server in servers}
        self.by_url: dict[str, list[Server]] = {}
        for server in servers:
            self.by_url.setdefault(server.base_url, []).append(server)

    def resolve(self, part: str) -> list[Server]:
        base_url, server_id = parse_server_target(part)
        if server_id is not None:
            server = self.by_id.get(server_id)
            return [server] if server is not None else []
        return self.by_url.get(base_url, [])


class ServerRepository:
    @staticmethod
    def list_by_model_id(model_id: int | None, vip: bool | None = None, min_context_window: int = 0) -> list[Server]:
        """Return routable servers: online + (closed or cooldown-expired open/half_open).

        ``vip``: when ``True`` only VIP servers, when ``False`` only non-VIP servers,
        when ``None`` (default) both.
        ``min_context_window``: when > 0, only servers whose context window is
        strictly larger than this (NULL context window is treated as unlimited).
        Used to retry on a larger-window server after a real context overflow.
        """
        now = timezone.now()
        queryset = Server.objects.filter(deleted_at__isnull=True, is_online=True)
        if model_id:
            queryset = queryset.filter(model_id=model_id)
        else:
            queryset = queryset.filter(model_id__isnull=True)
        if vip is True:
            queryset = queryset.filter(vip=True)
        elif vip is False:
            queryset = queryset.filter(vip=False)

        if min_context_window > 0:
            queryset = queryset.filter(Q(context_window__gt=min_context_window) | Q(context_window__isnull=True))
            
        servers = list(queryset.order_by("id"))
        return ServerRepository._filter_routable(servers, now)

    @staticmethod
    def list_all_online() -> list[Server]:
        now = timezone.now()
        servers = list(Server.objects.filter(deleted_at__isnull=True, is_online=True).order_by("id"))
        return ServerRepository._filter_routable(servers, now)

    @staticmethod
    def _filter_routable(servers: list[Server], now) -> list[Server]:
        """Include closed servers always; include open/half_open only if cooldown expired (and transition to half_open).

        A half_open server accepts only a limited number of in-flight probe
        requests (``half_open_probe_limit``) so a recovering node is not
        flooded and re-tripped. In-flight count is approximated by
        ``workload`` (incremented at dispatch, decremented on completion).
        """
        probe_limit = max(
            1,
            int(
                APP_CONFIG.get("load_balancer", {})
                .get("circuit_breaker", {})
                .get("half_open_probe_limit", 1)
            ),
        )
        routable = []
        for s in servers:
            if s.circuit_state == "closed":
                routable.append(s)
            elif s.circuit_state == "open":
                if s.last_state_change_at and (now - s.last_state_change_at).total_seconds() >= s.cooldown_seconds:
                    ServerRepository.transition_to_half_open(s)
                    routable.append(s)
            elif s.circuit_state == "half_open":
                if (s.workload or 0) < probe_limit:
                    routable.append(s)
        return routable

    @staticmethod
    def list_all_active() -> list[Server]:
        return list(Server.objects.filter(deleted_at__isnull=True).order_by("id"))

    @staticmethod
    def mark_checked(server: Server) -> None:
        now = timezone.now()
        Server.objects.filter(id=server.id).update(
            last_checked_at=now,
            updated_at=now,
        )
        server.last_checked_at = now
        server.updated_at = now

    @staticmethod
    def record_failure(server: Server, failure_threshold: int, base_cooldown_seconds: int, max_cooldown_seconds: int) -> None:
        """Increment failure counter. Open the circuit at the threshold; escalate cooldown per recovery cycle, not per failure.

        A server that crashes with many in-flight requests receives one
        ``record_failure`` per casualty. Once the circuit is open, those
        failures describe an outage that was already detected: they must not
        escalate the cooldown or re-stamp ``last_state_change_at``, or a
        single incident maxes the cooldown (issue #300). Escalation happens
        only on state transitions, each guarded by a compare-and-set on the
        current DB state so a stale in-memory snapshot (a request dispatched
        while the server was still healthy) cannot re-apply it.
        """
        now = timezone.now()
        Server.objects.filter(id=server.id).update(
            consecutive_failures=F("consecutive_failures") + 1,
            last_failure_at=now,
            updated_at=now,
        )
        server.consecutive_failures += 1
        server.last_failure_at = now
        server.updated_at = now

        if server.consecutive_failures < failure_threshold:
            return

        vip_demotion = {}
        if server.vip:
            vip_demotion = {"vip": False, "vip_cooldown": None}

        if server.circuit_state == "half_open":
            # A probe request failed: double the cooldown of this recovery cycle.
            new_cooldown = min(server.cooldown_seconds * 2, max_cooldown_seconds)
            updated = Server.objects.filter(id=server.id, circuit_state="half_open").update(
                circuit_state="open",
                last_state_change_at=now,
                cooldown_seconds=Least(F("cooldown_seconds") * 2, Value(max_cooldown_seconds)),
                updated_at=now,
                **vip_demotion,
            )
        else:
            # Threshold crossed from closed: open with the base cooldown. The
            # compare-and-set on "closed" skips rows already open or
            # half_open — those failures are casualties of requests
            # dispatched before the outage was detected, and a half_open row
            # is only re-opened by its own probe failing.
            new_cooldown = base_cooldown_seconds
            updated = Server.objects.filter(id=server.id, circuit_state="closed").update(
                circuit_state="open",
                last_state_change_at=now,
                cooldown_seconds=base_cooldown_seconds,
                updated_at=now,
                **vip_demotion,
            )
        if updated:
            server.circuit_state = "open"
            server.last_state_change_at = now
            server.cooldown_seconds = new_cooldown
            if vip_demotion:
                server.vip = False
                server.vip_cooldown = None

    @staticmethod
    def record_success(server: Server, base_cooldown_seconds: int) -> None:
        """Reset failure counter and close the circuit."""
        now = timezone.now()
        Server.objects.filter(id=server.id).update(
            consecutive_failures=0,
            circuit_state="closed",
            last_state_change_at=now,
            cooldown_seconds=base_cooldown_seconds,
            last_checked_at=now,
            updated_at=now,
        )
        server.consecutive_failures = 0
        server.circuit_state = "closed"
        server.last_state_change_at = now
        server.cooldown_seconds = base_cooldown_seconds
        server.last_checked_at = now
        server.updated_at = now

    @staticmethod
    def increment_workload(server: Server) -> None:
        Server.objects.filter(id=server.id).update(workload=F("workload") + 1)
        server.workload = (server.workload or 0) + 1

    @staticmethod
    def decrement_workload(server: Server) -> None:
        Server.objects.filter(id=server.id, workload__gt=0).update(workload=F("workload") - 1)
        server.workload = max((server.workload or 0) - 1, 0)

    @staticmethod
    def decrement_workload_by_targets(target_counts: dict[str, int]) -> None:
        """Decrement workload for stale requests grouped by target string.

        Qualified targets (``base_url#s<id>``, issue #310 — rows sharing a
        base_url) decrement exactly the row that served those requests;
        plain/legacy targets attribute to every row on that base_url.
        """
        for target, count in target_counts.items():
            if not target or count <= 0:
                continue
            base_url, server_id = parse_server_target(target)
            if server_id is not None:
                Server.objects.filter(id=server_id).update(
                    workload=Greatest(F("workload") - count, Value(0))
                )
            else:
                Server.objects.filter(base_url=base_url).update(
                    workload=Greatest(F("workload") - count, Value(0))
                )

    @staticmethod
    def release_active_tokens_by_targets(target_token_sums: dict[str, float]) -> None:
        """Release stale decode tokens against the exact decoder rows.

        Qualified targets release on the row identified by their ``#s<id>``
        suffix; plain/legacy targets fall back to the row found on that
        base_url (pre-#310 behavior).
        """
        id_targets: dict[int, float] = {}
        url_targets: dict[str, float] = {}
        for target, tokens in target_token_sums.items():
            if not target or tokens <= 0:
                continue
            base_url, server_id = parse_server_target(target)
            if server_id is not None:
                id_targets[server_id] = id_targets.get(server_id, 0.0) + tokens
            elif base_url:
                url_targets[base_url] = url_targets.get(base_url, 0.0) + tokens
        for server_id, tokens in id_targets.items():
            server = Server.objects.filter(id=server_id).first()
            if server is not None:
                ServerRepository.release_active_tokens(server, tokens)
        if url_targets:
            url_servers = {
                s.base_url: s
                for s in Server.objects.filter(base_url__in=list(url_targets.keys()))
            }
            for base_url, tokens in url_targets.items():
                server = url_servers.get(base_url)
                if server is not None:
                    ServerRepository.release_active_tokens(server, tokens)

    # ------------------------------------------------------------------
    # PD disaggregation: decoder load accounting and cluster helpers.
    # active_tokens is a decoder-only load estimate, reserved when a decoder
    # is chosen (after prefill, using the prefiller's exact prompt_tokens)
    # and released when the decode phase finishes. Prefillers are chosen by
    # prefix-cache affinity / workload, never by active_tokens.
    # ------------------------------------------------------------------

    @staticmethod
    def reserve_active_tokens(server: Server, load: float) -> None:
        Server.objects.filter(id=server.id).update(active_tokens=F("active_tokens") + load)
        server.active_tokens = (server.active_tokens or 0.0) + load

    @staticmethod
    def release_active_tokens(server: Server, load: float) -> None:
        Server.objects.filter(id=server.id, active_tokens__gt=0).update(
            active_tokens=Greatest(F("active_tokens") - load, Value(0))
        )
        server.active_tokens = max((server.active_tokens or 0.0) - load, 0.0)

    @staticmethod
    def list_pd_holders(model_id: int | None, vip: bool | None = None, min_context_window: int = 0) -> list[Server]:
        """Routable servers eligible for prefix-cache selection.

        Returns single-node (role='mixed') and prefiller-role servers — both
        styles: ``prefiller`` (n-prefiller) and ``prefix-prefiller``
        (p-prefiller, issue #276). Decoders are never directly routable and
        hold no prefix cache. A mixed server's ``group_id`` is ignored: mixed
        servers are never cluster members.

        A prefiller is included only if its cluster still has at least one
        routable decoder; otherwise the cluster cannot serve a PD request and the
        prefiller is dropped here so the chooser never proposes it.
        """
        servers = ServerRepository.list_by_model_id(model_id, vip=vip, min_context_window=min_context_window)
        prefillers_by_group: dict[str, list[Server]] = {}
        result: list[Server] = []
        for server in servers:
            role = getattr(server, "role", "mixed") or "mixed"
            if role == "mixed":
                result.append(server)
            elif is_prefiller_role(role):
                prefillers_by_group.setdefault(server.group_id or "", []).append(server)
            # decoders are skipped
        if not prefillers_by_group:
            return result
        # Keep a prefiller only when its cluster has a routable decoder.
        decoder_groups = {
            s.group_id
            for s in servers
            if (getattr(s, "role", "mixed") or "mixed") == "decoder"
        }
        for group_id, prefillers in prefillers_by_group.items():
            if group_id in decoder_groups:
                result.extend(prefillers)

        request_id = get_request_id()
        if request_id and prefillers_by_group:
            append_request_log(request_id, json.dumps({
                "event": "pd_holders_list",
                "total_candidates": len(result),
                "mixed_count": sum(1 for s in result if getattr(s, "role", "mixed") == "mixed"),
                "prefiller_count": sum(1 for s in result if is_prefiller_role(getattr(s, "role", None))),
                "n_prefiller_count": sum(1 for s in result if (getattr(s, "role", "mixed") or "mixed") == "prefiller"),
                "p_prefiller_count": sum(1 for s in result if (getattr(s, "role", "mixed") or "mixed") == "prefix-prefiller"),
                "prefiller_groups": sorted(prefillers_by_group.keys()),
                "decoder_groups": sorted(decoder_groups),
            }, ensure_ascii=False))

        return result

    @staticmethod
    def shared_pool_groups() -> set[str]:
        """group_ids whose prefillers share one KV pool (RDMA-transferable).

        Composition rule: the p/n split (issue #276) is the deployment signal
        that a cluster's prefillers transfer KV among themselves, so a group
        is a shared pool iff it has at least one ``prefix-prefiller``.
        Soft-deleted servers do not count; online/circuit state is ignored on
        purpose, so a pool's scope cannot flip while a p-prefiller restarts.
        An all-``prefiller`` group is NOT a shared pool: without the split
        there is no intra-cluster KV transfer, and the chooser treats each
        member as a standalone affinity scope.
        """
        return set(
            Server.objects.filter(deleted_at__isnull=True, role="prefix-prefiller")
            .exclude(group_id__isnull=True)
            .exclude(group_id="")
            .values_list("group_id", flat=True)
        )

    @staticmethod
    def cluster_decoder_avg_load(servers: list[Server]) -> dict[str, float]:
        """Per-cluster average decoder load.

        The decoder side of a PD cluster's load: the mean in-flight decode
        pressure across its decoders, each measured as ``workload / weight``
        (issue #331). Decoders are chosen by ``active_tokens``, not workload,
        so the least-workload decoder says nothing about who serves the next
        request — the average reflects the pressure the next request adds.
        The chooser uses this to floor each prefiller's effective load so a
        decoder-bound cluster is never mistaken for an idle prefiller. Mixed
        servers are ignored here.

        Returns a mapping of ``group_id`` -> average decoder load. Clusters
        with no decoder are omitted.
        """
        # effective_weight lives in the leaf module router/load, so this is a
        # plain module-level import with no cycle (it used to be imported
        # lazily from route_algorithm, which imports this module back).
        decoders: dict[str, list[float]] = {}
        for server in servers:
            role = getattr(server, "role", "mixed") or "mixed"
            if role != "decoder" or not server.group_id:
                continue
            load = int(getattr(server, "workload", 0) or 0) / effective_weight(server)
            decoders.setdefault(server.group_id, []).append(load)
        return {
            group_id: sum(loads) / len(loads)
            for group_id, loads in decoders.items()
        }

    @staticmethod
    def _pick_random_min(servers: list[Server], key) -> Server | None:
        """Least-key server with random tie breaking (issue #318): a plain
        min() would always favor the lowest-id server."""
        if not servers:
            return None
        min_key = min(key(s) for s in servers)
        return random.choice([s for s in servers if key(s) == min_key])

    @staticmethod
    def pick_least_tokens_decoder(group_id: str, attempted_ids: set[int] | None = None) -> Server | None:
        """Pick the routable decoder with the least weight-normalized active_tokens
        among the lightest node(s) of a cluster.

        Node-aware in two steps. Every port of a physical decode server is its
        own row, so the rows are first grouped by node (``load.
        decoder_node_key``: the ``base_url`` host, or its ``/engine/node-$N``
        segment) and the nodes with the least summed ``active_tokens / weight``
        are kept — ``load.node_token_load``; then the least row among them wins
        (random among ties). A per-row ranking alone balances the instances
        but not the machines: a node whose rows take the next requests after
        one of them turns heavy, or one with more live rows, ends up carrying
        far more tokens in total than its peers. With one row per node the two
        steps collapse into the plain per-row pick.
        """
        attempted_ids = attempted_ids or set()
        servers = ServerRepository.list_all_online()
        decoders = [
            s for s in servers
            if (getattr(s, "role", "mixed") or "mixed") == "decoder"
            and s.group_id == group_id
            and s.id not in attempted_ids
        ]
        nodes = group_by_node(decoders)
        node_loads = {node: node_token_load(members) for node, members in nodes.items()}
        lightest = min(node_loads.values(), default=0.0)
        candidates = [
            s for node, members in nodes.items() if node_loads[node] == lightest for s in members
        ]
        chosen = ServerRepository._pick_random_min(
            candidates,
            lambda s: float(getattr(s, "active_tokens", 0.0) or 0.0) / effective_weight(s),
        )
        request_id = get_request_id()
        if request_id:
            all_decoder_ids = sorted(s.id for s in servers if (getattr(s, "role", "mixed") or "mixed") == "decoder" and s.group_id == group_id)
            append_request_log(request_id, json.dumps({
                "event": "pd_decoder_pick",
                "group_id": group_id,
                "attempted_ids": sorted(attempted_ids),
                "all_decoder_ids": all_decoder_ids,
                "available_count": len(decoders),
                "chosen_id": chosen.id if chosen else None,
                # The node view the pick was made on: summed tokens over
                # summed weight per physical server.
                "node_loads": {node: round(load, 1) for node, load in node_loads.items()},
                "chosen_node": decoder_node_key(chosen) if chosen else None,
            }, ensure_ascii=False))
        return chosen

    @staticmethod
    def pick_least_workload_prefiller(group_id: str, attempted_ids: set[int] | None = None) -> Server | None:
        """Pick the routable prefiller (either style) with the least weight-normalized workload in a cluster."""
        attempted_ids = attempted_ids or set()
        servers = ServerRepository.list_all_online()
        prefillers = [
            s for s in servers
            if is_prefiller_role(getattr(s, "role", None))
            and s.group_id == group_id
            and s.id not in attempted_ids
        ]
        return ServerRepository._pick_random_min(
            prefillers, lambda s: int(getattr(s, "workload", 0) or 0) / effective_weight(s)
        )

    @staticmethod
    def count_new_prefills_by_targets(
        target_pod_ips: list[str], max_prefix_cache: float = 0.9
    ) -> dict[str, int]:
        """Count in-flight NEW (non-cached) PD prefills per prefiller target.

        Used by the p/n prefiller split (issue #276) to detect an n-prefiller
        that already has a long new request in its prefill queue, so cached
        requests can be steered to a same-cluster p-prefiller instead of
        queueing behind it.

        WARNING — phase invariant: a PD request's ``target_pod_ip`` equals
        ``"P: {prefiller.base_url}"`` ONLY while it is in the prefill phase;
        decode start rewrites it to ``"P: X -- D: Y"`` (forwarding.paths.pd_disaggregation),
        which the exact-match filter below deliberately excludes — the
        prefiller is already released at that point. Do not change either
        string format without updating this query.

        ``prefix_cache`` holds the request's dispatch-time classification
        (cluster-based match ratio), so ``<= max_prefix_cache`` selects new and
        partial requests — the ones a cached request would queue behind.
        """
        from router.models import RequestRecord
        from router.repositories.requests import is_processing_q

        if not target_pod_ips:
            return {}
        rows = (
            RequestRecord.objects
            .filter(target_pod_ip__in=target_pod_ips)
            .filter(is_processing_q())
            .filter(prefix_cache__lte=max_prefix_cache)
            .values("target_pod_ip")
            .annotate(count=Count("id"))
        )
        return {row["target_pod_ip"]: row["count"] for row in rows}

    @staticmethod
    def recalculate_workload(
        include_offline: bool = False,
        apply: bool = False,
    ) -> tuple[list[dict], list[dict]]:
        """Reconcile ``Server.workload`` (and ``active_tokens``) against
        in-flight requests.

        The authoritative workload for a server is the number of
        ``RequestRecord`` rows with in-flight statuses whose recorded
        target belongs to that server:

        * single-node (role=mixed): ``processing`` rows whose
          ``target_pod_ip`` equals the server's target string — its
          ``base_url``, plus the ``#s<id>`` suffix when several active rows
          share that base_url (issue #310; requests are linked to servers
          by string, not a foreign key);
        * PD prefill: ``prefilling`` rows whose target is
          ``"P: <prefiller>"`` (``parse_pd_prefill_target``);
        * PD decode: ``decoding`` rows whose target is
          ``"P: <prefiller> -- D: <decoder>"`` (``parse_pd_decode_target``,
          which strips any ``" -- KV_TRANS_FAIL"`` suffix). These rows also
          define the decoder's ``active_tokens``: the sum of their
          ``input_token_cnt``, exactly what dispatch reserved.

        PD target parts resolve like ``decrement_workload_by_targets``: a
        ``#s<id>`` suffix names the owning row, a plain part attributes to
        every active row on that base_url. Any in-flight row whose target
        carries the ``"P: "`` prefix but does not parse into a phase bucket
        is inside a dispatch transition window — task_status is flipped
        before the target is rewritten at decode start, or an old target
        lingers after the prefiller/decoder was released — so it belongs to
        no server and is skipped.

        Returns ``(changes, orphans)``: ``changes`` lists every server whose
        stored workload (or ``active_tokens``) differs from the expected
        value, with ``before``/``after`` (plus ``tokens_before``/
        ``tokens_after`` when ``active_tokens`` drifts); ``orphans`` lists
        target strings seen on in-flight records that match no non-deleted
        server, tagged with the phase as ``kind``
        (``processing``/``prefilling``/``decoding``).

        Set ``apply=True`` to persist the corrected values. Uses a PostgreSQL
        advisory lock (a no-op transaction on other backends) that
        serializes concurrent corrector runs ONLY: dispatch-side counter
        mutations (increment/decrement, reserve/release) do not take the
        lock, so a run under live traffic can still race them — most
        notably the finish-then-release gap, where a finished row has left
        the in-flight set but its server has not been decremented yet, and
        the decode-start window, where a decoder was reserved before its
        row became visible as decoding. A ``--fix`` landing in such a
        window writes a transiently wrong value that the next run
        self-heals; prefer running ``--fix`` in a low-traffic window.
        """
        from django.db import connection, transaction

        from router.models import RequestRecord

        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(%s)",
                        [_ADVISORY_LOCK_KEY],
                    )

            from router.repositories.requests import is_processing_q

            qs = (
                RequestRecord.objects
                .filter(target_pod_ip__isnull=False)
                .exclude(target_pod_ip="")
                .filter(is_processing_q())
            )
            buckets = _in_flight_buckets(qs)
            servers = ServerRepository._active_servers(include_offline)
            index = _ServerIndex(servers)
            expected_workload, expected_tokens = ServerRepository._expected_workloads(servers, buckets, index)
            changes = ServerRepository._workload_changes(servers, expected_workload, expected_tokens, apply)
            orphans = ServerRepository._workload_orphans(servers, buckets, index)
            return changes, orphans

    @staticmethod
    def _expected_workloads(
        servers: list[Server], buckets: _InFlightBuckets, index: _ServerIndex
    ) -> tuple[dict[int, int], dict[int, float]]:
        """Expected workload / active_tokens per server id: the PD buckets resolved to
        their owning rows, plus each server's plain (single-node) count."""
        expected_workload = {server.id: 0 for server in servers}
        expected_tokens = {server.id: 0.0 for server in servers}
        for part, count in buckets.prefill_counts.items():
            for server in index.resolve(part):
                expected_workload[server.id] += count
        for part, count in buckets.decode_counts.items():
            for server in index.resolve(part):
                expected_workload[server.id] += count
                expected_tokens[server.id] += buckets.decode_tokens.get(part, 0.0)
        for server in servers:
            expected_workload[server.id] += buckets.plain_counts.get(server_target(server), 0)
        return expected_workload, expected_tokens

    @staticmethod
    def _workload_changes(
        servers: list[Server], expected_workload: dict[int, int], expected_tokens: dict[int, float], apply: bool
    ) -> list[dict]:
        """Every server whose stored workload (or ``active_tokens``) differs from the
        expected value, with before/after; persisted in place when ``apply``."""
        changes: list[dict] = []
        for server in servers:
            tokens_drift = abs(
                float(server.active_tokens or 0.0) - expected_tokens[server.id]
            ) > _TOKENS_EPSILON
            if server.workload == expected_workload[server.id] and not tokens_drift:
                continue
            change = {
                "server_id": server.id,
                "base_url": server.base_url,
                "before": server.workload,
                "after": expected_workload[server.id],
            }
            if tokens_drift:
                change["tokens_before"] = float(server.active_tokens or 0.0)
                change["tokens_after"] = expected_tokens[server.id]
            changes.append(change)
            if apply:
                ServerRepository._apply_workload(server, expected_workload[server.id], expected_tokens[server.id])
        return changes

    @staticmethod
    def _apply_workload(server: Server, workload: int, tokens: float) -> None:
        """Persist the corrected counters on the row and on the in-memory instance."""
        Server.objects.filter(id=server.id).update(workload=workload, active_tokens=tokens)
        server.workload = workload
        server.active_tokens = tokens

    @staticmethod
    def _workload_orphans(servers: list[Server], buckets: _InFlightBuckets, index: _ServerIndex) -> list[dict]:
        """Target strings seen on in-flight records that match no non-deleted server,
        tagged with the phase as ``kind``."""
        known = {server_target(server) for server in servers}
        orphans = [
            {"target_pod_ip": target, "count": count, "kind": "processing"}
            for target, count in buckets.plain_counts.items()
            if target not in known
        ]
        for kind, counts in (("prefilling", buckets.prefill_counts), ("decoding", buckets.decode_counts)):
            orphans.extend(
                {"target_pod_ip": part, "count": count, "kind": kind}
                for part, count in counts.items()
                if not index.resolve(part)
            )
        orphans.sort(key=lambda item: (item["kind"], item["target_pod_ip"]))
        return orphans

    @staticmethod
    def _active_servers(include_offline: bool) -> list[Server]:
        qs = Server.objects.filter(deleted_at__isnull=True)
        if not include_offline:
            qs = qs.filter(is_online=True)
        return list(qs.order_by("id"))

    @staticmethod
    def transition_to_half_open(server: Server) -> None:
        now = timezone.now()
        # Compare-and-set: only transition servers still in the "open" state.
        # This avoids clobbering a concurrent record_success (-> closed) or
        # record_failure (-> open with doubled cooldown) from another thread.
        updated = Server.objects.filter(id=server.id, circuit_state="open").update(
            circuit_state="half_open",
            last_state_change_at=now,
            updated_at=now,
        )
        if updated:
            server.circuit_state = "half_open"
            server.last_state_change_at = now
            server.updated_at = now

    @staticmethod
    def promote_to_vip(server: Server) -> bool:
        """Atomically flip vip=False -> vip=True. Returns True if this caller did the flip."""
        now = timezone.now()
        updated = Server.objects.filter(id=server.id, vip=False).update(
            vip=True,
            vip_cooldown=None,
            updated_at=now,
        )
        if updated:
            server.vip = True
            server.vip_cooldown = None
            server.updated_at = now
        return bool(updated)

    @staticmethod
    def demote_to_normal(server: Server) -> None:
        now = timezone.now()
        Server.objects.filter(id=server.id).update(
            vip=False,
            vip_cooldown=None,
            updated_at=now,
        )
        server.vip = False
        server.vip_cooldown = None
        server.updated_at = now

    @staticmethod
    def mark_vip_cooldown(server: Server) -> bool:
        """Idempotent: only sets vip_cooldown when currently NULL. Returns True if this caller set it."""
        now = timezone.now()
        updated = Server.objects.filter(
            id=server.id, vip=True, vip_cooldown__isnull=True
        ).update(vip_cooldown=now, updated_at=now)
        if updated:
            server.vip_cooldown = now
            server.updated_at = now
        return bool(updated)

    @staticmethod
    def cancel_vip_cooldown(server: Server) -> bool:
        now = timezone.now()
        updated = Server.objects.filter(
            id=server.id, vip=True, vip_cooldown__isnull=False
        ).update(vip_cooldown=None, updated_at=now)
        if updated:
            server.vip_cooldown = None
            server.updated_at = now
        return bool(updated)

    @staticmethod
    def demote_expired_cooldowns(cooldown_seconds: int, model_id: int | None = None) -> int:
        """Demote any VIP servers whose cooldown started more than ``cooldown_seconds`` ago."""
        now = timezone.now()
        cutoff = now - timedelta(seconds=cooldown_seconds)
        queryset = Server.objects.filter(
            deleted_at__isnull=True,
            vip=True,
            vip_cooldown__isnull=False,
            vip_cooldown__lte=cutoff,
        )
        if model_id is not None:
            queryset = queryset.filter(model_id=model_id)
        return queryset.update(vip=False, vip_cooldown=None, updated_at=now)
