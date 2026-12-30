"""External-provider policy decision (issue #373) — pure, no I/O.

The router forwards a model to its provider according to the model's
``external_model_mappings.mode``:

* ``primary`` — the provider is the only service: every request goes there.
* ``backup``  — internal servers serve. A *new conversation* (best cached
  prefix ratio below the continuation threshold) goes to the provider once the
  internal deployment is over its workload threshold (``over_capacity``);
  a *continuation* stays where its prefix cache lives — with the internal
  server that holds it, or with the provider key that holds it (a conversation
  that started during an overflow keeps its key).
* ``never``   — the mapping is kept but never used, even for a forced rule.

A forced rule (``external.forced_rules``, e.g. all GREEN-zone traffic) sends
a request to the provider whatever the workload says; it cannot override
``never``.

The key for an external decision is the holder's key when the holder is a
key (``PrefixHolder.latest``), else None — the caller picks the least loaded
usable key.

The decision also tells the request row what the placement reuses
(``record_key_entry``): the chosen key's own prefix-cache entry — its match
ratio in ``prefix_cache`` and its writer in ``last_match`` — exactly as an
internal placement records its server's entry, so an external row says
whether the key was chosen by prefix affinity and how much it reuses.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from router.models import ExternalModelMapping


@dataclass(frozen=True)
class ExternalDecision:
    external: bool
    reason: str | None = None    # why the request goes external (request-log event)
    key_id: int | None = None    # the key that holds the conversation's prefix, else None


REASON_PRIMARY = "primary"
REASON_FORCED = "forced"
REASON_OVERFLOW = "overflow"
REASON_CONTINUATION = "continuation"


def record_key_entry(selection: Any, holder: Any | None, key_id: int | None) -> None:
    """Write on ``selection`` the prefix-cache entry the external placement
    with ``key_id`` reuses (issue #373): ``prefix_cache`` is the key's own
    match ratio and ``last_match`` the request that wrote its entry — the
    same pair, with the same meaning, that ``PrefixCachePrebleServerChooser``
    records for an internal server. A key that holds nothing on this prefix
    records ``(0.0, None)``: the provider prefills from scratch, whether the
    request is new, overflowed, forced, or switched to after a 429. ``holder``
    is the chooser's ``PrefixHolder`` (None when nothing could be read);
    ``selection`` is the request's ``ServerSelectionContext`` (None: nothing
    to record on)."""
    if selection is None:
        return
    entry = holder.key_entry(key_id) if holder is not None else None
    ratio, request_id = entry if entry is not None else (0.0, None)
    selection.prefix_cache = ratio
    selection.last_match = request_id


def decide_external(
    *,
    mode: str,
    forced: bool,
    holder: Any | None,
    over_capacity: bool,
    continuation_hit: float,
) -> ExternalDecision:
    """See the module docstring. ``holder`` is a ``PrefixHolder`` (or None when
    nothing is cached); ``continuation_hit`` is the ratio a request needs to
    count as a continuation of a cached conversation."""
    if mode == ExternalModelMapping.MODE_NEVER:
        return ExternalDecision(False)
    continuation = holder is not None and holder.ratio >= continuation_hit
    latest = holder.latest() if continuation and holder is not None else None
    sticky_key = latest[1] if latest is not None and latest[0] == "key" else None

    if mode == ExternalModelMapping.MODE_PRIMARY:
        return ExternalDecision(True, REASON_PRIMARY, sticky_key)
    if forced:
        return ExternalDecision(True, REASON_FORCED, sticky_key)
    # backup
    if continuation:
        if latest is not None and latest[0] == "key":
            return ExternalDecision(True, REASON_CONTINUATION, latest[1])
        return ExternalDecision(False)
    if over_capacity:
        return ExternalDecision(True, REASON_OVERFLOW)
    return ExternalDecision(False)


__all__ = [
    "ExternalDecision", "decide_external", "record_key_entry",
    "REASON_PRIMARY", "REASON_FORCED", "REASON_OVERFLOW", "REASON_CONTINUATION",
]
