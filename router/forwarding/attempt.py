"""``Attempt`` — the bookkeeping object of one (ctx, target) attempt (design doc §3.5 / D4).

Today's "general beginning" (``_start_attempt``) and "general ending"
(``_handle_upstream_response`` / ``_handle_upstream_error`` /
``_normal_success_response`` / ``_stream_success`` / ``_client_closed_response``
/ ``_finish_unhandled``) live here once. The three mutually exclusive
exits — ``settle`` (eager), ``complete_stream`` (streaming hand-off) and
``abort`` (router-internal exception) — all funnel into ``_release`` +
``_vip_after_finish`` so workload and VIP accounting cannot be skipped by a
forgotten ``finally``.
"""
from __future__ import annotations

import json
import logging
import traceback
from types import SimpleNamespace
from typing import Any

from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone

from router.observability import events
from router.forwarding.contracts import (
    AttemptDetails,
    AttemptResult,
    Outcome,
    PathResult,
    StreamHandoff,
    SuccessPolicy,
    TargetKind,
)
from router.forwarding.transport.exchange import Exchange, OpenedStream
from router.forwarding.transport.finish import (
    attach_response_close_hook,
    error_response,
    response_from_headers,
)
from router.forwarding.domain.body import request_non_utf8_fail_reason
from router.forwarding.domain.outcomes import EagerFacts, FailurePolicy, plan_eager
from router.forwarding.transport.relay import RelayOutcome, relay_sse
from router.forwarding.domain.usage import find_json_usage, is_fake_success, usage_from_json
from router.observability.request_log import flush_request_log

logger = logging.getLogger(__name__)


class Attempt:
    def __init__(self, ctx, target: Any, policy: int, servers: Any):
        self.ctx = ctx
        self.target = target
        self.policy = policy
        self.servers = servers
        self.ledger = ctx.ledger
        self.exchange = Exchange(
            django_request=ctx.django_request,
            path=ctx.path,
            headers=ctx.headers,
            target=target,
            send=ctx.send_for(target),
            client=ctx.disconnect.upstream_client,
        )
        self.released = False
        self.ttft_ms: int | None = None

    # ------------------------------------------------------------------
    # general beginning (today: _start_attempt + PD forward preamble)
    # ------------------------------------------------------------------

    @classmethod
    def begin(cls, ctx, target: Any, policy: int, servers: Any) -> "Attempt":
        state = ctx.state
        state.attempts += 1
        server_id = target.id
        if server_id is not None:
            state.attempted_server_ids.add(server_id)
        state.last_server = target.server
        state.last_target_pod_ip = target.key
        selection = ctx.selection
        ctx.ledger.record_attempt(
            target.key,
            state.attempts,
            getattr(selection, "prefix_cache", None) if selection is not None else None,
            getattr(selection, "last_match", None) if selection is not None else None,
        )
        ctx.ledger.record_choosing_latency_once()
        if target.router_result:
            # External targets carry their decision string on the target so it
            # is persisted before the first send (in-flight rows must never
            # have a NULL router_result — admission buckets by its prefix).
            ctx.ledger.set_router_result(target.router_result)
        if target.workload:
            servers.reserve(target)
        ctx.ledger.set_phase("prefilling" if target.kind.value == "prefiller" else "processing")
        return cls(ctx, target, policy, servers)

    # ------------------------------------------------------------------
    # eager exit (today: _handle_upstream_response / _handle_upstream_error /
    # _normal_success_response / transport-failure handlers)
    # ------------------------------------------------------------------

    def settle(self, result: PathResult) -> AttemptResult:
        """Apply ``plan_eager``'s verdict for one eager exchange (decision D5:
        paths report, Dispatch decides): breaker accounting, the ledger write,
        the reservation release and the attempt result, per outcome."""
        ctx, target = self.ctx, self.target
        status = result.status_code
        facts = EagerFacts(
            result.outcome, status, result.reason, result.content, result.headers,
            allow_overflow_retry=result.allow_overflow_retry,
            allow_output_reduction=result.allow_output_reduction,
        )
        outcome, retry, upstream_error, fail_reason = plan_eager(facts, policy=self.policy, target=target)
        ctx.state.last_outcome = outcome

        if outcome is Outcome.SUCCEEDED:
            return self._settle_succeeded(result, status)
        if outcome is Outcome.UPSTREAM_REJECTED:
            return self._settle_upstream_rejected(result, status, retry, upstream_error, fail_reason)
        if outcome is Outcome.READ_TIMEOUT:
            # A read timeout is a real upstream failure (the request was
            # accepted but the server never answered) and must count toward
            # the breaker; the terminal 504 is written by Dispatch. The
            # workload reserved by begin() is released here (today's
            # per-attempt ``finally``), the record is not finished yet.
            return self._settle_failure(
                result, outcome, status=504, reason="Gateway Timeout", log_as="read_timeout", log_reason="ReadTimeout"
            )
        if outcome is Outcome.CONNECT_FAILED:
            return self._settle_failure(
                result, outcome, status=502, reason="Bad Gateway",
                log_as=result.error_type or "ConnectionError", log_reason=(result.fail_reason or "")[:500], retry=retry,
            )
        if outcome is Outcome.UPSTREAM_ABORTED:
            return self._settle_failure(
                result, outcome, status=502, reason="Bad Gateway",
                log_as=result.error_type or "RequestException", log_reason=(result.fail_reason or "")[:500],
            )
        if outcome is Outcome.CLIENT_CLOSED:
            return self.client_closed()
        return self.abort(RuntimeError(result.fail_reason or result.outcome.value))

    def _settle_succeeded(self, result: PathResult, status: int | None) -> AttemptResult:
        ctx, target = self.ctx, self.target
        self._log_status(status)
        usage = result.details.usage or usage_from_json(result.content)
        if not result.breaker_accounted:
            # PD accounts against the decoder (and the prefiller via the
            # chooser notification) itself; the generic rule below is for
            # single-leg paths.
            fake = (
                (not ctx.is_stream) and 200 <= status < 300
                and is_fake_success(ctx.path, find_json_usage(result.content))
            )
            if fake:
                # Issue #353: the server returned 2xx but produced no output
                # tokens. The response is passed through unchanged; only the
                # breaker accounting counts it as a failure.
                self._mark_fake_success(status, stream=False)
            elif target.success_policy is SuccessPolicy.IMMEDIATE:
                self.servers.record_success(target)
        events.maybe_log_multi_server_route(ctx.request_id, ctx.state.attempted_server_ids, target.id)
        self._maybe_delay_opencode(status)
        self.ledger.finish_success(
            usage,
            status_code=status,
            reason=result.reason,
            target_key=result.target_key or target.key,
            model_id=ctx.model_id,
            attempt_count=ctx.state.attempts,
            router_result=ctx.router_result,
            success_note=request_non_utf8_fail_reason(ctx.body),
            vllm_id=result.details.response_id,
        )
        self._release()
        self._vip_after_finish()
        response = response_from_headers(None, result.content, status, result.headers)
        if 200 <= status < 300:
            self._attach_chooser_hook(response, status)
        return AttemptResult(Outcome.SUCCEEDED, response)

    def _settle_upstream_rejected(
        self, result: PathResult, status: int | None, retry, upstream_error, fail_reason: str | None
    ) -> AttemptResult:
        ctx, target = self.ctx, self.target
        self._log_status(status)
        if not result.breaker_accounted and ((status or 0) >= 500 or (self.policy & FailurePolicy.BREAKER_ON_4XX)):
            self.servers.record_failure(target)
        events.maybe_log_multi_server_route(ctx.request_id, ctx.state.attempted_server_ids, target.id)
        self._maybe_delay_opencode(status)
        self._remember_upstream(result, status, fail_reason, upstream_error)
        if retry is not None:
            # Context overflow: Dispatch decides between a larger-window
            # server and the output-budget ladder; nothing is finished yet.
            # The attempt is over, though — hand the reservation back now,
            # or every overflow (and every ladder rung after it) leaks one
            # unit of servers.workload per tried server. (PD already
            # released its prefiller in the path; _release is idempotent.)
            self._release()
            return AttemptResult(
                Outcome.UPSTREAM_REJECTED, retry=retry, upstream_error=upstream_error, fail_reason=fail_reason
            )
        self.ledger.finish(
            status, fail_reason,
            target_key=result.target_key or target.key, model_id=ctx.model_id,
            attempt_count=ctx.state.attempts, router_result=ctx.router_result,
        )
        self._release()
        self._vip_after_finish()
        events.log_error_detail(
            ctx.request_id, ctx.method, self.exchange.url(), ctx.headers, ctx.body, status, result.content
        )
        return AttemptResult(
            Outcome.UPSTREAM_REJECTED,
            response_from_headers(None, result.content, status, result.headers),
            upstream_error=upstream_error,
            fail_reason=fail_reason,
        )

    def _settle_failure(
        self, result: PathResult, outcome: Outcome, *, status: int, reason: str, log_as: str, log_reason: str,
        retry=None,
    ) -> AttemptResult:
        """An attempt that fails without an upstream answer to surface (the
        request never completed): count it on the breaker unless the path
        already did, log it, remember the status for Dispatch, release the
        reservation. ``retry`` (CONNECT_FAILED only) is handed back to Dispatch."""
        self._count_failure(result)
        events.log_attempt(
            self.ctx.request_id, self.ctx.state.attempts, self.target.server, log_as, retry is not None,
            reason=log_reason,
        )
        self.ctx.state.last_status, self.ctx.state.last_reason = status, reason
        self._release()
        return AttemptResult(outcome, retry=retry)

    def _count_failure(self, result: PathResult) -> None:
        """Breaker accounting for a failed attempt, unless the path already did
        it (PD accounts against the decoder itself)."""
        if not result.breaker_accounted:
            self.servers.record_failure(self.target)

    # ------------------------------------------------------------------
    # streaming hand-off (today: _stream_success's response assembly)
    # ------------------------------------------------------------------

    def complete_stream(self, handoff: StreamHandoff) -> AttemptResult:
        response = StreamingHttpResponse(handoff.iterator, status=200, content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        # The prefix-cache write runs after the last streamed chunk has been
        # delivered to the client (gunicorn calls close() in a finally after
        # writing every chunk).
        self._attach_chooser_hook(response, handoff.status_code)
        self.ctx.disconnect.hand_off()
        return AttemptResult(Outcome.SUCCEEDED, response, streaming=True)

    def handoff(self, opened: OpenedStream, *, tap=None, callbacks=None) -> StreamHandoff:
        """Turn an opened upstream stream into the ``StreamHandoff`` Proxy
        hands to Django; the relay owns completion from here on."""
        ctx = self.ctx
        iterator = relay_sse(
            opened.upstream,
            request_start=opened.request_start,
            total_timeout=ctx.timeouts.stream_total,
            client_disconnected=ctx.client_disconnected,
            scope_disconnected=lambda: ctx.disconnect.disconnected,
            callbacks=callbacks or self.stream_callbacks(opened.status_code, opened.reason),
            tap=tap,
            # Issue #390: once the model finished, a client that leaves must not
            # cancel the upstream; the relay drains the usage/[DONE] tail.
            mark_generation_done=ctx.disconnect.mark_generation_done,
        )
        return StreamHandoff(opened.status_code, opened.reason, opened.headers, iterator)

    def stream_callbacks(self, status_code: int, reason: str) -> "AttemptStreamCallbacks":
        return AttemptStreamCallbacks(self, status_code=status_code, reason=reason)

    def exchange_for(self, target: Any) -> Exchange:
        """An ``Exchange`` bound to another target of the same request (PD's
        decode leg talks to a decoder, not to the attempt's prefiller)."""
        return Exchange(
            django_request=self.ctx.django_request,
            path=self.ctx.path,
            headers=self.ctx.headers,
            target=target,
            send=self.ctx.send_for(target),
            client=self.ctx.disconnect.upstream_client,
        )

    def release_target(self) -> None:
        """Public form of ``_release`` for paths that release the attempt's
        target mid-flight (PD frees the prefiller once prefill succeeded)."""
        self._release()

    # ------------------------------------------------------------------
    # router-internal exception (today: _finish_unhandled / Scenario-2 guard)
    # ------------------------------------------------------------------

    def abort(self, exc: BaseException) -> AttemptResult:
        fail_reason = f"unhandled {type(exc).__name__}: {exc}"[:200]
        logger.error("proxy unhandled %s request_id=%s: %s", type(exc).__name__, self.ctx.request_id, str(exc)[:200])
        events.safe_append_request_log(
            self.ctx.request_id, f"proxy unhandled exception: {fail_reason}\n{traceback.format_exc()}"
        )
        self._release()
        self.ledger.finish(502, fail_reason, attempt_count=self.ctx.state.attempts, router_result=self.ctx.router_result)
        self._vip_after_finish()
        return AttemptResult(Outcome.PROXY_ERROR, error_response(502, "502 Bad Gateway", "server_error"), fail_reason=fail_reason)

    def client_closed(self) -> AttemptResult:
        """The client is gone: nothing this attempt produces will be delivered.
        Finish as 499 (issue #323); no breaker record, no retry."""
        self._release()
        self.ledger.finish_client_closed()
        self._vip_after_finish()
        return AttemptResult(Outcome.CLIENT_CLOSED, HttpResponse(status=499))

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _log_status(self, status: int | None) -> None:
        events.log_attempt(self.ctx.request_id, self.ctx.state.attempts, self.target.server, "status", False, status=status)

    def _mark_fake_success(self, status_code: int, *, stream: bool) -> None:
        self.ctx.state.last_status = status_code
        self.ctx.state.last_reason = "fake success"
        events.append_request_log(
            self.ctx.request_id,
            json.dumps({
                "event": "fake_success",
                "server_id": self.target.id,
                "base_url": self.target.base_url,
                "status_code": status_code,
                "stream": stream,
            }, ensure_ascii=False),
        )
        self.servers.record_failure(self.target)

    def _remember_upstream(self, result: PathResult, status: int | None, fail_reason: str | None, upstream_error) -> None:
        state = self.ctx.state
        state.last_status = status or 502
        state.last_reason = result.reason or ""
        state.last_fail_reason = fail_reason
        state.last_content = result.content
        # Dispatch's exhausted path passes the last real upstream error through;
        # it only needs ``.headers`` from the upstream object.
        state.last_upstream = SimpleNamespace(headers=dict(result.headers or {})) if upstream_error is not None else None

    def _maybe_delay_opencode(self, status_code: int | None) -> None:
        if status_code is None or self.ctx.maybe_delay_opencode is None:
            return
        self.ctx.maybe_delay_opencode(self.ctx.user_agent, status_code)

    def _attach_chooser_hook(self, response, status_code: int) -> None:
        """Attach the chooser's ``on_response`` (Redis prefix-cache write) so it
        runs once the WSGI server has finished sending the response. The hook
        is captured NOW: the effective chooser can change during the request.
        An external target has no server identity: the external path records
        its key itself (``on_external_response``, issue #373)."""
        if self.target.kind is TargetKind.EXTERNAL:
            return
        hook = getattr(self.ctx.effective_chooser(), "on_response", None)
        if hook is None:
            return
        server, context = self.target.server, self.ctx.selection

        def callback():
            try:
                hook(server, context, status_code)
            except Exception as exc:  # noqa: BLE001
                events.log_chooser_response_hook_error(context, server, status_code, exc)

        attach_response_close_hook(response, callback)

    def _release(self) -> None:
        if self.released:
            return
        self.released = True
        if self.target.workload:
            self.servers.release(self.target)

    def _vip_after_finish(self) -> None:
        if self.ctx.after_finish is not None:
            self.ctx.after_finish(self.ctx.served_as_vip, self.ctx.model)


class AttemptStreamCallbacks:
    """Relay callbacks for a single-node (pd-mix) stream. PD subclasses this
    to account against the decoder instead of the prefiller target."""

    def __init__(self, attempt: Attempt, *, status_code: int, reason: str):
        self.a = attempt
        self.status_code = status_code
        self.reason = reason
        self.target_key = attempt.target.key
        # The relay reader's exception (issue #191), kept between on_* and
        # finish_* so the terminal fail_reason can name it.
        self.stream_exc: BaseException | None = None

    # -- success ---------------------------------------------------------------

    def on_first_chunk(self) -> None:
        now = timezone.now()
        self.a.ttft_ms = int((now - self.a.ctx.record.send_time).total_seconds() * 1000)
        # Persist immediately: ttft must survive any later failure.
        self.a.ledger.record_ttft(self.a.ttft_ms)

    def on_response_id(self, response_id: str) -> None:
        # The stream's first ``data:`` frame named the upstream response:
        # persist its id now (issue #383), like ttft, so a later timeout or
        # disconnect still leaves the handle for the vllm-ascend logs on the
        # row. Single-node streams store the bare id; the PD callbacks
        # compose the ``P: … -- D: …`` pair.
        self.a.ledger.record_vllm_id(response_id)

    def on_success(self, usage: dict | None) -> None:
        if is_fake_success(self.a.ctx.path, usage):
            # Issue #353: a stream that completed 2xx but reported zero output
            # tokens is a fake success; count the failure toward the breaker
            # instead of the success that would reset it.
            self.a._mark_fake_success(self.status_code, stream=True)
        else:
            self._record_success()
        self._finish_success(usage)

    def _record_success(self) -> None:
        self.a.servers.record_success(self.a.target)

    def _finish_success(self, usage: dict | None) -> None:
        model_name = self.a.ctx.selection.model_name if self.a.ctx.selection is not None else None
        self.a.ledger.finish_stream_success(
            self.status_code, self.reason, usage, self.target_key,
            model_name, self.a.ctx.state.attempts, self.a.ctx.selection, self.a.ttft_ms,
        )

    # -- timeouts / disconnects ---------------------------------------------------

    def on_total_timeout(self) -> None:
        self.a.servers.record_failure(self.a.target)
        events.log_request_context_for(self.a.ctx.selection)

    def finish_total_timeout(self) -> None:
        self.a.ledger.finish_stream_total_timeout(self.target_key, self.a.ctx.state.attempts)

    def on_client_closed(self) -> None:
        self.a.ledger.finish_stream_client_disconnected(self.target_key, self.a.ctx.state.attempts)

    def on_client_left(self, *, generation_done: bool, done_seen: bool, chunks_forwarded: int, bytes_forwarded: int) -> None:
        # Issue #390 diagnostics: what the client had received when it went
        # away, so the 499s can be split into "left after the answer" and
        # "left mid-generation" from the request log instead of guessing.
        events.safe_append_request_log(self.a.ctx.request_id, json.dumps({
            "event": "client_left",
            "generation_done": generation_done,
            "done_seen": done_seen,
            "chunks_forwarded": chunks_forwarded,
            "bytes_forwarded": bytes_forwarded,
            "ttft_ms": self.a.ttft_ms,
        }, ensure_ascii=False))

    def _note_stream_exception(self, exc: BaseException | None, *, event: str) -> None:
        """Issue #191: keep the reader's exception for the terminal
        ``fail_reason`` and log it as its own event. ``None`` is the
        pre-issue call shape: the row keeps the generic reason."""
        self.stream_exc = exc
        if exc is not None:
            events.log_stream_exception(self.a.ctx.request_id, exc, event=event, ttft_ms=self.a.ttft_ms)

    def on_read_timeout(self, exc: BaseException | None = None) -> None:
        events.log_request_context_for(self.a.ctx.selection)
        self._note_stream_exception(exc, event="stream_read_timeout")
        self.a.servers.record_failure(self.a.target)
        self.a.ctx.state.last_status, self.a.ctx.state.last_reason = 504, "Gateway Timeout"

    def finish_read_timeout(self) -> None:
        self.a.ledger.finish_stream_read_timeout(
            self.target_key, self.a.ctx.state.attempts, self.a.ctx.model, self.a.ctx.selection
        )

    def on_request_exception(self, exc: BaseException | None = None) -> None:
        events.log_request_context_for(self.a.ctx.selection)
        self._note_stream_exception(exc, event="stream_request_exception")
        self.a.servers.record_failure(self.a.target)
        self.a.ctx.state.last_status, self.a.ctx.state.last_reason = 502, "Bad Gateway"

    def finish_request_exception(self) -> None:
        self.a.ledger.finish_stream_request_exception(
            self._stream_fail_reason(), self.target_key, self.a.ctx.state.attempts, self.a.ctx.model, self.a.ctx.selection
        )

    def _stream_fail_reason(self) -> str:
        """Issue #191: the terminal row names the reader's exception instead
        of repeating its status line; the generic text stays when the relay
        reported none. 200 is the column's width."""
        exc = self.stream_exc
        if exc is None:
            return "502 Bad Gateway"
        return f"stream {type(exc).__name__}: {exc}"[:200]

    def on_unhandled(self, exc: BaseException) -> None:
        fail_reason = f"unhandled stream {type(exc).__name__}: {exc}"[:200]
        logger.error("proxy stream unhandled %s request_id=%s: %s", type(exc).__name__, self.a.ctx.request_id, str(exc)[:200])
        try:
            events.safe_append_request_log(
                self.a.ctx.request_id, f"proxy stream unhandled exception: {fail_reason}\n{traceback.format_exc()}"
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            # The row carries the same self-describing reason as the log
            # (issue #191), not a second copy of the status line.
            self.a.ledger.finish_stream_request_exception(
                fail_reason, self.target_key, self.a.ctx.state.attempts, self.a.ctx.model, self.a.ctx.selection
            )
        except Exception:  # noqa: BLE001
            logger.exception("failed to finish streaming record %s after unhandled exception", self.a.ctx.request_id)

    # -- finally ------------------------------------------------------------------

    def on_release(self) -> None:
        self.a._release()

    def on_stream_done(self) -> None:
        self.a._vip_after_finish()
        self.a.ctx.disconnect.close()
        flush_request_log(self.a.ctx.request_id)


__all__ = ["Attempt", "AttemptStreamCallbacks", "RelayOutcome", "AttemptDetails"]
