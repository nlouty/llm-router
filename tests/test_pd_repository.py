import json

from django.utils import timezone

from router.models import Model, RequestRecord, Server
from router.repositories.servers import ServerRepository
from router.route_algorithm.base import ServerSelectionContext
from router.forwarding.transport.relay import DisconnectScope
from router.forwarding.facade import _RetryState


def _server(base_url, role="mixed", group_id=None, workload=0, active_tokens=0.0, **kwargs):
    return Server.objects.create(
        base_url=base_url,
        role=role,
        group_id=group_id,
        workload=workload,
        active_tokens=active_tokens,
        **kwargs,
    )


class TestActiveTokensAccounting:
    def test_reserve_and_release(self):
        s = _server("http://d1", role="decoder", group_id="g1", active_tokens=10.0)
        ServerRepository.reserve_active_tokens(s, 5.0)
        s.refresh_from_db()
        assert s.active_tokens == 15.0

        ServerRepository.release_active_tokens(s, 5.0)
        s.refresh_from_db()
        assert s.active_tokens == 10.0

    def test_release_floors_at_zero(self):
        s = _server("http://d2", role="decoder", group_id="g1", active_tokens=3.0)
        ServerRepository.release_active_tokens(s, 10.0)
        s.refresh_from_db()
        assert s.active_tokens == 0.0


class TestListPdHolders:
    def test_returns_mixed_and_prefillers_with_routable_decoders(self):
        _server("http://m1", role="mixed")
        _server("http://p1", role="prefiller", group_id="g1")
        _server("http://d1", role="decoder", group_id="g1")
        # cluster g2 has a prefiller but no routable decoder -> prefiller dropped
        _server("http://p2", role="prefiller", group_id="g2")
        # a standalone decoder is never returned
        _server("http://d3", role="decoder", group_id="g3")

        holders = ServerRepository.list_pd_holders(None)
        urls = sorted(s.base_url for s in holders)
        assert urls == ["http://m1", "http://p1"]

    def test_prefiller_dropped_when_cluster_decoder_open(self):
        p = _server("http://p1", role="prefiller", group_id="g1")
        # circuit open with no last_state_change_at -> not routable
        _server("http://d1", role="decoder", group_id="g1", circuit_state="open")
        holders = ServerRepository.list_pd_holders(None)
        assert p not in holders
        assert holders == []


class TestClusterDecoderAvgLoad:
    def test_decoder_avg_is_mean_workload_per_cluster(self):
        servers = [
            _server("http://p1", role="prefiller", group_id="g1", workload=2),
            _server("http://p2", role="prefiller", group_id="g1", workload=5),
            _server("http://d1", role="decoder", group_id="g1", workload=3),
            _server("http://d2", role="decoder", group_id="g1", workload=8),
            _server("http://m1", role="mixed"),
        ]
        decoder_avgs = ServerRepository.cluster_decoder_avg_load(servers)
        assert decoder_avgs == {"g1": 5.5}

    def test_cluster_without_decoder_is_omitted(self):
        servers = [
            _server("http://p1", role="prefiller", group_id="g1", workload=2),
            _server("http://d1", role="decoder", group_id="g2", workload=1),
        ]
        decoder_avgs = ServerRepository.cluster_decoder_avg_load(servers)
        # g1 has no decoder -> omitted
        assert decoder_avgs == {"g2": 1.0}

    def test_decoder_load_is_weight_normalized(self):
        # A weight-2 decoder at workload 4 counts like a weight-1 at 2 (#331).
        servers = [
            _server("http://d1", role="decoder", group_id="g1", workload=4, weight=2),
            _server("http://d2", role="decoder", group_id="g1", workload=2),
        ]
        decoder_avgs = ServerRepository.cluster_decoder_avg_load(servers)
        assert decoder_avgs == {"g1": 2.0}


class TestPickDecoder:
    def test_picks_least_active_tokens(self):
        _server("http://d1", role="decoder", group_id="g1", active_tokens=10.0)
        _server("http://d2", role="decoder", group_id="g1", active_tokens=2.0)
        d = ServerRepository.pick_least_tokens_decoder("g1")
        assert d is not None
        assert d.base_url == "http://d2"

    def test_picks_weight_normalized_active_tokens(self):
        # A weight-2 decoder absorbs twice the tokens per unit capacity (#331):
        # 60 tokens / weight 2 (= 30) beats 50 tokens / weight 1 (= 50).
        _server("http://d1", role="decoder", group_id="g1", active_tokens=60.0, weight=2)
        _server("http://d2", role="decoder", group_id="g1", active_tokens=50.0)
        d = ServerRepository.pick_least_tokens_decoder("g1")
        assert d is not None
        assert d.base_url == "http://d1"

    def test_excludes_attempted(self):
        d1 = _server("http://d1", role="decoder", group_id="g1", active_tokens=1.0)
        _server("http://d2", role="decoder", group_id="g1", active_tokens=2.0)
        d = ServerRepository.pick_least_tokens_decoder("g1", attempted_ids={d1.id})
        assert d.base_url == "http://d2"

    def test_visible_when_registered_with_model_id(self):
        # Regression: add_server always assigns a real model_id. The picker must
        # still find a decoder that carries one (previously list_by_model_id(None)
        # silently limited results to NULL-model servers).
        model = Model.objects.create(model_name="glm-4")
        _server(
            "http://d1", role="decoder", group_id="g1", model_id=model.id
        )
        d = ServerRepository.pick_least_tokens_decoder("g1")
        assert d is not None
        assert d.base_url == "http://d1"

    # --- node-aware pick: the rows of one physical server are ranked together ---

    def test_prefers_lighter_node_over_lightest_entry(self):
        # Node a carries 30k + 30k = 60k, node b carries 0 + 70k = 70k. The
        # least entry sits on b, but a carries less in total, so a keeps the
        # request (either of its tied rows).
        _server("http://a:9001/v1", role="decoder", group_id="g1", active_tokens=30_000.0)
        _server("http://a:9002/v1", role="decoder", group_id="g1", active_tokens=30_000.0)
        _server("http://b:9001/v1", role="decoder", group_id="g1", active_tokens=0.0)
        _server("http://b:9002/v1", role="decoder", group_id="g1", active_tokens=70_000.0)
        d = ServerRepository.pick_least_tokens_decoder("g1")
        assert d is not None
        assert d.base_url.startswith("http://a:")

    def test_least_entry_within_the_lightest_node(self):
        _server("http://a:9001/v1", role="decoder", group_id="g1", active_tokens=20_000.0)
        _server("http://a:9002/v1", role="decoder", group_id="g1", active_tokens=10_000.0)
        _server("http://b:9001/v1", role="decoder", group_id="g1", active_tokens=40_000.0)
        d = ServerRepository.pick_least_tokens_decoder("g1")
        assert d.base_url == "http://a:9002/v1"

    def test_node_load_is_weight_normalized(self):
        # a: 60k over weight 2 + 2 (= 15k per unit) beats b: 20k over weight 1
        # (= 20k) although a carries three times the raw tokens.
        _server("http://a:9001/v1", role="decoder", group_id="g1", active_tokens=60_000.0, weight=2)
        _server("http://a:9002/v1", role="decoder", group_id="g1", active_tokens=0.0, weight=2)
        _server("http://b:9001/v1", role="decoder", group_id="g1", active_tokens=20_000.0)
        d = ServerRepository.pick_least_tokens_decoder("g1")
        assert d.base_url == "http://a:9002/v1"

    def test_engine_style_urls_group_by_node_segment(self):
        # node-1 carries 40k + 40k = 80k, node-2 carries 0 + 100k: node-1 wins
        # although node-2 holds the least entry.
        _server("http://*/engine/node-1/9001/v1", role="decoder", group_id="g1", active_tokens=40_000.0)
        _server("http://*/engine/node-1/9002/v1", role="decoder", group_id="g1", active_tokens=40_000.0)
        _server("http://*/engine/node-2/9001/v1", role="decoder", group_id="g1", active_tokens=0.0)
        _server("http://*/engine/node-2/9002/v1", role="decoder", group_id="g1", active_tokens=100_000.0)
        d = ServerRepository.pick_least_tokens_decoder("g1")
        assert d is not None
        assert "/node-1/" in d.base_url

    def test_attempted_row_leaves_its_node_in_the_ranking(self):
        # Excluding a:9001 drops only that row; node a stays the lighter node
        # through its other row.
        a1 = _server("http://a:9001/v1", role="decoder", group_id="g1", active_tokens=30_000.0)
        _server("http://a:9002/v1", role="decoder", group_id="g1", active_tokens=30_000.0)
        _server("http://b:9001/v1", role="decoder", group_id="g1", active_tokens=70_000.0)
        d = ServerRepository.pick_least_tokens_decoder("g1", attempted_ids={a1.id})
        assert d.base_url == "http://a:9002/v1"

    def test_node_with_every_row_attempted_is_skipped(self):
        a1 = _server("http://a:9001/v1", role="decoder", group_id="g1", active_tokens=0.0)
        a2 = _server("http://a:9002/v1", role="decoder", group_id="g1", active_tokens=0.0)
        _server("http://b:9001/v1", role="decoder", group_id="g1", active_tokens=50_000.0)
        d = ServerRepository.pick_least_tokens_decoder("g1", attempted_ids={a1.id, a2.id})
        assert d.base_url == "http://b:9001/v1"

    def test_rows_sharing_a_base_url_form_one_node(self):
        # Issue #310 twins (same base_url, different api_key) are one endpoint
        # and therefore one node: their tokens add up (mean 30k per unit),
        # which loses to b at 25k although a holds the least row (20k).
        _server("http://a:9001/v1", role="decoder", group_id="g1", active_tokens=20_000.0, api_key="k1")
        _server("http://a:9001/v1", role="decoder", group_id="g1", active_tokens=40_000.0, api_key="k2")
        _server("http://b:9001/v1", role="decoder", group_id="g1", active_tokens=25_000.0)
        d = ServerRepository.pick_least_tokens_decoder("g1")
        assert d.base_url == "http://b:9001/v1"

    def test_tied_nodes_are_chosen_randomly(self, monkeypatch):
        # Both nodes carry 10k: the tie is broken randomly across the tied
        # nodes' rows, not by node or row order (#318).
        _server("http://a:9001/v1", role="decoder", group_id="g1", active_tokens=10_000.0)
        b1 = _server("http://b:9001/v1", role="decoder", group_id="g1", active_tokens=10_000.0)
        choices = []

        def choose(options):
            choices.append(list(options))
            return options[1]

        monkeypatch.setattr("router.repositories.servers.random.choice", choose)

        d = ServerRepository.pick_least_tokens_decoder("g1")

        assert d.base_url == b1.base_url
        assert [s.base_url for s in choices[0]] == ["http://a:9001/v1", "http://b:9001/v1"]

    def test_pick_event_carries_the_node_view(self, monkeypatch):
        from router.observability.context import clear_request_id, set_request_id

        _server("http://a:9001/v1", role="decoder", group_id="g1", active_tokens=30_000.0)
        _server("http://a:9002/v1", role="decoder", group_id="g1", active_tokens=30_000.0)
        b1 = _server("http://b:9001/v1", role="decoder", group_id="g1", active_tokens=0.0)
        events = []
        monkeypatch.setattr(
            "router.repositories.servers.append_request_log",
            lambda rid, msg: events.append(json.loads(msg)),
        )
        set_request_id(7)
        try:
            chosen = ServerRepository.pick_least_tokens_decoder("g1")
        finally:
            clear_request_id()

        assert chosen is not None
        assert chosen.id == b1.id
        (event,) = (e for e in events if e["event"] == "pd_decoder_pick")
        assert event["node_loads"] == {"a": 30000.0, "b": 0.0}
        assert event["chosen_node"] == "b"
        assert event["chosen_id"] == b1.id


class TestRandomTieBreaking:
    """Issue #318: tied picks must not permanently favor the lowest-id server."""

    def test_tied_decoders_are_chosen_randomly(self, monkeypatch):
        _server("http://d1", role="decoder", group_id="g1", active_tokens=5.0)
        d2 = _server("http://d2", role="decoder", group_id="g1", active_tokens=5.0)
        choices = []

        def choose(options):
            choices.append(list(options))
            return options[1]

        monkeypatch.setattr("router.repositories.servers.random.choice", choose)

        d = ServerRepository.pick_least_tokens_decoder("g1")

        assert d is not None
        assert d.base_url == d2.base_url
        assert [[s.base_url for s in options] for options in choices] == [["http://d1", "http://d2"]]

    def test_tied_prefillers_are_chosen_randomly(self, monkeypatch):
        _server("http://p1", role="prefiller", group_id="g1", workload=2)
        p2 = _server("http://p2", role="prefiller", group_id="g1", workload=2)
        choices = []

        def choose(options):
            choices.append(list(options))
            return options[1]

        monkeypatch.setattr("router.repositories.servers.random.choice", choose)

        p = ServerRepository.pick_least_workload_prefiller("g1")

        assert p is not None
        assert p.base_url == p2.base_url
        assert [[s.base_url for s in options] for options in choices] == [["http://p1", "http://p2"]]


class TestPickPrefiller:
    def test_picks_weight_normalized_workload(self):
        # 4 / weight 2 (= 2) beats 3 / weight 1 (= 3) (#331).
        _server("http://p1", role="prefiller", group_id="g1", workload=4, weight=2)
        _server("http://p2", role="prefiller", group_id="g1", workload=3)
        p = ServerRepository.pick_least_workload_prefiller("g1")
        assert p is not None
        assert p.base_url == "http://p1"


class TestDecoderCircuitRecovery:
    def test_decode_success_closes_half_open_decoder(self):
        # Regression for #192: a decoder must recover from half_open on a
        # successful decode. Decode success previously only recorded success on
        # the prefiller, leaving the decoder stuck half_open indefinitely.
        from router.governance.breaker import CircuitBreakerService

        decoder = _server(
            "http://d-rec", role="decoder", group_id="g1",
            circuit_state="half_open", consecutive_failures=3, cooldown_seconds=30,
        )
        cb = CircuitBreakerService()
        cb.record_success(decoder)
        decoder.refresh_from_db()
        assert decoder.circuit_state == "closed"
        assert decoder.consecutive_failures == 0

    def test_normal_decode_records_success_on_decoder(self, monkeypatch):
        # The actual fix lives here: on a terminal-success decode, the PD path
        # must call record_success on the decoder (not just the prefiller).
        # Before the fix this assertion failed because only the prefiller
        # notification ran.
        from router.forwarding.paths.pd_disaggregation import PdDisaggregation
        from tests.pd_helpers import RecordingLedger, make_pd_attempt, silence_pd_side_effects

        prefiller = _server("http://p-rec", role="prefiller", group_id="g1")
        decoder = _server(
            "http://d-rec2", role="decoder", group_id="g1",
            circuit_state="half_open", consecutive_failures=3,
        )

        record = RequestRecord.objects.create(
            user_ip_id=1, ip_id=None, send_time=timezone.now(),
            model_id=1, task_status="processing",
        )
        monkeypatch.setattr(
            ServerRepository, "pick_least_tokens_decoder",
            lambda group_id, attempted: decoder,
        )
        silence_pd_side_effects(monkeypatch)

        ledger = RecordingLedger()
        svc, attempt = make_pd_attempt(
            prefiller, record,
            ServerSelectionContext(
                request_id=1, ip_id=None, model_id=1, model_name="m",
                path="chat/completions", method="POST", is_stream=False, body=b"{}",
            ),
            ledger=ledger,
        )
        monkeypatch.setattr(svc, "_do_prefill", lambda *a, **k: ({}, 1, 0))

        def fake_post_decode(d, url, h, b, disconnect_scope, timeout=None):
            fake_response = type("R", (), {"reason": "OK", "headers": {}})()
            content = b'{"choices":[{"message":{"content":"x"}}],"usage":{"prompt_tokens":1,"completion_tokens":1}}'
            return fake_response, content, 200

        monkeypatch.setattr(PdDisaggregation, "_post_decode", staticmethod(fake_post_decode))

        result = svc.send(attempt, b'{"messages":[]}')
        settled = attempt.settle(result)
        assert settled.response is not None  # terminal success, not a retry
        assert decoder.id in [s.id for s in ledger.successes]  # decoder success recorded
        assert prefiller.id in [s.id for s in ledger.successes]


def _record(target_pod_ip=None, task_status="prefilling", prefix_cache=0.0, model_id=1):
    return RequestRecord.objects.create(
        user_ip_id=1,
        ip_id=None,
        send_time=timezone.now(),
        model_id=model_id,
        task_status=task_status,
        target_pod_ip=target_pod_ip,
        prefix_cache=prefix_cache,
    )


class TestListPdHoldersSplitRoles:
    def test_prefix_prefiller_returned_with_its_cluster(self):
        _server("http://n1", role="prefiller", group_id="g1")
        _server("http://p1", role="prefix-prefiller", group_id="g1")
        _server("http://d1", role="decoder", group_id="g1")

        holders = ServerRepository.list_pd_holders(None)
        urls = sorted(s.base_url for s in holders)
        assert urls == ["http://n1", "http://p1"]

    def test_prefix_prefiller_dropped_without_routable_decoder(self):
        # Same decoder-less-cluster rule as n-prefillers.
        _server("http://p1", role="prefix-prefiller", group_id="g1")

        holders = ServerRepository.list_pd_holders(None)
        assert holders == []


class TestCountNewPrefills:
    """The "new prefill in flight" signal for the busy-holder switch (#276).

    Pins the phase invariant: only rows whose target_pod_ip still equals
    "P: {base_url}" (prefill phase) count; decode rewrites the target to
    "P: X -- D: Y" and must be excluded.
    """

    def test_prefill_phase_new_row_counts(self):
        _record(target_pod_ip="P: http://n1", task_status="prefilling", prefix_cache=0.0)
        counts = ServerRepository.count_new_prefills_by_targets(["P: http://n1"])
        assert counts == {"P: http://n1": 1}

    def test_decode_phase_row_does_not_count(self):
        _record(
            target_pod_ip="P: http://n1 -- D: http://d1",
            task_status="decoding",
            prefix_cache=0.0,
        )
        counts = ServerRepository.count_new_prefills_by_targets(["P: http://n1"])
        assert counts == {}

    def test_cached_row_does_not_count(self):
        # A cached request queued on the holder does not trigger the switch.
        _record(target_pod_ip="P: http://n1", task_status="prefilling", prefix_cache=0.95)
        counts = ServerRepository.count_new_prefills_by_targets(["P: http://n1"])
        assert counts == {}

    def test_terminal_row_does_not_count(self):
        _record(target_pod_ip="P: http://n1", task_status="success", prefix_cache=0.0)
        counts = ServerRepository.count_new_prefills_by_targets(["P: http://n1"])
        assert counts == {}

    def test_batches_across_targets(self):
        _record(target_pod_ip="P: http://n1", task_status="prefilling", prefix_cache=0.3)
        _record(target_pod_ip="P: http://n1", task_status="processing", prefix_cache=0.0)
        _record(target_pod_ip="P: http://n2", task_status="prefilling", prefix_cache=0.0)
        counts = ServerRepository.count_new_prefills_by_targets(
            ["P: http://n1", "P: http://n2"]
        )
        assert counts == {"P: http://n1": 2, "P: http://n2": 1}

    def test_empty_targets(self):
        assert ServerRepository.count_new_prefills_by_targets([]) == {}
