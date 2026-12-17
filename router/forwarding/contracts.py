"""Data contracts between Dispatch, Proxy and the forwarding paths (design doc §3.1).

Everything here is a frozen dataclass or an Enum with no I/O, so any layer
may import it without taking on a dependency. ``PathResult`` deliberately
carries no retry decision: a path reports *what happened*; ``Dispatch``
decides *what to do next* (design decision D5).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Iterator, Literal, Mapping

if TYPE_CHECKING:  # pragma: no cover - typing only
    from django.http import HttpResponse


# Conventions of the internal routing-LLM (llm-choosing) request: it is
# recorded under ip_id = 0 with this user agent (design §3.9). They live here
# because both the kernel (Dispatch.ask) and the request repository need them.
LLM_CHOOSING_IP_ID = 0
LLM_CHOOSING_USER_AGENT = "llm-choosing"


class Outcome(Enum):
    """Terminal classification of one attempt on one target."""

    SUCCEEDED = "succeeded"                # upstream 2xx, response delivered (eager) or stream handed off
    UPSTREAM_REJECTED = "upstream_rejected"  # upstream answered >= 400 (status + body available)
    CONNECT_FAILED = "connect_failed"      # request never reached upstream → safe to retry
    READ_TIMEOUT = "read_timeout"          # upstream accepted but never answered in time
    UPSTREAM_ABORTED = "upstream_aborted"  # connection broke after send, or the path cannot continue
    TOTAL_TIMEOUT = "total_timeout"        # attempt-level absolute deadline exceeded
    CLIENT_CLOSED = "client_closed"        # client disconnected → 499, never retried
    PROXY_ERROR = "proxy_error"            # router-internal exception → 502, never retried


class RetryHint(Enum):
    NEXT_SERVER = "next_server"            # same model/body, let the chooser pick another server
    CONTEXT_OVERFLOW = "context_overflow"  # upstream reported overflow; Dispatch decides window vs. output budget


class RetryPolicy(Enum):
    CONNECT_ONLY = "connect_only"          # retry only when the request never reached the upstream
    NEVER = "never"                        # external providers: one attempt, no retry


class SuccessPolicy(Enum):
    IMMEDIATE = "immediate"                # breaker success recorded on this leg's 2xx
    DEFERRED_TO_ATTEMPT = "deferred"       # prefiller: success only when the whole attempt succeeds


class TargetKind(Enum):
    MIXED = "mixed"
    PREFILLER = "prefiller"
    DECODER = "decoder"
    EXTERNAL = "external"


@dataclass(frozen=True)
class RetryPlan:
    hint: RetryHint
    failed_context_window: int | None = None
    allow_output_reduction: bool = True   # PD prefill overflow: the output ladder cannot help (max_tokens=1 probe)


@dataclass(frozen=True)
class Usage:
    """Token usage as reported by an upstream. ``reported`` distinguishes an
    absent usage frame from a reported zero (issue #353)."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    reported: bool = False
    stop_reason: str | None = None


@dataclass(frozen=True)
class AttemptDetails:
    usage: Usage | None = None
    ttft_ms: int | None = None
    prefill_latency_ms: int | None = None
    decode_latency_ms: int | None = None
    recompute_count: int = 0
    decoder_key: str | None = None
    failed_leg: Literal["prefill", "decode"] | None = None
    # The upstream response ``id`` of an eager success, in its final
    # ``requests.vllm_id`` grammar (issue #383): the bare id, or the PD pair
    # ``P: <prefill id> -- D: <decode id>``. ``Attempt.settle`` writes it with
    # the terminal row; None leaves the column untouched.
    response_id: str | None = None


@dataclass(frozen=True)
class PathResult:
    """Path → Proxy: the facts of one attempt on one target."""

    outcome: Outcome
    status_code: int | None = None
    reason: str = ""
    content: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)
    fail_reason: str | None = None
    details: AttemptDetails = field(default_factory=AttemptDetails)
    context_overflow: bool = False
    error_type: str | None = None       # exception class name for transport failures (logging)
    # Path-level refinements of the generic settle() rules:
    target_key: str | None = None       # terminal target string when it differs from the attempt target (PD: decoder)
    breaker_accounted: bool = False     # the path already did breaker accounting for the node that failed (PD legs)
    allow_overflow_retry: bool = True   # False: a 400 naming the window must surface, not retry (PD decode leg)
    allow_output_reduction: bool = True # False: never step the output budget for this overflow (PD prefill leg)


@dataclass(frozen=True)
class StreamHandoff:
    """Streaming: the status line arrived with < 400 and the iterator is
    handed to Proxy. The iterator owns the attempt's completion."""

    status_code: int
    reason: str
    headers: Mapping[str, str]
    iterator: Iterator[bytes]


@dataclass(frozen=True)
class UpstreamError:
    """Everything needed to pass a real upstream error through to the client
    after retries are exhausted."""

    status_code: int
    reason: str
    content: bytes
    headers: Mapping[str, str]


@dataclass(frozen=True)
class AttemptResult:
    """Proxy → Dispatch."""

    outcome: Outcome
    response: HttpResponse | None = None       # deliver now: success / surfaced error / stream hand-off
    streaming: bool = False                    # disconnect scope + log scope handed to the generator
    upstream_error: UpstreamError | None = None
    retry: RetryPlan | None = None             # None ⇒ terminal
    fail_reason: str | None = None
    # Legacy adapters only (removed once PD/External are native paths): the
    # old services computed retry candidates / rewritten bodies themselves.
    candidates_override: list | None = None
    body_override: bytes | None = None
