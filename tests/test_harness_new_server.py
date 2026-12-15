"""AI-SSSC-HARNESS: RETRY-WITH-NEW-SERVER (issue #381).

A request carrying the header must not run on the server — or PD cluster —
its session's previous request ran on, i.e. the server named by
``requests.target_pod_ip`` of the newest dispatched row with the same
``session``. The exclusion is best effort: with nothing else to choose from,
the normal pick stands.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import patch

from router.forwarding.dispatch import Dispatch
from router.route_algorithm.base import ServerSelectionContext
from router.route_algorithm.least_connection import LeastConnectionServerChooser
from router.route_algorithm.prefix_cache_preble import PrefixCachePrebleServerChooser

SESSION = "harness-session"
HEADER = {"AI-SSSC-HARNESS": "RETRY-WITH-NEW-SERVER"}
LOG_PATH = "router.route_algorithm.least_connection.append_request_log"


@dataclass
class Server:
    id: int
    base_url: str
    cache_time: int = 3600
    weight: int = 1
    role: str = "mixed"
    group_id: str | None = None
    workload: int = 0


def make_server(server_id, base_url, role="mixed", group_id=None, weight=1, workload=0):
    return Server(
        id=server_id, base_url=base_url, role=role, group_id=group_id, weight=weight, workload=workload
    )


def make_context(body: bytes = b"{}", request_id: int = 103, session: str | None = SESSION, retry: bool = True):
    return ServerSelectionContext(
        request_id=request_id,
        ip_id=None,
        model_id=1,
        model_name="test-model",
        path="chat/completions",
        method="POST",
        is_stream=False,
        body=body,
        session=session,
        retry_with_new_server=retry,
    )


def make_body(words):
    return json.dumps({"messages": [{"role": "user", "content": " ".join(str(w) for w in words)}]}).encode("utf-8")


def with_previous_run(chooser, target):
    """Stub the session lookup: the session's previous request ran on ``target``
    (a raw ``requests.target_pod_ip`` string, or None for no predecessor)."""
    calls = []

    def provider(session, request_id):
        calls.append((session, request_id))
        return target

    chooser.session_target_provider = provider
    chooser.provider_calls = calls
    return chooser


def standalone_prefix_chooser(target, loads=None):
    return with_previous_run(
        PrefixCachePrebleServerChooser(lambda targets: loads or {}, prefix_block_chars=1), target
    )


def seed_prefix(chooser, server, rid, words=100):
    chooser.on_response(server, make_context(make_body(range(words)), request_id=rid, retry=False), 200)


# ---------------------------------------------------------------------------
# resolving the previous run's target_pod_ip to candidate server ids
# ---------------------------------------------------------------------------


class TestPreviousRunServerIds:
    def test_plain_target_matches_by_base_url_and_is_asked_for_the_requesting_row(self):
        candidates = [make_server(1, "http://a:8000"), make_server(2, "http://b:8000")]
        chooser = with_previous_run(LeastConnectionServerChooser(), "http://a:8000")

        assert chooser.previous_run_server_ids(candidates, make_context()) == {1}
        assert chooser.provider_calls == [(SESSION, 103)]

    def test_qualified_target_matches_by_row_id_on_a_duplicated_base_url(self):
        # issue #310: rows sharing a base_url are told apart by "#s<id>".
        candidates = [make_server(1, "http://a:8000"), make_server(2, "http://a:8000")]
        chooser = with_previous_run(LeastConnectionServerChooser(), "http://a:8000#s2")

        assert chooser.previous_run_server_ids(candidates, make_context()) == {2}

    def test_plain_target_on_a_duplicated_base_url_covers_every_row(self):
        # A plain target cannot tell duplicated rows apart: the legacy
        # fallback attributes it to every row on that base_url.
        candidates = [make_server(1, "http://a:8000"), make_server(2, "http://a:8000")]
        chooser = with_previous_run(LeastConnectionServerChooser(), "http://a:8000")

        assert chooser.previous_run_server_ids(candidates, make_context()) == {1, 2}

    def test_pd_prefill_target_avoids_the_whole_cluster(self):
        n1 = make_server(1, "http://n1:8000", role="prefiller", group_id="g1")
        p1 = make_server(2, "http://p1:8000", role="prefix-prefiller", group_id="g1")
        n2 = make_server(3, "http://n2:8000", role="prefiller", group_id="g2")
        mixed = make_server(4, "http://m1:8000")
        chooser = with_previous_run(LeastConnectionServerChooser(), f"P: {n1.base_url}")

        assert chooser.previous_run_server_ids([n1, p1, n2, mixed], make_context()) == {1, 2}

    def test_pd_decode_target_avoids_the_prefiller_cluster(self):
        n1 = make_server(1, "http://n1:8000", role="prefiller", group_id="g1")
        p1 = make_server(2, "http://p1:8000", role="prefix-prefiller", group_id="g1")
        n2 = make_server(3, "http://n2:8000", role="prefiller", group_id="g2")
        target = f"P: {n1.base_url} -- D: http://d1:9000"
        chooser = with_previous_run(LeastConnectionServerChooser(), target)

        assert chooser.previous_run_server_ids([n1, p1, n2], make_context()) == {1, 2}

    def test_pd_decode_target_tolerates_the_kv_transfer_failure_suffix(self):
        n1 = make_server(1, "http://n1:8000", role="prefiller", group_id="g1")
        p1 = make_server(2, "http://p1:8000", role="prefix-prefiller", group_id="g1")
        target = f"P: {n1.base_url} -- D: http://d1:9000 -- KV_TRANS_FAIL"
        chooser = with_previous_run(LeastConnectionServerChooser(), target)

        assert chooser.previous_run_server_ids([n1, p1], make_context()) == {1, 2}

    def test_standalone_prefiller_without_a_group_is_skipped_alone(self):
        n1 = make_server(1, "http://n1:8000", role="prefiller")
        n2 = make_server(2, "http://n2:8000", role="prefiller")
        chooser = with_previous_run(LeastConnectionServerChooser(), f"P: {n1.base_url}")

        assert chooser.previous_run_server_ids([n1, n2], make_context()) == {1}

    def test_mixed_server_is_skipped_alone_whatever_its_group(self):
        mixed = make_server(1, "http://m1:8000", role="mixed", group_id="g1")
        n1 = make_server(2, "http://n1:8000", role="prefiller", group_id="g1")
        chooser = with_previous_run(LeastConnectionServerChooser(), mixed.base_url)

        assert chooser.previous_run_server_ids([mixed, n1], make_context()) == {1}

    def test_targets_naming_no_candidate_are_ignored(self):
        candidates = [make_server(1, "http://a:8000"), make_server(2, "http://b:8000")]
        for target in ("external:provider:route", "http://gone:8000", "P: http://gone:8000", "http://a:8000#s9"):
            chooser = with_previous_run(LeastConnectionServerChooser(), target)
            assert chooser.previous_run_server_ids(candidates, make_context()) == set(), target

    def test_no_session_skips_the_lookup(self):
        def never(session, request_id):  # pragma: no cover - must not be called
            raise AssertionError("lookup without a session")

        chooser = LeastConnectionServerChooser()
        chooser.session_target_provider = never
        assert chooser.previous_run_server_ids([make_server(1, "http://a:8000")], make_context(session=None)) == set()
        assert chooser.previous_run_server_ids([make_server(1, "http://a:8000")], make_context(session="")) == set()

    def test_no_predecessor_is_nothing_to_avoid(self):
        chooser = with_previous_run(LeastConnectionServerChooser(), None)
        assert chooser.previous_run_server_ids([make_server(1, "http://a:8000")], make_context()) == set()


# ---------------------------------------------------------------------------
# the candidate filter: exclusion, fallback, attempt set, log event
# ---------------------------------------------------------------------------


class TestAvailableCandidates:
    def test_skips_the_previous_run_server(self):
        a, b = make_server(1, "http://a:8000"), make_server(2, "http://b:8000")
        chooser = with_previous_run(LeastConnectionServerChooser(), a.base_url)

        assert [s.id for s in chooser.available_candidates([a, b], make_context(), set())] == [2]

    def test_keeps_the_normal_pick_when_nothing_else_is_available(self):
        a, b = make_server(1, "http://a:8000"), make_server(2, "http://b:8000")
        chooser = with_previous_run(LeastConnectionServerChooser(), a.base_url)

        # The only candidate is the one to avoid ...
        assert [s.id for s in chooser.available_candidates([a], make_context(), set())] == [1]
        # ... or the rest was already attempted.
        assert [s.id for s in chooser.available_candidates([a, b], make_context(), {2})] == [1]
        # Nothing at all: the caller's "no server" handling stands.
        assert chooser.available_candidates([], make_context(), set()) == []

    def test_combines_with_the_attempted_set(self):
        a, b, c = (make_server(1, "http://a:8000"), make_server(2, "http://b:8000"), make_server(3, "http://c:8000"))
        chooser = with_previous_run(LeastConnectionServerChooser(), a.base_url)

        assert [s.id for s in chooser.available_candidates([a, b, c], make_context(), {2})] == [3]
        assert [s.id for s in chooser.available_candidates([a, b, c], make_context(), {2, 3})] == [1]

    def test_without_the_directive_nothing_is_looked_up(self):
        def never(session, request_id):  # pragma: no cover - must not be called
            raise AssertionError("lookup without the directive")

        a, b = make_server(1, "http://a:8000"), make_server(2, "http://b:8000")
        chooser = LeastConnectionServerChooser()
        chooser.session_target_provider = never

        available = chooser.available_candidates([a, b], make_context(retry=False), {1})
        assert [s.id for s in available] == [2]

    def test_logs_the_avoided_servers_and_whether_the_directive_was_honoured(self):
        a, b = make_server(1, "http://a:8000"), make_server(2, "http://b:8000")
        chooser = with_previous_run(LeastConnectionServerChooser(), a.base_url)

        with patch(LOG_PATH) as log:
            chooser.available_candidates([a, b], make_context(), set())
            chooser.available_candidates([a], make_context(), set())
        events = [json.loads(call.args[1]) for call in log.call_args_list]
        assert [e["event"] for e in events] == ["harness_retry_new_server"] * 2
        assert events[0] == {
            "event": "harness_retry_new_server",
            "session": SESSION,
            "avoided_server_ids": [1],
            "honoured": True,
            "available_count": 1,
        }
        assert events[1]["honoured"] is False and events[1]["available_count"] == 1


# ---------------------------------------------------------------------------
# behaviour of the two choosers
# ---------------------------------------------------------------------------


class TestPrefixCacheChooser:
    def test_retry_goes_to_another_server_than_the_session_ran_on(self):
        candidates = [
            make_server(1, "http://10.0.0.1:8000"),
            make_server(2, "http://10.0.0.2:8000"),
            make_server(3, "http://10.0.0.3:8000"),
        ]
        loads = {"http://10.0.0.1:8000": 0, "http://10.0.0.2:8000": 0, "http://10.0.0.3:8000": 5}
        chooser = standalone_prefix_chooser("http://10.0.0.1:8000", loads)
        seed_prefix(chooser, candidates[0], rid=102)
        context = make_context(make_body(list(range(99)) + ["new"]), request_id=103)

        selected = chooser.choose(candidates, context, set())

        # The holder is skipped; the prefix pair describes the cold placement.
        assert selected.id == 2
        assert context.prefix_cache == 0.0
        assert context.last_match is None
        assert context.matched_server_ids == ()

    def test_retry_prefers_another_holder_of_the_prefix(self):
        candidates = [make_server(1, "http://10.0.0.1:8000"), make_server(2, "http://10.0.0.2:8000")]
        chooser = standalone_prefix_chooser("http://10.0.0.1:8000")
        seed_prefix(chooser, candidates[0], rid=102)
        seed_prefix(chooser, candidates[1], rid=101)
        context = make_context(make_body(list(range(99)) + ["new"]), request_id=103)

        selected = chooser.choose(candidates, context, set())

        assert selected.id == 2
        assert context.prefix_cache > 0.9
        assert context.last_match == 101
        assert context.matched_server_ids == (2,)

    def test_without_the_directive_the_holder_keeps_the_conversation(self):
        candidates = [make_server(1, "http://10.0.0.1:8000"), make_server(2, "http://10.0.0.2:8000")]
        chooser = standalone_prefix_chooser("http://10.0.0.1:8000")
        seed_prefix(chooser, candidates[0], rid=102)
        context = make_context(make_body(list(range(99)) + ["new"]), request_id=103, retry=False)

        selected = chooser.choose(candidates, context, set())

        assert selected.id == 1
        assert context.last_match == 102

    def test_directive_without_a_previous_run_keeps_the_holder(self):
        candidates = [make_server(1, "http://10.0.0.1:8000"), make_server(2, "http://10.0.0.2:8000")]
        chooser = standalone_prefix_chooser(None)
        seed_prefix(chooser, candidates[0], rid=102)
        context = make_context(make_body(list(range(99)) + ["new"]), request_id=103)

        selected = chooser.choose(candidates, context, set())

        assert selected.id == 1
        assert context.last_match == 102

    def test_directive_with_a_single_candidate_keeps_the_normal_pick(self):
        candidates = [make_server(1, "http://10.0.0.1:8000")]
        chooser = standalone_prefix_chooser("http://10.0.0.1:8000")
        seed_prefix(chooser, candidates[0], rid=102)
        context = make_context(make_body(list(range(99)) + ["new"]), request_id=103)

        with patch(LOG_PATH) as log:
            selected = chooser.choose(candidates, context, set())

        assert selected.id == 1
        assert context.last_match == 102
        event = json.loads(log.call_args.args[1])
        assert event["avoided_server_ids"] == [1] and event["honoured"] is False

    def test_directive_leaves_the_pd_cluster_of_the_previous_run(self):
        n1 = make_server(1, "http://n1:8000", role="prefiller", group_id="g1")
        p1 = make_server(2, "http://p1:8000", role="prefix-prefiller", group_id="g1")
        n2 = make_server(3, "http://n2:8000", role="prefiller", group_id="g2")
        mixed = make_server(4, "http://m1:8000")
        chooser = standalone_prefix_chooser(f"P: {n1.base_url}")
        chooser._shared_pool_groups = lambda: {"g1", "g2"}
        chooser._cluster_decoder_avgs = staticmethod(lambda: {})
        chooser.new_prefill_provider = lambda targets: {}
        seed_prefix(chooser, n1, rid=102)
        context = make_context(make_body(list(range(99)) + ["new"]), request_id=103)

        selected = chooser.choose([n1, p1, n2, mixed], context, set())

        # Neither the holder nor its p-prefiller sibling is eligible; the
        # holder's entry is not probed, so the placement is a cold one.
        assert selected.id in {n2.id, mixed.id}
        assert context.prefix_cache == 0.0
        assert context.last_match is None


def test_least_connection_chooser_honours_the_directive():
    a, b = make_server(1, "http://a:8000"), make_server(2, "http://b:8000")
    chooser = with_previous_run(LeastConnectionServerChooser(lambda targets: {}), a.base_url)

    assert chooser.choose([a, b], make_context(), set()).id == 2
    assert chooser.choose([a, b], make_context(retry=False), set()).id in {1, 2}


def test_dispatch_selection_context_carries_the_directive():
    parsed = SimpleNamespace(stream=False, body=b"{}", model_name="m", data=None, estimated_full_body_tokens=0)
    record = SimpleNamespace(id=7, session=SESSION)
    model = SimpleNamespace(id=1, model_name="m")
    ctx = SimpleNamespace(
        parsed=parsed, record=record, model=model, ip_id=None, path="chat/completions", method="POST",
        headers=dict(HEADER),
    )

    selection = Dispatch.selection_context(None, ctx, auto_model_selection=False)

    assert selection.retry_with_new_server is True
    assert selection.session == SESSION
    ctx.headers = {"AI-SSSC-HARNESS": "RETRY-WITH-NEW-SERVER,OTHER"}
    assert Dispatch.selection_context(None, ctx, auto_model_selection=False).retry_with_new_server is False
