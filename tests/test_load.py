"""Pure decoder-node helpers in ``router/load.py``.

A decode server runs one engine per port and every port is its own
``servers`` row. These helpers derive the physical node from ``base_url``
and aggregate the rows' ``active_tokens`` per node, which is what the
node-aware decoder pick (``ServerRepository.pick_least_tokens_decoder``)
ranks on. No database: the helpers only read attributes.
"""
from types import SimpleNamespace

import pytest

from router.load import decoder_node_key, group_by_node, node_token_load


def _row(base_url, active_tokens=0.0, weight=1):
    return SimpleNamespace(base_url=base_url, active_tokens=active_tokens, weight=weight)


class TestDecoderNodeKey:
    def test_host_only_url_drops_the_port(self):
        # http(s)://$IP:$PORT/v1: every port of a node shares the key.
        assert decoder_node_key(_row("http://10.0.0.5:8001/v1")) == "10.0.0.5"
        assert decoder_node_key(_row("https://10.0.0.5:8443/v1")) == "10.0.0.5"
        assert decoder_node_key(_row("http://10.0.0.5/v1")) == "10.0.0.5"

    def test_host_is_case_folded(self):
        assert decoder_node_key(_row("http://Host-A.example:8001/v1")) == "host-a.example"

    def test_ipv6_host(self):
        assert decoder_node_key(_row("http://[fd00::1]:8001/v1")) == "fd00::1"

    def test_engine_url_keeps_host_and_node_segment(self):
        # http://*/engine/node-$N/$PORT/v1: the port is dropped, the node
        # segment stays, qualified by the host it is reached through.
        assert decoder_node_key(_row("http://*/engine/node-1/9001/v1")) == "*/node-1"
        assert decoder_node_key(_row("http://*/engine/node-1/9002/v1")) == "*/node-1"
        assert decoder_node_key(_row("http://router-x/engine/node-2/9001/v1")) == "router-x/node-2"
        assert decoder_node_key(_row("http://*/engine/node-1/v1")) == "*/node-1"

    def test_other_path_keeps_the_host(self):
        # Only the engine path carries a node; anything else is the host.
        assert decoder_node_key(_row("http://h/v1")) == "h"
        assert decoder_node_key(_row("http://h/engines/node-1/9001/v1")) == "h"
        assert decoder_node_key(_row("http://h/api/engine/node-1/9001/v1")) == "h"

    def test_url_without_host_is_its_own_node(self):
        # Neither pattern: fall back to the raw base_url so the row is
        # ranked alone, exactly like the per-row pick did.
        assert decoder_node_key(_row("unix:///run/x.sock/v1")) == "unix:///run/x.sock/v1"
        assert decoder_node_key(_row("")) == ""
        assert decoder_node_key(_row(None)) == ""
        assert decoder_node_key(SimpleNamespace()) == ""


class TestGroupByNode:
    def test_rows_of_a_node_land_together_in_first_seen_order(self):
        rows = [
            _row("http://a:9001/v1"),
            _row("http://b:9001/v1"),
            _row("http://a:9002/v1"),
            _row("http://*/engine/node-1/9001/v1"),
            _row("http://*/engine/node-2/9001/v1"),
            _row("http://*/engine/node-1/9002/v1"),
        ]
        nodes = group_by_node(rows)
        assert list(nodes) == ["a", "b", "*/node-1", "*/node-2"]
        assert nodes["a"] == [rows[0], rows[2]]
        assert nodes["*/node-1"] == [rows[3], rows[5]]

    def test_empty(self):
        assert group_by_node([]) == {}


class TestNodeTokenLoad:
    def test_sums_tokens_over_sums_weights(self):
        # 30k + 60k over weight 1 + 2 = 30k per unit of capacity.
        node = [_row("http://a:9001/v1", 30_000.0, 1), _row("http://a:9002/v1", 60_000.0, 2)]
        assert node_token_load(node) == 30_000.0

    def test_single_row_matches_the_per_row_ranking_key(self):
        row = _row("http://a:9001/v1", 50.0, 2)
        assert node_token_load([row]) == 25.0

    def test_none_tokens_count_as_zero(self):
        assert node_token_load([_row("http://a:9001/v1", None)]) == 0.0

    def test_empty(self):
        assert node_token_load([]) == 0.0

    @pytest.mark.parametrize("weight", [0, -3, None, "x"])
    def test_invalid_weight_counts_as_one(self, weight):
        # effective_weight's floor keeps the divisor positive.
        assert node_token_load([_row("http://a:9001/v1", 10.0, weight)]) == 10.0
