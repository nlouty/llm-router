"""Column ownership made executable (design doc §3.10 / D13).

Two write gates, one per column group:

* ``RequestLedger`` — every write to the ``requests`` row (attempt progress,
  phase columns, terminal state). Paths and Proxy write request columns only
  through it.
* ``ServerLedger`` — every write to server-side state (``servers.workload``,
  ``active_tokens``, circuit-breaker columns). Implemented by Dispatch
  (``RepositoryServerLedger``); Proxy and the paths call ``reserve`` /
  ``release`` synchronously around each send and never touch
  ``ServerRepository`` counters directly.

The repositories stay pure persistence; the policy of *when* to write lives
with the attempt, the policy of *what* to write lives here.
"""
from __future__ import annotations

from typing import Any, Protocol

from django.utils import timezone

from router.forwarding.contracts import Usage
from router.forwarding.domain.usage import usage_counts
from router.repositories.external import ExternalRouteRepository
from router.repositories.requests import RequestRepository
from router.repositories.servers import ServerRepository
from router.breaker import CircuitBreakerService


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

    def failure(self) -> None:
        self._service.record_failure(self.server)


class ProviderBreaker:
    """Circuit breaker for an external provider route. Breaker fields live per
    ``external_routes`` row but are always updated for the whole ``base_url``
    group (issue #287), so every employee of a provider sees the same state."""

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

    def record_success(self, target: Any) -> None: ...
    def record_failure(self, target: Any) -> None: ...


class RepositoryServerLedger:
    """``ServerLedger`` over the repositories (the production implementation).
    ``target`` is anything with ``server`` / ``breaker`` attributes (the
    ``Target`` contract); raw server rows are accepted for the decoder legs."""

    def reserve(self, target: Any) -> None:
        server = getattr(target, "server", target)
        if server is not None and getattr(server, "id", 0) != 0:
            ServerRepository.increment_workload(server)

    def release(self, target: Any) -> None:
        server = getattr(target, "server", target)
        if server is not None and getattr(server, "id", 0) != 0:
            ServerRepository.decrement_workload(server)

    def pick_decoder(self, group_id: str | None, attempted_ids: set[int]) -> Any | None:
        return ServerRepository.pick_least_tokens_decoder(group_id, attempted_ids)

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

    def record_failure(self, target: Any) -> None:
        breaker = getattr(target, "breaker", None)
        if breaker is None:
            server = getattr(target, "server", target)
            if server is not None and getattr(server, "id", 0) != 0:
                ServerBreaker(server).failure()
            return
        breaker.failure()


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
    ):
        return RequestRepository.create_processing(
            ip_id, model_id, is_stream, user_agent,
            user_ip_id=user_ip_id, vip=vip, estimate_tokens=estimate_tokens, session=session,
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

    def record_prefill(self, usage: Usage | None, elapsed_ms: int, *, ttft_ms: int | None = None) -> None:
        """Prefill succeeded: ``input_token_cnt`` / ``final_prefix_cache`` /
        ``prefill_latency`` are final here and survive a later decode failure
        (issue #330); non-stream requests anchor TTFT at the probe."""
        usage = usage or Usage()
        self.record.task_status = "processing"
        self.record.input_token_cnt = usage.prompt_tokens
        self.record.final_prefix_cache = usage.cached_tokens
        self.record.prefill_latency = elapsed_ms
        fields = ["task_status", "input_token_cnt", "final_prefix_cache", "prefill_latency"]
        if ttft_ms is not None:
            self.record.ttft = max(0, int(ttft_ms))
            fields.append("ttft")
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
        )

    def finish_success(self, usage: Usage | None, *, status_code: int, reason: str, target_key: str | None,
                       model_id: int | None, attempt_count: int | None, router_result: str | None,
                       success_note: str | None = None) -> None:
        usage = usage or Usage()
        self.finish(
            status_code, reason,
            input_tokens=usage.prompt_tokens, output_tokens=usage.completion_tokens,
            target_key=target_key, model_id=model_id, attempt_count=attempt_count,
            final_prefix_cache=usage.cached_tokens, router_result=router_result,
            success_note=success_note,
        )


__all__ = [
    "Breaker",
    "ProviderBreaker",
    "RequestLedger",
    "ServerBreaker",
    "ServerLedger",
    "RepositoryServerLedger",
    "usage_counts",
]
