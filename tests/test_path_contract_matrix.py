"""Path contract matrix (design doc §6.2 / issue #297 item B1).

The three forwarding paths — pd-mix, PD disaggregation, external provider —
are three *strategies* on one engine (design D14). This suite runs the same
scenarios through each of them with a fake upstream and a recording
``ServerLedger`` and asserts the same ``PathResult`` shape (via ``plan_eager``,
what ``Attempt.settle`` applies) and the same ledger discipline:

* ``reserve`` precedes every send and is balanced by ``release`` (the PD
  decoder legs: ``reserve_decoder`` / ``release_decoder``),
* at most one terminal ``finish_*``, and ``after_finish`` only after it,
* breaker accounting per the path's declared policy.

Where the paths are *designed* to differ — PD counts 4xx toward the breaker,
external never retries, a PD decode-leg overflow surfaces instead of retrying
— the expectation table says so explicitly, so a drift in any one path fails
its cell rather than being averaged away.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import pytest
import requests
from django.utils import timezone

from router.forwarding.attempt import Attempt
from router.forwarding.contexts import DispatchPolicy, RequestContext, RetryState, Target
from router.forwarding.contracts import Outcome, PathResult, RetryHint
from router.forwarding.domain.outcomes import EagerFacts, plan_eager
from router.forwarding.ledger import RequestLedger
from router.forwarding.paths.external import External
from router.forwarding.paths.pd_disaggregation import PdDisaggregation
from router.forwarding.paths.pd_mix import PdMix
from router.forwarding.transport import http
from router.forwarding.transport.relay import DisconnectScope
from router.repositories.requests import RequestRepository
from router.route_algorithm.base import ServerSelectionContext

BODY = b'{"model":"m","messages":[{"role":"user","content":"hello"}]}'

MIXED = "mixed"
PD = "pd"
EXTERNAL = "external"
ALL_PATHS = (MIXED, PD, EXTERNAL)

SERVER = dict(id=7, base_url="http://s.example", role="mixed", context_window=8192, group_id=None, model_id=3)
PREFILLER = dict(id=1, base_url="http://p.example", role="prefiller", context_window=8192, group_id="g1", model_id=3)
DECODER = dict(id=2, base_url="http://d.example", role="decoder", context_window=8192, group_id="g1", model_id=3)
DECODER2 = dict(id=4, base_url="http://d2.example", role="decoder", context_window=8192, group_id="g1", model_id=3)
ROUTE = dict(id=5, name="prov", base_url="http://ext.example", api_key="k", csb_token=None)
ROUTE2 = dict(id=6, name="prov", base_url="http://ext.example", api_key="k2", csb_token=None)
MAPPING = dict(id=9, internal_model_name="m", external_model_name="prov-m")
# An external attempt records the provider key that served it (issue #373).
EXTERNAL_TARGET = "http://ext.example#k5"
EXTERNAL_TARGET2 = "http://ext.example#k6"


# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------

_UNSET = object()


class FakeResponse:
    def __init__(self, status_code=200, content=b"", reason="OK", json_data=_UNSET):
        self.status_code = status_code
        self.content = content
        self.reason = reason
        self.headers = {"content-type": "application/json"}
        self._json = json_data

    def json(self):
        if self._json is _UNSET:
            return json.loads(self.content.decode("utf-8")) if self.content else {}
        return self._json

    def close(self):  # pragma: no cover - only the streaming relay closes
        pass


class FakeUpstream:
    """The ``DisconnectScope.upstream_client``: one scripted queue of
    responses / exceptions per upstream host. The last item of a queue
    repeats, so a host may be called any number of times."""

    def __init__(self, script: dict[str, list]):
        self.script = {host: list(items) for host, items in script.items()}
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method, url, **kwargs):
        host = urlparse(url).hostname or ""
        self.calls.append((host, method, kwargs))
        queue = self.script.get(host)
        if not queue:
            raise AssertionError(f"unexpected upstream call: {method} {url}")
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, BaseException):
            raise item
        return item

    def hosts_called(self) -> list[str]:
        return [host for host, _method, _kw in self.calls]


class Sequence:
    def __init__(self):
        self.calls: list[tuple] = []

    def add(self, *call) -> None:
        self.calls.append(call)

    def kinds(self) -> list[str]:
        return [c[0] for c in self.calls]

    def count(self, kind: str) -> int:
        return self.kinds().count(kind)

    def finish_statuses(self) -> list[int]:
        return [c[1] for c in self.calls if c[0] == "finish"]

    def finish_vllm_ids(self) -> list[str | None]:
        """The ``vllm_id`` every terminal write carried (None: not written)."""
        return [c[3] for c in self.calls if c[0] == "finish"]


class SeqServerLedger:
    """``ServerLedger`` test double recording every accounting call in order."""

    def __init__(self, seq: Sequence, decoders: list | None = None):
        self.seq = seq
        self.decoders = list(decoders or [])

    def reserve(self, target):
        self.seq.add("reserve", target.key)

    def release(self, target):
        self.seq.add("release", target.key)

    def reserve_decoder(self, decoder, prompt_tokens):
        self.seq.add("reserve_decoder", decoder.id)

    def release_decoder(self, decoder, prompt_tokens):
        self.seq.add("release_decoder", decoder.id)

    def pick_decoder(self, group_id, attempted_ids):
        self.seq.add("pick_decoder", group_id)
        for decoder in self.decoders:
            if decoder.id not in attempted_ids:
                return decoder
        return None

    def record_success(self, target):
        self.seq.add("record_success", target.key)

    def record_failure(self, target, *, exempt=False):
        self.seq.add("record_failure", target.key)

    # External key pool (issue #373): the next key a rate-limited request
    # switches to (set by wire()), and the benching of an exhausted key.
    next_key = None

    def other_external_key(self, target, tried_key_ids):
        self.seq.add("other_external_key", sorted(tried_key_ids))
        return self.next_key

    def bench_external_key(self, key, seconds):
        self.seq.add("bench_external_key", key.id)


# --------------------------------------------------------------------------
# wiring: one scripted attempt per path
# --------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def fast_external_waits(monkeypatch):
    # Rate-limit waits are a no-op in the matrix; the routing tests cover them.
    monkeypatch.setattr(External, "_wait", staticmethod(lambda attempt, seconds: False))


@pytest.fixture
def seq(monkeypatch) -> Sequence:
    seq = Sequence()
    monkeypatch.setattr(RequestRepository, "record_attempt", staticmethod(lambda record, *a, **k: seq.add("record_attempt", *a)))
    monkeypatch.setattr(
        RequestRepository, "record_model_choosing_latency",
        staticmethod(lambda record, *a, **k: seq.add("choosing_latency")),
    )
    monkeypatch.setattr(RequestRepository, "record_ttft", staticmethod(lambda record, ms: seq.add("record_ttft", ms)))
    monkeypatch.setattr(
        RequestRepository, "finish",
        staticmethod(lambda record, status, reason, *a, **k: seq.add("finish", status, reason, k.get("vllm_id"))),
    )
    return seq


def _ctx(seq: Sequence, scope: DisconnectScope, ledger: SeqServerLedger) -> RequestContext:
    record = type("Record", (), {})()
    record.id = 4242
    record.model_choosing_latency = None
    record.send_time = timezone.now()
    record.router_result = None

    def _save(**kwargs):
        # ``save`` is the ledger's direct write (record_prefill, ttft, phase);
        # a write touching vllm_id also reports the value it put there.
        fields = tuple(kwargs.get("update_fields", ()))
        seq.add("save", fields, getattr(record, "vllm_id", None) if "vllm_id" in fields else None)

    record.save = _save
    return RequestContext(
        django_request=type("Req", (), {"method": "POST", "headers": {}, "META": {"QUERY_STRING": ""}, "client_disconnect_tracker": None})(),
        path="chat/completions",
        headers={},
        user_agent=None,
        ip=None,
        identity=None,
        ip_id=None,
        user_ip_id=1,
        is_vip_channel=False,
        is_identity_vip=False,
        employee_no="e1",
        parsed=type("Parsed", (), {"stream": False, "body": BODY, "data": json.loads(BODY)})(),
        model=None,
        record=record,
        ledger=RequestLedger(record),
        server_ledger=ledger,
        selection=ServerSelectionContext(
            request_id=4242, ip_id=None, model_id=3, model_name="m", path="chat/completions",
            method="POST", is_stream=False, body=BODY,
        ),
        served_as_vip=False,
        policy=DispatchPolicy.client(3),
        state=RetryState(),
        disconnect=scope,
        timeouts=http.Timeouts.from_config(),
        maybe_delay_opencode=None,
        after_finish=lambda served_as_vip, model: seq.add("after_finish", served_as_vip),
    )


@dataclass
class Wired:
    path: Any
    attempt: Attempt
    upstream: FakeUpstream


def wire(path_key: str, seq: Sequence, script: dict, *, recompute_max: int | None = None,
         decoders: tuple[dict, ...] = (DECODER,), second_key: dict | None = None) -> Wired:
    scope = DisconnectScope()
    upstream = FakeUpstream(script)
    scope.upstream_client = upstream
    if path_key == MIXED:
        ledger = SeqServerLedger(seq)
        ctx = _ctx(seq, scope, ledger)
        target = Target.for_server(type("Server", (), SERVER)())
        return Wired(PdMix(), Attempt.begin(ctx, target, PdMix.policy, ledger), upstream)
    if path_key == EXTERNAL:
        ledger = SeqServerLedger(seq)
        ledger.next_key = type("Route", (), second_key)() if second_key else None
        ctx = _ctx(seq, scope, ledger)
        target = Target.external(type("Route", (), ROUTE)(), type("Mapping", (), MAPPING)(), 3)
        return Wired(External(), Attempt.begin(ctx, target, External.policy, ledger), upstream)
    if path_key == PD:
        ledger = SeqServerLedger(seq, [type("Decoder", (), d)() for d in decoders])
        ctx = _ctx(seq, scope, ledger)
        path = PdDisaggregation()
        if recompute_max is not None:
            path.recompute_max = recompute_max
        target = Target.prefiller(type("Prefiller", (), PREFILLER)())
        return Wired(path, Attempt.begin(ctx, target, PdDisaggregation.policy, ledger), upstream)
    raise AssertionError(path_key)


def run(wired: Wired) -> tuple[PathResult, RetryHint | None]:
    result = wired.path.send(wired.attempt, BODY)
    wired.attempt.settle(result)
    facts = EagerFacts(
        result.outcome, result.status_code, result.reason, result.content, result.headers,
        allow_overflow_retry=result.allow_overflow_retry,
        allow_output_reduction=result.allow_output_reduction,
    )
    retry = plan_eager(facts, policy=type(wired.path).policy, target=wired.attempt.target)[1]
    return result, (retry.hint if retry is not None else None)


# --------------------------------------------------------------------------
# scripted upstream behaviour
# --------------------------------------------------------------------------

OK = FakeResponse(200, b'{"id":"chatcmpl-ok","choices":[{"message":{"content":"x"}}],"usage":{"prompt_tokens":1,"completion_tokens":1,"prompt_tokens_details":{"cached_tokens":0}}}')
PREFILL_OK = FakeResponse(200, json_data={
    "id": "chatcmpl-prefill",
    "choices": [{"message": {"content": ""}}],
    "usage": {"prompt_tokens": 11, "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 3}},
    "kv_transfer_params": {"remote_engine_id": "e1", "remote_host": "h", "remote_port": 1},
})
BAD_REQUEST = FakeResponse(400, b'{"error":{"message":"bad request"}}', "Bad Request")
SERVER_ERROR = FakeResponse(500, b'{"error":{"message":"boom"}}', "Internal Server Error")
OVERFLOW = FakeResponse(400, b'{"error":{"message":"context length is 8192 tokens; the request exceeds it"}}', "Bad Request")
RECOMPUTED = FakeResponse(200, b'{"id":"chatcmpl-recomputed","choices":[{"message":{"content":"ab"},"stop_reason":"recomputed"}],"usage":{"prompt_tokens":11,"completion_tokens":2}}')
CONNECT_ERROR = requests.exceptions.ConnectionError("refused")
READ_TIMEOUT = requests.exceptions.ReadTimeout("slow")
# Provider rate limits (issue #373): the error names the budget.
RATE_RPM = FakeResponse(429, b'{"error":{"message":"RPM limit exceeded","type":"rate_limit"}}', "Too Many Requests")
RATE_RPH = FakeResponse(429, b'{"error":{"message":"RPH limit exceeded","type":"rate_limit"}}', "Too Many Requests")
RATE_OTHER = FakeResponse(429, b'{"error":{"message":"quota exceeded for this month"}}', "Too Many Requests")

# Issue #383: every vllm-ascend response carries an id. The prefill leg's is
# written at prefill completion (``P: <id>``), the decode response's with the
# terminal write (the full pair); single-node / external rows get the bare id.
PREFILL_ID = "P: chatcmpl-prefill"
DECODE_PAIR = "P: chatcmpl-prefill -- D: chatcmpl-ok"


def every_host(answer) -> dict:
    """The same answer from the mixed server, the PD prefiller's decoder and
    the provider (the prefill leg itself always succeeds in these scenarios)."""
    return {"s.example": [answer], "p.example": [PREFILL_OK], "d.example": [answer], "ext.example": [answer]}


@dataclass(frozen=True)
class Expect:
    outcome: Outcome
    retry: RetryHint | None = None
    failures: int = 0
    successes: int = 0
    finish: int | None = None          # terminal status written at the Attempt level (None: Dispatch finishes)
    fail_reason: str | None = None
    recompute_count: int | None = None
    decode_rounds: int | None = None           # decoder reservations (default: 1 + recompute rounds)
    record_attempt_target: str | None = None   # the last ``target_pod_ip`` written
    prefill_vllm_id: str | None = None         # the PD prefill leg's id written at prefill completion (issue #383)
    finish_vllm_id: str | None = None          # the ``vllm_id`` the terminal write carries (None: it carries none)
    reserves: int = 1                         # workload reservations == releases (external: one per key used)
    sends: int = 1                            # upstream sends of an external attempt (rate-limit retries included)


@dataclass(frozen=True)
class Scenario:
    name: str
    script: dict
    expect: dict[str, Expect]
    paths: tuple[str, ...] = ALL_PATHS
    recompute_max: int | None = None
    decoders: tuple[dict, ...] = (DECODER,)      # the cluster's routable decoders
    second_key: dict | None = None               # external: the provider's other key (RPH switch)


SCENARIOS = [
    Scenario(
        "2xx_eager",
        every_host(OK),
        {
            MIXED: Expect(Outcome.SUCCEEDED, successes=1, finish=200, record_attempt_target="http://s.example",
                          finish_vllm_id="chatcmpl-ok"),
            PD: Expect(Outcome.SUCCEEDED, successes=2, finish=200, recompute_count=0,
                       record_attempt_target="P: http://p.example -- D: http://d.example",
                       prefill_vllm_id=PREFILL_ID, finish_vllm_id=DECODE_PAIR),
            EXTERNAL: Expect(Outcome.SUCCEEDED, successes=1, finish=200, record_attempt_target=EXTERNAL_TARGET,
                             finish_vllm_id="chatcmpl-ok"),
        },
    ),
    Scenario(
        "4xx",
        every_host(BAD_REQUEST),
        {
            # mixed / external: a 4xx is the client's problem, not the server's
            MIXED: Expect(Outcome.UPSTREAM_REJECTED, finish=400),
            # PD counts 4xx toward the breaker (FailurePolicy.BREAKER_ON_4XX), on the decoder;
            # the error body carries no id, so the terminal write leaves the prefill id alone
            PD: Expect(Outcome.UPSTREAM_REJECTED, failures=1, finish=400, prefill_vllm_id=PREFILL_ID),
            EXTERNAL: Expect(Outcome.UPSTREAM_REJECTED, finish=400),
        },
    ),
    Scenario(
        "5xx",
        every_host(SERVER_ERROR),
        {
            MIXED: Expect(Outcome.UPSTREAM_REJECTED, failures=1, finish=500),
            PD: Expect(Outcome.UPSTREAM_REJECTED, failures=1, finish=500, prefill_vllm_id=PREFILL_ID),
            EXTERNAL: Expect(Outcome.UPSTREAM_REJECTED, failures=1, finish=500),
        },
    ),
    Scenario(
        "connect_failed",
        every_host(CONNECT_ERROR),
        {
            # safe to retry on another server; nothing terminal is written yet
            MIXED: Expect(Outcome.CONNECT_FAILED, retry=RetryHint.NEXT_SERVER, failures=1),
            # the decode leg never connected; the prefill id of this attempt
            # stays on the row until the next attempt's prefill replaces it
            PD: Expect(Outcome.CONNECT_FAILED, retry=RetryHint.NEXT_SERVER, failures=1, prefill_vllm_id=PREFILL_ID),
            EXTERNAL: Expect(Outcome.CONNECT_FAILED, retry=None, failures=1),   # Target.retry is NEVER
        },
    ),
    Scenario(
        "read_timeout",
        every_host(READ_TIMEOUT),
        {
            # Dispatch writes the 504; the failure counts toward the breaker
            MIXED: Expect(Outcome.READ_TIMEOUT, failures=1),
            PD: Expect(Outcome.READ_TIMEOUT, failures=1, prefill_vllm_id=PREFILL_ID),
            EXTERNAL: Expect(Outcome.READ_TIMEOUT, failures=1),
        },
    ),
    Scenario(
        "context_overflow_400",
        every_host(OVERFLOW),
        {
            # Dispatch decides: larger window, else the output-budget ladder
            MIXED: Expect(Outcome.UPSTREAM_REJECTED, retry=RetryHint.CONTEXT_OVERFLOW),
            # #374: a decode-leg 400 naming the window is a capacity overflow too —
            # the prefill probe (max_tokens=1) cannot see a prompt that fits but
            # leaves no room for the output budget. Dispatch retries on a
            # larger-window prefiller; an overflow is a routing fact, so neither
            # node takes a breaker failure (the plain-4xx cell above still counts).
            PD: Expect(Outcome.UPSTREAM_REJECTED, retry=RetryHint.CONTEXT_OVERFLOW, prefill_vllm_id=PREFILL_ID),
            # a provider overflow cannot be helped by a bigger window: surface it
            EXTERNAL: Expect(Outcome.UPSTREAM_REJECTED, finish=400),
        },
    ),
    # -- external only: provider rate limits (issue #373) --------------------------
    Scenario(
        "429_rpm_wait_and_retry_same_key",
        {"ext.example": [RATE_RPM, OK]},
        {EXTERNAL: Expect(Outcome.SUCCEEDED, successes=1, finish=200, sends=2,
                          record_attempt_target=EXTERNAL_TARGET, finish_vllm_id="chatcmpl-ok")},
        paths=(EXTERNAL,),
    ),
    Scenario(
        "429_rph_bench_and_switch_key",
        {"ext.example": [RATE_RPH, OK]},
        {EXTERNAL: Expect(Outcome.SUCCEEDED, successes=1, finish=200, sends=2, reserves=2,
                          record_attempt_target=EXTERNAL_TARGET2, finish_vllm_id="chatcmpl-ok")},
        paths=(EXTERNAL,),
        second_key=ROUTE2,
    ),
    Scenario(
        "429_other_surfaces_to_the_client",
        {"ext.example": [RATE_OTHER]},
        {EXTERNAL: Expect(Outcome.UPSTREAM_REJECTED, finish=429)},
        paths=(EXTERNAL,),
    ),
    # -- PD only -----------------------------------------------------------------
    Scenario(
        "pd_prefill_connect_failed_skips_decode",
        {"p.example": [CONNECT_ERROR]},
        {PD: Expect(Outcome.CONNECT_FAILED, retry=RetryHint.NEXT_SERVER, failures=1, decode_rounds=0,
                    record_attempt_target="P: http://p.example")},
        paths=(PD,),
    ),
    Scenario(
        "pd_prefill_overflow_goes_to_dispatch_without_output_ladder",
        {"p.example": [OVERFLOW]},
        {PD: Expect(Outcome.UPSTREAM_REJECTED, retry=RetryHint.CONTEXT_OVERFLOW, decode_rounds=0,
                    record_attempt_target="P: http://p.example")},
        paths=(PD,),
    ),
    Scenario(
        "pd_no_decoder",
        {"p.example": [PREFILL_OK]},
        # UPSTREAM_ABORTED is terminal at Dispatch (it synthesizes the 502), like READ_TIMEOUT
        {PD: Expect(Outcome.UPSTREAM_ABORTED, fail_reason="no routable decoder in cluster",
                    decode_rounds=0, record_attempt_target="P: http://p.example", prefill_vllm_id=PREFILL_ID)},
        paths=(PD,),
        decoders=(),                                   # nothing routable in the cluster
    ),
    Scenario(
        # the recompute round picks a *different* decoder (attempted ones are excluded)
        "pd_recompute_once",
        {"p.example": [PREFILL_OK], "d.example": [RECOMPUTED], "d2.example": [OK]},
        {PD: Expect(Outcome.SUCCEEDED, successes=2, finish=200, recompute_count=1,
                    record_attempt_target="P: http://p.example -- D: http://d2.example -- KV_TRANS_FAIL",
                    prefill_vllm_id=PREFILL_ID, finish_vllm_id=DECODE_PAIR)},   # the delivered round's id
        paths=(PD,),
        decoders=(DECODER, DECODER2),
    ),
    Scenario(
        "pd_recompute_limit_exceeded",
        {"p.example": [PREFILL_OK], "d.example": [RECOMPUTED]},
        # the limit trips right after the first recomputed decode: one decoder round, no second pick
        {PD: Expect(Outcome.UPSTREAM_ABORTED, fail_reason="PD recompute limit exceeded", recompute_count=1, decode_rounds=1,
                    prefill_vllm_id=PREFILL_ID)},
        paths=(PD,),
        recompute_max=0,
    ),
]

MATRIX = [(s.name, path) for s in SCENARIOS for path in s.paths]

# The last ``target_pod_ip`` an attempt writes unless a scenario says otherwise
# (PD's prefill-only scenarios record the prefiller alone; once a decoder is
# picked the decode-phase target is the one that sticks).
DEFAULT_TARGET = {
    MIXED: "http://s.example",
    PD: "P: http://p.example -- D: http://d.example",
    EXTERNAL: EXTERNAL_TARGET,
}


# --------------------------------------------------------------------------
# the matrix
# --------------------------------------------------------------------------

@pytest.mark.parametrize("name,path", MATRIX)
def test_path_contract(name, path, seq):
    scenario = next(s for s in SCENARIOS if s.name == name)
    assert path in scenario.paths
    expected = scenario.expect[path]

    wired = wire(path, seq, scenario.script, recompute_max=scenario.recompute_max, decoders=scenario.decoders,
                 second_key=scenario.second_key)
    result, retry = run(wired)

    assert result.outcome is expected.outcome, (result.outcome, result.fail_reason)
    assert retry is expected.retry
    assert result.details.recompute_count == (expected.recompute_count or 0)
    if expected.fail_reason is not None:
        assert result.fail_reason == expected.fail_reason

    # breaker accounting per path policy
    assert seq.count("record_failure") == expected.failures, seq.calls
    assert seq.count("record_success") == expected.successes, seq.calls

    # terminal write: at most one, at the Attempt level only where expected
    finishes = seq.finish_statuses()
    if expected.finish is None:
        assert finishes == [], seq.calls
    else:
        assert finishes == [expected.finish], seq.calls
    if expected.finish is not None:
        assert seq.count("after_finish") == 1
        assert seq.kinds().index("after_finish") > seq.kinds().index("finish")
    else:
        assert seq.count("after_finish") == 0

    # ledger discipline (D4 / D13): reserve precedes every send and is balanced
    assert seq.kinds()[0] == "record_attempt"
    # The attempt's own target (a server, or the provider key of an external
    # target — issue #373) is reserved and released once per key used.
    assert seq.count("reserve") == seq.count("release") == expected.reserves
    if path == EXTERNAL:
        assert len(wired.upstream.calls) == expected.sends, wired.upstream.calls
    assert seq.kinds().index("record_attempt") < seq.kinds().index("reserve")
    assert seq.count("reserve_decoder") == seq.count("release_decoder")
    if path == PD:
        rounds = expected.decode_rounds if expected.decode_rounds is not None else 1 + (expected.recompute_count or 0)
        assert seq.count("reserve_decoder") == rounds
        # the prefiller is released before any decoder is reserved
        if seq.count("reserve_decoder"):
            assert seq.kinds().index("release") < seq.kinds().index("reserve_decoder")

    # the target string written for the attempt (the DB protocol, byte for byte)
    last_attempt = [c for c in seq.calls if c[0] == "record_attempt"][-1]
    assert last_attempt[1] == (expected.record_attempt_target or DEFAULT_TARGET[path])

    # the response ids (issue #383): the PD prefill leg's id rides on the
    # prefill-phase write; the terminal write carries the response id — the
    # bare id, or the full PD pair — only when the client got the response
    prefill_writes = [c[2] for c in seq.calls if c[0] == "save" and "vllm_id" in c[1]]
    assert prefill_writes == ([expected.prefill_vllm_id] if expected.prefill_vllm_id else [])
    assert seq.finish_vllm_ids() == ([expected.finish_vllm_id] if expected.finish is not None else [])


@pytest.mark.parametrize("name", [s.name for s in SCENARIOS])
def test_scenario_declares_every_path_it_runs(name):
    scenario = next(s for s in SCENARIOS if s.name == name)
    assert set(scenario.paths) <= set(scenario.expect)
    assert scenario.script, "a scenario must script at least one upstream"


def test_pd_decode_connect_failure_never_reaches_the_client_as_terminal(seq):
    """A PD decode-leg connection failure hands ``NEXT_SERVER`` back to
    Dispatch — the next attempt re-prefills on another prefiller — so no
    decoder stays reserved and no terminal row is written by the attempt."""
    wired = wire(PD, seq, {"p.example": [PREFILL_OK], "d.example": [CONNECT_ERROR]})
    result, retry = run(wired)
    assert result.outcome is Outcome.CONNECT_FAILED and retry is RetryHint.NEXT_SERVER
    assert seq.count("reserve_decoder") == seq.count("release_decoder") == 1
    assert seq.finish_statuses() == []


def test_external_router_result_is_persisted_at_attempt_begin(seq):
    """``external:<provider>:<internal>`` is written before the first send:
    admission buckets in-flight rows by its prefix (design §3.8 / #287)."""
    wired = wire(EXTERNAL, seq, {"ext.example": [OK]})
    assert wired.attempt.ctx.record.router_result == "external:prov:m"
    run(wired)
    # the provider's model name replaced the client's in the body actually sent
    _host, _method, kwargs = wired.upstream.calls[0]
    assert json.loads(kwargs["data"])["model"] == "prov-m"


def test_mixed_overflow_retry_carries_the_failed_window(seq):
    wired = wire(MIXED, seq, every_host(OVERFLOW))
    _result, retry = run(wired)
    assert retry is RetryHint.CONTEXT_OVERFLOW
    assert wired.attempt.ctx.state.last_outcome is Outcome.UPSTREAM_REJECTED
