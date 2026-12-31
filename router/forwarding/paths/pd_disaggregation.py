"""④b Pd-Disaggregation: prefill → pick decoder → decode, with the KV-transfer
recompute loop (design doc §3.7 / decision D12).

The path owns everything PD-specific — decoder selection (least active
tokens in the prefiller's cluster), the recompute loop, prefill / decode
legs, phase columns — and talks to the rest of the kernel only through the
``Path`` protocol and the attempt's ports (``exchange`` / ``ledger`` /
``servers``). To Proxy it exposes nothing but success-or-failure plus the
details; Proxy never learns that a PD request has two legs.

Replaces the former PD forward service (removed), which reached back into
``ProxyService`` for ten helpers. The leg senders ``_do_prefill`` and
``_post_decode`` keep their signatures: they are the natural exchange points
and the seams the tests use to inject fakes.
"""
from __future__ import annotations

import json
import logging
import time
import traceback
from dataclasses import dataclass
from typing import Any

import requests
from django.utils import timezone

from router.config import APP_CONFIG
from router.forwarding.attempt import Attempt, AttemptStreamCallbacks
from router.forwarding.contexts import Target
from router.forwarding.transport import http
from router.forwarding.domain.body import (
    build_decode_body,
    build_prefill_body,
    effective_output_limit,
    extend_for_recompute,
)
from router.forwarding.contracts import AttemptDetails, Outcome, PathResult, StreamHandoff, Usage
from router.forwarding.transport.exchange import EagerResult
from router.forwarding.transport.finish import sse_error_frame
from router.forwarding.domain.outcomes import FailurePolicy, check_context_overflow, extract_fail_reason
from router.forwarding.transport.relay import RelayOutcome, relay_sse
from router.forwarding.domain.usage import (
    is_fake_success,
    iter_sse_data_objects,
    response_id_of,
    rewrite_json_cached_tokens,
    rewrite_sse_chunk_cached_tokens,
    usage_counts,
)
from router.observability import events
from router.observability.request_log import append_request_log, flush_request_log
from router.utils.headers import build_upstream_headers
from router.utils.target import pd_vllm_id

logger = logging.getLogger(__name__)

PD_POLICY = (
    FailurePolicy.RETRY_ON_CONNECT
    | FailurePolicy.OVERFLOW_TO_DISPATCH
    | FailurePolicy.SURFACE_UPSTREAM
    | FailurePolicy.BREAKER_ON_4XX
)


class _PrefillHttpError(Exception):
    def __init__(self, status_code: int, reason: str, response, content: bytes):
        super().__init__(f"prefill HTTP {status_code}")
        self.status_code = status_code
        self.reason = reason
        self.response = response
        self.content = content


@dataclass(frozen=True)
class PrefillResult:
    """Phase-1 output / phase-2 input (the third kind of data a path handles)."""

    kv_params: dict
    prompt_tokens: int
    cached_tokens: int
    ttft_ms: int | None
    elapsed_ms: int
    vllm_id: str | None = None       # the prefill probe's response id (issue #383)


@dataclass(frozen=True)
class _DecodeRound:
    """One decoder dispatch: the server row, its URL and the decoder as a
    ``Target`` (whose ``key`` is the decode-phase string written to the
    request row). Built by ``PdDisaggregation._open_decode_round``."""

    decoder: Any
    url: str
    target: Target

    @property
    def key(self) -> str:
        return self.target.key


# --------------------------------------------------------------------------
# pure helpers (moved from the legacy service)
# --------------------------------------------------------------------------

def _extract_kv_params(prefill_json: dict) -> dict:
    params = prefill_json.get("kv_transfer_params")
    return params if isinstance(params, dict) and params else {}


def _json_or_none(content: bytes) -> dict | None:
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _first_choice(data: dict | None) -> dict | None:
    if not data:
        return None
    choices = data.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        return choices[0]
    return None


def _is_recomputed(choice: dict) -> bool:
    return choice.get("stop_reason") == "recomputed" or choice.get("finish_reason") == "recomputed"


def _accumulate_content(data: dict | None, generated: str) -> str:
    choice = _first_choice(data)
    if not choice:
        return generated
    message = choice.get("message") or {}
    content = message.get("content") if isinstance(message, dict) else None
    if content is None:
        content = choice.get("text")
    if isinstance(content, str):
        return generated + content
    return generated


def _stream_choice_content(choice: dict) -> str | None:
    """The text a streaming ``choices[0]`` carries: ``delta.content``, else
    ``message.content``, else ``text``; ``None`` when it carries no string."""
    delta = choice.get("delta") or {}
    content = delta.get("content") if isinstance(delta, dict) else None
    if not content:
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) else None
    if not content:
        content = choice.get("text")
    return content if isinstance(content, str) else None


def _scan_chunk(chunk: bytes, generated: str, completion_tokens: int) -> tuple[str, int, bool]:
    """Parse one SSE chunk: accumulate content, detect recomputed."""
    try:
        text = chunk.decode("utf-8").strip()
    except UnicodeDecodeError:
        return generated, completion_tokens, False
    recomputed = False
    for obj in iter_sse_data_objects(text):
        choice = _first_choice(obj)
        if not choice:
            continue
        content = _stream_choice_content(choice)
        if isinstance(content, str):
            generated += content
            completion_tokens += 1
        if _is_recomputed(choice):
            recomputed = True
    return generated, completion_tokens, recomputed


class RecomputeTap:
    """Relay ``ChunkTap`` for the decode stream: rewrites cached_tokens on
    every forwarded frame and aborts the relay when the decoder reports
    ``stop_reason == "recomputed"`` (KV-transfer miss → re-prefill)."""

    def __init__(self, generated: str, completion_tokens: int, cached_tokens: int):
        self.generated = generated
        self.completion_tokens = completion_tokens
        self.cached_tokens = cached_tokens
        self.aborted = False

    def on_chunk(self, chunk: bytes) -> bytes | None:
        self.generated, self.completion_tokens, recomputed = _scan_chunk(chunk, self.generated, self.completion_tokens)
        if recomputed:
            self.aborted = True
            return None
        return rewrite_sse_chunk_cached_tokens(chunk, self.cached_tokens)


# --------------------------------------------------------------------------
# the path
# --------------------------------------------------------------------------

class PdDisaggregation:
    policy = PD_POLICY

    def __init__(self, circuit_breaker: Any = None):
        pd_config = APP_CONFIG.get("pd", {})
        self.recompute_max = int(pd_config.get("recompute_max", 3))
        # No prefill read timeout (issue #323): a fixed cap killed requests
        # that were merely queued long. Prefill waits as long as the
        # prefiller needs; the connect timeout still applies and the
        # llm-choosing deadline still clamps internal routing calls.
        self.prefill_timeout = (float(pd_config.get("prefill_connect_timeout_seconds", 5)), None)
        # Optional observer seam (tests inject a fake breaker); production
        # accounting goes through the attempt's ServerLedger port.
        self.circuit_breaker = circuit_breaker

    # -- breaker accounting per leg ------------------------------------------

    def _failure(self, attempt: Attempt, node: Any) -> None:
        if self.circuit_breaker is not None:
            self.circuit_breaker.record_failure(node.server if hasattr(node, "server") else node)
        else:
            attempt.servers.record_failure(node)

    def _success(self, attempt: Attempt, node: Any) -> None:
        if self.circuit_breaker is not None:
            self.circuit_breaker.record_success(node.server if hasattr(node, "server") else node)
        else:
            attempt.servers.record_success(node)

    # -- Path protocol -----------------------------------------------------------

    def send(self, attempt: Attempt, body: bytes) -> PathResult:
        prefill = self._prefill(attempt, body)
        if isinstance(prefill, PathResult):
            return prefill
        decode_start = time.monotonic()
        try:
            return self._normal_decode(attempt, body, prefill)
        finally:
            # Decode phase ended (success, error, or retry handoff): the wall
            # time covers KV-transfer wait, decoder (re)selection and all
            # recompute rounds.
            attempt.ctx.ledger.record_decode_latency(int((time.monotonic() - decode_start) * 1000))

    def open_stream(self, attempt: Attempt, body: bytes):
        prefill = self._prefill(attempt, body)
        if isinstance(prefill, PathResult):
            return prefill
        return StreamHandoff(200, "OK", {}, self._stream_decode(attempt, body, prefill))

    # -- Phase 1: prefill ------------------------------------------------------------

    def _prefill(self, attempt: Attempt, body: bytes):
        ctx, target = attempt.ctx, attempt.target
        prefiller, state, record, selection = target.server, ctx.state, ctx.record, ctx.selection
        prefiller_url = http.build_url(prefiller.base_url, ctx.path, ctx.query_string)
        prefill_start = time.monotonic()
        append_request_log(record.id, json.dumps({
            "event": "pd_prefill_start",
            "prefiller_id": prefiller.id,
            "prefiller_url": prefiller.base_url,
            "group_id": getattr(prefiller, "group_id", None),
        }, ensure_ascii=False))
        # Attempt.begin already reserved the prefiller, recorded the attempt
        # and the choosing latency, and set task_status=prefilling.
        try:
            prefill_json, prompt_tokens, cached_tokens = self._do_prefill(
                prefiller, prefiller_url, ctx.headers, body, ctx.disconnect, timeout=ctx.prefill_timeout(),
            )
        except requests.exceptions.ReadTimeout:
            if ctx.disconnect.disconnected:
                return self._prefill_client_closed(attempt)
            logger.warning("PD prefill read timeout on %s", prefiller.base_url)
            ctx.ledger.set_phase("processing")
            self._log_prefill_error(attempt, "read_timeout", prefill_start)
            attempt.release_target()
            self._failure(attempt, target)
            state.last_status, state.last_reason = 504, "Gateway Timeout"
            return PathResult(Outcome.READ_TIMEOUT, breaker_accounted=True,
                              details=AttemptDetails(prefill_latency_ms=self._elapsed(prefill_start), failed_leg="prefill"))
        except requests.RequestException as exc:
            if ctx.disconnect.disconnected:
                return self._prefill_client_closed(attempt)
            is_connection = http.is_connection_failure(exc)
            logger.warning("PD prefill %s on %s: %s", "connection error" if is_connection else "request error", prefiller.base_url, exc)
            ctx.ledger.set_phase("processing")
            self._log_prefill_error(attempt, "connection" if is_connection else "request_error", prefill_start, reason=str(exc)[:500])
            attempt.release_target()
            self._failure(attempt, target)
            state.last_status, state.last_reason = 502, "Bad Gateway"
            return PathResult(
                Outcome.CONNECT_FAILED if is_connection else Outcome.UPSTREAM_ABORTED,
                fail_reason=str(exc)[:500], error_type=type(exc).__name__, breaker_accounted=True,
                details=AttemptDetails(prefill_latency_ms=self._elapsed(prefill_start), failed_leg="prefill"),
            )
        except _PrefillHttpError as exc:
            logger.warning("PD prefill HTTP %s on %s", exc.status_code, prefiller.base_url)
            self._log_prefill_error(attempt, "http", prefill_start, status_code=exc.status_code, content=exc.content)
            fail_reason = extract_fail_reason(exc.content, exc.reason)
            state.last_status, state.last_reason = exc.status_code, exc.reason
            state.last_content, state.last_fail_reason = exc.content, fail_reason
            state.last_upstream = exc.response
            headers = self._safe_headers(exc.response)
            elapsed = self._elapsed(prefill_start)
            attempt.release_target()
            if check_context_overflow(exc.status_code, target.context_window, fail_reason):
                # Dispatch decides: a same-model prefiller with a strictly
                # larger window (the window only ever gates the prefill tier,
                # candidates come from list_pd_holders, issue #248). The
                # output-budget ladder cannot help a max_tokens=1 probe, so
                # it is disabled for this overflow.
                events.log_request_context_for(selection)
                ctx.ledger.set_phase("processing")
                return PathResult(Outcome.UPSTREAM_REJECTED, exc.status_code, exc.reason, exc.content, headers,
                                  fail_reason=fail_reason, breaker_accounted=True, allow_output_reduction=False,
                                  details=AttemptDetails(prefill_latency_ms=elapsed, failed_leg="prefill"))
            self._failure(attempt, target)
            return PathResult(Outcome.UPSTREAM_REJECTED, exc.status_code, exc.reason, exc.content, headers,
                              fail_reason=fail_reason, breaker_accounted=True, allow_overflow_retry=False,
                              details=AttemptDetails(prefill_latency_ms=elapsed, failed_leg="prefill"))

        kv_params = _extract_kv_params(prefill_json)
        # The prefill probe is a real completion: its response id is the
        # prefill leg's handle on the vllm-ascend side (issue #383).
        prefill_vllm_id = response_id_of(prefill_json)
        # The prefill probe generates exactly one token (max_tokens=1), so its
        # completion is the request's first-token moment.
        prefill_ttft = int((timezone.now() - record.send_time).total_seconds() * 1000)
        prefill_ms = self._elapsed(prefill_start)
        append_request_log(record.id, json.dumps({
            "event": "pd_prefill_success",
            "prefiller_url": prefiller.base_url,
            "prompt_tokens": prompt_tokens,
            "cached_tokens": cached_tokens,
            "prefix_cache_ratio": round(cached_tokens / prompt_tokens, 4) if prompt_tokens else 0.0,
            "has_kv_params": bool(kv_params),
            "elapsed_ms": prefill_ms,
            "ttft_ms": prefill_ttft,
            "vllm_id": pd_vllm_id(prefill_vllm_id),
        }, ensure_ascii=False))
        # Prefill succeeded: release the prefiller and transition to neutral
        # "processing". cached_tokens is authoritative from the prefiller and
        # fixed at this point; prefill_latency is final here too (issue #330).
        # The prefill id (``P: <id>``) rides on the same write and survives a
        # later decode failure the same way (issue #383).
        ctx.ledger.record_prefill(
            Usage(prompt_tokens, 0, cached_tokens, reported=True), prefill_ms,
            ttft_ms=(None if ctx.is_stream else prefill_ttft),
            vllm_id=pd_vllm_id(prefill_vllm_id),
        )
        attempt.release_target()
        if ctx.disconnect.disconnected:
            append_request_log(record.id, json.dumps({"event": "pd_prefill_cancelled", "prefiller_url": prefiller.base_url}, ensure_ascii=False))
            return PathResult(Outcome.CLIENT_CLOSED, details=AttemptDetails(prefill_latency_ms=prefill_ms, ttft_ms=prefill_ttft))
        return PrefillResult(kv_params, prompt_tokens, cached_tokens, prefill_ttft, prefill_ms, vllm_id=prefill_vllm_id)

    def _prefill_client_closed(self, attempt: Attempt) -> PathResult:
        """The client cancelled while the prefill was in flight (issue #323):
        release the reserved prefiller, log the cancellation, finish as 499.
        Not an upstream failure: no breaker record, no retry."""
        append_request_log(attempt.ctx.request_id, json.dumps({
            "event": "pd_prefill_cancelled", "prefiller_url": attempt.target.base_url,
        }, ensure_ascii=False))
        attempt.release_target()
        return PathResult(Outcome.CLIENT_CLOSED, details=AttemptDetails(failed_leg="prefill"))

    def _do_prefill(self, prefiller, prefiller_url: str, headers: dict, body: bytes, disconnect_scope, *, timeout=None):
        """Phase 1 send: prefill-only body through the cancellable client.
        ``timeout`` is the leg's socket plan — (connect, None) clamped to a
        routing probe's deadline by ``RequestContext.prefill_timeout``; the
        default is the unclamped plan."""
        if timeout is None:
            timeout = self.prefill_timeout
        prefill_body = build_prefill_body(body)
        req_headers = build_upstream_headers(headers, prefiller)
        response = disconnect_scope.upstream_client.request(
            "POST",
            prefiller_url,
            headers=req_headers,
            data=prefill_body,
            timeout=timeout,
        )
        if response.status_code >= 400:
            raise _PrefillHttpError(response.status_code, response.reason or "", response, response.content)
        try:
            prefill_json = response.json()
        except (ValueError, json.JSONDecodeError):
            prefill_json = {}
        prompt_tokens, _completion, cached_tokens = usage_counts(prefill_json.get("usage"))
        return prefill_json, prompt_tokens, cached_tokens

    # -- Phase 2: the decode loop ------------------------------------------------------
    # Two drivers — eager (``_normal_decode``) and stream (``_stream_decode``) —
    # share all of the bookkeeping: opening a decoder round, the recompute
    # accounting and the decode-leg details. Only the I/O (one POST vs. the SSE
    # relay) and the terminal delivery (a ``PathResult`` vs. SSE frames + a
    # ledger finish) differ. The stream driver keeps a loop of its own because
    # its recompute state must survive across ``yield`` (design R1).

    @staticmethod
    def _decode_details(prefill: PrefillResult, recompute_count: int, **extra) -> AttemptDetails:
        """The details every decode-phase ``PathResult`` carries."""
        return AttemptDetails(
            ttft_ms=prefill.ttft_ms, prefill_latency_ms=prefill.elapsed_ms,
            recompute_count=recompute_count, failed_leg="decode", **extra,
        )

    def _open_decode_round(
        self, attempt: Attempt, prefill: PrefillResult, attempted_decoder_ids: set[int], *, recompute_count: int,
    ) -> "_DecodeRound | None":
        """Pick the next decoder of the prefiller's cluster and do the round's
        opening bookkeeping, once for both drivers: the tried decoders are
        excluded, the choice is logged, workload + active tokens are reserved,
        the phase switches to ``decoding`` and the decode-phase target
        (``P: X -- D: Y[ -- KV_TRANS_FAIL]``) is recorded as the attempt.
        ``None`` when the cluster has no routable decoder left (logged; the
        terminal reason is set on the request state)."""
        ctx, target = attempt.ctx, attempt.target
        prefiller, state, selection = target.server, ctx.state, ctx.selection
        decoder = ctx.server_ledger.pick_decoder(prefiller.group_id, attempted_decoder_ids)
        if decoder is None:
            logger.error("No routable decoder in cluster %s for PD request", prefiller.group_id)
            append_request_log(ctx.request_id, json.dumps({
                "event": "pd_no_decoder",
                "group_id": prefiller.group_id,
                "attempted_decoder_ids": sorted(attempted_decoder_ids),
                "recompute_count": recompute_count,
            }, ensure_ascii=False))
            state.last_status, state.last_reason = 502, "no routable decoder in cluster"
            return None
        attempted_decoder_ids.add(decoder.id)
        append_request_log(ctx.request_id, json.dumps({
            "event": "pd_decoder_chosen",
            "decoder_id": decoder.id,
            "decoder_url": decoder.base_url,
            "active_tokens": float(getattr(decoder, "active_tokens", 0.0) or 0.0),
            "recompute_count": recompute_count,
        }, ensure_ascii=False))
        state.last_server = decoder
        ctx.server_ledger.reserve_decoder(decoder, float(prefill.prompt_tokens or 0))
        ctx.ledger.set_phase("decoding")
        decoder_target = Target.decoder(decoder, target.key, recompute_count > 0)
        state.last_target_pod_ip = decoder_target.key
        ctx.ledger.record_attempt(decoder_target.key, state.attempts, getattr(selection, "prefix_cache", None), getattr(selection, "last_match", None))
        return _DecodeRound(decoder, http.build_url(decoder.base_url, ctx.path, ""), decoder_target)

    def _log_recompute(self, attempt: Attempt, decoder_url: str, recompute_count: int, *, vllm_id: str | None = None) -> None:
        """The recompute event. ``vllm_id`` (issue #383) names the aborted
        decode round's response id pair — the only place it is kept once the
        next round replaces it on the request row."""
        event = {
            "event": "pd_recompute",
            "decoder_url": decoder_url,
            "recompute_count": recompute_count,
            "recompute_max": self.recompute_max,
        }
        if vllm_id:
            event["vllm_id"] = vllm_id
        append_request_log(attempt.ctx.request_id, json.dumps(event, ensure_ascii=False))

    def _recompute_limit_exceeded(self, attempt: Attempt, recompute_count: int) -> str:
        """The limit branch both drivers share — the error log, the event and
        the terminal reason. Returns the fail reason to surface."""
        logger.error("PD recompute limit (%s) exceeded for request %s", self.recompute_max, attempt.ctx.request_id)
        append_request_log(attempt.ctx.request_id, json.dumps({
            "event": "pd_recompute_limit_exceeded",
            "recompute_count": recompute_count,
            "recompute_max": self.recompute_max,
        }, ensure_ascii=False))
        attempt.ctx.state.last_status, attempt.ctx.state.last_reason = 502, "PD recompute limit exceeded"
        return "PD recompute limit exceeded"

    def _normal_decode(self, attempt: Attempt, body: bytes, prefill: PrefillResult) -> PathResult:
        ctx = attempt.ctx
        decode_body = build_decode_body(body, prefill.kv_params)
        generated = ""
        completion_tokens = 0
        recompute_count = 0
        attempted_decoder_ids: set[int] = set()
        origin_max_tokens = effective_output_limit(body)

        while True:
            if ctx.disconnect.disconnected:
                # Client gone: no further decoder dispatch (issue #323).
                return PathResult(Outcome.CLIENT_CLOSED, details=self._decode_details(prefill, recompute_count))
            leg = self._open_decode_round(attempt, prefill, attempted_decoder_ids, recompute_count=recompute_count)
            if leg is None:
                return PathResult(Outcome.UPSTREAM_ABORTED, fail_reason="no routable decoder in cluster", breaker_accounted=True,
                                  details=self._decode_details(prefill, recompute_count))
            decoder, decoder_url, decoder_target, current_target = leg.decoder, leg.url, leg.target, leg.key

            try:
                response, content, status_code = self._post_decode(
                    decoder, decoder_url, ctx.headers, decode_body, ctx.disconnect, timeout=ctx.decode_eager_timeout(),
                )
            except requests.exceptions.ReadTimeout:
                return self._decode_read_timeout(attempt, decoder, decoder_target, prefill, recompute_count)
            except requests.RequestException as exc:
                return self._decode_request_error(attempt, decoder, decoder_target, prefill, recompute_count, exc)
            if status_code >= 400:
                return self._decode_rejected(
                    attempt, decoder, decoder_target, current_target, prefill, recompute_count,
                    response, content, status_code,
                )

            data = _json_or_none(content)
            choice = _first_choice(data)
            generated = _accumulate_content(data, generated)
            _prompt, usage_completion, _cached = usage_counts(data.get("usage") if data else None)
            completion_tokens += usage_completion

            if data and choice and _is_recomputed(choice):
                # KV-transfer miss: the decoder re-prefilled; one more round
                # with the generated text appended, up to recompute_max.
                recompute_count += 1
                self._log_recompute(
                    attempt, decoder.base_url, recompute_count,
                    vllm_id=pd_vllm_id(prefill.vllm_id, response_id_of(data)),
                )
                ctx.server_ledger.release_decoder(decoder, float(prefill.prompt_tokens or 0))
                ctx.ledger.set_phase("processing")
                if recompute_count > self.recompute_max:
                    return PathResult(Outcome.UPSTREAM_ABORTED, fail_reason=self._recompute_limit_exceeded(attempt, recompute_count),
                                      breaker_accounted=True, details=self._decode_details(prefill, recompute_count, decoder_key=current_target))
                decode_body = extend_for_recompute(body, generated, origin_max_tokens, completion_tokens, recompute_count)
                continue

            return self._decode_succeeded(
                attempt, decoder, decoder_target, current_target, prefill, response, content, data, status_code,
                completion_tokens, recompute_count,
            )

    def _decode_error_prelude(
        self, attempt: Attempt, decoder, prefill: PrefillResult, recompute_count: int
    ) -> PathResult | None:
        """A decode leg failed: hand the decoder back; ``CLIENT_CLOSED`` when the
        client is already gone (nothing left to report), else ``None``."""
        ctx = attempt.ctx
        ctx.server_ledger.release_decoder(decoder, float(prefill.prompt_tokens or 0))
        if ctx.disconnect.disconnected:
            return PathResult(Outcome.CLIENT_CLOSED, details=self._decode_details(prefill, recompute_count))
        return None

    def _decode_read_timeout(
        self, attempt: Attempt, decoder, decoder_target, prefill: PrefillResult, recompute_count: int
    ) -> PathResult:
        """The decode leg timed out (a real upstream failure): count the
        failure, 504 — unless the client is already gone."""
        ctx = attempt.ctx
        closed = self._decode_error_prelude(attempt, decoder, prefill, recompute_count)
        if closed is not None:
            return closed
        append_request_log(ctx.request_id, json.dumps({
            "event": "pd_decode_error", "error_type": "read_timeout",
            "decoder_url": decoder.base_url, "recompute_count": recompute_count,
        }, ensure_ascii=False))
        self._failure(attempt, decoder_target)
        ctx.state.last_status, ctx.state.last_reason = 504, "Gateway Timeout"
        return PathResult(
            Outcome.READ_TIMEOUT, breaker_accounted=True, details=self._decode_details(prefill, recompute_count)
        )

    def _decode_request_error(
        self, attempt: Attempt, decoder, decoder_target, prefill: PrefillResult, recompute_count: int, exc: Exception
    ) -> PathResult:
        """The decode leg raised a connection or request error: count the
        failure, 502 — unless the client is already gone."""
        ctx = attempt.ctx
        closed = self._decode_error_prelude(attempt, decoder, prefill, recompute_count)
        if closed is not None:
            return closed
        is_connection = http.is_connection_failure(exc)
        logger.warning(
            "PD decode %s on %s: %s", "connection error" if is_connection else "request error", decoder.base_url, exc
        )
        append_request_log(ctx.request_id, json.dumps({
            "event": "pd_decode_error", "error_type": "connection" if is_connection else "request_error",
            "decoder_url": decoder.base_url, "reason": str(exc)[:500], "recompute_count": recompute_count,
        }, ensure_ascii=False))
        self._failure(attempt, decoder_target)
        ctx.state.last_status, ctx.state.last_reason = 502, "Bad Gateway"
        return PathResult(
            Outcome.CONNECT_FAILED if is_connection else Outcome.UPSTREAM_ABORTED,
            fail_reason=str(exc)[:500], error_type=type(exc).__name__, breaker_accounted=True,
            allow_overflow_retry=False,
            details=self._decode_details(prefill, recompute_count),
        )

    def _decode_rejected(
        self, attempt: Attempt, decoder, decoder_target, current_target, prefill: PrefillResult, recompute_count: int,
        response, content, status_code: int,
    ) -> PathResult:
        """The decoder answered >= 400: no retry on this server. A 400 naming the
        context window is a capacity overflow handed to Dispatch as such (not a
        health failure); any other error is terminal and counts on the decoder."""
        ctx = attempt.ctx
        append_request_log(ctx.request_id, json.dumps({
            "event": "pd_decode_response",
            "decoder_url": decoder.base_url,
            "status_code": status_code,
            "recompute_count": recompute_count,
            "is_error": True,
            "response_body": events.decode_body_for_log(content)[:5000],
        }, ensure_ascii=False))
        fail_reason = extract_fail_reason(content, response.reason or "")
        ctx.state.last_status, ctx.state.last_reason = status_code, response.reason or ""
        ctx.state.last_content, ctx.state.last_fail_reason = content, fail_reason
        ctx.state.last_upstream = response
        ctx.server_ledger.release_decoder(decoder, float(prefill.prompt_tokens or 0))
        # A 400 naming the context window is a capacity overflow, not a
        # health failure: let Dispatch retry on a larger-window
        # prefiller. The prefill probe uses max_tokens=1, so a prompt
        # that fits the prefiller but leaves no room for the output
        # budget only overflows here, on the decode leg.
        decoder_window = getattr(decoder, "context_window", None)
        overflow_window = decoder_window if decoder_window is not None else attempt.target.context_window
        is_overflow = check_context_overflow(status_code, overflow_window, fail_reason)
        if not is_overflow:
            self._failure(attempt, decoder_target)
        return PathResult(
            Outcome.UPSTREAM_REJECTED, status_code, response.reason or "", content, self._safe_headers(response),
            fail_reason=fail_reason, breaker_accounted=True, allow_overflow_retry=is_overflow,
            target_key=current_target,
            details=self._decode_details(prefill, recompute_count, decoder_key=current_target),
        )

    def _decode_succeeded(
        self, attempt: Attempt, decoder, decoder_target, current_target, prefill: PrefillResult, response, content,
        data, status_code: int, completion_tokens: int, recompute_count: int,
    ) -> PathResult:
        """Terminal decode success: breaker accounting (issue #353: zero accumulated
        output tokens is a fake success), the success log, the decoder release and
        the result the client receives."""
        ctx = attempt.ctx
        usage_dict = data.get("usage") if isinstance(data, dict) else None
        # The decode response is the one the client receives: its id
        # completes the request's vllm_id pair (issue #383).
        decode_vllm_id = pd_vllm_id(prefill.vllm_id, response_id_of(data))
        if completion_tokens == 0 and is_fake_success(ctx.path, usage_dict):
            self._failure(attempt, decoder_target)
            append_request_log(ctx.request_id, json.dumps({
                "event": "fake_success", "decoder_url": decoder.base_url, "status_code": status_code, "stream": False,
            }, ensure_ascii=False))
        else:
            self._success(attempt, decoder_target)
        # The prefiller's breaker success is recorded at terminal success
        # (today: _notify_chooser_response(prefiller, ...)).
        self._success(attempt, attempt.target)
        append_request_log(ctx.request_id, json.dumps({
            "event": "pd_decode_success",
            "decoder_url": decoder.base_url,
            "status_code": status_code,
            "prompt_tokens": prefill.prompt_tokens,
            "completion_tokens": completion_tokens,
            "cached_tokens": prefill.cached_tokens,
            "recompute_count": recompute_count,
            "ttft_ms": prefill.ttft_ms,
            "vllm_id": decode_vllm_id,
        }, ensure_ascii=False))
        _prompt, output_tokens, _cached = usage_counts(usage_dict)
        ctx.server_ledger.release_decoder(decoder, float(prefill.prompt_tokens or 0))
        return PathResult(
            Outcome.SUCCEEDED, status_code, response.reason or "",
            rewrite_json_cached_tokens(content, prefill.cached_tokens), self._safe_headers(response),
            details=AttemptDetails(
                usage=Usage(prefill.prompt_tokens, output_tokens, prefill.cached_tokens, reported=True),
                ttft_ms=prefill.ttft_ms, prefill_latency_ms=prefill.elapsed_ms, recompute_count=recompute_count,
                decoder_key=current_target, response_id=decode_vllm_id,
            ),
            breaker_accounted=True, target_key=current_target,
        )

    def _post_decode(self, decoder, decoder_url: str, headers: dict, decode_body: bytes, disconnect_scope, *, timeout=None):
        """Phase 2 send (eager): through the cancellable client so a client
        cancel aborts the in-flight decode POST. ``timeout`` is the leg's
        socket plan clamped to a routing probe's deadline by
        ``RequestContext.decode_eager_timeout``; the default is the normal
        (connect, read) plan from config."""
        if timeout is None:
            timeout = self._normal_timeout()
        req_headers = build_upstream_headers(headers, decoder)
        response = disconnect_scope.upstream_client.request(
            "POST", decoder_url, headers=req_headers, data=decode_body, timeout=timeout,
        )
        return response, response.content, response.status_code

    # -- Phase 2 (stream): the generator owns the recompute loop -------------------------

    def _stream_decode(self, attempt: Attempt, body: bytes, prefill: PrefillResult):
        ctx, target = attempt.ctx, attempt.target
        state, selection = ctx.state, ctx.selection
        decode_body = build_decode_body(body, prefill.kv_params)
        origin_max_tokens = effective_output_limit(body)

        def generate():
            nonlocal decode_body
            generated = ""
            completion_tokens = 0
            recompute_count = 0
            attempted_decoder_ids: set[int] = set()
            stream_start = time.monotonic()      # one absolute budget for the whole stream (all recompute rounds)
            current_decoder = None
            current_target = target.key
            decoder_released = True
            callbacks = _PdStreamCallbacks(self, attempt, prefill)

            def release_current_decoder():
                nonlocal current_decoder, decoder_released
                if current_decoder is not None and not decoder_released:
                    ctx.server_ledger.release_decoder(current_decoder, float(prefill.prompt_tokens or 0))
                    decoder_released = True

            callbacks.release_hook = release_current_decoder

            def after_finish():
                if ctx.after_finish is not None:
                    ctx.after_finish(ctx.served_as_vip, ctx.model)

            try:
                while True:
                    if ctx.disconnect.disconnected:
                        # Client gone (issue #323): stop dispatching decoders
                        # and end the stream — nothing further is delivered.
                        ctx.ledger.finish_stream_client_disconnected(current_target, state.attempts)
                        release_current_decoder()
                        after_finish()
                        return
                    leg = self._open_decode_round(attempt, prefill, attempted_decoder_ids, recompute_count=recompute_count)
                    if leg is None:
                        message = "No routable decoder in PD cluster"
                        events.log_request_context_for(selection)
                        yield sse_error_frame(message, "server_error")
                        ctx.ledger.finish_stream_request_exception(message, current_target, state.attempts, ctx.model, selection)
                        after_finish()
                        return
                    decoder, decoder_target = leg.decoder, leg.target
                    current_decoder = decoder
                    decoder_released = False
                    current_target = leg.key
                    callbacks.bind_decoder(decoder_target, current_target)

                    opened = attempt.exchange_for(decoder_target).open_stream(decode_body, timeout=ctx.stream_timeout, query="")
                    if isinstance(opened, EagerResult):
                        if opened.outcome is Outcome.UPSTREAM_REJECTED:
                            try:
                                content = opened.content
                            except Exception:  # noqa: BLE001
                                content = b""
                            append_request_log(ctx.request_id, json.dumps({
                                "event": "pd_decode_response",
                                "decoder_url": decoder.base_url,
                                "status_code": opened.status_code,
                                "recompute_count": recompute_count,
                                "is_error": True,
                                "response_body": events.decode_body_for_log(content)[:5000],
                            }, ensure_ascii=False))
                            events.log_request_context_for(selection)
                            fail_reason = extract_fail_reason(content, opened.reason or "")
                            self._failure(attempt, decoder_target)
                            if content:
                                yield content
                            ctx.ledger.finish_upstream_error(
                                opened.status_code, fail_reason, current_target, ctx.model, state.attempts, selection
                            )
                            release_current_decoder()
                            after_finish()
                            return
                        # Transport error while opening the decode stream.
                        if ctx.disconnect.disconnected:
                            ctx.ledger.finish_stream_client_disconnected(current_target, state.attempts)
                            release_current_decoder()
                            after_finish()
                            return
                        logger.warning("PD decode connection error on %s: %s", decoder.base_url, opened.exc)
                        append_request_log(ctx.request_id, json.dumps({
                            "event": "pd_decode_error", "error_type": "connection",
                            "decoder_url": decoder.base_url, "reason": str(opened.exc)[:500],
                            "recompute_count": recompute_count,
                        }, ensure_ascii=False))
                        events.log_request_context_for(selection)
                        self._failure(attempt, decoder_target)
                        yield sse_error_frame("502 Bad Gateway", "server_error")
                        ctx.ledger.finish_stream_request_exception(
                            "502 Bad Gateway", current_target, state.attempts, ctx.model, selection
                        )
                        release_current_decoder()
                        after_finish()
                        return

                    tap = RecomputeTap(generated, completion_tokens, prefill.cached_tokens)
                    result = yield from relay_sse(
                        opened.upstream,
                        request_start=stream_start,
                        total_timeout=ctx.timeouts.stream_total,
                        client_disconnected=ctx.client_disconnected,
                        scope_disconnected=lambda: ctx.disconnect.disconnected,
                        callbacks=callbacks,
                        tap=tap,
                        # Issue #390: once the model finished, a client that leaves
                        # must not cancel the decoder; the relay drains the tail.
                        mark_generation_done=ctx.disconnect.mark_generation_done,
                    )
                    generated, completion_tokens = tap.generated, tap.completion_tokens
                    release_current_decoder()
                    if result.outcome is RelayOutcome.TAPPED:
                        recompute_count += 1
                        self._log_recompute(
                            attempt, decoder.base_url, recompute_count,
                            vllm_id=pd_vllm_id(prefill.vllm_id, callbacks.decode_id),
                        )
                        ctx.ledger.set_phase("processing")
                        if recompute_count > self.recompute_max:
                            events.log_request_context_for(selection)
                            message = self._recompute_limit_exceeded(attempt, recompute_count)
                            yield sse_error_frame(message, "server_error")
                            ctx.ledger.finish_stream_request_exception(
                                message, current_target, state.attempts, ctx.model, selection
                            )
                            after_finish()
                            return
                        decode_body = extend_for_recompute(body, generated, origin_max_tokens, completion_tokens, recompute_count)
                        continue
                    # Terminal outcome (COMPLETED / timeout / disconnect /
                    # exception): the callbacks already finished the record.
                    return
            except Exception as exc:  # noqa: BLE001 - Scenario-2 guard
                fail_reason = f"unhandled pd stream {type(exc).__name__}: {exc}"[:200]
                logger.error("PD stream unhandled %s request_id=%s: %s", type(exc).__name__, ctx.request_id, str(exc)[:200])
                try:
                    events.safe_append_request_log(
                        ctx.request_id, f"PD stream unhandled exception: {fail_reason}\n{traceback.format_exc()}"
                    )
                except Exception:  # noqa: BLE001
                    pass
                try:
                    # The row carries the same self-describing reason as the
                    # log (issue #191), not a second copy of the status line.
                    ctx.ledger.finish_stream_request_exception(
                        fail_reason, current_target, state.attempts, ctx.model, selection
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("failed to finish PD streaming record %s after unhandled exception", ctx.request_id)
                try:
                    yield sse_error_frame("502 Bad Gateway", "server_error")
                except Exception:  # noqa: BLE001
                    pass
            finally:
                release_current_decoder()
                try:
                    # Decode phase ended (success, error, or disconnect): mirror
                    # the eager path's decode_latency save.
                    ctx.ledger.record_decode_latency(int((time.monotonic() - stream_start) * 1000))
                except Exception:  # noqa: BLE001
                    logger.exception("failed to persist decode_latency for request %s", ctx.request_id)
                # The generator owns the disconnect scope for streaming
                # responses (issue #323): stop the watcher and release the
                # cancellable client now that streaming has ended.
                ctx.disconnect.close()
                flush_request_log(ctx.request_id)

        return generate()

    # -- helpers ---------------------------------------------------------------------------

    @staticmethod
    def _elapsed(start: float) -> int:
        return int((time.monotonic() - start) * 1000)

    @staticmethod
    def _safe_headers(response) -> dict:
        try:
            return dict(response.headers)
        except Exception:  # noqa: BLE001
            return {}

    def _normal_timeout(self):
        return (float(APP_CONFIG.get("proxy", {}).get("normal_connect_timeout_seconds", 5)),
                float(APP_CONFIG.get("proxy", {}).get("normal_read_timeout_seconds", 3660)))

    @staticmethod
    def _log_prefill_error(attempt: Attempt, error_type: str, start: float, *, status_code: int | None = None,
                           content: bytes = b"", reason: str | None = None) -> None:
        event: dict[str, Any] = {
            "event": "pd_prefill_error",
            "error_type": error_type,
            "prefiller_url": attempt.target.base_url,
            "elapsed_ms": PdDisaggregation._elapsed(start),
        }
        if status_code is not None:
            event["status_code"] = status_code
            event["response_body"] = events.decode_body_for_log(content)[:5000]
        if reason:
            event["reason"] = reason
        append_request_log(attempt.ctx.request_id, json.dumps(event, ensure_ascii=False))


class _PdStreamCallbacks(AttemptStreamCallbacks):
    """Relay callbacks for the decode stream: breaker accounting targets the
    *decoder* (and, at terminal success, the prefiller via the chooser
    notification), the terminal target string is the decode-phase target, and
    the workload released is the decoder's."""

    def __init__(self, path: PdDisaggregation, attempt: Attempt, prefill: PrefillResult):
        super().__init__(attempt, status_code=200, reason="OK")
        self.path = path
        self.prefill = prefill
        self.decoder_target: Target | None = None
        self.release_hook = None
        self.decode_id: str | None = None      # the current decode round's response id (issue #383)

    def bind_decoder(self, decoder_target: Target, current_target: str) -> None:
        self.decoder_target = decoder_target
        self.target_key = current_target

    def on_response_id(self, response_id: str) -> None:
        # Every decode round is its own vllm request with its own id. The
        # relay announces the round's first frame; the pair replaces the
        # previous round's on the row, so it names the round whose output
        # the client receives (a recomputed round's id lives on in the
        # ``pd_recompute`` event). Written here, not at success: a stream
        # that later times out or loses its client keeps the pair.
        self.decode_id = response_id
        self.a.ledger.record_vllm_id(pd_vllm_id(self.prefill.vllm_id, response_id))

    def on_success(self, usage: dict | None) -> None:
        # Issue #353: a stream whose usage frame reports zero output tokens
        # is a fake success. The trailing usage frame is the authoritative
        # count (the same one finish_stream_success records) — NOT the
        # _scan_chunk content counter, which reads 0 on healthy
        # reasoning_content streams and false-flagged every decoder.
        if is_fake_success(self.a.ctx.path, usage):
            self.path._failure(self.a, self.decoder_target)
            append_request_log(self.a.ctx.request_id, json.dumps({
                "event": "fake_success",
                "decoder_url": self.decoder_target.base_url if self.decoder_target else None,
                "status_code": 200, "stream": True,
            }, ensure_ascii=False))
        else:
            self.path._success(self.a, self.decoder_target)
        self.path._success(self.a, self.a.target)   # prefiller: today's _notify_chooser_response
        append_request_log(self.a.ctx.request_id, json.dumps({
            "event": "pd_decode_success",
            "decoder_url": self.decoder_target.base_url if self.decoder_target else None,
            "status_code": 200,
            "prompt_tokens": self.prefill.prompt_tokens,
            "cached_tokens": self.prefill.cached_tokens,
            "ttft_ms": self.a.ttft_ms,
            "vllm_id": pd_vllm_id(self.prefill.vllm_id, self.decode_id),
        }, ensure_ascii=False))
        self._finish_success(usage)
        self.a.ctx.record.refresh_from_db()
        self.a.ledger.set_final_prefix_cache(self.prefill.cached_tokens)

    def on_total_timeout(self) -> None:
        # Same as today's PD stream: the absolute budget is a client-side
        # cut-off, not evidence against the decoder.
        events.log_request_context_for(self.a.ctx.selection)

    def on_read_timeout(self, exc: BaseException | None = None) -> None:
        events.log_request_context_for(self.a.ctx.selection)
        self._note_stream_exception(exc, event="stream_read_timeout")
        self.path._failure(self.a, self.decoder_target)

    def on_request_exception(self, exc: BaseException | None = None) -> None:
        # Issue #191: the inherited finish_request_exception then names the
        # reader's exception on the row, against the decoder's key.
        events.log_request_context_for(self.a.ctx.selection)
        self._note_stream_exception(exc, event="stream_request_exception")
        self.path._failure(self.a, self.decoder_target)

    def on_release(self) -> None:
        if self.release_hook is not None:
            self.release_hook()

    def on_stream_done(self) -> None:
        self.a._vip_after_finish()


# Names kept for callers of the legacy module.
_scan_chunk = _scan_chunk
_first_choice = _first_choice
_is_recomputed = _is_recomputed
_accumulate_content = _accumulate_content
_json_or_none = _json_or_none
_extract_kv_params = _extract_kv_params

__all__ = [
    "PD_POLICY",
    "PrefillResult",
    "PdDisaggregation",
    "RecomputeTap",
    "_PrefillHttpError",
]
