"""Pure load/capacity helpers shared by every layer (design doc §2.3).

This module is a leaf: it imports nothing from the project, so the routing
algorithms, the repositories and the services can all depend on it without
forming a cycle. It exists because ``effective_weight`` used to live in
``route_algorithm/least_connection.py`` and ``repositories/servers.py`` had to
import it lazily to avoid a circular import (the old comment there read "a
module-level import makes every cold CLI entry point die on the cycle").
The decoder-node helpers (``decoder_node_key`` & co.) live here for the same
reason: the decoder picker in the repository reads them, and they must stay
importable from every layer that ranks servers.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit


def effective_weight(server: Any) -> int:
    """Server capacity multiplier. Falls back to 1 for missing/invalid values."""
    weight = getattr(server, "weight", 1)
    try:
        weight = int(weight)
    except (TypeError, ValueError):
        weight = 1
    return weight if weight >= 1 else 1


def normalized_load(server: Any, load: float) -> float:
    """In-flight load divided by the server's capacity multiplier."""
    return load / effective_weight(server)


# PD-disaggregation roles that take the prefill side of a request (n- and
# p-prefillers); kept inline so this module stays a leaf (no model import).
_PREFILLER_ROLES = ("prefiller", "prefix-prefiller")


def _role(server: Any) -> str:
    return getattr(server, "role", "mixed") or "mixed"


def designed_workload(servers: list[Any]) -> int:
    """Capacity of a model's deployment in ``weight`` units (issue #373).

    A pd-mix server contributes its ``weight``. A PD-disaggregation cluster
    (its rows share a ``group_id``) contributes the bottleneck of its two
    sides, ``min(sum of prefiller weights, sum of decoder weights)``: requests
    in flight are counted once (on a prefiller during prefill, on a decoder
    during decode), so the cluster cannot carry more than its smaller side.
    A cluster without a routable decoder contributes nothing. Servers that are
    down (offline, or circuit-open inside the cooldown) are simply not in
    ``servers`` — the routable set the caller passes — so their weight is not
    accumulated while they cannot take traffic.
    """
    designed = 0
    prefillers: dict[Any, int] = {}
    decoders: dict[Any, int] = {}
    for server in servers:
        role = _role(server)
        if role == "mixed":
            designed += effective_weight(server)
        elif role in _PREFILLER_ROLES:
            group = getattr(server, "group_id", None)
            prefillers[group] = prefillers.get(group, 0) + effective_weight(server)
        elif role == "decoder":
            group = getattr(server, "group_id", None)
            decoders[group] = decoders.get(group, 0) + effective_weight(server)
    for group in prefillers.keys() | decoders.keys():
        designed += min(prefillers.get(group, 0), decoders.get(group, 0))
    return designed


def current_workload(servers: list[Any]) -> int:
    """In-flight requests over ``servers`` (sum of ``workload``)."""
    return sum(int(getattr(server, "workload", 0) or 0) for server in servers)


# --------------------------------------------------------------------------
# Decoder nodes
#
# A physical decode server usually runs several engine instances, one per
# port, and each port is its own ``servers`` row (``base_url``): a node with
# 8 NPUs is 8 rows. ``active_tokens`` is accounted per row, so a per-row
# least-loaded pick balances the instances but not the machines — a node
# with more live rows, or whose rows get the next requests after one of them
# turns heavy, ends up carrying far more tokens in total than its peers. A
# node key derived from ``base_url`` lets the picker compare whole machines.
# --------------------------------------------------------------------------

# Engine-style URLs (SGLang router and the like) name the node in the first
# path segment: ``http://*/engine/node-3/9001/v1``.
_ENGINE_NODE_RE = re.compile(r"^/engine/(?P<node>[^/]+)(?:/|$)")


def decoder_node_key(server: Any) -> str:
    """Identity of the physical server a decoder row runs on, derived from
    its ``base_url``:

    - ``http(s)://$IP:$PORT/v1``  -> ``$IP`` (the port is dropped, so every
      instance of a node shares one key);
    - ``http://*/engine/node-$N/$PORT/v1`` -> ``*/node-$N`` (host and the
      ``node-$N`` segment; the port is dropped likewise).

    A URL without a host is its own node, which keeps the per-row behaviour
    for anything that fits neither pattern. The key is computed on the fly
    from the row: no column stores it.
    """
    base_url = getattr(server, "base_url", "") or ""
    parts = urlsplit(base_url)
    host = (parts.hostname or "").lower()
    engine = _ENGINE_NODE_RE.match(parts.path or "")
    if engine:
        return f"{host}/{engine.group('node')}"
    return host or base_url


def group_by_node(servers: list[Any]) -> dict[str, list[Any]]:
    """``node key -> its servers``, in first-seen order."""
    nodes: dict[str, list[Any]] = {}
    for server in servers:
        nodes.setdefault(decoder_node_key(server), []).append(server)
    return nodes


def node_token_load(servers: list[Any]) -> float:
    """A node's decode pressure: the sum of its rows' ``active_tokens`` over
    the sum of their ``weight`` — a node's capacity is the sum of its
    instances' capacities, normalised exactly once (same shape as the
    per-row ``active_tokens / weight`` the picker compares within a node)."""
    weight = sum(effective_weight(server) for server in servers)
    tokens = sum(float(getattr(server, "active_tokens", 0.0) or 0.0) for server in servers)
    return tokens / weight if weight else 0.0


def is_over_capacity(servers: list[Any], threshold: float) -> bool:
    """True when the in-flight workload exceeds ``threshold`` of the designed
    workload (issue #373's ``backup`` trigger). No routable server at all means
    the deployment carries nothing, so every request overflows."""
    designed = designed_workload(servers)
    if designed <= 0:
        return True
    return current_workload(servers) / designed > threshold
