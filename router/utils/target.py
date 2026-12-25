"""Pod-identity strings recorded in ``requests.target_pod_ip`` (issue #310).

The request→server link is this string (there is no foreign key). Rows that
share a ``base_url`` — one endpoint dispatching each ``api_key`` to a
different backend — must be told apart, so their targets carry a
self-describing ``#s<server.id>`` suffix. Normal servers keep the bare
``base_url``, byte-identical to the historical format.

Readers parse the suffix (``parse_server_target``); they never re-derive the
duplication set, so writes and reads stay consistent even when rows are added
or soft-deleted. A plain target whose base_url later gains a second row is
handled by the legacy fallback (attribute to every row on that base_url).
"""
from __future__ import annotations

import re
import time

from router.models import Server

TARGET_MAX_LENGTH = 500
_DUPLICATION_CACHE_TTL_SECONDS = 30.0
_ID_SUFFIX_RE = re.compile(r"#s(\d+)$")

# PD-disaggregation target formats (forwarding/paths/pd_disaggregation.py writes them):
#   prefill phase: "P: <prefiller target>"
#   decode phase:  "P: <prefiller target> -- D: <decoder target>"
#                  (optionally suffixed with " -- KV_TRANS_FAIL" after a
#                  KV-transfer failure re-dispatch)
# requests.vllm_id (issue #383) reuses the two PD forms for the upstream
# response ids instead of the targets (pd_vllm_id below).
PD_PREFILL_PREFIX = "P: "
PD_DECODE_PREFIX = "D: "
PD_DECODE_SEPARATOR = " -- " + PD_DECODE_PREFIX
PD_KV_TRANSFER_FAIL_SUFFIX = " -- KV_TRANS_FAIL"

# External provider keys (issue #373): a request sent with one of a
# provider's API keys records "<base_url>#k<external_routes.id>" so the row
# names the key that served it — key workload is reserved and released per
# key, and the stale cleanup releases it from this string, like the "#s<id>"
# form above does for servers. Legacy external rows carry the bare base_url.
EXTERNAL_KEY_SUFFIX = "#k"
_EXTERNAL_KEY_RE = re.compile(r"#k(\d+)$")

_duplication_cache: tuple[float, frozenset[str]] | None = None


def duplicated_base_urls() -> frozenset[str]:
    """base_urls used by more than one non-deleted server row.

    TTL-cached: the set only decides whether a freshly written target needs
    the row-id suffix, and readers parse the suffix instead of consulting
    this set — a stale cache can only produce a plain target, which the
    legacy fallback handles.
    """
    global _duplication_cache
    now = time.monotonic()
    if _duplication_cache is not None and now - _duplication_cache[0] < _DUPLICATION_CACHE_TTL_SECONDS:
        return _duplication_cache[1]
    from django.db.models import Count

    urls = frozenset(
        Server.objects.filter(deleted_at__isnull=True)
        .values("base_url")
        .annotate(row_count=Count("id"))
        .filter(row_count__gt=1)
        .values_list("base_url", flat=True)
    )
    _duplication_cache = (now, urls)
    return urls


def clear_duplication_cache() -> None:
    global _duplication_cache
    _duplication_cache = None


def plain_target(server) -> str:
    """Historical format: the bare base_url, truncated to the column width."""
    return (getattr(server, "base_url", "") or "")[:TARGET_MAX_LENGTH]


def qualified_target(server) -> str:
    """Row-qualified format for base_urls shared by several active rows."""
    base = plain_target(server)
    server_id = getattr(server, "id", None)
    if not base or server_id is None:
        return base
    suffix = f"#s{server_id}"
    return base[: TARGET_MAX_LENGTH - len(suffix)] + suffix


def server_target(server) -> str:
    """The target to record: qualified only when the base_url is duplicated."""
    base = plain_target(server)
    if base and base in duplicated_base_urls():
        return qualified_target(server)
    return base


def parse_server_target(target: str | None) -> tuple[str, int | None]:
    """Split a recorded target into ``(base_url, server_id | None)``.

    The ``#s<id>`` suffix self-describes the owning row; targets without it
    are plain/legacy strings attributed by base_url. An external key target
    (``#k<id>``) does not match, so it names no server — as intended.
    """
    if not target:
        return "", None
    match = _ID_SUFFIX_RE.search(target)
    if match:
        return target[: match.start()], int(match.group(1))
    return target, None


def external_key_target(key) -> str:
    """``<base_url>#k<id>`` of the ``external_routes`` row a request is sent
    with; the bare ``base_url`` when the row has no id yet."""
    base = (getattr(key, "base_url", "") or "")
    key_id = getattr(key, "id", None)
    if not base or key_id is None:
        return base[:TARGET_MAX_LENGTH]
    suffix = f"{EXTERNAL_KEY_SUFFIX}{key_id}"
    return base[: TARGET_MAX_LENGTH - len(suffix)] + suffix


def parse_external_key_target(target: str | None) -> tuple[str, int | None]:
    """Split an external key target into ``(base_url, key_id | None)``.

    A legacy bare provider ``base_url`` (issue #287 rows) yields no key id:
    it names no ``external_routes`` row, so nothing is released for it.
    """
    if not target:
        return "", None
    match = _EXTERNAL_KEY_RE.search(target)
    if match:
        return target[: match.start()], int(match.group(1))
    return target, None


def parse_pd_prefill_target(target: str | None) -> str | None:
    """The prefiller target part of a prefill-phase PD target, else ``None``.

    ``"P: <target>"`` is written only for the prefill phase; decode start
    rewrites the record, so a bare ``"P: "``-prefixed target still marks a
    request that is prefilling (or in the brief window before its decoder
    is chosen).
    """
    if not target or not target.startswith(PD_PREFILL_PREFIX):
        return None
    return target[len(PD_PREFILL_PREFIX):] or None


def parse_pd_decode_target(target: str | None) -> str | None:
    """The decoder target part of a decode-phase PD target, else ``None``.

    Strips the leading prefiller part and any ``" -- KV_TRANS_FAIL"``
    suffix; the remainder is the decoder's own target string (plain or
    ``#s<id>``-qualified).
    """
    if not target or PD_DECODE_SEPARATOR not in target:
        return None
    part = target.split(PD_DECODE_SEPARATOR, 1)[1]
    part = part.removesuffix(PD_KV_TRANSFER_FAIL_SUFFIX)
    return part or None


def target_server_parts(target: str | None) -> list[str]:
    """Every server target string a recorded ``target_pod_ip`` names.

    A single-node target names one server; a PD prefill-phase target its
    prefiller; a decode-phase target both the prefiller and the decoder.
    ``parse_pd_prefill_target`` is no help for the last format — it keeps the
    whole remainder, its job being only to flag prefilling rows — so the
    prefiller is cut out here. Empty for a blank target.
    """
    if not target:
        return []
    if not target.startswith(PD_PREFILL_PREFIX):
        return [target]
    head = target[len(PD_PREFILL_PREFIX):]
    if PD_DECODE_SEPARATOR not in head:
        return [head] if head else []
    prefiller, _ = head.split(PD_DECODE_SEPARATOR, 1)
    return [part for part in (prefiller, parse_pd_decode_target(target)) if part]


# --------------------------------------------------------------------------
# requests.vllm_id (issue #383)
# --------------------------------------------------------------------------

def pd_vllm_id(prefill_id: str | None, decode_id: str | None = None) -> str | None:
    """``requests.vllm_id`` of a pd-disaggregation request: the upstream
    response ids in the target grammar above — ``"P: <prefill id>"`` once the
    prefill probe answered, ``"P: <prefill id> -- D: <decode id>"`` once the
    decoder did. A decoder id without a prefill id (the probe body carried
    none) stays self-describing as ``"D: <decode id>"``; nothing known is
    ``None``. Single-node and external requests store the bare id, like their
    bare ``base_url`` target."""
    if prefill_id and decode_id:
        return f"{PD_PREFILL_PREFIX}{prefill_id}{PD_DECODE_SEPARATOR}{decode_id}"
    if prefill_id:
        return f"{PD_PREFILL_PREFIX}{prefill_id}"
    if decode_id:
        return f"{PD_DECODE_PREFIX}{decode_id}"
    return None
