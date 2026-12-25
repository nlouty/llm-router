"""External-provider routing (issue #373, formerly the per-employee divert of
issue #287).

A model whose ``external_model_mappings`` policy is ``primary`` is served
only by its provider: the router records the request, rewrites the body's
``model`` via the policy, swaps the client credential for one of the
provider's API keys (``external_routes`` rows — one key per row, picked
least-loaded), and passes the response through. A provider circuit breaker
(grouped by ``base_url``) falls routing back to the internal pipeline when
open. The ``backup`` and ``never`` modes stay internal for now.
"""

import json

import pytest
import requests
from django.db import IntegrityError, transaction
from django.test import Client
from django.utils import timezone

from router.models import (
    ExternalModelMapping,
    ExternalRoute,
    Ips,
    Model,
    RequestRecord,
    Server,
    UserIP,
)
from router.repositories.external import ExternalRouteRepository
from router.repositories.requests import RequestRepository
from router.admission.checks import AdmissionService
from router.forwarding.transport.cancellable import CancellableUpstreamRequest
from router.admission.external_routes import ExternalRouteService
from router.utils.target import external_key_target

CLIENT_IP = "127.0.0.1"
EMPLOYEE = "E1001"
PROVIDER_URL = "http://ext.example/v1"
INTERNAL_URL = "http://internal.example/v1"
POLICY = 1


class FakeUpstream:
    def __init__(self, status_code=200, content=b"", headers=None, reason="OK", chunks=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {"Content-Type": "application/json"}
        self.reason = reason
        self._chunks = chunks
        self.closed = False

    def iter_content(self, chunk_size=8192):
        for chunk in self._chunks or []:
            yield chunk

    def close(self):
        self.closed = True


def ok_body(model="GLM-5.2"):
    return json.dumps({
        "id": "chatcmpl-1",
        "model": model,
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    }).encode("utf-8")


def patch_upstream(monkeypatch, calls, response):
    """Patch the non-stream upstream client used by both the external and the
    internal path; every send is recorded in *calls*."""
    def fake_request(self, method, url, **kwargs):
        calls.append({"method": method, "url": url, "kwargs": kwargs})
        return response

    monkeypatch.setattr(
        "router.forwarding.transport.cancellable.CancellableUpstreamRequest.request",
        fake_request,
    )
    return calls


def seed_identity(employee_no=EMPLOYEE, vip=False):
    ip = Ips.objects.create(ip=CLIENT_IP, vip=vip)
    UserIP.objects.create(
        ip_id=ip.id,
        employee_no=employee_no,
        user_name="External Tester",
        vip=vip,
    )
    return ip


def seed_key(api_key="sk-emp-1", name="vendor-a", base_url=PROVIDER_URL, policy=POLICY, **extra):
    """One provider API key: an ``external_routes`` row (issue #373)."""
    return ExternalRoute.objects.create(
        name=name,
        base_url=base_url,
        api_key=api_key,
        model_mapping_policy=policy,
        **extra,
    )


def seed_policy(internal="glm-5.2", external="GLM-5.2", mode=ExternalModelMapping.MODE_PRIMARY, policy=POLICY):
    """The model's external policy: an ``external_model_mappings`` row."""
    return ExternalModelMapping.objects.create(
        policy_id=policy,
        internal_model_name=internal,
        external_model_name=external,
        mode=mode,
    )


def seed_internal_model(name="glm-5.2", online=True, base_url=INTERNAL_URL, **extra):
    # max_tokens above the parser-injected default so the internal path's
    # max-token admission never interferes with routing assertions.
    extra.setdefault("max_tokens", 65536)
    model = Model.objects.create(model_name=name, **extra)
    Server.objects.create(model_id=model.id, base_url=base_url, is_online=online)
    return model


def post_chat(payload, **extra_meta):
    return Client().post(
        "/v1/chat/completions",
        data=json.dumps(payload),
        content_type="application/json",
        **extra_meta,
    )


def key_target(key):
    return external_key_target(key)


@pytest.mark.django_db
class TestExternalRouteServiceResolve:
    def test_matrix(self):
        seed_key()
        seed_policy()
        service = ExternalRouteService()

        # primary policy -> resolved to (key, policy)
        resolved = service.resolve("glm-5.2")
        assert resolved is not None
        key, policy = resolved
        assert key.base_url == PROVIDER_URL and key.api_key == "sk-emp-1"
        assert policy.external_model_name == "GLM-5.2"

        # no policy for the name (internal-only model)
        assert service.resolve("Qwen3.6-35B") is None
        # exact, case-sensitive match only
        assert service.resolve("GLM-5.2") is None
        # no model name (e.g. auto entrance never reaches resolve directly)
        assert service.resolve(None) is None
        # other modes stay internal
        seed_policy(internal="backup-model", mode=ExternalModelMapping.MODE_BACKUP)
        seed_policy(internal="never-model", mode=ExternalModelMapping.MODE_NEVER)
        assert service.resolve("backup-model") is None
        assert service.resolve("never-model") is None
        # soft-deleted policy
        gone = seed_policy(internal="gone-model")
        ExternalModelMapping.objects.filter(id=gone.id).update(deleted_at=timezone.now())
        assert service.resolve("gone-model") is None

    def test_primary_policy_without_keys_stays_internal(self):
        seed_policy()
        assert ExternalRouteService().resolve("glm-5.2") is None

    def test_inactive_and_blocked_keys_are_skipped(self):
        seed_policy()
        seed_key(api_key="sk-inactive", is_active=False)
        seed_key(api_key="sk-blocked", blocked_until=timezone.now() + timezone.timedelta(minutes=5))
        usable = seed_key(api_key="sk-usable")

        key, _policy = ExternalRouteService().resolve("glm-5.2")
        assert key.id == usable.id

        # A block that has expired no longer hides the key.
        ExternalRoute.objects.filter(api_key="sk-blocked").update(
            blocked_until=timezone.now() - timezone.timedelta(seconds=1)
        )
        chosen = {ExternalRouteService().resolve("glm-5.2")[0].api_key for _ in range(50)}
        assert chosen == {"sk-blocked", "sk-usable"}

        # Nothing usable: all inactive or blocked.
        ExternalRoute.objects.update(is_active=False)
        assert ExternalRouteService().resolve("glm-5.2") is None

    def test_soft_deleted_key_is_not_a_key(self):
        seed_policy()
        seed_key(api_key="sk-gone", deleted_at=timezone.now())
        assert ExternalRouteService().resolve("glm-5.2") is None

    def test_open_circuit_blocks_until_cooldown_expires(self):
        seed_policy()
        key = seed_key()
        seed_key(api_key="sk-emp-2")
        now = timezone.now()
        # The breaker columns are the provider's: setting them group-wide is
        # what the repository's own writes do.
        ExternalRoute.objects.filter(base_url=PROVIDER_URL).update(
            circuit_state="open", last_state_change_at=now, cooldown_seconds=30
        )

        assert ExternalRouteRepository.is_routable(ExternalRoute.objects.get(id=key.id)) is False
        assert ExternalRouteService().resolve("glm-5.2") is None

        # Cooldown expired -> half-open probe is allowed and persists for the
        # whole provider group.
        ExternalRoute.objects.filter(base_url=PROVIDER_URL).update(
            last_state_change_at=now - timezone.timedelta(seconds=31)
        )
        assert ExternalRouteRepository.is_routable(ExternalRoute.objects.get(id=key.id)) is True
        assert set(ExternalRoute.objects.values_list("circuit_state", flat=True)) == {"half_open"}
        assert ExternalRouteService().resolve("glm-5.2") is not None


@pytest.mark.django_db
class TestKeyPool:
    def test_least_loaded_key_is_chosen(self):
        seed_policy()
        seed_key(api_key="sk-busy", workload=5)
        seed_key(api_key="sk-quiet", workload=1)
        seed_key(api_key="sk-mid", workload=3)
        key, _policy = ExternalRouteService().resolve("glm-5.2")
        assert key.api_key == "sk-quiet"

    def test_least_loaded_ties_pick_a_random_winner(self):
        seed_policy()
        first = seed_key(api_key="sk-1")
        second = seed_key(api_key="sk-2")
        seed_key(api_key="sk-busy", workload=2)
        chosen = {ExternalRouteService().resolve("glm-5.2")[0].id for _ in range(100)}
        assert chosen == {first.id, second.id}

    def test_workload_counters(self):
        key = seed_key()
        ExternalRouteRepository.increment_workload(key)
        ExternalRouteRepository.increment_workload(key)
        assert ExternalRoute.objects.get(id=key.id).workload == 2
        ExternalRouteRepository.decrement_workload(key)
        ExternalRouteRepository.decrement_workload(key)
        ExternalRouteRepository.decrement_workload(key)  # never below zero
        assert ExternalRoute.objects.get(id=key.id).workload == 0

    def test_decrement_by_targets_names_only_key_targets(self):
        key = seed_key()
        seed_key(api_key="sk-emp-2", workload=1)
        ExternalRoute.objects.filter(id=key.id).update(workload=3)
        ExternalRouteRepository.decrement_workload_by_targets({
            key_target(key): 2,
            PROVIDER_URL: 5,          # legacy bare base_url (issue #287 rows)
            "http://other.example/v1": 1,
            "": 1,
        })
        assert ExternalRoute.objects.get(id=key.id).workload == 1
        assert ExternalRoute.objects.get(api_key="sk-emp-2").workload == 1

    def test_block_key_hides_it_until_the_timestamp(self):
        seed_policy()
        key = seed_key()
        until = timezone.now() + timezone.timedelta(minutes=10)
        ExternalRouteRepository.block_key(key, until)
        assert ExternalRouteRepository.list_usable_keys(POLICY) == []
        assert ExternalRouteRepository.list_usable_keys(POLICY, now=until + timezone.timedelta(seconds=1)) == [key]

    def test_key_workload_reserved_and_released_around_the_request(self, monkeypatch):
        seed_policy()
        key = seed_key()
        seed_internal_model("glm-5.2")
        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=ok_body()))

        response = post_chat({"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]})

        assert response.status_code == 200
        assert len(calls) == 1
        record = RequestRecord.objects.last()
        # The row names the key that served it, so stale cleanup can release it.
        assert record.target_pod_ip == f"{PROVIDER_URL}#k{key.id}"
        # Reserved at dispatch, released at completion.
        assert ExternalRoute.objects.get(id=key.id).workload == 0
        # The internal server's counter is never touched by an external request.
        assert Server.objects.get(base_url=INTERNAL_URL).workload == 0

    def test_stale_cleanup_releases_key_workload(self):
        key = seed_key()
        ExternalRoute.objects.filter(id=key.id).update(workload=1)
        stale = RequestRecord.objects.create(
            user_ip_id=0,
            send_time=timezone.now() - timezone.timedelta(hours=3),
            model_id=0,
            task_status="processing",
            is_stream=True,
            user_agent="tester",
            router_result="external:vendor-a:glm-5.2",
            target_pod_ip=key_target(key),
        )

        assert RequestRepository.cleanup_stale(threshold_minutes=60) == 1

        assert ExternalRoute.objects.get(id=key.id).workload == 0
        assert RequestRecord.objects.get(id=stale.id).task_status == "incomplete"

    def test_stale_cleanup_ignores_legacy_external_rows(self):
        key = seed_key()
        ExternalRoute.objects.filter(id=key.id).update(workload=1)
        RequestRecord.objects.create(
            user_ip_id=0,
            send_time=timezone.now() - timezone.timedelta(hours=3),
            model_id=0,
            task_status="processing",
            is_stream=True,
            user_agent="tester",
            router_result="external:vendor-a:glm-5.2",
            target_pod_ip=PROVIDER_URL,     # issue #287 rows carry the bare base_url
        )

        assert RequestRepository.cleanup_stale(threshold_minutes=60) == 1
        assert ExternalRoute.objects.get(id=key.id).workload == 1


@pytest.mark.django_db
class TestSchema:
    # A constraint violation inside the test transaction would poison it for
    # the rest of the test; each violation runs under a savepoint.
    def _violates(self, **kwargs):
        with pytest.raises(IntegrityError), transaction.atomic():
            seed_key(**kwargs)

    def test_one_key_row_per_base_url_and_api_key(self):
        seed_key(api_key="sk-dup")
        self._violates(api_key="sk-dup")
        # A soft-deleted row frees the pair.
        ExternalRoute.objects.update(deleted_at=timezone.now())
        assert seed_key(api_key="sk-dup") is not None

    def test_same_key_string_on_another_provider_is_a_distinct_key(self):
        seed_key(api_key="sk-shared", base_url="http://a.example/v1")
        assert seed_key(api_key="sk-shared", base_url="http://b.example/v1") is not None

    def test_api_key_must_not_be_empty(self):
        self._violates(api_key="")

    def test_one_policy_per_model_name(self):
        seed_policy(internal="glm-5.2", policy=1)
        with pytest.raises(IntegrityError), transaction.atomic():
            seed_policy(internal="glm-5.2", policy=2)
        ExternalModelMapping.objects.update(deleted_at=timezone.now())
        assert seed_policy(internal="glm-5.2", policy=2) is not None

    def test_mode_is_one_of_the_three_values(self):
        seed_policy(internal="glm-5.2", mode=ExternalModelMapping.MODE_BACKUP)
        seed_policy(internal="other", mode=ExternalModelMapping.MODE_NEVER)
        with pytest.raises(IntegrityError), transaction.atomic():
            seed_policy(internal="broken", mode="sometimes")


@pytest.mark.django_db
class TestHookOneConcreteNames:
    def test_primary_model_forwards_externally(self, monkeypatch):
        ip = seed_identity()
        seed_policy()
        key = seed_key()
        seed_internal_model("glm-5.2")

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=ok_body()))

        response = Client().post(
            "/v1/chat/completions",
            data=json.dumps({"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]}),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer client-own-key",
            HTTP_X_API_KEY="client-x-key",
        )

        assert response.status_code == 200
        assert len(calls) == 1
        call = calls[0]
        # URL: provider base_url + the incoming path
        assert call["url"] == f"{PROVIDER_URL}/chat/completions"
        # Body rewritten to the provider's model name
        assert json.loads(call["kwargs"]["data"])["model"] == "GLM-5.2"
        # The provider key is injected, client credentials stripped
        headers = {k.lower(): v for k, v in call["kwargs"]["headers"].items()}
        assert headers["authorization"] == "Bearer sk-emp-1"
        assert "x-api-key" not in headers and "api-key" not in headers
        # Internal server untouched
        assert Server.objects.get(base_url=INTERNAL_URL).workload == 0

        record = RequestRecord.objects.last()
        assert record.task_status == "success"
        assert record.router_result == "external:vendor-a:glm-5.2"
        assert record.target_pod_ip == key_target(key)
        assert record.attempt_count == 1
        assert record.model_id == Model.objects.get(model_name="glm-5.2").id
        assert record.user_ip_id == UserIP.objects.get(ip_id=ip.id).id
        assert record.input_token_cnt == 11
        assert record.output_token_cnt == 7
        assert record.model_choosing_latency is not None

    def test_any_caller_is_forwarded_without_an_identity(self, monkeypatch):
        # The divert is a property of the model, not of the caller: an IP
        # CMDB never heard of (admitted here by the permissive test default)
        # is served exactly like a registered employee.
        seed_policy()
        seed_key()
        seed_internal_model("glm-5.2")
        assert not UserIP.objects.exists()

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=ok_body()))
        response = post_chat({"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]})

        assert response.status_code == 200
        assert calls[0]["url"] == f"{PROVIDER_URL}/chat/completions"

    def test_provider_only_model_forwarded_externally(self, monkeypatch):
        seed_policy(internal="deepseek-v4-pro", external="deepseek-v4-pro")
        seed_key()

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=ok_body(model="deepseek-v4-pro")))

        response = post_chat({"model": "deepseek-v4-pro", "messages": [{"role": "user", "content": "hi"}]})
        assert response.status_code == 200
        assert calls[0]["url"] == f"{PROVIDER_URL}/chat/completions"
        record = RequestRecord.objects.last()
        assert record.router_result == "external:vendor-a:deepseek-v4-pro"
        # No internal models row exists for a provider-only name.
        assert record.model_id == 0
        assert not Model.objects.filter(model_name="deepseek-v4-pro").exists()

    def test_provider_only_name_without_policy_rejected(self, monkeypatch):
        ip = seed_identity()
        seed_key()

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream())

        response = post_chat({"model": "deepseek-v4-pro"})
        assert response.status_code == 400
        assert "not supported" in response.json()["error"]["message"]
        assert calls == []
        assert RequestRecord.objects.last().task_status == "failed"
        assert RequestRecord.objects.last().ip_id == ip.id

    @pytest.mark.parametrize("mode", [ExternalModelMapping.MODE_BACKUP, ExternalModelMapping.MODE_NEVER])
    def test_other_modes_serve_internally(self, monkeypatch, mode):
        seed_policy(mode=mode)
        seed_key()
        seed_internal_model("glm-5.2")

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=ok_body(model="glm-5.2")))

        response = post_chat({"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]})
        assert response.status_code == 200
        assert calls[0]["url"] == f"{INTERNAL_URL}/chat/completions"
        assert json.loads(calls[0]["kwargs"]["data"])["model"] == "glm-5.2"
        record = RequestRecord.objects.last()
        assert record.router_result is None
        assert record.target_pod_ip == INTERNAL_URL

    def test_primary_policy_wins_over_auto(self, monkeypatch):
        seed_policy()
        seed_key()
        # auto=True would normally enter the auto pipeline; the primary policy wins.
        seed_internal_model("glm-5.2", auto=True, complexity_min=1, complexity_max=10)

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=ok_body()))

        response = post_chat({"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]})
        assert response.status_code == 200
        assert calls[0]["url"] == f"{PROVIDER_URL}/chat/completions"
        assert RequestRecord.objects.last().router_result == "external:vendor-a:glm-5.2"


@pytest.mark.django_db
class TestHookTwoAutoResolution:
    def _seed_session_sticky(self, session="session-1"):
        ip = seed_identity()
        seed_policy()
        seed_key()
        glm = seed_internal_model("glm-5.2", complexity_min=1, complexity_max=10)
        # A recent committed auto choice anchors the session to glm-5.2, so
        # the auto pipeline resolves deterministically without an LLM call.
        RequestRecord.objects.create(
            user_ip_id=0,
            ip_id=ip.id,
            send_time=timezone.now(),
            model_id=glm.id,
            task_status="success",
            is_stream=False,
            user_agent="tester",
            session=session,
            router_result="auto:complexity:7",
        )
        return glm

    def test_auto_entrance_resolves_then_diverts(self, monkeypatch):
        glm = self._seed_session_sticky()
        key = ExternalRoute.objects.get()

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=ok_body()))

        response = Client().post(
            "/v1/chat/completions",
            data=json.dumps({"model": "auto", "messages": [{"role": "user", "content": "hi"}]}),
            content_type="application/json",
            HTTP_X_SESSION_ID="session-1",
        )

        assert response.status_code == 200
        assert calls[0]["url"] == f"{PROVIDER_URL}/chat/completions"
        assert json.loads(calls[0]["kwargs"]["data"])["model"] == "GLM-5.2"
        record = RequestRecord.objects.last()
        assert record.router_result == "external:vendor-a:glm-5.2"
        assert record.model_id == glm.id
        assert record.target_pod_ip == key_target(key)

    def test_auto_entrance_resolves_to_a_non_primary_model_internally(self, monkeypatch):
        ip = seed_identity()
        seed_policy()
        seed_key()
        qwen = seed_internal_model("Qwen3.6-35B", complexity_min=1, complexity_max=10)

        RequestRecord.objects.create(
            user_ip_id=0,
            ip_id=ip.id,
            send_time=timezone.now(),
            model_id=qwen.id,
            task_status="success",
            is_stream=False,
            user_agent="tester",
            session="session-2",
            router_result="auto:complexity:3",
        )

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=ok_body(model="Qwen3.6-35B")))

        response = Client().post(
            "/v1/chat/completions",
            data=json.dumps({"model": "auto", "messages": [{"role": "user", "content": "hi"}]}),
            content_type="application/json",
            HTTP_X_SESSION_ID="session-2",
        )
        assert response.status_code == 200
        assert calls[0]["url"] == f"{INTERNAL_URL}/chat/completions"
        record = RequestRecord.objects.last()
        assert record.router_result == "auto:session-sticky"
        assert record.model_id == qwen.id


@pytest.mark.django_db
class TestVipGating:
    def test_vip_port_never_goes_external(self, monkeypatch):
        seed_identity(vip=True)
        seed_policy()
        seed_key()
        seed_internal_model("glm-5.2")

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=ok_body(model="glm-5.2")))

        response = post_chat(
            {"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]},
            SERVER_PORT="8008",
        )
        assert response.status_code == 200
        assert calls[0]["url"] == f"{INTERNAL_URL}/chat/completions"
        record = RequestRecord.objects.last()
        assert record.router_result is None

    def test_vip_identity_on_normal_port_goes_external(self, monkeypatch):
        seed_identity(vip=True)
        seed_policy()
        seed_key()
        seed_internal_model("glm-5.2")

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=ok_body()))

        response = post_chat({"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]})
        assert response.status_code == 200
        assert calls[0]["url"] == f"{PROVIDER_URL}/chat/completions"
        assert RequestRecord.objects.last().router_result == "external:vendor-a:glm-5.2"


@pytest.mark.django_db
class TestCircuitBreaker:
    def test_open_circuit_falls_back_to_internal(self, monkeypatch):
        seed_policy()
        seed_key()
        seed_internal_model("glm-5.2")
        ExternalRoute.objects.update(circuit_state="open", last_state_change_at=timezone.now())

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=ok_body(model="glm-5.2")))

        response = post_chat({"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]})
        assert response.status_code == 200
        assert calls[0]["url"] == f"{INTERNAL_URL}/chat/completions"

    def test_open_circuit_provider_only_name_returns_400(self, monkeypatch):
        seed_policy(internal="deepseek-v4-pro", external="deepseek-v4-pro")
        seed_key()
        ExternalRoute.objects.update(circuit_state="open", last_state_change_at=timezone.now())

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream())

        response = post_chat({"model": "deepseek-v4-pro"})
        assert response.status_code == 400
        assert calls == []

    def test_500_trips_breaker_for_whole_provider_group(self, monkeypatch):
        seed_policy()
        seed_key(api_key="sk-emp-1")
        # Two keys share the provider; the group must trip together.
        seed_key(api_key="sk-emp-2")
        seed_internal_model("glm-5.2")
        # One failure away from the threshold (3).
        ExternalRoute.objects.update(consecutive_failures=2)

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(status_code=500, content=b'{"error": {"message": "upstream exploded"}}', reason="Internal Server Error"))

        response = post_chat({"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]})
        assert response.status_code == 500
        assert response.json()["error"]["message"] == "upstream exploded"

        routes = {r.api_key: r for r in ExternalRoute.objects.all()}
        assert all(r.circuit_state == "open" for r in routes.values())
        assert all(r.consecutive_failures == 3 for r in routes.values())
        # The failed request's key reservation is released too.
        assert all(r.workload == 0 for r in routes.values())
        record = RequestRecord.objects.last()
        assert record.task_status == "failed"
        assert record.fail_reason == "upstream exploded"

    def test_401_passthrough_does_not_trip_breaker(self, monkeypatch):
        seed_policy()
        seed_key()
        seed_internal_model("glm-5.2")

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(status_code=401, content=b'{"error": {"message": "bad key"}}', reason="Unauthorized"))

        response = post_chat({"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]})
        assert response.status_code == 401
        key = ExternalRoute.objects.get()
        assert key.circuit_state == "closed"
        assert key.consecutive_failures == 0

    def test_success_closes_half_open_circuit(self, monkeypatch):
        seed_policy()
        seed_key()
        seed_internal_model("glm-5.2")
        ExternalRoute.objects.update(circuit_state="half_open", consecutive_failures=3, cooldown_seconds=30)

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=ok_body()))

        response = post_chat({"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]})
        assert response.status_code == 200
        key = ExternalRoute.objects.get()
        assert key.circuit_state == "closed"
        assert key.consecutive_failures == 0

    def test_connection_error_returns_502_and_counts_failure(self, monkeypatch):
        seed_policy()
        seed_key()
        seed_internal_model("glm-5.2")

        calls = []

        def fake_request(self, method, url, **kwargs):
            calls.append({"method": method, "url": url, "kwargs": kwargs})
            raise requests.exceptions.ConnectionError("connection refused")

        monkeypatch.setattr(
            "router.forwarding.transport.cancellable.CancellableUpstreamRequest.request",
            fake_request,
        )

        response = post_chat({"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]})
        assert response.status_code == 502
        key = ExternalRoute.objects.get()
        assert key.consecutive_failures == 1
        assert key.workload == 0
        record = RequestRecord.objects.last()
        assert record.task_status == "failed"
        assert "external provider unreachable" in record.fail_reason


@pytest.mark.django_db
class TestStreaming:
    def test_stream_forwarded_without_models_row_pollution(self, monkeypatch):
        seed_policy()
        key = seed_key()
        seed_internal_model("glm-5.2")

        sse_chunks = [
            b'data: {"id":"c1","choices":[{"delta":{"content":"he"}}]}\n\n',
            b'data: {"id":"c1","choices":[{"delta":{"content":"llo"}}]}\n\n',
            b'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2}}\n\n',
            b"data: [DONE]\n\n",
        ]
        calls = []

        def fake_stream_request(self, method, url, **kwargs):
            calls.append({"method": method, "url": url, "kwargs": kwargs})
            return FakeUpstream(chunks=sse_chunks)

        monkeypatch.setattr(CancellableUpstreamRequest, "request", fake_stream_request)

        response = Client().post(
            "/v1/chat/completions",
            data=json.dumps({"model": "glm-5.2", "stream": True, "messages": [{"role": "user", "content": "hi"}]}),
            content_type="application/json",
        )
        assert response.status_code == 200
        assert response["Content-Type"] == "text/event-stream"
        body = b"".join(response.streaming_content)
        assert b"he" in body and b"llo" in body

        assert calls[0]["url"] == f"{PROVIDER_URL}/chat/completions"
        assert json.loads(calls[0]["kwargs"]["data"])["model"] == "GLM-5.2"
        headers = {k.lower(): v for k, v in calls[0]["kwargs"]["headers"].items()}
        assert headers["authorization"] == "Bearer sk-emp-1"

        record = RequestRecord.objects.last()
        assert record.task_status == "success"
        assert record.is_stream is True
        assert record.router_result == "external:vendor-a:glm-5.2"
        assert record.target_pod_ip == key_target(key)
        assert record.input_token_cnt == 5
        assert record.output_token_cnt == 2
        assert record.ttft is not None
        # The stream's end released the key.
        assert ExternalRoute.objects.get(id=key.id).workload == 0
        # The provider's response model name must not create a models row.
        assert not Model.objects.filter(model_name="GLM-5.2").exists()

    def test_stream_ttft_survives_mid_stream_failure(self, monkeypatch):
        seed_policy()
        seed_key()
        seed_internal_model("glm-5.2")

        def gen(chunk_size=8192):
            yield b'data: {"id":"c1","choices":[{"delta":{"content":"he"}}]}\n\n'
            raise requests.exceptions.ReadTimeout("slow")

        upstream = FakeUpstream(chunks=None)
        upstream.iter_content = gen

        monkeypatch.setattr(
            CancellableUpstreamRequest, "request",
            lambda self, method, url, **kwargs: upstream,
        )

        response = Client().post(
            "/v1/chat/completions",
            data=json.dumps({"model": "glm-5.2", "stream": True, "messages": [{"role": "user", "content": "hi"}]}),
            content_type="application/json",
        )
        assert response.status_code == 200
        b"".join(response.streaming_content)

        record = RequestRecord.objects.last()
        assert record.task_status == "failed"
        # A token was delivered before the stream died, so ttft is recorded
        # despite the failure (issue #330).
        assert record.ttft is not None
        assert ExternalRoute.objects.get().workload == 0


@pytest.mark.django_db
class TestAccounting:
    def test_external_inflight_rows_invisible_to_concurrency(self, monkeypatch):
        # Pin the off-peak boost off so the limit stays at 1 regardless of
        # when the suite runs.
        monkeypatch.setattr(
            AdmissionService, "off_peak_boost_active", staticmethod(lambda beijing_time=None: False)
        )
        ip = seed_identity(employee_no="E3003")
        glm = Model.objects.create(model_name="glm-5.2", concurrent_limit=1)
        common = dict(
            user_ip_id=0,
            vip=False,
            ip_id=ip.id,
            send_time=timezone.now(),
            model_id=glm.id,
            task_status="processing",
            is_stream=True,
            user_agent="tester",
            input_token_cnt=0,
            output_token_cnt=0,
            attempt_count=1,
            prefix_cache=0.0,
            final_prefix_cache=0,
            estimate_tokens=0,
        )
        # An in-flight external request must not consume the model bucket...
        RequestRecord.objects.create(router_result="external:vendor-a:glm-5.2", **common)
        assert AdmissionService().check_concurrency(ip, glm).allowed is True
        # ...while a normal internal in-flight row does (negative control).
        RequestRecord.objects.filter(router_result="external:vendor-a:glm-5.2").update(router_result=None)
        assert AdmissionService().check_concurrency(ip, glm).allowed is False

    def test_embeddings_stay_internal(self, monkeypatch):
        seed_policy()
        seed_key()
        seed_internal_model("glm-5.2")

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=b'{"data": []}'))

        response = Client().post(
            "/v1/embeddings",
            data=json.dumps({"model": "glm-5.2", "input": "hi"}),
            content_type="application/json",
        )
        assert response.status_code == 200
        assert calls[0]["url"] == f"{INTERNAL_URL}/embeddings"
        assert json.loads(calls[0]["kwargs"]["data"])["model"] == "glm-5.2"


@pytest.mark.django_db
class TestApikeyIdentity:
    """A Bearer-apikey identity is forwarded like any other caller; the
    record keeps resolving the key's owner for statistics."""

    def test_apikey_identity_diverts_externally(self, monkeypatch):
        Ips.objects.create(ip=CLIENT_IP)
        key_row = UserIP.objects.create(ip_id=0, apikey="sk-user", employee_no=EMPLOYEE)
        seed_policy()
        seed_key()
        seed_internal_model("glm-5.2")

        calls = []
        patch_upstream(monkeypatch, calls, FakeUpstream(content=ok_body()))

        response = Client().post(
            "/v1/chat/completions",
            data=json.dumps({"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]}),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer sk-user",
        )

        assert response.status_code == 200
        assert calls[0]["url"] == f"{PROVIDER_URL}/chat/completions"
        headers = {k.lower(): v for k, v in calls[0]["kwargs"]["headers"].items()}
        # The provider key (not the client's router apikey) goes upstream.
        assert headers["authorization"] == "Bearer sk-emp-1"
        record = RequestRecord.objects.last()
        assert record.router_result == "external:vendor-a:glm-5.2"
        assert record.user_ip_id == key_row.id


@pytest.mark.django_db
class TestModelsCapability:
    def test_primary_policies_listed_for_every_caller(self):
        seed_identity()
        seed_policy()  # glm-5.2 -> GLM-5.2 (shadows the internal entry)
        seed_policy(internal="deepseek-v4-pro", external="deepseek-v4-pro")
        seed_key()
        seed_internal_model("glm-5.2")
        seed_internal_model("Qwen3.6-35B", base_url="http://internal-qwen.example/v1")

        payload = Client().get("/v1/models").json()
        ids = {entry["id"]: entry for entry in payload["data"]}

        assert payload["employee_no"] == EMPLOYEE
        # Primary name present exactly once, owned by the provider.
        assert len([e for e in payload["data"] if e["id"] == "glm-5.2"]) == 1
        assert ids["glm-5.2"]["owned_by"] == "external:vendor-a"
        assert ids["glm-5.2"]["concurrent_limit"] is None
        # Provider-only name listed.
        assert ids["deepseek-v4-pro"]["owned_by"] == "external:vendor-a"
        # Unmapped internal model and auto stay.
        assert ids["Qwen3.6-35B"]["owned_by"] == "gateway"
        assert "auto" in ids

    def test_catalog_does_not_depend_on_the_caller(self):
        seed_identity()
        seed_policy()
        seed_key()
        seed_internal_model("glm-5.2")

        with_employee = Client().get("/v1/models").json()
        Ips.objects.all().delete()
        UserIP.objects.all().delete()
        anonymous = Client().get("/v1/models").json()

        assert with_employee["data"] == anonymous["data"]
        assert "employee_no" not in anonymous

    def test_other_modes_keep_the_gateway_entry(self):
        seed_policy(mode=ExternalModelMapping.MODE_BACKUP)
        seed_policy(internal="never-model", mode=ExternalModelMapping.MODE_NEVER)
        seed_policy(internal="keyless-model", policy=2)   # primary, but no key row
        seed_key()
        seed_internal_model("glm-5.2")

        payload = Client().get("/v1/models").json()
        ids = {entry["id"]: entry for entry in payload["data"]}

        assert ids["glm-5.2"]["owned_by"] == "gateway"
        assert "never-model" not in ids and "keyless-model" not in ids

    def test_vip_port_catalog_stays_internal(self):
        seed_identity(vip=True)   # the VIP port admits VIP clients only
        seed_policy()
        seed_policy(internal="deepseek-v4-pro", external="deepseek-v4-pro")
        seed_key()
        seed_internal_model("glm-5.2")

        payload = Client().get("/v1/models", SERVER_PORT="8008").json()
        ids = {entry["id"]: entry for entry in payload["data"]}
        assert ids["glm-5.2"]["owned_by"] == "gateway"
        assert "deepseek-v4-pro" not in ids


@pytest.mark.django_db
class TestExternalCircuitBreakerEscalation:
    """Provider cooldown escalates per recovery cycle, not per failed request (issue #300).

    Mirrors the Server breaker: casualties of requests sent before the
    provider outage was detected must not ramp the cooldown or re-stamp
    last_state_change_at.
    """

    def _record_failure(self, route):
        ExternalRouteRepository.record_failure(
            route,
            failure_threshold=3,
            base_cooldown_seconds=30,
            max_cooldown_seconds=3000,
        )

    def _trip(self):
        """Open the provider's circuit from closed with three failures."""
        key = seed_key(api_key="sk-emp-1")
        seed_key(api_key="sk-emp-2")
        for _ in range(3):
            self._record_failure(key)
        return key

    def test_pending_failures_do_not_escalate_cooldown(self):
        key = self._trip()
        key.refresh_from_db()
        assert key.circuit_state == "open"
        assert key.cooldown_seconds == 30
        opened_at = key.last_state_change_at

        # Stale copy: dispatched while the provider was still healthy.
        victim = ExternalRoute.objects.get(id=key.id)
        victim.circuit_state = "closed"
        for _ in range(50):
            self._record_failure(victim)

        key.refresh_from_db()
        assert key.circuit_state == "open"
        assert key.consecutive_failures == 53
        assert key.cooldown_seconds == 30  # not ramped to max
        assert key.last_state_change_at == opened_at  # open window not extended
        # The whole provider group behaves identically.
        other = ExternalRoute.objects.get(api_key="sk-emp-2")
        assert other.circuit_state == "open"
        assert other.cooldown_seconds == 30

    def test_cooldown_escalates_only_through_failed_probe_cycles(self):
        """Escalation sequence is base on open, doubled per failed probe: 30 -> 60 -> 120."""
        key = self._trip()
        key.refresh_from_db()
        assert key.cooldown_seconds == 30

        for expected in (60, 120):
            ExternalRouteRepository.transition_to_half_open(key)
            self._record_failure(key)
            key.refresh_from_db()
            assert key.circuit_state == "open"
            assert key.cooldown_seconds == expected

    def test_second_concurrent_probe_failure_does_not_double_again(self):
        """Two half_open snapshots racing to fail only double the cooldown once."""
        key = self._trip()
        ExternalRouteRepository.transition_to_half_open(key)
        probe_a = ExternalRoute.objects.get(id=key.id)
        probe_b = ExternalRoute.objects.get(id=key.id)

        self._record_failure(probe_a)
        self._record_failure(probe_b)

        key.refresh_from_db()
        assert key.circuit_state == "open"
        assert key.cooldown_seconds == 60  # doubled once, not twice
