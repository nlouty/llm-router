"""Forwarded output-limit fields and PD decode context-overflow retry.

The router used to send only the client's alias (``max_tokens`` by default).
An upstream that validates the context limit only against
``max_completion_tokens`` then clamps ``max_tokens`` to its remaining context
and returns a truncated 200 instead of the overflow 400 the larger-window
retry keys on. Both aliases now carry the same effective budget, and a PD
decode leg that reports the overflow 400 is retried on a larger-window
prefiller.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from django.test import Client

from router.models import Model, RequestRecord, Server
from router.forwarding.transport.cancellable import CancellableUpstreamRequest


def _decode_ok(prompt_tokens=1):
    resp = MagicMock()
    resp.status_code = 200
    resp.reason = "OK"
    resp.headers = {"content-type": "application/json"}
    resp.content = json.dumps({
        "choices": [{"message": {"content": "ok"}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 2,
                  "prompt_tokens_details": {"cached_tokens": 0}},
    }).encode("utf-8")
    return resp


def _prefill_ok(prompt_tokens):
    resp = MagicMock()
    resp.status_code = 200
    resp.reason = "OK"
    resp.headers = {}
    resp.json.return_value = {
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 1,
                  "prompt_tokens_details": {"cached_tokens": 0}},
        "kv_transfer_params": {"remote_engine_id": "e2", "remote_host": "h", "remote_port": 1},
    }
    return resp


def _overflow(window, requested, prompt_tokens):
    message = (
        f"This model's maximum context length is {window} tokens. However, you "
        f"requested {requested} output tokens and your prompt contains at least "
        f"{prompt_tokens} input tokens, for a total of at least "
        f"{prompt_tokens + requested} tokens. Please reduce the length of the "
        "input prompt or the number of requested output tokens."
    )
    resp = MagicMock()
    resp.status_code = 400
    resp.reason = "Bad Request"
    resp.headers = {"content-type": "application/json"}
    resp.content = json.dumps({
        "object": "error", "message": message, "type": "BadRequestError",
        "param": None, "code": 400,
    }).encode("utf-8")
    return resp


@pytest.mark.django_db
def test_pd_mix_sends_both_output_limit_aliases():
    model = Model.objects.create(model_name="m", max_tokens=58528)
    Server.objects.create(
        model_id=model.id, base_url="http://mix.example", is_online=True,
        context_window=None,
    )
    sent = []

    def fake_request(self_inner, method, url, **kwargs):
        sent.append(json.loads(kwargs["data"].decode("utf-8")))
        return _decode_ok()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(CancellableUpstreamRequest, "request", fake_request)
        response = Client().post(
            "/v1/chat/completions",
            data=json.dumps({"model": "m", "messages": [{"role": "user", "content": "hello"}]}),
            content_type="application/json",
            HTTP_X_FORWARDED_FOR="1.2.3.4",
        )

    assert response.status_code == 200
    assert sent[0]["max_tokens"] == 58528
    assert sent[0]["max_completion_tokens"] == 58528


@pytest.mark.django_db
def test_pd_prefill_probe_and_decode_body_carry_both_aliases():
    model = Model.objects.create(model_name="m", max_tokens=58528)
    Server.objects.create(
        model_id=model.id, base_url="http://p.example", is_online=True,
        role="prefiller", group_id="g1", context_window=400000,
    )
    Server.objects.create(
        model_id=model.id, base_url="http://d.example", is_online=True,
        role="decoder", group_id="g1", context_window=400000,
    )
    bodies = {}

    def fake_request(self_inner, method, url, **kwargs):
        body = json.loads(kwargs["data"].decode("utf-8"))
        if "p.example" in url:
            bodies["prefill"] = body
            return _prefill_ok(1000)
        bodies["decode"] = body
        return _decode_ok(1000)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(CancellableUpstreamRequest, "request", fake_request)
        response = Client().post(
            "/v1/chat/completions",
            data=json.dumps({"model": "m", "messages": [{"role": "user", "content": "hello"}]}),
            content_type="application/json",
            HTTP_X_FORWARDED_FOR="1.2.3.4",
        )

    assert response.status_code == 200
    # The prefill probe generates exactly one token on both aliases.
    assert bodies["prefill"]["max_tokens"] == 1
    assert bodies["prefill"]["max_completion_tokens"] == 1
    # The decode leg carries the full budget on both aliases.
    assert bodies["decode"]["max_tokens"] == 58528
    assert bodies["decode"]["max_completion_tokens"] == 58528


@pytest.mark.django_db
def test_pd_mix_context_error_retries_on_larger_window_server():
    # The reported scenario: a 400k and a 1M server behind the same model.
    model = Model.objects.create(model_name="m", max_tokens=58528)
    Server.objects.create(
        model_id=model.id, base_url="http://small.example", is_online=True,
        context_window=400000,
    )
    large = Server.objects.create(
        model_id=model.id, base_url="http://large.example", is_online=True,
        context_window=1000000,
    )
    # The chooser ranks mixed servers by in-flight rows, so park one request
    # on the large server to make the small server the first choice.
    from router.repositories.requests import RequestRepository
    from router.utils.target import server_target
    parked = RequestRepository.create_processing(
        ip_id=None, model_id=model.id, is_stream=False, user_agent="parked"
    )
    RequestRecord.objects.filter(id=parked.id).update(target_pod_ip=server_target(large))

    contacted = []

    def fake_request(self_inner, method, url, **kwargs):
        contacted.append(url)
        if "small.example" in url:
            return _overflow(400000, 58528, 341473)
        assert "large.example" in url
        return _decode_ok(300000)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(CancellableUpstreamRequest, "request", fake_request)
        response = Client().post(
            "/v1/chat/completions",
            data=json.dumps({"model": "m", "messages": [{"role": "user", "content": "hello"}]}),
            content_type="application/json",
            HTTP_X_FORWARDED_FOR="1.2.3.4",
        )

    assert response.status_code == 200
    assert contacted == [
        "http://small.example/chat/completions",
        "http://large.example/chat/completions",
    ]


@pytest.mark.django_db
def test_pd_decode_context_error_retries_on_larger_window_prefiller():
    model = Model.objects.create(model_name="m", max_tokens=58528)
    p1 = Server.objects.create(
        model_id=model.id, base_url="http://g1-p.example", is_online=True,
        role="prefiller", group_id="g1", context_window=400000,
    )
    d1 = Server.objects.create(
        model_id=model.id, base_url="http://g1-d.example", is_online=True,
        role="decoder", group_id="g1", context_window=400000,
    )
    # The large cluster is more loaded so the first attempt lands on g1.
    p2 = Server.objects.create(
        model_id=model.id, base_url="http://g2-p.example", is_online=True,
        role="prefiller", group_id="g2", context_window=1000000, workload=5,
    )
    Server.objects.create(
        model_id=model.id, base_url="http://g2-d.example", is_online=True,
        role="decoder", group_id="g2", context_window=1000000,
    )

    contacted = []

    def fake_request(self_inner, method, url, **kwargs):
        contacted.append(url)
        if "g1-p.example" in url:
            # 300000 + 58528 fits 400000, so the decode is actually attempted.
            return _prefill_ok(300000)
        if "g1-d.example" in url:
            return _overflow(400000, 58528, 300000)
        if "g2-p.example" in url:
            return _prefill_ok(300000)
        assert "g2-d.example" in url
        return _decode_ok(300000)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(CancellableUpstreamRequest, "request", fake_request)
        response = Client().post(
            "/v1/chat/completions",
            data=json.dumps({"model": "m", "messages": [{"role": "user", "content": "hello"}]}),
            content_type="application/json",
            HTTP_X_FORWARDED_FOR="1.2.3.4",
        )

    assert response.status_code == 200
    assert contacted == [
        "http://g1-p.example/chat/completions",
        "http://g1-d.example/chat/completions",
        "http://g2-p.example/chat/completions",
        "http://g2-d.example/chat/completions",
    ]
    record = RequestRecord.objects.get(model_id=model.id)
    assert record.attempt_count == 2
    assert record.target_pod_ip == "P: http://g2-p.example -- D: http://g2-d.example"
    assert record.task_status == "success"
    # An overflow is a routing fact, not a health failure.
    p1.refresh_from_db()
    d1.refresh_from_db()
    assert p1.consecutive_failures == 0
    assert d1.consecutive_failures == 0


@pytest.mark.django_db
def test_pd_prefill_prompt_over_window_retries_on_larger_window_prefiller():
    # 400100 prompt tokens + the 1-token prefill probe already exceed the
    # 400k prefiller. The prefill 400 names the window, so the request retries
    # on the 1M cluster before any decode is attempted.
    model = Model.objects.create(model_name="m", max_tokens=58528)
    p1 = Server.objects.create(
        model_id=model.id, base_url="http://g1-p.example", is_online=True,
        role="prefiller", group_id="g1", context_window=400000,
    )
    Server.objects.create(
        model_id=model.id, base_url="http://g1-d.example", is_online=True,
        role="decoder", group_id="g1", context_window=400000,
    )
    # The large cluster is more loaded so the first attempt lands on g1.
    Server.objects.create(
        model_id=model.id, base_url="http://g2-p.example", is_online=True,
        role="prefiller", group_id="g2", context_window=1000000, workload=5,
    )
    Server.objects.create(
        model_id=model.id, base_url="http://g2-d.example", is_online=True,
        role="decoder", group_id="g2", context_window=1000000,
    )

    contacted = []

    def fake_request(self_inner, method, url, **kwargs):
        contacted.append(url)
        if "g1-p.example" in url:
            return _overflow(400000, 1, 400100)
        if "g2-p.example" in url:
            return _prefill_ok(400100)
        assert "g2-d.example" in url
        return _decode_ok(400100)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(CancellableUpstreamRequest, "request", fake_request)
        response = Client().post(
            "/v1/chat/completions",
            data=json.dumps({"model": "m", "messages": [{"role": "user", "content": "hello"}]}),
            content_type="application/json",
            HTTP_X_FORWARDED_FOR="1.2.3.4",
        )

    assert response.status_code == 200
    assert contacted == [
        "http://g1-p.example/chat/completions",
        "http://g2-p.example/chat/completions",
        "http://g2-d.example/chat/completions",
    ]
    record = RequestRecord.objects.get(model_id=model.id)
    assert record.attempt_count == 2
    assert record.target_pod_ip == "P: http://g2-p.example -- D: http://g2-d.example"
    assert record.task_status == "success"
    # The prefill overflow is a routing fact, not a health failure.
    p1.refresh_from_db()
    assert p1.consecutive_failures == 0
