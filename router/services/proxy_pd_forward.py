"""Backwards-compatible shim: the PD disaggregation path lives in
``router/forwarding/paths/pd_disaggregation.py`` (design doc §3.7). This
module keeps ``router.services.proxy_pd_forward.PDForwardService`` and the
module-level names the existing tests patch importable from here.
"""
from router.forwarding.paths.pd_disaggregation import (  # noqa: F401
    PD_POLICY,
    PrefillResult,
    PdDisaggregation,
    RecomputeTap,
    _PrefillHttpError,
)
from router.forwarding.paths.pd_disaggregation import (  # noqa: F401
    _accumulate_content,
    _extract_kv_params,
    _first_choice,
    _is_recomputed,
    _json_or_none,
    _scan_chunk,
)
from router.forwarding.domain.body import build_decode_body, build_prefill_body  # noqa: F401
from router.forwarding.domain.body import effective_output_limit as _origin_max_tokens  # noqa: F401
from router.forwarding.domain.usage import (  # noqa: F401
    rewrite_json_cached_tokens,
    rewrite_sse_cached_tokens,
    rewrite_sse_chunk_cached_tokens,
    usage_counts as _parse_usage,
)
from router.repositories.requests import RequestRepository  # noqa: F401
from router.services import proxy_response  # noqa: F401
from router.observability.request_log import append_request_log  # noqa: F401


class PDForwardService(PdDisaggregation):
    """Legacy constructor shape: the old service took the ``ProxyService`` it
    reached back into; the native path needs nothing but the attempt."""

    def __init__(self, proxy=None):
        super().__init__()


__all__ = [
    "PD_POLICY",
    "PDForwardService",
    "PrefillResult",
    "PdDisaggregation",
    "RecomputeTap",
    "RequestRepository",
    "_PrefillHttpError",
    "append_request_log",
    "proxy_response",
]
