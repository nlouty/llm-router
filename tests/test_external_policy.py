"""Issue #373 — the pure pieces of the external policy: designed workload /
overflow (``router.load``) and the decision table with its forced rules
(``router.route_algorithm.external_policy``, ``ExternalRouteService.forced``).
No I/O here; the request-level behaviour lives in ``test_external_routing.py``.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from router.admission.external_routes import ExternalRouteService
from router.config import APP_CONFIG
from router.load import current_workload, designed_workload, is_over_capacity
from router.models import ExternalModelMapping
from router.route_algorithm.external_policy import (
    REASON_CONTINUATION,
    REASON_FORCED,
    REASON_OVERFLOW,
    REASON_PRIMARY,
    decide_external,
    record_key_entry,
)
from router.route_algorithm.base import ServerSelectionContext
from router.route_algorithm.prefix_cache_preble import (
    PrefixHolder,
    external_key_field,
    parse_holder_field,
    rid_order,
)


def server(id, role="mixed", weight=1, workload=0, group=None):
    return SimpleNamespace(id=id, role=role, weight=weight, workload=workload, group_id=group)


class TestDesignedWorkload:
    def test_pd_mix_servers_sum_their_weights(self):
        assert designed_workload([server(1, weight=2), server(2, weight=3)]) == 5
        assert current_workload([server(1, workload=2), server(2, workload=1)]) == 3

    def test_pd_cluster_is_the_bottleneck_of_its_sides(self):
        cluster = [
            server(1, "prefiller", weight=2, group="g"),
            server(2, "prefix-prefiller", weight=2, group="g"),   # p-prefillers count as prefillers
            server(3, "decoder", weight=1, group="g"),
        ]
        assert designed_workload(cluster) == 1                     # min(2 + 2, 1)
        assert designed_workload(cluster + [server(4, "decoder", weight=4, group="g")]) == 4   # min(4, 1 + 4)

    def test_cluster_without_a_routable_decoder_contributes_nothing(self):
        assert designed_workload([server(1, "prefiller", weight=8, group="g")]) == 0
        assert designed_workload([server(3, "decoder", weight=8, group="g")]) == 0

    def test_mixed_servers_and_clusters_add_up(self):
        pool = [
            server(1, weight=3),
            server(2, "prefiller", weight=2, group="a"),
            server(3, "decoder", weight=5, group="a"),
            server(4, "prefiller", weight=4, group="b"),
            server(5, "decoder", weight=4, group="b"),
        ]
        assert designed_workload(pool) == 3 + 2 + 4

    def test_down_servers_are_simply_absent(self):
        # The caller passes the routable rows only; a server that is offline or
        # circuit-open is not in the list, so its weight is not accumulated
        # ("do not accumulate the designed workload of down servers").
        online = [server(1, weight=1), server(2, weight=1)]
        down = [server(3, weight=10)]
        assert designed_workload(online) == 2
        assert designed_workload(online + down) == 12  # only to show the contrast


class TestOverCapacity:
    def test_threshold_is_exclusive(self):
        pool = [server(1, weight=5, workload=3), server(2, weight=5)]    # designed 10
        assert is_over_capacity(pool, 0.3) is False   # 3/10 == threshold: not over
        assert is_over_capacity(pool, 0.29) is True

    def test_no_routable_server_overflows(self):
        assert is_over_capacity([], 0.7) is True
        assert is_over_capacity([server(1, "prefiller", weight=9, group="g")], 0.7) is True

    def test_pd_workload_counts_each_request_once(self):
        # one request prefilling (prefiller workload 1) and one decoding (decoder 1)
        cluster = [
            server(1, "prefiller", weight=1, workload=1, group="g"),
            server(2, "decoder", weight=1, workload=1, group="g"),
        ]
        assert is_over_capacity(cluster, 0.7) is True    # 2 in flight on a capacity of 1


class TestDecisionTable:
    holder_none = None
    holder_server = PrefixHolder(ratio=0.9, server_request_ids={7: 100})
    holder_key = PrefixHolder(ratio=0.9, key_request_ids={3: 100})
    holder_low = PrefixHolder(ratio=0.3, key_request_ids={3: 100})
    holder_both_latest_key = PrefixHolder(ratio=0.8, server_request_ids={7: 100}, key_request_ids={3: 101})
    holder_both_latest_server = PrefixHolder(ratio=0.8, server_request_ids={7: 102}, key_request_ids={3: 101})

    @pytest.mark.parametrize("holder", [holder_none, holder_low, holder_key])
    def test_primary_always_goes_external_sticking_to_the_holder_key(self, holder):
        decision = decide_external(mode=ExternalModelMapping.MODE_PRIMARY, forced=False, holder=holder,
                                   over_capacity=False, continuation_hit=0.5)
        assert decision.external is True and decision.reason == REASON_PRIMARY
        assert decision.key_id == (3 if holder is self.holder_key else None)

    def test_primary_with_internal_holder_picks_no_key(self):
        decision = decide_external(mode=ExternalModelMapping.MODE_PRIMARY, forced=False, holder=self.holder_server,
                                   over_capacity=False, continuation_hit=0.5)
        assert decision == decision.__class__(True, REASON_PRIMARY, None)

    def test_never_never_diverts_even_when_forced_or_over_capacity(self):
        for forced in (False, True):
            decision = decide_external(mode=ExternalModelMapping.MODE_NEVER, forced=forced, holder=self.holder_key,
                                       over_capacity=True, continuation_hit=0.5)
            assert decision.external is False and decision.reason is None

    def test_backup_new_conversation_follows_the_threshold(self):
        new = decide_external(mode=ExternalModelMapping.MODE_BACKUP, forced=False, holder=None,
                              over_capacity=True, continuation_hit=0.5)
        assert new.external is True and new.reason == REASON_OVERFLOW and new.key_id is None
        quiet = decide_external(mode=ExternalModelMapping.MODE_BACKUP, forced=False, holder=self.holder_low,
                                over_capacity=False, continuation_hit=0.5)
        assert quiet.external is False

    def test_backup_continuation_stays_with_its_holder_even_under_the_threshold(self):
        key = decide_external(mode=ExternalModelMapping.MODE_BACKUP, forced=False, holder=self.holder_key,
                              over_capacity=False, continuation_hit=0.5)
        assert key.external is True and key.reason == REASON_CONTINUATION and key.key_id == 3
        internal = decide_external(mode=ExternalModelMapping.MODE_BACKUP, forced=False, holder=self.holder_server,
                                   over_capacity=True, continuation_hit=0.5)
        assert internal.external is False

    def test_backup_continuation_with_both_holders_follows_the_latest_turn(self):
        latest_key = decide_external(mode=ExternalModelMapping.MODE_BACKUP, forced=False, holder=self.holder_both_latest_key,
                                     over_capacity=False, continuation_hit=0.5)
        assert latest_key.external is True and latest_key.key_id == 3
        latest_server = decide_external(mode=ExternalModelMapping.MODE_BACKUP, forced=False, holder=self.holder_both_latest_server,
                                        over_capacity=True, continuation_hit=0.5)
        assert latest_server.external is False

    def test_forced_rule_beats_threshold_and_holder_alike(self):
        forced = decide_external(mode=ExternalModelMapping.MODE_BACKUP, forced=True, holder=None,
                                 over_capacity=False, continuation_hit=0.5)
        assert forced.external is True and forced.reason == REASON_FORCED
        # "all traffic": even a continuation cached on an internal server goes
        # to the provider (least loaded — the holder is not a key).
        forced_server_holder = decide_external(mode=ExternalModelMapping.MODE_BACKUP, forced=True, holder=self.holder_server,
                                               over_capacity=False, continuation_hit=0.5)
        assert forced_server_holder.external is True and forced_server_holder.key_id is None
        forced_key_holder = decide_external(mode=ExternalModelMapping.MODE_BACKUP, forced=True, holder=self.holder_key,
                                            over_capacity=False, continuation_hit=0.5)
        assert forced_key_holder.external is True and forced_key_holder.key_id == 3

    def test_continuation_threshold_is_applied_inclusively(self):
        at_threshold = PrefixHolder(ratio=0.5, key_request_ids={3: 1})
        decision = decide_external(mode=ExternalModelMapping.MODE_BACKUP, forced=False, holder=at_threshold,
                                   over_capacity=True, continuation_hit=0.5)
        assert decision.external is True and decision.reason == REASON_CONTINUATION


class TestPrefixHolder:
    def test_field_grammar(self):
        assert external_key_field(12) == "k12"
        assert parse_holder_field("k12") == ("key", 12)
        assert parse_holder_field("7") == ("server", 7)
        assert parse_holder_field("None") == (None, None)
        assert parse_holder_field("k") == (None, None)

    def test_latest_is_the_most_recent_turn_whatever_the_kind(self):
        assert PrefixHolder().latest() is None
        assert PrefixHolder(server_request_ids={7: 10}, key_request_ids={3: 11}).latest() == ("key", 3)
        assert PrefixHolder(server_request_ids={7: 12}, key_request_ids={3: 11}).latest() == ("server", 7)
        # a tie keeps the server (internal is cheaper); a non-numeric rid is the oldest
        assert PrefixHolder(server_request_ids={7: 5}, key_request_ids={3: 5}).latest() == ("server", 7)
        assert PrefixHolder(server_request_ids={7: None}, key_request_ids={3: 1}).latest() == ("key", 3)
        assert rid_order(None) == -1.0 and rid_order(True) == -1.0 and rid_order("9") == -1.0

    def test_key_entry_is_the_pair_a_key_placement_records(self):
        holder = PrefixHolder(ratio=0.8, server_request_ids={7: 100}, key_request_ids={3: 101})
        assert holder.key_entry(3) == (0.8, 101)
        assert holder.key_entry(7) is None            # a server id is not a key
        assert holder.key_entry(None) is None
        assert PrefixHolder().key_entry(3) is None

    def test_record_key_entry_writes_the_chosen_keys_own_entry(self):
        selection = ServerSelectionContext(
            request_id=1, ip_id=None, model_id=1, model_name="m", path="chat/completions",
            method="POST", is_stream=False, body=b"",
        )
        holder = PrefixHolder(ratio=0.8, key_request_ids={3: 101})
        record_key_entry(selection, holder, 3)
        assert (selection.prefix_cache, selection.last_match) == (0.8, 101)
        # Another key, or nothing cached: the provider prefills from scratch.
        selection.prefix_cache, selection.last_match = 0.9, 5
        record_key_entry(selection, holder, 4)
        assert (selection.prefix_cache, selection.last_match) == (0.0, None)
        record_key_entry(selection, None, 3)
        assert (selection.prefix_cache, selection.last_match) == (0.0, None)
        record_key_entry(None, holder, 3)             # nothing to record on


class TestForcedRules:
    @pytest.fixture
    def rules(self, monkeypatch):
        def set_rules(value):
            monkeypatch.setitem(APP_CONFIG["external"], "forced_rules", value)
        return set_rules

    def test_zone_rule(self, rules):
        rules([{"zone": "GREEN"}])
        forced = ExternalRouteService.forced
        assert forced(zone="GREEN", employee_no=None, department_id=None) is True
        assert forced(zone="green ", employee_no="E1", department_id=None) is True   # case-insensitive
        assert forced(zone="YELLOW", employee_no=None, department_id=None) is False
        assert forced(zone=None, employee_no=None, department_id=None) is False

    def test_every_condition_of_a_rule_must_hold(self, rules):
        rules([{"zone": "GREEN", "department_id": 7}, {"employee_no": ["E1001", "E1002"]}])
        forced = ExternalRouteService.forced
        assert forced(zone="GREEN", employee_no="E1", department_id=7) is True
        assert forced(zone="GREEN", employee_no="E1", department_id=8) is False
        assert forced(zone="YELLOW", employee_no="e1002", department_id=None) is True   # list, case-insensitive
        assert forced(zone="YELLOW", employee_no="E1003", department_id=None) is False

    def test_unknown_subjects_never_match_and_malformed_rules_are_ignored(self, rules):
        rules([{"employee_no": ""}, {}, "not-a-dict", {"department_id": 7}])
        forced = ExternalRouteService.forced
        assert forced(zone="GREEN", employee_no="", department_id=None) is False
        assert forced(zone="GREEN", employee_no=None, department_id="7") is True
        assert forced(zone="GREEN", employee_no=None, department_id=None) is False

    def test_no_rules_by_default(self):
        assert APP_CONFIG["external"]["forced_rules"] == []
        assert ExternalRouteService.forced(zone="GREEN", employee_no="E1", department_id=1) is False
