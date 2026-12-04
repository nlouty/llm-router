"""Ledger call sequences (design doc §6.4 / decisions D4 and D13).

Every terminal scenario must drive the two write gates in the same order —
``ServerLedger.reserve`` at the attempt's beginning, exactly one
``RequestLedger.finish_*`` at the end, ``ServerLedger.release`` balanced with
the reserve, ``after_finish`` (VIP scale-down) only after the terminal write.
A retryable outcome writes no terminal row at all (Dispatch decides and the
next attempt, or Dispatch's exhausted path, finishes the record).

The sequences below are asserted on ``Attempt.begin`` + ``Attempt.settle`` /
``Attempt.abort`` directly, with the mixed path's ``FailurePolicy`` and a
recording ``ServerLedger``; ``RequestRepository`` is patched so the test runs
without a database.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.utils import timezone

from router.forwarding.attempt import Attempt
from router.forwarding.contexts import DispatchPolicy, RequestContext, RetryState, Target
from router.forwarding.contracts import Outcome, PathResult, TargetKind
from router.forwarding.ledger import RequestLedger
from router.forwarding.paths.pd_mix import PD_MIX_POLICY
from router.forwarding.transport import http
from router.forwarding.transport.relay import DisconnectScope
from router.repositories.requests import RequestRepository

SERVER = SimpleNamespace(id=7, base_url="http://s.example", role="mixed", context_window=None, group_id=None, model_id=3)
TARGET = Target(TargetKind.MIXED, "http://s.example", "http://s.example", server=SERVER, model_id=3)


class Sequence:
    """One ordered log of every write-gate call, request rows and server rows alike."""

    def __init__(self):
        self.calls: list[tuple] = []

    def add(self, *call) -> None:
        self.calls.append(call)

    def kinds(self) -> list[str]:
        return [c[0] for c in self.calls]

    def finish_statuses(self) -> list[int]:
        return [c[1] for c in self.calls if c[0] == "finish"]

    def count(self, kind: str) -> int:
        return self.kinds().count(kind)


class RecordingServerLedger:
    def __init__(self, seq: Sequence):
        self.seq = seq

    def reserve(self, target):
        self.seq.add("reserve", target.key)

    def release(self, target):
        self.seq.add("release", target.key)

    def record_success(self, target):
        self.seq.add("record_success", target.key)

    def record_failure(self, target):
        self.seq.add("record_failure", target.key)


@pytest.fixture
def seq(monkeypatch) -> Sequence:
    seq = Sequence()
    monkeypatch.setattr(RequestRepository, "record_attempt", staticmethod(lambda record, *a, **k: seq.add("record_attempt")))
    monkeypatch.setattr(
        RequestRepository, "record_model_choosing_latency",
        staticmethod(lambda record, *a, **k: seq.add("choosing_latency")),
    )
    monkeypatch.setattr(
        RequestRepository, "finish",
        staticmethod(lambda record, status, reason, *a, **k: seq.add("finish", status, k.get("task_status"))),
    )
    return seq


def _attempt(seq: Sequence, *, stream: bool = False) -> Attempt:
    record = SimpleNamespace(
        id=4242,
        model_choosing_latency=None,
        send_time=timezone.now(),
        save=lambda **kwargs: seq.add("save", tuple(kwargs.get("update_fields", ()))),
    )
    servers = RecordingServerLedger(seq)
    ctx = RequestContext(
        django_request=SimpleNamespace(method="POST", headers={}, META={"QUERY_STRING": ""}, client_disconnect_tracker=None),
        path="chat/completions",
        headers={},
        user_agent=None,
        ip=None,
        identity=None,
        ip_id=None,
        user_ip_id=1,
        is_vip_channel=False,
        is_identity_vip=False,
        employee_no="",
        parsed=SimpleNamespace(stream=stream, body=b'{"messages":[]}', data={"messages": []}),
        model=None,
        record=record,
        ledger=RequestLedger(record),
        server_ledger=servers,
        selection=None,
        served_as_vip=False,
        policy=DispatchPolicy.client(3),
        state=RetryState(),
        disconnect=DisconnectScope(),
        timeouts=http.Timeouts.from_config(),
        maybe_delay_opencode=None,
        after_finish=lambda served_as_vip, model: seq.add("after_finish", served_as_vip),
    )
    return Attempt.begin(ctx, TARGET, PD_MIX_POLICY, servers)


# Attempt.begin: attempt counter / record_attempt, first-try choosing latency,
# workload reservation, then the phase column (``processing`` / ``prefilling``).
BEGINNING = ["record_attempt", "choosing_latency", "reserve", "save"]


def test_begin_reserves_then_records_the_attempt(seq):
    _attempt(seq)
    assert seq.kinds() == BEGINNING


def test_eager_success_finishes_once_then_releases(seq):
    attempt = _attempt(seq)
    result = attempt.settle(PathResult(
        Outcome.SUCCEEDED, 200, "OK",
        b'{"usage": {"prompt_tokens": 3, "completion_tokens": 5}}',
        {"content-type": "application/json"},
    ))
    assert result.outcome is Outcome.SUCCEEDED
    assert seq.kinds() == BEGINNING + ["record_success", "finish", "release", "after_finish"]
    assert seq.finish_statuses() == [200]
    assert seq.count("release") == seq.count("reserve") == 1


def test_upstream_4xx_passes_through_without_breaker_accounting(seq):
    attempt = _attempt(seq)
    result = attempt.settle(PathResult(
        Outcome.UPSTREAM_REJECTED, 400, "Bad Request", b'{"error": {"message": "nope"}}',
        fail_reason="nope",
    ))
    assert result.outcome is Outcome.UPSTREAM_REJECTED and result.retry is None
    assert seq.kinds() == BEGINNING + ["finish", "release", "after_finish"]
    assert seq.finish_statuses() == [400]


def test_upstream_5xx_counts_toward_the_breaker_before_finishing(seq):
    attempt = _attempt(seq)
    attempt.settle(PathResult(Outcome.UPSTREAM_REJECTED, 500, "Internal Server Error", b"boom", fail_reason="boom"))
    assert seq.kinds() == BEGINNING + ["record_failure", "finish", "release", "after_finish"]
    assert seq.finish_statuses() == [500]


def test_connect_failure_releases_without_a_terminal_row(seq):
    """Retryable: the request row stays ``processing`` — the next attempt or
    Dispatch's exhausted path writes the terminal state."""
    attempt = _attempt(seq)
    result = attempt.settle(PathResult(
        Outcome.CONNECT_FAILED, fail_reason="connection refused", error_type="ConnectionError",
    ))
    assert result.retry is not None
    assert seq.kinds() == BEGINNING + ["record_failure", "release"]
    assert seq.finish_statuses() == []
    assert seq.count("after_finish") == 0


def test_client_closed_finishes_499_after_release(seq):
    attempt = _attempt(seq)
    result = attempt.settle(PathResult(Outcome.CLIENT_CLOSED))
    assert result.outcome is Outcome.CLIENT_CLOSED
    assert seq.kinds() == BEGINNING + ["release", "finish", "after_finish"]
    assert seq.calls[[i for i, c in enumerate(seq.calls) if c[0] == "finish"][0]] == ("finish", 499, "agent_disconnected")


def test_abort_releases_then_finishes_502_once(seq):
    attempt = _attempt(seq)
    result = attempt.abort(RuntimeError("boom"))
    assert result.outcome is Outcome.PROXY_ERROR
    assert seq.kinds() == BEGINNING + ["release", "finish", "after_finish"]
    assert seq.finish_statuses() == [502]
