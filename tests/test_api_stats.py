from datetime import datetime
from zoneinfo import ZoneInfo

from django.test import Client
from django.utils import timezone

from router.models import Ips, Model, RequestRecord, Server, UserIP


def _dt(value):
    return timezone.make_aware(datetime.strptime(value, "%Y-%m-%d %H:%M:%S"), ZoneInfo("Asia/Shanghai"))


def _serialize_record(record):
    item = {}
    for field in RequestRecord._meta.concrete_fields:
        value = getattr(record, field.attname)
        if hasattr(value, "astimezone"):
            value = value.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
        item[field.name] = value
    return item


def _request(
    model,
    send_time,
    task_status="success",
    latency=100,
    ip_id=1,
    router_result=None,
    user_agent=None,
    user_ip_id=1,
    input_token_cnt=0,
    output_token_cnt=0,
    final_prefix_cache=0,
    status=None,
    fail_reason=None,
    zone="YELLOW",
):
    return RequestRecord.objects.create(
        user_ip_id=user_ip_id,
        ip_id=ip_id,
        send_time=_dt(send_time),
        end_time=_dt(send_time),
        latency=latency,
        model_id=model.id,
        task_status=task_status,
        status=status,
        fail_reason=fail_reason,
        router_result=router_result,
        user_agent=user_agent,
        input_token_cnt=input_token_cnt,
        output_token_cnt=output_token_cnt,
        final_prefix_cache=final_prefix_cache,
        zone=zone,
    )


def test_request_stats_counts_distinct_ips():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    _request(model, "2026-01-01 00:10:00", ip_id=1)
    _request(model, "2026-01-01 00:20:00", ip_id=1)
    _request(model, "2026-01-01 00:30:00", ip_id=2)
    _request(model, "2026-01-01 00:40:00", ip_id=0)

    response = client.get("/api/request_stats", {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"})

    assert response.status_code == 200
    assert response.json()["total_count"] == 2


def test_total_request_count_counts_success_only():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    _request(model, "2026-01-01 00:10:00", task_status="success")
    _request(model, "2026-01-01 00:20:00", task_status="failed")

    response = client.get("/api/total_request_count", {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"})

    assert response.status_code == 200
    assert response.json()["total_count"] == 1


def test_model_request_stats_filters_model():
    client = Client()
    model_a = Model.objects.create(model_name="model-a", concurrent_limit=3)
    model_b = Model.objects.create(model_name="model-b", concurrent_limit=3)
    _request(model_a, "2026-01-01 00:10:00")
    _request(model_b, "2026-01-01 00:20:00")

    response = client.get(
        "/api/model_request_stats",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00", "model_name": "model-a"},
    )

    assert response.status_code == 200
    assert response.json()["model_id"] == model_a.id
    assert response.json()["total_count"] == 1


def test_all_model_request_stats_includes_zero_count_models():
    client = Client()
    model_a = Model.objects.create(model_name="model-a", concurrent_limit=3)
    Model.objects.create(model_name="model-b", concurrent_limit=5)
    _request(model_a, "2026-01-01 00:10:00")

    response = client.get(
        "/api/all_model_request_stats",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"},
    )

    assert response.status_code == 200
    assert response.json()["data"] == [
        {"model_name": "model-a", "total_count": 1},
        {"model_name": "model-b", "total_count": 0},
    ]


def test_models_and_model_info():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=7)

    models_response = client.get("/api/models")
    info_response = client.get("/api/model_info", {"model_name": "model-a"})

    assert models_response.status_code == 200
    assert models_response.json()["data"] == [{"id": model.id, "model_name": "model-a", "concurrent_limit": 7}]
    assert info_response.status_code == 200
    assert info_response.json()["data"] == {"model_name": "model-a", "concurrent_limit": 7}


def test_request_time_stats_uses_beijing_bucket_and_excludes_failed_and_null_latency():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    _request(model, "2026-01-01 00:30:00", task_status="success", latency=100)
    _request(model, "2026-01-01 00:40:00", task_status="success", latency=200)
    _request(model, "2026-01-01 00:50:00", task_status="failed", latency=900)
    _request(model, "2026-01-01 00:55:00", task_status="success", latency=None)

    response = client.get(
        "/api/request_time_stats",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"},
    )

    assert response.status_code == 200
    assert response.json()["stats"] == [
        {"time": "2026-01-01 00:00:00", "avg_duration_ms": 150.0},
        {"time": "2026-01-01 01:00:00", "avg_duration_ms": None},
    ]


def test_period_counts_fill_missing_buckets_and_count_distinct_ips():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    _request(model, "2026-01-01 00:10:00", ip_id=1)
    _request(model, "2026-01-01 00:20:00", ip_id=1)
    _request(model, "2026-01-01 00:30:00", ip_id=0)
    _request(model, "2026-01-01 02:10:00", ip_id=2)

    count_response = client.get(
        "/api/model_request_count_by_period",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 02:30:00", "model_name": "model-a"},
    )
    ip_response = client.get(
        "/api/model_ip_count_by_period",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 02:30:00", "model_name": "model-a"},
    )

    assert count_response.status_code == 200
    assert count_response.json()["stats"] == [
        {"time": "2026-01-01 00:00:00", "count": 2},
        {"time": "2026-01-01 01:00:00", "count": 0},
        {"time": "2026-01-01 02:00:00", "count": 1},
    ]
    assert ip_response.status_code == 200
    assert ip_response.json()["stats"] == [
        {"time": "2026-01-01 00:00:00", "count": 1},
        {"time": "2026-01-01 01:00:00", "count": 0},
        {"time": "2026-01-01 02:00:00", "count": 1},
    ]


def test_boxplot_filters_over_limit_truncates_top_one_percent_and_interpolates():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    for latency in [100, 200, 300, 400, 500, 900001]:
        _request(model, "2026-01-01 00:10:00", latency=latency)

    response = client.get(
        "/api/model_latency_boxplot",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00", "model_names": "model-a"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["start_time"] == "2026-01-01 00:00:00"
    assert body["end_time"] == "2026-01-01 01:00:00"
    assert body["time_labels"] == ["00:00"]
    assert body["model_data"]["model-a"] == {
        "time_labels": ["00:00"],
        "boxplot_data": [[100.0, 175.0, 250.0, 325.0, 400.0]],
        "over_threshold_count": [1],
        "over_threshold_ratio": [0.1667],
    }


def test_latency_stats_returns_percentile_map_without_bucketing_or_trim():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    for latency in [100, 200, 300, 400]:
        _request(model, "2026-01-01 00:10:00", latency=latency)

    response = client.get(
        "/api/model_latency_stats",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00", "model_names": "model-a"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["start_time"] == "2026-01-01 00:00:00"
    assert body["end_time"] == "2026-01-01 01:00:00"
    assert body["latency_data"]["model-a"] == {
        "100%": 400.0,
        "99%": 397.0,
        "95%": 385.0,
        "90%": 370.0,
        "75%": 325.0,
        "50%": 250.0,
        "25%": 175.0,
        "0%": 100.0,
    }


def test_latency_stats_keep_over_890s_and_split_by_provider():
    # Provider-served rows are latency data too (issue #373): a primary model
    # has no other rows. ``provider=internal`` is the servers-only view the
    # latency charts had under issue #308.
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    _request(model, "2026-01-01 00:10:00", latency=100)
    _request(model, "2026-01-01 00:20:00", latency=900001)
    _request(model, "2026-01-01 00:30:00", latency=5000, router_result="external:prov-a:model-a")
    params = {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00", "model_names": "model-a"}

    everything = client.get("/api/model_latency_stats", params).json()["latency_data"]["model-a"]
    assert everything["100%"] == 900001.0
    assert everything["50%"] == 5000.0
    assert everything["0%"] == 100.0

    internal = client.get("/api/model_latency_stats", {**params, "provider": "internal"}).json()["latency_data"]["model-a"]
    assert internal["100%"] == 900001.0
    assert internal["0%"] == 100.0

    provider = client.get("/api/model_latency_stats", {**params, "provider": "prov-a"}).json()["latency_data"]["model-a"]
    assert provider["100%"] == 5000.0 and provider["0%"] == 5000.0


def test_primary_external_model_without_servers_stays_visible_to_stats():
    # Issue #373 field report: a model switched to ``primary`` whose servers
    # were removed vanished from the dashboard (its model list came from the
    # servers table) and had empty latency / period stats (external rows were
    # excluded unconditionally).
    from router.models import ExternalModelMapping, ExternalRoute

    client = Client()
    model = Model.objects.create(model_name="glm-x", concurrent_limit=3)
    ExternalRoute.objects.create(name="vendor-a", base_url="http://ext.example/v1", api_key="sk-1", model_mapping_policy=1)
    ExternalModelMapping.objects.create(policy_id=1, internal_model_name="glm-x", external_model_name="GLM-X",
                                        mode=ExternalModelMapping.MODE_PRIMARY)
    for minutes, latency in ((10, 1200), (20, 1800)):
        _request(model, f"2026-01-01 00:{minutes:02d}:00", latency=latency, router_result="external:vendor-a:glm-x")
    assert not Server.objects.filter(model_id=model.id).exists()

    assert "glm-x" in client.get("/api/model_online_list").json()["data"]

    period = {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"}
    time_stats = client.get("/api/model_request_time_stats", {**period, "model_name": "glm-x"}).json()["stats"]
    assert [point["avg_duration_ms"] for point in time_stats if point["avg_duration_ms"] is not None] == [1500.0]
    counts = client.get("/api/model_request_count_by_period", {**period, "model_name": "glm-x"}).json()["stats"]
    assert [point["count"] for point in counts if point["count"]] == [2]
    latency = client.get("/api/model_latency_stats", {**period, "model_names": "glm-x"}).json()["latency_data"]["glm-x"]
    assert latency["100%"] == 1800.0 and latency["0%"] == 1200.0
    # Two samples: the boxplot's top-1 % trim keeps the lower one.
    boxplot = client.get("/api/model_latency_boxplot", {**period, "model_names": "glm-x"}).json()["model_data"]["glm-x"]
    assert boxplot["time_labels"] == ["00:00"] and boxplot["boxplot_data"] == [[1200.0] * 5]

    # The servers-only view stays available through the provider filter.
    internal = client.get("/api/model_request_time_stats", {**period, "model_name": "glm-x", "provider": "internal"})
    assert all(point["avg_duration_ms"] is None for point in internal.json()["stats"])
    provider = client.get("/api/model_request_count_by_period", {**period, "model_name": "glm-x", "provider": "vendor-a"})
    assert [point["count"] for point in provider.json()["stats"] if point["count"]] == [2]


def test_user_agent_stats_groups_success_by_raw_user_agent():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    _request(model, "2026-01-01 00:10:00", user_agent="opencode/1.2.3", ip_id=5)
    _request(model, "2026-01-01 00:20:00", user_agent="opencode/1.2.3", ip_id=5)
    _request(model, "2026-01-01 00:30:00", user_agent="claude-cli/0.5", ip_id=5)
    _request(model, "2026-01-01 00:40:00", user_agent="claude-cli/0.5", ip_id=5, task_status="failed")
    # Internal routing rows (ip_id=0) are excluded.
    _request(model, "2026-01-01 00:50:00", user_agent="llm-choosing", ip_id=0)

    response = client.get(
        "/api/user_agent_stats",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["start_time"] == "2026-01-01 00:00:00"
    assert body["end_time"] == "2026-01-01 01:00:00"
    assert body["employee"] is None
    assert body["stats"] == {"opencode/1.2.3": 2, "claude-cli/0.5": 1}


def test_user_agent_stats_filters_by_employee_footprint():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    UserIP.objects.create(ip_id=5, apikey="", employee_no="E1")
    UserIP.objects.create(ip_id=6, apikey="", employee_no="E2")
    _request(model, "2026-01-01 00:10:00", user_agent="opencode/1.2.3", ip_id=5, user_ip_id=0)
    _request(model, "2026-01-01 00:20:00", user_agent="opencode/1.2.3", ip_id=6, user_ip_id=0)

    response = client.get(
        "/api/user_agent_stats",
        {"employee": "E1", "start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["start_time"] == "2026-01-01 00:00:00"
    assert body["end_time"] == "2026-01-01 01:00:00"
    assert body["employee"] == "E1"
    assert body["stats"] == {"opencode/1.2.3": 1}


def test_user_agent_stats_requires_time_range():
    """No unbounded aggregate: without start/end the group-by would
    sequential-scan the whole requests table (no user_agent index)."""
    client = Client()

    missing_both = client.get("/api/user_agent_stats")
    missing_end = client.get("/api/user_agent_stats", {"start_time": "2026-01-01 00:00:00"})

    assert missing_both.status_code == 400
    assert missing_end.status_code == 400


def test_user_agent_usage_stats_aggregates_tokens_users_and_requests_per_agent():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    cred = UserIP.objects.create(ip_id=0, apikey="key1", employee_no="E1")
    UserIP.objects.create(ip_id=11, apikey="", employee_no="E2")

    # E1 uses agentA twice via apikey.
    _request(
        model, "2026-01-01 00:10:00", user_agent="agentA", user_ip_id=cred.id, ip_id=10,
        input_token_cnt=10, output_token_cnt=5, final_prefix_cache=2,
    )
    _request(
        model, "2026-01-01 00:20:00", user_agent="agentA", user_ip_id=cred.id, ip_id=10,
        input_token_cnt=20, output_token_cnt=7, final_prefix_cache=3,
    )
    # E2 uses agentA once, resolved via its bound IP.
    _request(
        model, "2026-01-01 00:30:00", user_agent="agentA", user_ip_id=0, ip_id=11,
        input_token_cnt=5, output_token_cnt=1, final_prefix_cache=1,
    )
    # E1 uses agentB once.
    _request(
        model, "2026-01-01 00:40:00", user_agent="agentB", user_ip_id=cred.id, ip_id=10,
        input_token_cnt=100, output_token_cnt=50, final_prefix_cache=10,
    )
    # Failed and internal rows are excluded.
    _request(
        model, "2026-01-01 00:50:00", task_status="failed", user_agent="agentC",
        user_ip_id=cred.id, ip_id=10, input_token_cnt=999, output_token_cnt=999,
    )
    _request(
        model, "2026-01-01 00:55:00", user_agent="llm-choosing", user_ip_id=0, ip_id=0,
        input_token_cnt=999, output_token_cnt=999,
    )

    response = client.get(
        "/api/user_agent_usage_stats",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["start_time"] == "2026-01-01 00:00:00"
    assert body["end_time"] == "2026-01-01 01:00:00"
    assert body["stats"] == {
        "agentA": {
            "input_token_cnt": 35,
            "output_token_cnt": 13,
            "final_prefix_cache": 6,
            "user_count": 2,
            "request_count": 3,
        },
        "agentB": {
            "input_token_cnt": 100,
            "output_token_cnt": 50,
            "final_prefix_cache": 10,
            "user_count": 1,
            "request_count": 1,
        },
    }


def test_user_agent_usage_stats_requires_time_range():
    client = Client()

    response = client.get("/api/user_agent_usage_stats")

    assert response.status_code == 400


def test_user_token_stats_groups_tokens_by_employee_with_fuzzy_user_agent_filter():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    cred = UserIP.objects.create(ip_id=0, apikey="key1", employee_no="E1")
    UserIP.objects.create(ip_id=11, apikey="", employee_no="E2")

    _request(
        model, "2026-01-01 00:10:00", user_agent="opencode/1.2.3", user_ip_id=cred.id, ip_id=10,
        input_token_cnt=10, output_token_cnt=5, final_prefix_cache=2,
    )
    _request(
        model, "2026-01-01 00:20:00", user_agent="claude-cli/0.5", user_ip_id=cred.id, ip_id=10,
        input_token_cnt=20, output_token_cnt=7, final_prefix_cache=3,
    )
    _request(
        model, "2026-01-01 00:30:00", user_agent="opencode/1.3.0", user_ip_id=0, ip_id=11,
        input_token_cnt=5, output_token_cnt=1, final_prefix_cache=1,
    )
    _request(
        model, "2026-01-01 00:40:00", task_status="failed", user_agent="opencode/1.2.3",
        user_ip_id=cred.id, ip_id=10, input_token_cnt=999, output_token_cnt=999,
    )
    _request(
        model, "2026-01-01 00:50:00", user_agent="opencode/1.2.3", user_ip_id=0, ip_id=0,
        input_token_cnt=999, output_token_cnt=999,
    )

    params = {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"}
    response = client.get("/api/user_token_stats", params)
    assert response.status_code == 200
    assert response.json()["stats"] == {
        "E1": {"input_token_cnt": 30, "output_token_cnt": 12, "final_prefix_cache": 5},
        "E2": {"input_token_cnt": 5, "output_token_cnt": 1, "final_prefix_cache": 1},
    }

    filtered = client.get("/api/user_token_stats", {**params, "user_agent": "OPENCODE"})
    assert filtered.status_code == 200
    assert filtered.json()["user_agent"] == "OPENCODE"
    assert filtered.json()["stats"] == {
        "E1": {"input_token_cnt": 10, "output_token_cnt": 5, "final_prefix_cache": 2},
        "E2": {"input_token_cnt": 5, "output_token_cnt": 1, "final_prefix_cache": 1},
    }


def test_non_ok_requests_returns_non_200_with_ip_model_and_user_info():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    ip1 = Ips.objects.create(ip="10.0.0.1")
    ip2 = Ips.objects.create(ip="10.0.0.2")
    ip3 = Ips.objects.create(ip="10.0.0.3")
    cred = UserIP.objects.create(ip_id=0, apikey="key1", employee_no="E1", user_name="张三")
    UserIP.objects.create(ip_id=ip2.id, apikey="", employee_no="E2", user_name="李四")

    _request(model, "2026-01-01 00:10:00", status="200 OK", user_ip_id=cred.id, ip_id=ip1.id)
    rec_500 = _request(
        model, "2026-01-01 00:20:00", status="500 Internal Server Error", fail_reason="upstream",
        user_ip_id=cred.id, ip_id=ip1.id,
    )
    # NULL status is included; employee resolved via the IP row.
    rec_null = _request(model, "2026-01-01 00:30:00", status=None, user_ip_id=0, ip_id=ip2.id)
    # Internal routing row is excluded.
    _request(
        model, "2026-01-01 00:40:00", status="500 Internal Server Error",
        user_ip_id=0, ip_id=0,
    )
    # Unknown owner -> empty employee_no / user_name.
    rec_499 = _request(model, "2026-01-01 00:50:00", status="499 Client Closed Request", user_ip_id=0, ip_id=ip3.id)

    response = client.get(
        "/api/non_ok_requests",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["start_time"] == "2026-01-01 00:00:00"
    assert body["end_time"] == "2026-01-01 01:00:00"
    assert body["total"] == 3
    expected_keys = {field.name for field in RequestRecord._meta.concrete_fields} | {
        "ip",
        "model_name",
        "employee_no",
        "user_name",
    }
    assert set(body["data"][0]) == expected_keys
    assert body["data"] == [
        {**_serialize_record(rec_499), "ip": "10.0.0.3", "model_name": "model-a", "employee_no": "", "user_name": ""},
        {**_serialize_record(rec_null), "ip": "10.0.0.2", "model_name": "model-a", "employee_no": "E2", "user_name": "李四"},
        {**_serialize_record(rec_500), "ip": "10.0.0.1", "model_name": "model-a", "employee_no": "E1", "user_name": "张三"},
    ]


def test_non_ok_requests_requires_time_range():
    client = Client()

    response = client.get("/api/non_ok_requests")

    assert response.status_code == 400


def test_user_agent_stats_rejects_reversed_time_range():
    client = Client()

    response = client.get(
        "/api/user_agent_stats",
        {"start_time": "2026-01-02 00:00:00", "end_time": "2026-01-01 00:00:00"},
    )

    assert response.status_code == 400


def test_zone_filter_case_insensitive_exact_match_across_all_stats_endpoints():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    ip1 = Ips.objects.create(ip="10.0.0.1")
    ip2 = Ips.objects.create(ip="10.0.0.2")
    ip3 = Ips.objects.create(ip="10.0.0.3")
    UserIP.objects.create(ip_id=ip1.id, apikey="", employee_no="E1", user_name="张三")
    UserIP.objects.create(ip_id=ip2.id, apikey="", employee_no="E2", user_name="李四")
    UserIP.objects.create(ip_id=ip3.id, apikey="", employee_no="E3", user_name="王五")

    _request(
        model, "2026-01-01 00:10:00", ip_id=ip1.id, user_ip_id=0, latency=111,
        input_token_cnt=10, output_token_cnt=5, final_prefix_cache=2,
        user_agent="opencode/1.2.3", status="200 OK", zone="GREEN",
    )
    _request(
        model, "2026-01-01 00:15:00", ip_id=ip3.id, user_ip_id=0, latency=111,
        input_token_cnt=10, output_token_cnt=5, final_prefix_cache=2,
        user_agent="opencode/1.2.3", status="200 OK", zone="GREEN",
    )
    _request(
        model, "2026-01-01 00:20:00", ip_id=ip2.id, user_ip_id=0, latency=222,
        input_token_cnt=30, output_token_cnt=9, final_prefix_cache=4,
        user_agent="opencode/1.2.3", status="200 OK", zone="YELLOW",
    )
    _request(
        model, "2026-01-01 00:30:00", ip_id=ip1.id, user_ip_id=0, task_status="failed",
        status="500 Internal Server Error", zone="GREEN",
    )

    base = {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"}

    def get(path, **params):
        response = client.get(path, {**base, **params})
        assert response.status_code == 200, (path, response.content)
        return response

    assert get("/api/request_stats", zone="green").json()["total_count"] == 2
    assert get("/api/request_stats", zone="yellow").json()["total_count"] == 1
    assert get("/api/total_request_count", zone="green").json()["total_count"] == 2
    assert get("/api/total_request_count", zone="greenish").json()["total_count"] == 0

    input_stats = get("/api/input_token", zone="green").json()["stats"]
    assert input_stats[0]["total_input_tokens"] == 20
    assert get("/api/input_token", zone="yellow").json()["stats"][0]["total_input_tokens"] == 30
    assert get("/api/output_token", zone="green").json()["stats"][0]["total_output_tokens"] == 10
    assert get("/api/output_token", zone="yellow").json()["stats"][0]["total_output_tokens"] == 9

    summary = get("/api/token_summary", zone="green").json()
    assert summary["input_token"] == 20 and summary["output_token"] == 10
    assert get("/api/token_summary", zone="yellow").json()["input_token"] == 30

    assert get("/api/model_request_stats", model_name="model-a", zone="green").json()["total_count"] == 2
    assert get("/api/all_model_request_stats", zone="green").json()["data"][0]["total_count"] == 2

    assert get("/api/request_time_stats", zone="green").json()["stats"][0]["avg_duration_ms"] == 111.0
    assert get("/api/model_request_time_stats", model_name="model-a", zone="yellow").json()["stats"][0]["avg_duration_ms"] == 222.0
    assert get("/api/model_request_count_by_period", zone="green").json()["stats"][0]["count"] == 2
    assert get("/api/model_ip_count_by_period", zone="green").json()["stats"][0]["count"] == 2
    assert get("/api/model_ip_count_by_period", zone="yellow").json()["stats"][0]["count"] == 1

    assert get("/api/user_agent_stats", zone="green").json()["stats"] == {"opencode/1.2.3": 2}
    usage = get("/api/user_agent_usage_stats", zone="green").json()["stats"]["opencode/1.2.3"]
    assert usage == {
        "input_token_cnt": 20,
        "output_token_cnt": 10,
        "final_prefix_cache": 4,
        "user_count": 2,
        "request_count": 2,
    }
    user_tokens = get("/api/user_token_stats", zone="green").json()["stats"]
    assert user_tokens == {
        "E1": {"input_token_cnt": 10, "output_token_cnt": 5, "final_prefix_cache": 2},
        "E3": {"input_token_cnt": 10, "output_token_cnt": 5, "final_prefix_cache": 2},
    }
    assert get("/api/user_token_stats", zone="yellow").json()["stats"] == {
        "E2": {"input_token_cnt": 30, "output_token_cnt": 9, "final_prefix_cache": 4},
    }

    non_ok = get("/api/non_ok_requests", zone="green").json()
    assert non_ok["total"] == 1 and non_ok["data"][0]["status"] == "500 Internal Server Error"
    assert get("/api/non_ok_requests", zone="yellow").json()["total"] == 0

    boxplot = get("/api/model_latency_boxplot", zone="green").json()["model_data"]["model-a"]
    assert boxplot["boxplot_data"] == [[111.0, 111.0, 111.0, 111.0, 111.0]]
    assert get("/api/model_latency_stats", zone="green").json()["latency_data"]["model-a"]["50%"] == 111.0
    assert get("/api/model_latency_stats", zone="yellow").json()["latency_data"]["model-a"]["50%"] == 222.0

    assert get("/api/access_stats_by_department", zone="green").json()["total"] == 2
    assert get("/api/access_stats_by_department", zone="yellow").json()["total"] == 1

    export_green = get("/api/access_stats_by_department/export", zone="green").content.decode("utf-8-sig")
    assert "E1" in export_green and "E3" in export_green and "E2" not in export_green


def test_provider_filter_splits_self_hosted_and_turing_rows_across_stats_endpoints():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    ip1 = Ips.objects.create(ip="10.0.0.1")
    ip2 = Ips.objects.create(ip="10.0.0.2")
    ip3 = Ips.objects.create(ip="10.0.0.3")
    UserIP.objects.create(ip_id=ip1.id, apikey="", employee_no="E1", user_name="张三")
    UserIP.objects.create(ip_id=ip2.id, apikey="", employee_no="E2", user_name="李四")
    UserIP.objects.create(ip_id=ip3.id, apikey="", employee_no="E3", user_name="王五")

    # 固态自有: served by ``servers`` rows - no external prefix on router_result.
    _request(
        model, "2026-01-01 00:10:00", ip_id=ip1.id, user_ip_id=0, router_result=None,
        input_token_cnt=10, output_token_cnt=5, final_prefix_cache=2,
        user_agent="opencode/1.2.3", status="200 OK", zone="GREEN",
    )
    _request(
        model, "2026-01-01 00:15:00", ip_id=ip1.id, user_ip_id=0, router_result="auto:complexity:5",
        input_token_cnt=20, output_token_cnt=10, final_prefix_cache=4,
        user_agent="opencode/1.2.3", status="200 OK", zone="YELLOW",
    )
    # 图灵资源: the ``Turing`` provider's rows (``external_routes.name``).
    _request(
        model, "2026-01-01 00:20:00", ip_id=ip2.id, user_ip_id=0, router_result="external:Turing:model-a",
        input_token_cnt=30, output_token_cnt=15, final_prefix_cache=6,
        user_agent="opencode/1.2.3", status="200 OK", zone="GREEN",
    )
    _request(
        model, "2026-01-01 00:30:00", ip_id=ip2.id, user_ip_id=0, task_status="failed",
        router_result="external:Turing:model-a", status="500 Internal Server Error", zone="GREEN",
    )
    # Another provider is neither of the two.
    _request(
        model, "2026-01-01 00:25:00", ip_id=ip3.id, user_ip_id=0, router_result="external:other-prov:model-a",
        input_token_cnt=40, output_token_cnt=20, final_prefix_cache=8,
        user_agent="opencode/1.2.3", status="200 OK", zone="YELLOW",
    )

    base = {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"}

    def get(path, **params):
        response = client.get(path, {**base, **params})
        assert response.status_code == 200, (path, response.content)
        return response

    # ``internal`` = the ``servers``-served rows; a label is matched case- and
    # whitespace-insensitively; providers are never lumped into ``internal``.
    assert get("/api/request_stats", provider="internal").json()["total_count"] == 1
    assert get("/api/request_stats", provider="turing").json()["total_count"] == 1
    assert get("/api/request_stats", provider=" Turing ").json()["total_count"] == 1
    assert get("/api/request_stats", provider="other-prov").json()["total_count"] == 1
    assert get("/api/request_stats", provider="unknown").json()["total_count"] == 0
    assert get("/api/request_stats", provider="").json()["total_count"] == 3
    assert get("/api/total_request_count", provider="internal").json()["total_count"] == 2
    assert get("/api/total_request_count", provider="Turing").json()["total_count"] == 1

    assert get("/api/input_token", provider="internal").json()["stats"][0]["total_input_tokens"] == 30
    assert get("/api/input_token", provider="Turing").json()["stats"][0]["total_input_tokens"] == 30
    assert get("/api/input_token").json()["stats"][0]["total_input_tokens"] == 100
    assert get("/api/output_token", provider="internal").json()["stats"][0]["total_output_tokens"] == 15
    assert get("/api/output_token", provider="Turing").json()["stats"][0]["total_output_tokens"] == 15

    summary = get("/api/token_summary", provider="internal").json()
    assert summary["input_token"] == 30 and summary["output_token"] == 15
    assert get("/api/token_summary", provider="Turing").json()["input_token"] == 30

    assert get("/api/model_request_stats", model_name="model-a", provider="Turing").json()["total_count"] == 1
    assert get("/api/all_model_request_stats", provider="internal").json()["data"][0]["total_count"] == 2

    assert get("/api/model_ip_count_by_period", provider="Turing").json()["stats"][0]["count"] == 1
    assert get("/api/model_ip_count_by_period", provider="internal").json()["stats"][0]["count"] == 1

    assert get("/api/user_agent_stats", provider="Turing").json()["stats"] == {"opencode/1.2.3": 1}
    usage = get("/api/user_agent_usage_stats", provider="internal").json()["stats"]["opencode/1.2.3"]
    assert usage == {
        "input_token_cnt": 30,
        "output_token_cnt": 15,
        "final_prefix_cache": 6,
        "user_count": 1,
        "request_count": 2,
    }
    assert get("/api/user_token_stats", provider="Turing").json()["stats"] == {
        "E2": {"input_token_cnt": 30, "output_token_cnt": 15, "final_prefix_cache": 6},
    }
    assert get("/api/user_token_stats", provider="internal").json()["stats"] == {
        "E1": {"input_token_cnt": 30, "output_token_cnt": 15, "final_prefix_cache": 6},
    }

    non_ok = get("/api/non_ok_requests", provider="Turing").json()
    assert non_ok["total"] == 1 and non_ok["data"][0]["status"] == "500 Internal Server Error"
    assert get("/api/non_ok_requests", provider="internal").json()["total"] == 0

    # Composes with zone (AND): the Turing row is GREEN, other-prov is YELLOW.
    assert get("/api/total_request_count", provider="Turing", zone="green").json()["total_count"] == 1
    assert get("/api/total_request_count", provider="Turing", zone="yellow").json()["total_count"] == 0
    assert get("/api/total_request_count", provider="other-prov", zone="yellow").json()["total_count"] == 1

    assert get("/api/access_stats_by_department", provider="Turing").json()["total"] == 1
    assert get("/api/access_stats_by_department", provider="internal").json()["total"] == 1
    export_turing = get("/api/access_stats_by_department/export", provider="Turing").content.decode("utf-8-sig")
    assert "E2" in export_turing and "E1" not in export_turing


def test_validation_errors():
    client = Client()

    missing = client.get("/api/total_request_count")
    invalid = client.get("/api/total_request_count", {"start_time": "bad", "end_time": "2026-01-01 00:00:00"})
    reversed_range = client.get(
        "/api/total_request_count",
        {"start_time": "2026-01-02 00:00:00", "end_time": "2026-01-01 00:00:00"},
    )
    missing_model = client.get(
        "/api/model_request_stats",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"},
    )
    unknown_model = client.get(
        "/api/model_request_stats",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00", "model_name": "missing"},
    )

    assert missing.status_code == 400
    assert invalid.status_code == 400
    assert reversed_range.status_code == 400
    assert missing_model.status_code == 400
    assert unknown_model.status_code == 404


def test_granularity_thresholds():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    _request(model, "2026-01-01 00:10:00", latency=100)

    hourly = client.get(
        "/api/request_time_stats",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-03 00:00:00"},
    )
    daily = client.get(
        "/api/request_time_stats",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-02-01 00:00:00"},
    )
    monthly = client.get(
        "/api/request_time_stats",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-02-02 00:00:00"},
    )

    assert hourly.json()["stats"][0]["time"] == "2026-01-01 00:00:00"
    assert hourly.json()["stats"][1]["time"] == "2026-01-01 01:00:00"
    assert daily.json()["stats"][0]["time"] == "2026-01-01"
    assert daily.json()["stats"][1]["time"] == "2026-01-02"
    assert monthly.json()["stats"][0]["time"] == "2026-01"
    assert monthly.json()["stats"][1]["time"] == "2026-02"


def test_latency_and_period_count_stats_split_internal_and_provider_rows():
    # Issue #308 kept provider-diverted rows (same model_id, provider
    # latency) out of the latency charts and the period count; since issue
    # #373 a primary model has nothing but such rows, so the split is now the
    # ``provider`` filter: the default counts every row a model served,
    # ``provider=internal`` is the servers-only view.
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    for latency in [100, 200, 300, 400]:
        _request(model, "2026-01-01 00:10:00", latency=latency)
    # Far below the boxplot's 890s drop line, so the provider filter — not
    # the over-limit rule — is what keeps it in or out.
    _request(
        model,
        "2026-01-01 00:20:00",
        latency=5000,
        router_result="external:prov-a:model-a",
    )
    period = {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"}

    def get(path, **extra):
        return client.get(path, {**period, **extra}).json()

    # Default: the model's served latency, provider row included.
    assert get("/api/request_time_stats")["stats"][0]["avg_duration_ms"] == 1200.0
    assert get("/api/model_request_time_stats", model_name="model-a")["stats"][0]["avg_duration_ms"] == 1200.0
    assert get("/api/model_request_count_by_period", model_name="model-a")["stats"][0]["count"] == 5
    # The boxplot trims the top 1 % (one sample here: the 5000 row), so the
    # quartiles are interpolated over the four remaining samples.
    boxplot = get("/api/model_latency_boxplot", model_names="model-a")["model_data"]["model-a"]
    assert boxplot["boxplot_data"] == [[100.0, 175.0, 250.0, 325.0, 400.0]]
    assert boxplot["over_threshold_count"] == [0] and boxplot["over_threshold_ratio"] == [0.0]

    # provider=internal: the servers-only view of issue #308 (the boxplot's
    # top-1 % trim then removes the 400 row instead).
    assert get("/api/request_time_stats", provider="internal")["stats"][0]["avg_duration_ms"] == 250.0
    assert get("/api/model_request_time_stats", model_name="model-a", provider="internal")["stats"][0]["avg_duration_ms"] == 250.0
    assert get("/api/model_request_count_by_period", model_name="model-a", provider="internal")["stats"][0]["count"] == 4
    internal_boxplot = get("/api/model_latency_boxplot", model_names="model-a", provider="internal")["model_data"]["model-a"]
    assert internal_boxplot == {
        "time_labels": ["00:00"],
        "boxplot_data": [[100.0, 150.0, 200.0, 250.0, 300.0]],
        "over_threshold_count": [0],
        "over_threshold_ratio": [0.0],
    }

    # A provider label keeps only that provider's rows.
    assert get("/api/model_request_time_stats", model_name="model-a", provider="prov-a")["stats"][0]["avg_duration_ms"] == 5000.0
    assert get("/api/model_request_count_by_period", model_name="model-a", provider="prov-a")["stats"][0]["count"] == 1


def test_other_stats_keep_external_provider_rows():
    client = Client()
    model = Model.objects.create(model_name="model-a", concurrent_limit=3)
    _request(model, "2026-01-01 00:10:00", ip_id=1)
    _request(model, "2026-01-01 00:20:00", ip_id=2, router_result="external:prov-a:model-a")

    total = client.get("/api/total_request_count", {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00"})
    by_model = client.get(
        "/api/model_request_stats",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00", "model_name": "model-a"},
    )
    ips_by_period = client.get(
        "/api/model_ip_count_by_period",
        {"start_time": "2026-01-01 00:00:00", "end_time": "2026-01-01 01:00:00", "model_name": "model-a"},
    )

    assert total.json()["total_count"] == 2
    assert by_model.json()["total_count"] == 2
    assert ips_by_period.json()["stats"][0]["count"] == 2
