"""Column ownership made executable (design doc §3.10 / D13).

Two write gates, one per column group:

* ``RequestLedger`` — every write to the ``requests`` row (attempt progress,
  phase columns, terminal state). Paths and Proxy write request columns only
  through it.
* ``ServerLedger`` — every write to server-side state (``servers.workload``,
  ``active_tokens``, circuit-breaker columns, and the per-key
  ``external_routes.workload`` of issue #373). Implemented by Dispatch
  (``RepositoryServerLedger``); Proxy and the paths call ``reserve`` /
  ``release`` synchronously around each send and never touch
  ``ServerRepository`` counters directly.

The repositories stay pure persistence; the policy of *when* to write lives
with the attempt, the policy of *what* to write lives here.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Protocol

from django.utils import timezone

from router.forwarding.contracts import TargetKind, Usage
from router.forwarding.domain.body import request_non_utf8_fail_reason
from router.forwarding.domain.usage import find_json_id, parse_json_usage, usage_counts
from router.repositories.external import ExternalRouteRepository
from router.repositories.models import ModelRepository
from router.repositories.requests import RequestRepository, VLLM_ID_MAX_LENGTH
from router.repositories.servers import ServerRepository
from router.governance.breaker import CircuitBreakerService


# --------------------------------------------------------------------------
# Breakers (server health columns)
# --------------------------------------------------------------------------

class Breaker(Protocol):
    def success(self) -> None: ...
    def failure(self) -> None: ...


class ServerBreaker:
    """Circuit breaker for one ``servers`` row (CAS transitions, exponential
    cooldown, llm-choosing exemption — all inside ``CircuitBreakerService``)."""

    def __init__(self, server: Any, service: CircuitBreakerService | None = None):
        self.server = server
        self._service = service or CircuitBreakerService()

    def success(self) -> None:
        self._service.record_success(self.server)

    def failure(self, exempt: bool = False) -> None:
        self._service.record_failure(self.server, exempt=exempt)


class ProviderBreaker:
    """Circuit breaker for an external provider. The route passed in is one
    of the provider's key rows (``external_routes``); the breaker columns
    are always updated for the whole ``base_url`` group (issue #287), so
    every key of a provider sees the same state."""

    def __init__(self, route: Any, service: CircuitBreakerService | None = None):
        self.route = route
        svc = service or CircuitBreakerService()
        self._failure_threshold = svc.failure_threshold
        self._base_cooldown_seconds = svc.base_cooldown_seconds
        self._max_cooldown_seconds = svc.max_cooldown_seconds

    def success(self) -> None:
        ExternalRouteRepository.record_success(self.route, base_cooldown_seconds=self._base_cooldown_seconds)

    def failure(self) -> None:
        ExternalRouteRepository.record_failure(
            self.route,
            failure_threshold=self._failure_threshold,
            base_cooldown_seconds=self._base_cooldown_seconds,
            max_cooldown_seconds=self._max_cooldown_seconds,
        )


# --------------------------------------------------------------------------
# Server columns
# --------------------------------------------------------------------------

class ServerLedger(Protocol):
    def reserve(self, target: Any) -> None: ...
    def release(self, target: Any) -> None: ...
    def reserve_decoder(self, decoder: Any, prompt_tokens: int) -> None: ...
    def release_decoder(self, decoder: Any, prompt_tokens: int) -> None: ...
    def pick_decoder(self, group_id: str | None, attempted_ids: set[int]) -> Any | None:
        """Read port: the least-loaded routable decoder of a cluster (PD
        keeps the *selection policy*; the ledger is the data gateway)."""
        ...

    # Read / VIP-pool ports used by Dispatch's target resolution (Phase C4a):
    # the kernel never imports ``repositories``; this is its data gateway.
    def list_pd_holders(self, model_id: int | None, *, vip: bool | None = None, min_context_window: int = 0) -> list: ...
    def list_all_online(self) -> list: ...
    def demote_expired_cooldowns(self, cooldown_seconds: int, model_id: int | None) -> None: ...

    def record_success(self, target: Any) -> None: ...
    def record_failure(self, target: Any, *, exempt: bool = False) -> None:
        """``exempt``: a routing probe's failure (design D11) — counted by
        nobody, see ``CircuitBreakerService.record_failure``."""
        ...

    # External key pool (issue #373): the external path asks for another key
    # of the provider while absorbing rate limits, and benches a key whose
    # hourly budget the provider reported exhausted.
    def other_external_key(self, target: Any, tried_key_ids: set[int]) -> Any | None: ...
    def bench_external_key(self, key: Any, seconds: float) -> None: ...


class RepositoryServerLedger:
    """``ServerLedger`` over the repositories (the production implementation).
    ``target`` is anything with ``server`` / ``breaker`` attributes (the
    ``Target`` contract); raw server rows are accepted for the decoder legs."""

    def reserve(self, target: Any) -> None:
        key = _external_key(target)
        if key is not None:
            ExternalRouteRepository.increment_workload(key)
            return
        server = getattr(target, "server", target)
        if server is not None and getattr(server, "id", 0) not in (None, 0):
            ServerRepository.increment_workload(server)

    def release(self, target: Any) -> None:
        key = _external_key(target)
        if key is not None:
            ExternalRouteRepository.decrement_workload(key)
            return
        server = getattr(target, "server", target)
        if server is not None and getattr(server, "id", 0) not in (None, 0):
            ServerRepository.decrement_workload(server)

    def pick_decoder(self, group_id: str | None, attempted_ids: set[int]) -> Any | None:
        return ServerRepository.pick_least_tokens_decoder(group_id, attempted_ids)

    def list_pd_holders(self, model_id: int | None, *, vip: bool | None = None, min_context_window: int = 0) -> list:
        return ServerRepository.list_pd_holders(model_id, vip=vip, min_context_window=min_context_window)

    def list_all_online(self) -> list:
        return ServerRepository.list_all_online()

    def demote_expired_cooldowns(self, cooldown_seconds: int, model_id: int | None) -> None:
        ServerRepository.demote_expired_cooldowns(cooldown_seconds, model_id)

    def reserve_decoder(self, decoder: Any, prompt_tokens: int) -> None:
        ServerRepository.increment_workload(decoder)
        ServerRepository.reserve_active_tokens(decoder, float(prompt_tokens or 0))

    def release_decoder(self, decoder: Any, prompt_tokens: int) -> None:
        ServerRepository.decrement_workload(decoder)
        ServerRepository.release_active_tokens(decoder, float(prompt_tokens or 0))

    def record_success(self, target: Any) -> None:
        breaker = getattr(target, "breaker", None)
        if breaker is None:
            server = getattr(target, "server", target)
            if server is not None and getattr(server, "id", 0) != 0:
                ServerBreaker(server).success()
            return
        breaker.success()

    def record_failure(self, target: Any, *, exempt: bool = False) -> None:
        breaker = getattr(target, "breaker", None)
        if breaker is None:
            server = getattr(target, "server", target)
            if server is not None and getattr(server, "id", 0) != 0:
                ServerBreaker(server).failure(exempt=exempt)
            return
        # Provider breakers (external routes) never see a routing probe.
        breaker.failure()

    def other_external_key(self, target: Any, tried_key_ids: set[int]) -> Any | None:
        """The least-loaded usable key of the external target's provider,
        skipping the keys the request already tried; None when none is left."""
        policy = getattr(target, "mapping", None)
        if policy is None:
            return None
        keys = ExternalRouteRepository.list_usable_keys(policy.policy_id, exclude_ids=tried_key_ids)
        return ExternalRouteRepository.pick_least_loaded(keys)

    def bench_external_key(self, key: Any, seconds: float) -> None:
        """Keep new requests off the key for ``seconds`` (RPH exhausted)."""
        ExternalRouteRepository.block_key(key, timezone.now() + timedelta(seconds=seconds))


class RequestServerLedger:
    """The request's view of the ``ServerLedger`` (design D11): it knows
    whether the request is a routing probe, so a probe's failures are exempt
    from the circuit breaker — a routing server busy with client traffic
    answers the choosing call at the deadline without being unhealthy
    (``CircuitBreakerService.record_failure``). Every other call is the inner
    ledger's."""

    def __init__(self, inner: ServerLedger, *, probe: bool):
        self._inner = inner
        self._probe = bool(probe)

    def record_failure(self, target: Any) -> None:
        self._inner.record_failure(target, exempt=self._probe)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


# --------------------------------------------------------------------------
# Request columns
# --------------------------------------------------------------------------

class RequestLedger:
    """Write gate for the ``requests`` row of one request (design §3.10).

    Wraps ``RequestRepository`` so the column list lives in one place and the
    forwarding layers never call ``record.save(update_fields=[...])`` by hand.
    """

    def __init__(self, record: Any):
        self.record = record

    @property
    def request_id(self) -> int:
        return self.record.id

    @staticmethod
    def create_processing(
        ip_id: int | None,
        model_id: int,
        is_stream: bool,
        user_agent: str | None,
        user_ip_id: int = 0,
        vip: bool = False,
        estimate_tokens: int = 0,
        session: str | None = None,
        zone: str = "YELLOW",
    ):
        return RequestRepository.create_processing(
            ip_id, model_id, is_stream, user_agent,
            user_ip_id=user_ip_id, vip=vip, estimate_tokens=estimate_tokens, session=session,
            zone=zone,
        )

    # --- routing decision columns (Dispatch / rewrite) ---------------------

    def set_route(self, model_id: int | None, router_result: str | None) -> None:
        if model_id is not None:
            self.record.model_id = model_id
        if router_result:
            self.record.router_result = router_result[:300]
        self.record.save(update_fields=["model_id", "router_result"])

    def set_router_result(self, router_result: str | None) -> None:
        if router_result:
            self.record.router_result = router_result[:300]
            self.record.save(update_fields=["router_result"])

    def set_vip(self, vip: bool = True) -> None:
        self.record.vip = vip
        self.record.save(update_fields=["vip"])

    def set_estimate_tokens(self, count: int) -> None:
        self.record.estimate_tokens = count
        self.record.save(update_fields=["estimate_tokens"])

    # --- attempt progress columns (Proxy: Attempt.begin) -------------------

    def record_attempt(self, target_key: str | None, attempt_no: int, prefix_cache: float | None, last_match: int | None) -> None:
        RequestRepository.record_attempt(self.record, target_key, attempt_no, prefix_cache, last_match)

    def record_choosing_latency_once(self) -> None:
        """Elapsed time from request receipt to the first upstream send — only
        on the first attempt (the three copies of ``if record.
        model_choosing_latency is None`` collapse here)."""
        if self.record.model_choosing_latency is not None:
            return
        RequestRepository.record_model_choosing_latency(
            self.record,
            int((timezone.now() - self.record.send_time).total_seconds() * 1000),
        )

    def set_phase(self, task_status: str) -> None:
        self.record.task_status = task_status
        self.record.save(update_fields=["task_status"])

    # --- phase columns (paths: whoever knows, when they know) --------------

    def record_ttft(self, ttft_ms: int) -> None:
        RequestRepository.record_ttft(self.record, ttft_ms)

    def record_ttft_from(self, anchor) -> None:
        """TTFT measured from ``record.send_time`` to ``anchor`` (a datetime)."""
        self.record_ttft(int((anchor - self.record.send_time).total_seconds() * 1000))

    def record_vllm_id(self, vllm_id: str | None) -> None:
        """The upstream response id, in its final grammar (issue #383): a
        plain id for single-node / external streams, the PD pair built by
        ``pd_vllm_id`` for a decode round. Written when first seen — a
        stream's first ``data:`` frame — so it survives a later timeout or
        disconnect; a PD recompute round replaces the previous round's pair."""
        RequestRepository.record_vllm_id(self.record, vllm_id)

    def record_prefill(self, usage: Usage | None, elapsed_ms: int, *, ttft_ms: int | None = None,
                       vllm_id: str | None = None) -> None:
        """Prefill succeeded: ``input_token_cnt`` / ``final_prefix_cache`` /
        ``prefill_latency`` are final here and survive a later decode failure
        (issue #330); non-stream requests anchor TTFT at the probe. The
        prefill probe's response id (``"P: <id>"``, issue #383) rides on the
        same write and survives the same way."""
        usage = usage or Usage()
        self.record.task_status = "processing"
        self.record.input_token_cnt = usage.prompt_tokens
        self.record.final_prefix_cache = usage.cached_tokens
        self.record.prefill_latency = elapsed_ms
        fields = ["task_status", "input_token_cnt", "final_prefix_cache", "prefill_latency"]
        if ttft_ms is not None:
            self.record.ttft = max(0, int(ttft_ms))
            fields.append("ttft")
        if vllm_id:
            self.record.vllm_id = vllm_id[:VLLM_ID_MAX_LENGTH]
            fields.append("vllm_id")
        self.record.save(update_fields=fields)

    def record_decode_latency(self, latency_ms: int) -> None:
        self.record.decode_latency = int(latency_ms)
        self.record.save(update_fields=["decode_latency"])

    def set_final_prefix_cache(self, cached_tokens: int) -> None:
        if self.record.final_prefix_cache != cached_tokens:
            self.record.final_prefix_cache = cached_tokens
            self.record.save(update_fields=["final_prefix_cache"])

    # --- terminal columns (Proxy: Attempt._finish) -------------------------

    def finish(
        self,
        http_status: int,
        reason: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        target_key: str | None = None,
        model_id: int | None = None,
        task_status: str | None = None,
        attempt_count: int | None = None,
        final_prefix_cache: int = 0,
        router_result: str | None = None,
        ttft: int | None = None,
        success_note: str | None = None,
        vllm_id: str | None = None,
    ) -> None:
        RequestRepository.finish(
            self.record,
            http_status,
            reason,
            input_tokens,
            output_tokens,
            target_key,
            model_id,
            task_status=task_status,
            attempt_count=attempt_count,
            final_prefix_cache=final_prefix_cache,
            router_result=router_result,
            ttft=ttft,
            success_note=success_note,
            vllm_id=vllm_id,
        )

    def finish_success(self, usage: Usage | None, *, status_code: int, reason: str, target_key: str | None,
                       model_id: int | None, attempt_count: int | None, router_result: str | None,
                       success_note: str | None = None, vllm_id: str | None = None) -> None:
        usage = usage or Usage()
        self.finish(
            status_code, reason,
            input_tokens=usage.prompt_tokens, output_tokens=usage.completion_tokens,
            target_key=target_key, model_id=model_id, attempt_count=attempt_count,
            final_prefix_cache=usage.cached_tokens, router_result=router_result,
            success_note=success_note, vllm_id=vllm_id,
        )

    # The shape-specific terminal writes (formerly the ``finish_*`` family of
    # ``services/proxy_response.py``, Phase C3). Historical parameter order
    # minus the leading ``record``; ``RequestLedger`` is now the only writer
    # of a request row's terminal state.

    def finish_no_candidates(self, reason: str, context, model) -> None:
        self.finish(
            502, reason,
            model_id=model.id if model else None,
            attempt_count=0,
            router_result=_router_result(context),
        )

    def finish_upstream_error(self, status_code: int, fail_reason: str, target_key: str | None,
                              model, attempts: int, context) -> None:
        self.finish(
            status_code, fail_reason,
            input_tokens=0, output_tokens=0,
            target_key=target_key, model_id=model.id if model else None,
            attempt_count=attempts, router_result=_router_result(context),
        )

    def finish_normal_success(self, content: bytes, model, context, status_code: int, reason: str,
                              target_key: str | None, attempts: int, ttft: int | None = None) -> None:
        input_tokens, output_tokens, cached_tokens = parse_json_usage(content)
        self.finish(
            status_code, reason,
            input_tokens=input_tokens, output_tokens=output_tokens,
            target_key=target_key, model_id=model.id if model else None,
            attempt_count=attempts, final_prefix_cache=cached_tokens,
            router_result=_router_result(context), ttft=ttft,
            success_note=request_non_utf8_fail_reason(getattr(context, "body", b"")),
            vllm_id=find_json_id(content),
        )

    def finish_retry_failure(self, status: int, message: str, target_key: str | None,
                             attempts: int, context) -> None:
        self.finish(status, message, target_key=target_key, attempt_count=attempts, router_result=_router_result(context))

    def finish_stream_success(self, status_code: int, reason: str, usage: dict | None, target_key: str | None,
                              model_name: str | None, attempts: int, context, ttft: int | None = None) -> None:
        input_tokens, output_tokens, cached_tokens = usage_counts(usage)
        final_model_id = _ensure_model_after_success(model_name, status_code)
        self.finish(
            status_code, reason,
            input_tokens=input_tokens, output_tokens=output_tokens,
            target_key=target_key, model_id=final_model_id,
            attempt_count=attempts, final_prefix_cache=cached_tokens,
            router_result=_router_result(context), ttft=ttft,
            success_note=request_non_utf8_fail_reason(getattr(context, "body", b"")),
        )

    def finish_stream_total_timeout(self, target_key: str | None, attempts: int) -> None:
        self.finish(504, "request timeout, please try again later", target_key=target_key, attempt_count=attempts)

    def finish_stream_client_disconnected(self, target_key: str | None, attempts: int) -> None:
        self.finish(499, "Client Closed Request", target_key=target_key, task_status="agent_disconnected", attempt_count=attempts)

    def finish_stream_read_timeout(self, target_key: str | None, attempts: int, model, context) -> None:
        self.finish(
            504, "request timeout, please try again later",
            target_key=target_key, attempt_count=attempts,
            model_id=model.id if model else None, router_result=_router_result(context),
        )

    def finish_stream_request_exception(self, message: str, target_key: str | None, attempts: int, model, context) -> None:
        self.finish(
            502, message,
            target_key=target_key, attempt_count=attempts,
            model_id=model.id if model else None, router_result=_router_result(context),
        )

    def finish_client_closed(self) -> None:
        self.finish(499, "Client Closed Request", task_status="agent_disconnected")


def _external_key(target: Any) -> Any | None:
    """The ``external_routes`` key row an EXTERNAL target reserves workload
    on (issue #373), else None. Key rows have no ``servers`` identity: their
    stand-in ``server`` carries ``id=None`` so the server counters are never
    touched for them."""
    if getattr(target, "kind", None) is TargetKind.EXTERNAL:
        return getattr(target, "route", None)
    return None


def _router_result(context) -> str | None:
    return getattr(context, "router_result", None)


def _ensure_model_after_success(model_name: str | None, status_code: int) -> int | None:
    """A provider-only model name seen on a 2xx terminal row gets its
    ``models`` row created (the legacy ``ensure_model_after_success``)."""
    if model_name and 200 <= status_code < 300:
        model, _ = ModelRepository.get_or_create(model_name)
        return model.id
    return None


__all__ = [
    "Breaker",
    "ProviderBreaker",
    "RequestLedger",
    "RequestServerLedger",
    "ServerBreaker",
    "ServerLedger",
    "RepositoryServerLedger",
    "usage_counts",
]
