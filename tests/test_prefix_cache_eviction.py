"""Consecutive cache-miss eviction (issue #362).

``on_response`` normally writes the serving server's entry at every block of
the request's rendered prefix. When this request AND the one that wrote its
matched entry (``last_match``) both predicted a hit above 0.9 but actually
hit below 0.8 (``final_prefix_cache / input_token_cnt``), the winning
scope's entries on the matched prefix are removed instead — ``HDEL`` of the
scope's holders' fields, never ``DEL`` of the key — so the conversation's
next turn is routed as a brand-new request instead of being steered back to
a holder that keeps losing its KV.

Ratio construction: prefix_block_chars=4 over a ``{"prompt": ...}`` body, so
a 40-char seeded text writes 10 block keys (4..40) and a 44-char follow-up
turn shares all of them, predicting 40/44 (~0.91 > 0.9). The cluster loop
test uses the p/n-split helpers from test_pd_chooser (block 128).
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from django.utils import timezone

from router.models import RequestRecord
from router.route_algorithm.base import ServerSelectionContext
from router.route_algorithm.prefix_cache_preble import PrefixCachePrebleServerChooser
from router.repositories.requests import RequestRepository

from tests.test_pd_chooser import _chooser_with_workload, make_body, make_server

BLOCK = 4
MODEL_KEY = "test-model"
SEEDED_TEXT = "a" * 40
NEXT_TURN_TEXT = SEEDED_TEXT + "b" * 4
NEXT_TURN_RATIO = len(SEEDED_TEXT) / len(NEXT_TURN_TEXT)  # ~0.909


def _body(text: str) -> bytes:
    return json.dumps({"prompt": text}).encode("utf-8")


def _chooser() -> PrefixCachePrebleServerChooser:
    return PrefixCachePrebleServerChooser(lambda targets: {}, prefix_block_chars=BLOCK)


def _context(
    body: bytes,
    request_id: int = 1,
    *,
    prefix_cache: float = 0.0,
    last_match: int | None = None,
    matched_server_ids: tuple[int, ...] = (),
) -> ServerSelectionContext:
    return ServerSelectionContext(
        request_id=request_id,
        ip_id=None,
        model_id=1,
        model_name=MODEL_KEY,
        path="chat/completions",
        method="POST",
        is_stream=False,
        body=body,
        prefix_cache=prefix_cache,
        last_match=last_match,
        matched_server_ids=matched_server_ids,
    )


def _seed(chooser, server, text: str, request_id: int) -> None:
    # prefix_cache=0 fails the eviction gate before any DB access, so this is
    # the plain write path: the server gets an entry (rid=request_id) at
    # every block of ``text``.
    chooser.on_response(server, _context(_body(text), request_id), 200)


def _record(
    request_id: int,
    *,
    predicted: float,
    actual: float,
    input_tokens: int = 1000,
    task_status: str = "success",
) -> None:
    RequestRecord.objects.create(
        id=request_id,
        user_ip_id=1,
        send_time=timezone.now(),
        model_id=1,
        task_status=task_status,
        prefix_cache=predicted,
        input_token_cnt=input_tokens,
        final_prefix_cache=int(round(actual * input_tokens)),
    )


def _mismatched_records() -> None:
    """Request 1 (the holder's turn that wrote the entry) and request 2 (the
    turn matched against it) both predicted > 0.9 and actually hit 0.5. As in
    production, each record's prefix_cache is its context's prediction."""
    _record(1, predicted=0.95, actual=0.5)
    _record(2, predicted=NEXT_TURN_RATIO, actual=0.5)


def _block_keys(chooser, text: str) -> list[tuple[str, int]]:
    prefix_data = chooser._get_prefix_hashes(text)
    return [(chooser._cache_key(MODEL_KEY, prefix_hash), char_len) for prefix_hash, char_len in prefix_data]


def _fields(key: str) -> dict[str, str]:
    return PrefixCachePrebleServerChooser._redis_client.hgetall(key)


def _pipeline():
    pipe = PrefixCachePrebleServerChooser._redis_client.pipeline.return_value
    pipe.reset_mock()
    return pipe


def _hdeld_fields(pipe) -> set[str]:
    """Every server field the pipeline's HDELs named, across all blocks."""
    return {field for call in pipe.hdel.call_args_list for field in call.args[1:]}


def _mismatched_turn(request_id: int = 2, last_match: int = 1, holders: tuple[int, ...] = (1,)):
    """Context of a turn predicted to hit an entry written by request
    ``last_match``, held by ``holders``."""
    return _context(
        _body(NEXT_TURN_TEXT),
        request_id,
        prefix_cache=NEXT_TURN_RATIO,
        last_match=last_match,
        matched_server_ids=holders,
    )


class TestConsecutiveMissEviction:
    @pytest.mark.django_db
    def test_removes_only_the_scope_holders_entries_and_skips_the_write(self):
        chooser = _chooser()
        holder = make_server(1, "http://s1")
        other = make_server(2, "http://s2")
        _seed(chooser, holder, SEEDED_TEXT, request_id=1)
        _seed(chooser, other, SEEDED_TEXT, request_id=7)
        _mismatched_records()
        pipe = _pipeline()

        with patch("router.route_algorithm.prefix_cache_preble.append_request_log") as log:
            chooser.on_response(holder, _mismatched_turn(), 200)

        # Every block of the matched prefix lost the holder's field and
        # nothing else: the other server's entries survive untouched, the
        # block past the match never gets one, and no fresh entry is written
        # (which would steer the next turn straight back).
        for key, char_len in _block_keys(chooser, NEXT_TURN_TEXT):
            fields = _fields(key)
            assert "1" not in fields, key
            if char_len <= len(SEEDED_TEXT):
                assert json.loads(fields["2"])["rid"] == 7, key
            else:
                assert fields == {}, key
        assert pipe.hdel.call_count == 10
        assert _hdeld_fields(pipe) == {"1"}
        assert pipe.hset.call_count == 0

        event = json.loads(log.call_args.args[1])
        assert event["event"] == "prefix_cache_evicted"
        assert event["server_ids"] == [1]
        assert event["last_match"] == 1
        assert event["predicted"] == round(NEXT_TURN_RATIO, 4)
        assert event["actual"] == 0.5
        assert event["last_match_predicted"] == 0.95
        assert event["last_match_actual"] == 0.5

    @pytest.mark.django_db
    def test_keeps_holder_entries_beyond_the_matched_prefix(self):
        # A longer entry on the same server (another conversation sharing
        # this prefix) outlives the eviction: only blocks inside the match lose
        # the holder's field.
        chooser = _chooser()
        holder = make_server(1, "http://s1")
        _seed(chooser, holder, NEXT_TURN_TEXT, request_id=1)
        _mismatched_records()
        pipe = _pipeline()

        chooser.on_response(holder, _mismatched_turn(), 200)

        for key, char_len in _block_keys(chooser, NEXT_TURN_TEXT):
            if char_len <= len(SEEDED_TEXT):
                assert "1" not in _fields(key), key
            else:
                assert json.loads(_fields(key)["1"])["rid"] == 1, key
        assert pipe.hdel.call_count == 10

    @pytest.mark.django_db
    def test_removes_every_scope_holder_not_just_the_selected_server(self):
        # Busy-holder switch: the request ran on p, but the scope's entries
        # are the holder's and p's own older one. Both go — leaving either
        # would re-anchor the conversation on the next turn (#363 review).
        chooser = _chooser()
        holder = make_server(1, "http://n1")
        p_prefiller = make_server(2, "http://p1")
        _seed(chooser, holder, SEEDED_TEXT, request_id=1)
        _seed(chooser, p_prefiller, SEEDED_TEXT, request_id=5)
        _mismatched_records()
        pipe = _pipeline()

        with patch("router.route_algorithm.prefix_cache_preble.append_request_log") as log:
            chooser.on_response(p_prefiller, _mismatched_turn(holders=(1, 2)), 200)

        for key, _ in _block_keys(chooser, NEXT_TURN_TEXT):
            assert _fields(key) == {}, key
        assert _hdeld_fields(pipe) == {"1", "2"}
        assert pipe.hset.call_count == 0
        assert json.loads(log.call_args.args[1])["server_ids"] == [1, 2]

    @pytest.mark.django_db
    def test_breaks_the_holder_to_p_switch_loop(self):
        """The #363 review scenario. A (n-prefiller) holds the entry, A is
        busy, the request is switched to B (p-prefiller). Evicting only the
        argmax writer left A's older entry alive, so the conversation went
        A -> switch -> B, B direct, evict B, A -> switch -> B, ... forever.
        The second consecutive miss now clears every holder in the cluster
        and the following turn is brand-new."""
        chooser = _chooser_with_workload({}, decoder_avgs={}, new_prefill_targets={"http://n1"})
        n1 = make_server(1, "http://n1", role="prefiller", group_id="g1", workload=1)
        p1 = make_server(2, "http://p1", role="prefix-prefiller", group_id="g1", workload=0)
        base = "cached " + "x" * 1024
        turn1_body = make_body(base + "y" * 64)
        turn2_body = make_body(base + "y" * 64 + "z" * 16)
        turn3_body = make_body(base + "y" * 64 + "z" * 16 + "w" * 16)

        # Turn 0: n1 served a good hit and wrote its entry.
        chooser.on_response(n1, _context(make_body(base), request_id=42), 200)
        _record(42, predicted=0.95, actual=0.95)

        # Turn 1: n1's entry predicts a hit, n1 is busy -> switched to p1.
        # One miss is noise: no eviction, p1 writes its own (more recent) entry.
        turn1 = _context(turn1_body, request_id=43)
        assert chooser.choose([n1, p1], turn1, set()) is p1
        assert turn1.prefix_cache > 0.9
        assert turn1.last_match == 42
        assert turn1.matched_server_ids == (1,)
        _record(43, predicted=turn1.prefix_cache, actual=0.5)
        pipe = _pipeline()
        chooser.on_response(p1, turn1, 200)
        assert pipe.hdel.call_count == 0
        assert pipe.hset.call_count > 0

        # Turn 2: p1's entry wins (same block, more recent) and p1 serves
        # directly. Second consecutive miss -> every holder in g1 is evicted,
        # n1's older entry included, and nothing is written.
        turn2 = _context(turn2_body, request_id=44)
        assert chooser.choose([n1, p1], turn2, set()) is p1
        assert turn2.prefix_cache > 0.9
        assert turn2.last_match == 43
        assert turn2.matched_server_ids == (1, 2)
        _record(44, predicted=turn2.prefix_cache, actual=0.5)
        pipe = _pipeline()
        chooser.on_response(p1, turn2, 200)
        assert _hdeld_fields(pipe) == {"1", "2"}
        assert pipe.hset.call_count == 0

        # Turn 3: nothing left to match — brand-new, not n1 -> p1 again.
        turn3 = _context(turn3_body, request_id=45)
        chooser.choose([n1, p1], turn3, set())
        assert turn3.prefix_cache == 0.0
        assert turn3.last_match is None
        assert turn3.matched_server_ids == ()

    @pytest.mark.django_db
    def test_writes_normally_when_the_previous_request_hit_well(self):
        # One misprediction is noise: the previous turn hit as predicted, so
        # this turn's entry is written exactly as before.
        chooser = _chooser()
        holder = make_server(1, "http://s1")
        _seed(chooser, holder, SEEDED_TEXT, request_id=1)
        _record(1, predicted=0.95, actual=0.95)
        _record(2, predicted=NEXT_TURN_RATIO, actual=0.5)
        pipe = _pipeline()

        with patch("router.route_algorithm.prefix_cache_preble.append_request_log") as log:
            chooser.on_response(holder, _mismatched_turn(), 200)

        for key, _ in _block_keys(chooser, NEXT_TURN_TEXT):
            assert json.loads(_fields(key)["1"])["rid"] == 2, key
        assert pipe.hdel.call_count == 0
        assert pipe.hset.call_count == 11
        log.assert_not_called()

    @pytest.mark.django_db
    @pytest.mark.parametrize("predicted", [0.9, 0.5, 0.0])
    def test_predicted_at_or_below_threshold_never_reads_the_db(self, predicted):
        chooser = _chooser()
        holder = make_server(1, "http://s1")
        _record(1, predicted=0.95, actual=0.5)
        _record(2, predicted=0.95, actual=0.5)
        pipe = _pipeline()
        context = _context(
            _body(NEXT_TURN_TEXT), 2, prefix_cache=predicted,
            last_match=1, matched_server_ids=(1,),
        )

        with patch.object(RequestRepository, "prefix_hit_outcome") as outcome:
            chooser.on_response(holder, context, 200)

        outcome.assert_not_called()
        assert pipe.hdel.call_count == 0
        assert pipe.hset.call_count == 11

    @pytest.mark.django_db
    @pytest.mark.parametrize("last_match", [None, 2, 999])
    def test_no_eviction_without_a_distinct_known_previous_record(self, last_match):
        # None: cold. 2: self-reference (an entry can never be the request's
        # own). 999: row gone.
        chooser = _chooser()
        holder = make_server(1, "http://s1")
        _seed(chooser, holder, SEEDED_TEXT, request_id=1)
        _record(2, predicted=NEXT_TURN_RATIO, actual=0.5)
        pipe = _pipeline()

        chooser.on_response(holder, _mismatched_turn(last_match=last_match), 200)

        for key, _ in _block_keys(chooser, NEXT_TURN_TEXT):
            assert json.loads(_fields(key)["1"])["rid"] == 2, key
        assert pipe.hdel.call_count == 0

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "previous",
        [
            dict(predicted=0.95, actual=0.5, task_status="processing", input_tokens=0),
            dict(predicted=0.95, actual=0.5, task_status="failed"),
            dict(predicted=0.95, actual=0.5, input_tokens=0),
            dict(predicted=0.9, actual=0.5),
            dict(predicted=0.95, actual=0.8),
        ],
        ids=["unfinished", "failed", "no-input", "predicted-at-threshold", "actual-at-threshold"],
    )
    def test_no_eviction_when_the_previous_record_is_not_the_same_misprediction(self, previous):
        chooser = _chooser()
        holder = make_server(1, "http://s1")
        _seed(chooser, holder, SEEDED_TEXT, request_id=1)
        _record(1, **previous)
        _record(2, predicted=NEXT_TURN_RATIO, actual=0.5)
        pipe = _pipeline()

        chooser.on_response(holder, _mismatched_turn(), 200)

        for key, _ in _block_keys(chooser, NEXT_TURN_TEXT):
            assert json.loads(_fields(key)["1"])["rid"] == 2, key
        assert pipe.hdel.call_count == 0

    @pytest.mark.django_db
    def test_no_eviction_when_the_current_request_is_not_a_success(self):
        # 2xx headers with a mid-stream failure reach the hook; their usage
        # is not a hit-rate verdict.
        chooser = _chooser()
        holder = make_server(1, "http://s1")
        _seed(chooser, holder, SEEDED_TEXT, request_id=1)
        _record(1, predicted=0.95, actual=0.5)
        _record(2, predicted=NEXT_TURN_RATIO, actual=0.5, task_status="failed")
        pipe = _pipeline()

        chooser.on_response(holder, _mismatched_turn(), 200)

        assert pipe.hdel.call_count == 0
        assert pipe.hset.call_count == 11

    @pytest.mark.django_db
    def test_non_2xx_response_neither_evicts_nor_writes(self):
        chooser = _chooser()
        holder = make_server(1, "http://s1")
        _seed(chooser, holder, SEEDED_TEXT, request_id=1)
        _mismatched_records()
        pipe = _pipeline()

        chooser.on_response(holder, _mismatched_turn(), 500)

        assert pipe.hdel.call_count == 0
        assert pipe.hset.call_count == 0

    @pytest.mark.django_db
    def test_redis_failure_skips_the_write_and_claims_no_eviction(self):
        chooser = _chooser()
        holder = make_server(1, "http://s1")
        _seed(chooser, holder, SEEDED_TEXT, request_id=1)
        _mismatched_records()
        pipe = _pipeline()
        pipe.execute.side_effect = RuntimeError("redis down")

        with patch("router.route_algorithm.prefix_cache_preble.append_request_log") as log:
            chooser.on_response(holder, _mismatched_turn(), 200)

        # The eviction was attempted (and, in the fake, applied before the
        # simulated execute() failure), the fresh write still did not happen,
        # and no "evicted" event claims a success Redis did not confirm.
        assert pipe.hdel.call_count == 10
        assert pipe.hset.call_count == 0
        log.assert_not_called()


class TestPrefixHitOutcome:
    @pytest.mark.django_db
    def test_returns_both_ratios_of_a_successful_request(self):
        _record(1, predicted=0.93, actual=0.5, input_tokens=800)
        assert RequestRepository.prefix_hit_outcome(1) == (0.93, 0.5)

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "kwargs",
        [
            dict(predicted=0.9, actual=0.5, task_status="failed"),
            dict(predicted=0.9, actual=0.5, task_status="processing", input_tokens=0),
            dict(predicted=0.9, actual=0.5, input_tokens=0),
        ],
        ids=["failed", "unfinished", "no-input"],
    )
    def test_is_none_when_the_ratio_is_undefined(self, kwargs):
        _record(1, **kwargs)
        assert RequestRepository.prefix_hit_outcome(1) is None

    @pytest.mark.django_db
    def test_is_none_for_unknown_or_missing_id(self):
        assert RequestRepository.prefix_hit_outcome(None) is None
        assert RequestRepository.prefix_hit_outcome(12345) is None


class TestMatchedServerIdsWiring:
    def test_standalone_path_records_the_selected_server(self):
        chooser = _chooser()
        holder = make_server(1, "http://s1")
        _seed(chooser, holder, SEEDED_TEXT, request_id=1)

        context = _context(_body(NEXT_TURN_TEXT), request_id=2)
        selected = chooser.choose([holder], context, set())

        assert selected is holder
        assert context.prefix_cache == pytest.approx(NEXT_TURN_RATIO)
        assert context.last_match == 1
        assert context.matched_server_ids == (1,)

    def test_cold_path_clears_the_holders(self):
        chooser = _chooser()
        server = make_server(1, "http://s1")
        _seed(chooser, server, SEEDED_TEXT, request_id=1)

        context = _context(_body("nothing in common with the seeded text"))
        chooser.choose([server], context, set())

        assert context.prefix_cache == 0.0
        assert context.last_match is None
        assert context.matched_server_ids == ()

    def test_unclassifiable_request_clears_the_holders(self):
        chooser = _chooser()
        server = make_server(1, "http://s1")
        context = _context(b"", request_id=2)

        chooser.choose([server], context, set())

        assert context.last_match is None
        assert context.matched_server_ids == ()

    def test_cluster_switch_records_every_member_with_an_entry(self):
        # Mirrors test_prefix_split's busy-holder switch: the request is
        # served by the p-prefiller, but the entry behind (prefix_cache,
        # last_match) is the n-prefiller holder's — and only n1 has one here.
        # A third member with no entry is not an eviction target.
        chooser = _chooser_with_workload({}, decoder_avgs={}, new_prefill_targets={"http://n1"})
        n1 = make_server(1, "http://n1", role="prefiller", group_id="g1", workload=1)
        p1 = make_server(2, "http://p1", role="prefix-prefiller", group_id="g1", workload=0)
        p2 = make_server(3, "http://p2", role="prefix-prefiller", group_id="g1", workload=5)
        cached_body = json.dumps({"messages": [{"role": "user", "content": "cached " + "x" * 1024}]}).encode()
        hit_body = json.dumps({"messages": [{"role": "user", "content": "cached " + "x" * 1024 + "y" * 64}]}).encode()
        chooser.on_response(n1, _context(cached_body, request_id=42), 200)

        context = _context(hit_body, request_id=43)
        selected = chooser.choose([n1, p1, p2], context, set())

        assert selected is p1  # longest base_url prefix with the origin
        assert context.prefix_cache > 0.9
        assert context.last_match == 42
        assert context.matched_server_ids == (1,)
