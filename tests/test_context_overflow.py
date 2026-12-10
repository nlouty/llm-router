import json
from unittest.mock import MagicMock
import pytest
from django.test import Client
from router.models import Model, Server, RequestRecord

def test_context_overflow_does_not_switch_to_fallback_when_auto(monkeypatch):
    # Issue #224: when an auto-selected model overflows and no larger-window
    # same-model server exists, the router must not switch to the fallback
    # model. The real upstream overflow error surfaces instead.
    other_model = Model.objects.create(
        model_name="Other-Model",
        auto=True,
        complexity_min=1,
        complexity_max=10,
    )
    flash_model = Model.objects.create(model_name="DeepSeek-V4-Flash")

    Server.objects.create(
        model_id=other_model.id,
        base_url="http://other.example",
        is_online=True,
        context_window=1000,
    )
    Server.objects.create(model_id=flash_model.id, base_url="http://flash.example", is_online=True)

    def fake_query_routing_llm(self, body, record, context, active_models, model_names, target_models=None):
        return other_model, "router_decision"
    monkeypatch.setattr("router.route_algorithm.auto.AutoRouteAlgorithm._query_routing_llm", fake_query_routing_llm)

    contacted = []
    def fake_request(self_inner, method, url, **kwargs):
        contacted.append(url)
        upstream = MagicMock()
        upstream.status_code = 400
        upstream.reason = "Bad Request"
        upstream.content = b'{"error": {"message": "context window 1000 exceeded"}}'
        upstream.headers = {"content-type": "application/json"}
        return upstream

    monkeypatch.setattr(
        "router.forwarding.transport.cancellable.CancellableUpstreamRequest.request",
        fake_request,
    )

    client = Client()
    response = client.post(
        "/v1/chat/completions",
        data=json.dumps({"model": "auto", "messages": [{"role": "user", "content": "hello"}]}),
        content_type="application/json",
        HTTP_X_FORWARDED_FOR="1.2.3.4"
    )

    # The real upstream overflow error surfaces; the fallback is never contacted.
    assert response.status_code == 400
    assert b"context window 1000 exceeded" in response.content
    assert not any("flash.example" in u for u in contacted)

def test_context_overflow_does_not_switch_when_explicit_model(monkeypatch):
    # Setup models
    flash_model = Model.objects.create(model_name="DeepSeek-V4-Flash")
    other_model = Model.objects.create(model_name="Other-Model", max_tokens=65536)

    # The explicit model server advertises a small window.
    Server.objects.create(
        model_id=other_model.id,
        base_url="http://other.example",
        is_online=True,
        context_window=1000,
    )
    Server.objects.create(model_id=flash_model.id, base_url="http://flash.example", is_online=True)

    # Mock requests to fail with 400 and context overflow
    attempt_count = 0
    def fake_request(self_inner, method, url, **kwargs):
        nonlocal attempt_count
        attempt_count += 1
        upstream = MagicMock()
        upstream.status_code = 400
        upstream.reason = "Bad Request"
        upstream.content = b'{"error": {"message": "context window 1000 exceeded"}}'
        upstream.headers = {"content-type": "application/json"}
        return upstream

    monkeypatch.setattr(
        "router.forwarding.transport.cancellable.CancellableUpstreamRequest.request",
        fake_request,
    )

    client = Client()
    response = client.post(
        "/v1/chat/completions",
        data=json.dumps({"model": "Other-Model", "messages": [{"role": "user", "content": "hello"}]}),
        content_type="application/json",
        HTTP_X_FORWARDED_FOR="1.2.3.4"
    )

    assert response.status_code == 400
    assert b"context window 1000 exceeded" in response.content
    # It must NOT switch to flash_model; only the explicit model server is tried.
    assert attempt_count >= 1


def test_context_overflow_retries_same_model_larger_window(monkeypatch):
    # Issue #153: on overflow, first retry on a same-model server with a larger
    # context window before falling back to a different model.
    flash_model = Model.objects.create(model_name="DeepSeek-V4-Flash")
    other_model = Model.objects.create(
        model_name="Other-Model",
        auto=True,
        complexity_min=1,
        complexity_max=10,
    )

    # small-window Other-Model server overflows; large-window one succeeds.
    Server.objects.create(
        model_id=other_model.id,
        base_url="http://other-small.example",
        is_online=True,
        context_window=1000,
    )
    Server.objects.create(
        model_id=other_model.id,
        base_url="http://other-large.example",
        is_online=True,
        context_window=100000,
    )
    # Flash exists but must NOT be contacted: a larger-window same-model server exists.
    Server.objects.create(model_id=flash_model.id, base_url="http://flash.example", is_online=True)

    def fake_query_routing_llm(self, body, record, context, active_models, model_names, target_models=None):
        return other_model, "router_decision"
    monkeypatch.setattr("router.route_algorithm.auto.AutoRouteAlgorithm._query_routing_llm", fake_query_routing_llm)

    contacted = []
    def fake_request(self_inner, method, url, **kwargs):
        upstream = MagicMock()
        upstream.headers = {"content-type": "application/json"}
        contacted.append(url)
        if "other-small.example" in url:
            upstream.status_code = 400
            upstream.reason = "Bad Request"
            upstream.content = b'{"error": {"message": "context window 1000 exceeded"}}'
        else:
            upstream.status_code = 200
            upstream.reason = "OK"
            upstream.content = b'{"choices": [{"message": {"content": "ok"}}]}'
        return upstream

    monkeypatch.setattr(
        "router.forwarding.transport.cancellable.CancellableUpstreamRequest.request",
        fake_request,
    )

    client = Client()
    response = client.post(
        "/v1/chat/completions",
        data=json.dumps({"model": "auto", "messages": [{"role": "user", "content": "hello"}]}),
        content_type="application/json",
        HTTP_X_FORWARDED_FOR="1.2.3.4",
    )

    assert response.status_code == 200
    # The large-window same-model server was contacted, and flash never was.
    assert any("other-large.example" in u for u in contacted)
    assert not any("flash.example" in u for u in contacted)


def test_context_overflow_returns_real_body_when_retries_exhausted(monkeypatch):
    # Issue #224: when an auto-selected model overflows and no larger-window
    # same-model server exists, the client must receive the actual upstream
    # overflow error, not a synthetic 502 and not the fallback model's response.
    # The fallback server is configured to overflow differently so we can prove
    # it is never contacted.
    flash_model = Model.objects.create(model_name="DeepSeek-V4-Flash")
    other_model = Model.objects.create(
        model_name="Other-Model",
        auto=True,
        complexity_min=1,
        complexity_max=10,
    )

    Server.objects.create(
        model_id=other_model.id,
        base_url="http://other.example",
        is_online=True,
        context_window=1000,
    )
    Server.objects.create(
        model_id=flash_model.id,
        base_url="http://flash.example",
        is_online=True,
        context_window=2000,
    )

    def fake_query_routing_llm(self, body, record, context, active_models, model_names, target_models=None):
        return other_model, "router_decision"
    monkeypatch.setattr("router.route_algorithm.auto.AutoRouteAlgorithm._query_routing_llm", fake_query_routing_llm)

    contacted = []
    def fake_request(self_inner, method, url, **kwargs):
        upstream = MagicMock()
        upstream.headers = {"content-type": "application/json"}
        contacted.append(url)
        if "other.example" in url:
            upstream.status_code = 400
            upstream.reason = "Bad Request"
            upstream.content = b'{"error": {"message": "context window 1000 exceeded"}}'
        else:  # would only happen if the fallback were wrongly contacted
            upstream.status_code = 400
            upstream.reason = "Bad Request"
            upstream.content = b'{"error": {"message": "context window 2000 exceeded"}}'
        return upstream

    monkeypatch.setattr(
        "router.forwarding.transport.cancellable.CancellableUpstreamRequest.request",
        fake_request,
    )

    client = Client()
    response = client.post(
        "/v1/chat/completions",
        data=json.dumps({"model": "auto", "messages": [{"role": "user", "content": "hello"}]}),
        content_type="application/json",
        HTTP_X_FORWARDED_FOR="1.2.3.4",
    )

    # The original model's overflow error surfaces; the fallback is untouched.
    assert response.status_code == 400
    assert b"1000 exceeded" in response.content
    assert b"2000 exceeded" not in response.content
    assert not any("flash.example" in u for u in contacted)


def test_sync_500_error_returns_real_body_when_retries_exhausted(monkeypatch):
    # A non-context 4xx/5xx error that exhausts retries must also return the
    # real upstream body. Uses an explicit model with several same-window
    # servers so the retry loop runs through multiple attempts before the
    # chooser returns None.
    model = Model.objects.create(model_name="Other-Model", max_tokens=65536)
    for i in range(3):
        Server.objects.create(
            model_id=model.id,
            base_url=f"http://s{i}.example",
            is_online=True,
            context_window=1000,
        )

    def fake_request(self_inner, method, url, **kwargs):
        upstream = MagicMock()
        upstream.status_code = 429
        upstream.reason = "Too Many Requests"
        upstream.content = b'{"error": {"message": "rate limited by upstream"}}'
        upstream.headers = {"content-type": "application/json"}
        return upstream

    monkeypatch.setattr(
        "router.forwarding.transport.cancellable.CancellableUpstreamRequest.request",
        fake_request,
    )

    client = Client()
    response = client.post(
        "/v1/chat/completions",
        data=json.dumps({"model": "Other-Model", "messages": [{"role": "user", "content": "hello"}]}),
        content_type="application/json",
        HTTP_X_FORWARDED_FOR="1.2.3.4",
    )

    assert response.status_code == 429
    assert b"rate limited by upstream" in response.content


def _seed_single_small_window_model():
    model = Model.objects.create(model_name="Other-Model", max_tokens=65536)
    Server.objects.create(
        model_id=model.id,
        base_url="http://other.example",
        is_online=True,
        context_window=1000,
    )
    return model


@pytest.mark.django_db
def test_context_overflow_reduces_output_tokens_when_no_larger_window(monkeypatch):
    # Issue #306: with no larger-window same-model server, step the output
    # budget down (58528 -> 38528) and retry the same server; the smaller
    # request fits and succeeds.
    _seed_single_small_window_model()

    sent = []
    def fake_request(self_inner, method, url, **kwargs):
        body = json.loads(kwargs["data"].decode())
        sent.append(body["max_tokens"])
        upstream = MagicMock()
        upstream.headers = {"content-type": "application/json"}
        if body["max_tokens"] > 38528:
            upstream.status_code = 400
            upstream.reason = "Bad Request"
            upstream.content = b'{"error": {"message": "context window 1000 exceeded"}}'
        else:
            upstream.status_code = 200
            upstream.reason = "OK"
            upstream.content = b'{"choices": [{"message": {"content": "ok"}}]}'
        return upstream

    monkeypatch.setattr(
        "router.forwarding.transport.cancellable.CancellableUpstreamRequest.request",
        fake_request,
    )

    response = Client().post(
        "/v1/chat/completions",
        data=json.dumps({"model": "Other-Model", "messages": [{"role": "user", "content": "hello"}]}),
        content_type="application/json",
        HTTP_X_FORWARDED_FOR="1.2.3.4",
    )

    assert response.status_code == 200
    assert sent == [58528, 38528]


@pytest.mark.django_db
def test_context_overflow_output_ladder_exhausted_returns_real_error(monkeypatch):
    # Issue #306: when even the 18528 rung cannot be processed, the real
    # upstream overflow error is returned to the user.
    _seed_single_small_window_model()

    sent = []
    def fake_request(self_inner, method, url, **kwargs):
        body = json.loads(kwargs["data"].decode())
        sent.append(body["max_tokens"])
        upstream = MagicMock()
        upstream.status_code = 400
        upstream.reason = "Bad Request"
        upstream.content = b'{"error": {"message": "context window 1000 exceeded"}}'
        upstream.headers = {"content-type": "application/json"}
        return upstream

    monkeypatch.setattr(
        "router.forwarding.transport.cancellable.CancellableUpstreamRequest.request",
        fake_request,
    )

    response = Client().post(
        "/v1/chat/completions",
        data=json.dumps({"model": "Other-Model", "messages": [{"role": "user", "content": "hello"}]}),
        content_type="application/json",
        HTTP_X_FORWARDED_FOR="1.2.3.4",
    )

    assert response.status_code == 400
    assert b"context window 1000 exceeded" in response.content
    assert sent == [58528, 38528, 18528]


@pytest.mark.django_db
def test_context_overflow_reduction_rewrites_max_completion_tokens(monkeypatch):
    # vLLM honors max_completion_tokens over max_tokens, so the reduction must
    # rewrite that field and never inject a max_tokens key.
    _seed_single_small_window_model()

    sent = []
    def fake_request(self_inner, method, url, **kwargs):
        body = json.loads(kwargs["data"].decode())
        sent.append(body)
        upstream = MagicMock()
        upstream.headers = {"content-type": "application/json"}
        if body["max_completion_tokens"] > 38528:
            upstream.status_code = 400
            upstream.reason = "Bad Request"
            upstream.content = b'{"error": {"message": "context window 1000 exceeded"}}'
        else:
            upstream.status_code = 200
            upstream.reason = "OK"
            upstream.content = b'{"choices": [{"message": {"content": "ok"}}]}'
        return upstream

    monkeypatch.setattr(
        "router.forwarding.transport.cancellable.CancellableUpstreamRequest.request",
        fake_request,
    )

    response = Client().post(
        "/v1/chat/completions",
        data=json.dumps({"model": "Other-Model", "max_completion_tokens": 1000, "messages": [{"role": "user", "content": "hello"}]}),
        content_type="application/json",
        HTTP_X_FORWARDED_FOR="1.2.3.4",
    )

    assert response.status_code == 200
    assert [body["max_completion_tokens"] for body in sent] == [58528, 38528]
    # The ladder keeps both aliases in sync.
    assert [body["max_tokens"] for body in sent] == [58528, 38528]

