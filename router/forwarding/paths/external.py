"""④c External provider path (design doc §3.8, decisions D6–D10; issue #373).

One attempt against the provider with one of its API keys (the key row is
``target.route``, its workload reserved by the ledger): no retry on another
*server*, no internal prefix cache, no PD. The body's ``model`` is rewritten
to the provider's name, the provider ``api_key`` replaces the client
credential (``build_upstream_headers`` via ``Target.server``-less route — see
``_headers``), and failures count toward the *provider* breaker (5xx and
transport errors; 4xx is the client's problem). ``router_result`` is carried
on the target and persisted by ``Attempt.begin``.

Two things live inside the attempt (issue #373):

* **Rate limits.** A 429 whose error names the per-minute budget ("RPM limit
  exceeded") is waited out and retried on the same key, a bounded number of
  times; a 429 naming the per-hour budget ("RPH limit exceeded") benches the
  key (``blocked_until``) and the request continues with another key of the
  provider — the reservation is handed over and the new key recorded. Any
  other answer, including a 429 of another kind, is returned as is.
* **Key affinity.** A successful request records its key as the holder of the
  request's prefix in the prefix cache (``on_external_response``), so the
  conversation's next turn is sent with the same key — the provider routes by
  prefix cache per key. The key chosen by that affinity is what the request
  row's ``prefix_cache`` / ``last_match`` describe (``record_key_entry`` at
  hook-2, re-recorded here on a key switch): a cold, overflowed, forced or
  switched-to key holds nothing on the prefix and records (0, None).
"""
from __future__ import annotations

import json
import logging
import time

from router.config import APP_CONFIG
from router.forwarding.attempt import Attempt, AttemptStreamCallbacks
from router.forwarding.contexts import Target
from router.forwarding.domain.body import rewrite_model
from router.forwarding.contracts import AttemptDetails, Outcome, PathResult
from router.forwarding.transport.exchange import EagerResult
from router.forwarding.domain.outcomes import FailurePolicy, extract_fail_reason
from router.forwarding.domain.usage import usage_and_id_from_json
from router.observability import events
from router.observability.request_log import append_request_log
from router.route_algorithm.external_policy import record_key_entry

logger = logging.getLogger(__name__)

EXTERNAL_POLICY = FailurePolicy.SURFACE_UPSTREAM  # never retry another server: Target.retry is NEVER

RPM_MARKER = "rpm limit exceeded"
RPH_MARKER = "rph limit exceeded"


class External:
    policy = EXTERNAL_POLICY

    # -- Path protocol -----------------------------------------------------------

    def send(self, attempt: Attempt, body: bytes) -> PathResult:
        ctx = attempt.ctx
        body = self._rewrite(attempt, body)
        self._log_route(attempt)
        result = self._exchange(attempt, lambda: attempt.exchange.eager(body, timeout=ctx.external_eager_timeout()))
        if result.outcome is Outcome.CLIENT_CLOSED:
            return PathResult(Outcome.CLIENT_CLOSED)
        if result.ok:
            self._success(attempt)
            self._record_prefix(attempt, result.status_code)
            usage, response_id = usage_and_id_from_json(result.content)
            return PathResult(
                Outcome.SUCCEEDED, result.status_code, result.reason, result.content, result.headers,
                details=AttemptDetails(usage=usage, response_id=response_id), breaker_accounted=True,
            )
        return self._failed(attempt, result)

    def open_stream(self, attempt: Attempt, body: bytes):
        ctx = attempt.ctx
        body = self._rewrite(attempt, body)
        self._log_route(attempt)
        opened = self._exchange(attempt, lambda: attempt.exchange.open_stream(body, timeout=ctx.stream_timeout))
        if isinstance(opened, EagerResult):
            if opened.outcome is Outcome.CLIENT_CLOSED:
                return PathResult(Outcome.CLIENT_CLOSED)
            return self._failed(attempt, opened)
        return attempt.handoff(
            opened,
            callbacks=_ExternalStreamCallbacks(attempt, status_code=opened.status_code, reason=opened.reason),
        )

    # -- rate limits ---------------------------------------------------------------

    def _exchange(self, attempt: Attempt, call):
        """Run ``call`` against the provider and absorb its rate-limit answers
        within this attempt (see the module docstring). ``call`` is re-run
        after a wait or a key switch; it reads ``attempt.exchange``, which a
        switch rebinds to the new key. Everything that is not a recognised
        rate limit is returned untouched."""
        config = APP_CONFIG.get("external", {})
        rpm_left = int(config.get("rpm_max_retries", 2))
        delay = float(config.get("rpm_retry_delay_seconds", 3))
        tried_key_ids = {attempt.target.route.id}
        while True:
            result = call()
            if not isinstance(result, EagerResult):
                return result
            action = self._rate_limit_action(result)
            if action is None:
                return result
            key = attempt.target.route
            if action == "rpm":
                if rpm_left <= 0:
                    return result
                rpm_left -= 1
                append_request_log(attempt.ctx.request_id, json.dumps({
                    "event": "external_rate_limited",
                    "kind": "rpm",
                    "key_id": key.id,
                    "retries_left": rpm_left,
                    "delay_seconds": delay,
                }, ensure_ascii=False))
                if self._wait(attempt, delay):
                    return EagerResult(Outcome.CLIENT_CLOSED)
                continue
            cooldown = float(config.get("rph_key_cooldown_seconds", 300))
            attempt.servers.bench_external_key(key, cooldown)
            next_key = self._other_key(attempt, tried_key_ids)
            append_request_log(attempt.ctx.request_id, json.dumps({
                "event": "external_rate_limited",
                "kind": "rph",
                "key_id": key.id,
                "blocked_for_seconds": cooldown,
                "next_key_id": next_key.id if next_key is not None else None,
            }, ensure_ascii=False))
            if next_key is None:
                return result
            tried_key_ids.add(next_key.id)
            self._switch_key(attempt, next_key)

    @staticmethod
    def _rate_limit_action(result) -> str | None:
        """``"rpm"`` / ``"rph"`` for a 429 whose error names that budget
        (case-insensitive, as the provider words it), else None."""
        if result.outcome is not Outcome.UPSTREAM_REJECTED or (result.status_code or 0) != 429:
            return None
        reason = extract_fail_reason(result.content, result.reason).lower()
        if RPM_MARKER in reason:
            return "rpm"
        if RPH_MARKER in reason:
            return "rph"
        return None

    @staticmethod
    def _wait(attempt: Attempt, seconds: float) -> bool:
        """Sleep ``seconds`` in slices while watching the client. True when the
        client is gone — the attempt then ends as 499 like any other
        disconnect, instead of retrying a request nobody waits for."""
        deadline = time.monotonic() + seconds
        while True:
            if attempt.ctx.disconnect.disconnect_event.is_set() or attempt.ctx.client_disconnected():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.2, remaining))

    @staticmethod
    def _other_key(attempt: Attempt, tried_key_ids: set[int]):
        """Another usable key of the same provider, least loaded; None when
        the request has run out of keys (read through the ledger)."""
        return attempt.servers.other_external_key(attempt.target, tried_key_ids)

    @staticmethod
    def _switch_key(attempt: Attempt, new_key) -> None:
        """Continue the attempt with another key: the reservation is handed
        over (release the old key, reserve the new one — the attempt's own
        final release then frees exactly the key in use), the request row
        names the new target, and the exchange is rebound so the next send
        carries the new credential. The row's (prefix_cache, last_match) pair
        is re-recorded for the new key (issue #373): the entry it reuses is
        its own, not the benched key's — usually nothing, so the provider
        prefills from scratch."""
        ctx, old_target = attempt.ctx, attempt.target
        new_target = Target.external(new_key, old_target.mapping, old_target.model_id, holder=old_target.holder)
        ctx.state.attempts += 1
        ctx.state.last_target_pod_ip = new_target.key
        ctx.state.last_server = new_target.server
        selection = ctx.selection
        record_key_entry(selection, old_target.holder, new_key.id)
        ctx.ledger.record_attempt(
            new_target.key,
            ctx.state.attempts,
            getattr(selection, "prefix_cache", None) if selection is not None else None,
            getattr(selection, "last_match", None) if selection is not None else None,
        )
        append_request_log(ctx.request_id, json.dumps({
            "event": "external_key_switch",
            "from_key_id": old_target.route.id,
            "to_key_id": new_key.id,
            "attempt": ctx.state.attempts,
        }, ensure_ascii=False))
        attempt.servers.release(old_target)
        attempt.target = new_target
        attempt.exchange = attempt.exchange_for(new_target)
        attempt.servers.reserve(new_target)

    # -- helpers ------------------------------------------------------------------

    def _rewrite(self, attempt: Attempt, body: bytes) -> bytes:
        """Rewrite the body's ``model`` to the provider's name, keeping the
        parsed copy in sync."""
        ctx, target = attempt.ctx, attempt.target
        try:
            new_body, new_data = rewrite_model(ctx.parsed.data, body, target.mapping.external_model_name, False)
        except Exception:  # noqa: BLE001 — a non-JSON body is forwarded as-is
            return body
        if new_data is not None:
            ctx.parsed.data = new_data
        return new_body

    @staticmethod
    def _log_route(attempt: Attempt) -> None:
        target, ctx = attempt.target, attempt.ctx
        selection = ctx.selection
        append_request_log(ctx.request_id, json.dumps({
            "event": "external_route",
            "request_id": ctx.request_id,
            "provider": target.route.name,
            "base_url": target.route.base_url,
            "key_id": target.route.id,
            "internal_model": target.mapping.internal_model_name,
            "external_model": target.mapping.external_model_name,
            "reason": ctx.external_reason,
            "prefix_cache": round(getattr(selection, "prefix_cache", 0.0) or 0.0, 4),
            "last_match": getattr(selection, "last_match", None),
            "stream": bool(ctx.is_stream),
        }, ensure_ascii=False))

    @staticmethod
    def _record_prefix(attempt: Attempt, status_code: int) -> None:
        """Tell the chooser's prefix cache which key served the request, so the
        conversation's next turn keeps it (issue #373)."""
        hook = getattr(attempt.ctx.effective_chooser(), "on_external_response", None)
        if hook is None:
            return
        try:
            hook(attempt.target.route, attempt.ctx.selection, status_code, model_name=attempt.target.mapping.internal_model_name)
        except Exception as exc:  # noqa: BLE001 — the cache is an optimisation
            events.log_chooser_response_hook_error(attempt.ctx.selection, attempt.target.route, status_code, exc)

    def _success(self, attempt: Attempt) -> None:
        attempt.servers.record_success(attempt.target)   # → ProviderBreaker(key row)

    def _failure(self, attempt: Attempt) -> None:
        attempt.servers.record_failure(attempt.target)

    def _failed(self, attempt: Attempt, result: EagerResult) -> PathResult:
        ctx, target = attempt.ctx, attempt.target
        if result.outcome is Outcome.UPSTREAM_REJECTED:
            # Only provider-side failures (5xx) count toward the circuit: a
            # 4xx (e.g. a bad key) is the client's problem and must not open
            # the circuit for the provider's other keys.
            if (result.status_code or 0) >= 500:
                self._failure(attempt)
            fail_reason = extract_fail_reason(result.content, result.reason)
            append_request_log(ctx.request_id, json.dumps({
                "event": "external_upstream_error",
                "provider": target.route.name,
                "key_id": target.route.id,
                "status": result.status_code,
                "fail_reason": fail_reason[:200],
            }, ensure_ascii=False))
            return PathResult(
                Outcome.UPSTREAM_REJECTED, result.status_code, result.reason, result.content, result.headers,
                fail_reason=fail_reason, breaker_accounted=True, allow_overflow_retry=False,
            )

        # Transport failure: counts toward the provider circuit; the terminal
        # 504/502 is synthesized by Dispatch, which never retries a NEVER target.
        self._failure(attempt)
        if result.outcome is Outcome.READ_TIMEOUT:
            append_request_log(ctx.request_id, json.dumps({
                "event": "external_read_timeout", "provider": target.route.name,
            }, ensure_ascii=False))
        else:
            append_request_log(ctx.request_id, json.dumps({
                "event": "external_upstream_exception",
                "provider": target.route.name,
                "error": result.error_type if hasattr(result, "error_type") else (type(result.exc).__name__ if result.exc else None),
                "reason": str(result.exc)[:200] if result.exc is not None else "",
            }, ensure_ascii=False))
            ctx.state.transport_fail_reason = f"external provider unreachable: {result.exc}"[:200] if result.exc is not None else "external provider unreachable"
        return PathResult(
            result.outcome, fail_reason=(str(result.exc)[:500] if result.exc is not None else None),
            error_type=type(result.exc).__name__ if result.exc is not None else None,
            breaker_accounted=True,
        )


class _ExternalStreamCallbacks(AttemptStreamCallbacks):
    """Relay callbacks for the provider stream: no fake-success rule, the
    terminal row never carries a model name (so no ``models`` row is created
    for a provider-only name), every failure counts toward the provider
    breaker except a client disconnect, and a success records its key as the
    prefix holder (issue #373)."""

    def on_success(self, usage: dict | None) -> None:
        self._record_success()
        External._record_prefix(self.a, self.status_code)
        self._finish_success(usage)

    def _finish_success(self, usage: dict | None) -> None:
        # No model name on the terminal row: a provider-only name must never
        # create a ``models`` row (``finish_stream_success`` would do so).
        self.a.ledger.finish_stream_success(
            self.status_code, self.reason, usage, self.target_key,
            None, self.a.ctx.state.attempts, self.a.ctx.selection, self.a.ttft_ms,
        )

    def on_total_timeout(self) -> None:
        self._record_failure()

    def on_read_timeout(self, exc: BaseException | None = None) -> None:
        self._note_stream_exception(exc, event="stream_read_timeout")
        self._record_failure()

    def on_request_exception(self, exc: BaseException | None = None) -> None:
        # Issue #191: the inherited finish_request_exception names the
        # reader's exception on the row; the breaker counts the provider.
        self._note_stream_exception(exc, event="stream_request_exception")
        self._record_failure()

    def on_unhandled(self, exc: BaseException) -> None:
        fail_reason = f"unhandled external stream {type(exc).__name__}: {exc}"[:200]
        logger.error(
            "external stream unhandled %s request_id=%s: %s",
            type(exc).__name__, self.a.ctx.request_id, str(exc)[:200],
        )
        try:
            self.a.ledger.finish(502, fail_reason, target_key=self.target_key, attempt_count=self.a.ctx.state.attempts)
        except Exception:  # noqa: BLE001
            logger.exception("failed to finish external streaming record %s after unhandled exception", self.a.ctx.request_id)

    def _record_failure(self) -> None:
        self.a.servers.record_failure(self.a.target)


__all__ = ["EXTERNAL_POLICY", "External"]
