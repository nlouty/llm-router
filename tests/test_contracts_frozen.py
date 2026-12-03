"""The forwarding contracts are frozen and complete (design doc §6.4).

``PathResult`` must stay a facts-only object (no retry decision — D5) and the
dataclasses in ``contracts.py`` must stay immutable so nothing smuggles state
across the Dispatch / Proxy / Path boundaries."""
from __future__ import annotations

import dataclasses

import pytest

from router.forwarding import contracts


def test_contracts_are_frozen():
    for name in ("RetryPlan", "Usage", "AttemptDetails", "PathResult", "StreamHandoff", "UpstreamError", "AttemptResult"):
        cls = getattr(contracts, name)
        assert dataclasses.is_dataclass(cls), name
        assert cls.__dataclass_params__.frozen, f"{name} must be frozen"


def test_path_result_reports_facts_not_decisions():
    fields = {f.name for f in dataclasses.fields(contracts.PathResult)}
    assert {"outcome", "status_code", "reason", "content", "headers", "fail_reason", "details"} <= fields
    # The retry decision belongs to Dispatch (D5): a path may only *refine*
    # how the generic rule applies, never carry a RetryPlan.
    assert "retry" not in fields and "should_retry" not in fields


def test_attempt_result_is_the_proxy_to_dispatch_contract():
    fields = {f.name for f in dataclasses.fields(contracts.AttemptResult)}
    assert {"outcome", "response", "streaming", "upstream_error", "retry", "fail_reason"} <= fields
    retry_field = next(f for f in dataclasses.fields(contracts.AttemptResult) if f.name == "retry")
    assert "RetryPlan" in str(retry_field.type)


def test_outcomes_cover_every_terminal_classification():
    names = {o.name for o in contracts.Outcome}
    assert {
        "SUCCEEDED", "UPSTREAM_REJECTED", "CONNECT_FAILED", "READ_TIMEOUT",
        "UPSTREAM_ABORTED", "TOTAL_TIMEOUT", "CLIENT_CLOSED", "PROXY_ERROR",
    } == names


def test_frozen_instances_reject_mutation():
    plan = contracts.RetryPlan(contracts.RetryHint.NEXT_SERVER)
    with pytest.raises(dataclasses.FrozenInstanceError):
        plan.hint = contracts.RetryHint.CONTEXT_OVERFLOW  # type: ignore[misc]
