import os
from unittest.mock import MagicMock, patch

os.environ.setdefault("USE_SQLITE_FOR_TESTS", "1")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "router_project.settings")

import django
import pytest
from django.db import connection


django.setup()

from router.models import Ips, Model, RequestRecord, Server, Whitelist, ServerOperation, MrLiveReview, DailyMrReview, UserIP, Department, CodehubReview, ExternalRoute, ExternalModelMapping
from router.config import APP_CONFIG
from router.route_algorithm.prefix_cache_preble import PrefixCachePrebleServerChooser


@pytest.fixture(scope="session", autouse=True)
def api_test_tables(django_db_setup, django_db_blocker):
    with django_db_blocker.unblock():
        existing_tables = connection.introspection.table_names()
        with connection.schema_editor() as schema_editor:
            if UserIP._meta.db_table in existing_tables and (
                not has_column("user_ips", "apikey") or not has_column("user_ips", "vip")
            ):
                schema_editor.delete_model(UserIP)
                schema_editor.create_model(UserIP)
            # Issue #373: external_routes became the providers' key pool and
            # external_model_mappings the per-model policy. A persisted test
            # database may still carry the per-employee layout (employee_no /
            # is_enabled, no workload / mode): rebuild both tables in place.
            for model, table, retired, added in (
                (ExternalRoute, "external_routes", ("employee_no",), ("workload", "blocked_until")),
                (ExternalModelMapping, "external_model_mappings", ("is_enabled",), ("mode",)),
            ):
                if table in existing_tables and (
                    any(has_column(table, column) for column in retired)
                    or any(not has_column(table, column) for column in added)
                ):
                    schema_editor.delete_model(model)
                    schema_editor.create_model(model)
            for model in (Ips, Model, RequestRecord, Server, Whitelist, ServerOperation, MrLiveReview, DailyMrReview, UserIP, Department, CodehubReview, ExternalRoute, ExternalModelMapping):
                if model._meta.db_table not in existing_tables:
                    schema_editor.create_model(model)
            if Ips._meta.db_table in connection.introspection.table_names() and not has_column("ips", "vip"):
                schema_editor.add_field(Ips, Ips._meta.get_field("vip"))
            if RequestRecord._meta.db_table in connection.introspection.table_names() and not has_column("requests", "last_match"):
                schema_editor.add_field(RequestRecord, RequestRecord._meta.get_field("last_match"))
            if RequestRecord._meta.db_table in connection.introspection.table_names() and not has_column("requests", "final_prefix_cache"):
                schema_editor.add_field(RequestRecord, RequestRecord._meta.get_field("final_prefix_cache"))
            # Circuit breaker columns
            for col in ("circuit_state", "consecutive_failures", "last_state_change_at", "cooldown_seconds", "workload"):
                if Server._meta.db_table in connection.introspection.table_names() and not has_column("servers", col):
                    schema_editor.add_field(Server, Server._meta.get_field(col))
            # VIP columns
            for col in ("vip", "vip_cooldown"):
                if Server._meta.db_table in connection.introspection.table_names() and not has_column("servers", col):
                    schema_editor.add_field(Server, Server._meta.get_field(col))
            if Model._meta.db_table in connection.introspection.table_names() and not has_column("models", "vip"):
                schema_editor.add_field(Model, Model._meta.get_field("vip"))
            if Model._meta.db_table in connection.introspection.table_names() and not has_column("models", "deprecation"):
                schema_editor.add_field(Model, Model._meta.get_field("deprecation"))
            # New router fields
            if Model._meta.db_table in connection.introspection.table_names() and not has_column("models", "is_routing_model"):
                schema_editor.add_field(Model, Model._meta.get_field("is_routing_model"))
            if Model._meta.db_table in connection.introspection.table_names() and not has_column("models", "auto"):
                schema_editor.add_field(Model, Model._meta.get_field("auto"))
            if Model._meta.db_table in connection.introspection.table_names() and not has_column("models", "complexity_min"):
                schema_editor.add_field(Model, Model._meta.get_field("complexity_min"))
            if Model._meta.db_table in connection.introspection.table_names() and not has_column("models", "complexity_max"):
                schema_editor.add_field(Model, Model._meta.get_field("complexity_max"))
            if Model._meta.db_table in connection.introspection.table_names() and not has_column("models", "multimodal"):
                schema_editor.add_field(Model, Model._meta.get_field("multimodal"))
            if Model._meta.db_table in connection.introspection.table_names() and not has_column("models", "model_path"):
                schema_editor.add_field(Model, Model._meta.get_field("model_path"))
            if RequestRecord._meta.db_table in connection.introspection.table_names() and not has_column("requests", "router_result"):
                schema_editor.add_field(RequestRecord, RequestRecord._meta.get_field("router_result"))
            if RequestRecord._meta.db_table in connection.introspection.table_names() and not has_column("requests", "estimate_tokens"):
                schema_editor.add_field(RequestRecord, RequestRecord._meta.get_field("estimate_tokens"))
            if RequestRecord._meta.db_table in connection.introspection.table_names() and not has_column("requests", "model_choosing_latency"):
                schema_editor.add_field(RequestRecord, RequestRecord._meta.get_field("model_choosing_latency"))
            if RequestRecord._meta.db_table in connection.introspection.table_names() and not has_column("requests", "ttft"):
                schema_editor.add_field(RequestRecord, RequestRecord._meta.get_field("ttft"))
            # PD phase-latency columns
            for col in ("prefill_latency", "decode_latency"):
                if RequestRecord._meta.db_table in connection.introspection.table_names() and not has_column("requests", col):
                    schema_editor.add_field(RequestRecord, RequestRecord._meta.get_field(col))
            if RequestRecord._meta.db_table in connection.introspection.table_names() and not has_column("requests", "vip"):
                schema_editor.add_field(RequestRecord, RequestRecord._meta.get_field("vip"))
            if RequestRecord._meta.db_table in connection.introspection.table_names() and not has_column("requests", "session"):
                schema_editor.add_field(RequestRecord, RequestRecord._meta.get_field("session"))
            if RequestRecord._meta.db_table in connection.introspection.table_names() and not has_column("requests", "zone"):
                schema_editor.add_field(RequestRecord, RequestRecord._meta.get_field("zone"))
            if RequestRecord._meta.db_table in connection.introspection.table_names() and not has_column("requests", "vllm_id"):
                schema_editor.add_field(RequestRecord, RequestRecord._meta.get_field("vllm_id"))
            if Server._meta.db_table in connection.introspection.table_names() and not has_column("servers", "context_window"):
                schema_editor.add_field(Server, Server._meta.get_field("context_window"))
            # Whitelist due-time column
            if Whitelist._meta.db_table in connection.introspection.table_names() and not has_column("whitelist", "expire_time"):
                schema_editor.add_field(Whitelist, Whitelist._meta.get_field("expire_time"))
            # PD disaggregation columns
            for col in ("role", "group_id", "active_tokens"):
                if Server._meta.db_table in connection.introspection.table_names() and not has_column("servers", col):
                    schema_editor.add_field(Server, Server._meta.get_field(col))
            # Per-server credential columns
            for col in ("csb_token", "api_key"):
                if Server._meta.db_table in connection.introspection.table_names() and not has_column("servers", col):
                    schema_editor.add_field(Server, Server._meta.get_field(col))
            # Department manager column
            if Department._meta.db_table in connection.introspection.table_names() and not has_column("departments", "manager"):
                schema_editor.add_field(Department, Department._meta.get_field("manager"))
            # Issue #310: base_url uniqueness moved to the (model_id,
            # base_url, api_key) tuple. A persisted test database may still
            # carry the old single-column unique; drop it on PostgreSQL, or
            # rebuild the table on SQLite (its auto-indexes cannot be
            # dropped in place).
            if Server._meta.db_table in existing_tables:
                if connection.vendor == "postgresql":
                    with connection.cursor() as cursor:
                        cursor.execute('ALTER TABLE "servers" DROP CONSTRAINT IF EXISTS "servers_base_url_key";')
                elif connection.vendor == "sqlite" and _sqlite_servers_base_url_is_unique():
                    schema_editor.delete_model(Server)
                    schema_editor.create_model(Server)
        yield


def has_column(table, column):
    with connection.cursor() as cursor:
        description = connection.introspection.get_table_description(cursor, table)
    return column in {item.name for item in description}


def _sqlite_servers_base_url_is_unique():
    if connection.vendor != "sqlite":
        return False
    with connection.cursor() as cursor:
        cursor.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = %s", ["servers"])
        row = cursor.fetchone()
    return bool(row and row[0]) and '"base_url" varchar(500) NOT NULL UNIQUE' in row[0]


@pytest.fixture(autouse=True)
def _permissive_missing_user_info(monkeypatch):
    # The shipped config.yaml denies incomplete identities
    # (admission.allow_when_user_info_missing: false). Most tests drive the
    # proxy from IPs CMDB never heard of and are not about admission, so the
    # harness restores the permissive value for them. Tests that exercise the
    # toggle set it explicitly and override this (tests/test_identity.py,
    # tests/test_refresh_user_info_command.py).
    monkeypatch.setitem(APP_CONFIG["admission"], "allow_when_user_info_missing", True)


@pytest.fixture(autouse=True)
def _clear_target_duplication_cache():
    # server_target() caches the duplicated-base_url set; never let one
    # test's rows leak into another test's target strings.
    from router.utils import target as server_target_utils

    server_target_utils.clear_duplication_cache()
    yield
    server_target_utils.clear_duplication_cache()


@pytest.fixture(autouse=True)
def _reset_request_log_buffers():
    # Buffered per-request log events (request_logger) must not leak from one
    # test into the next test's log_path assertions.
    yield
    from router.observability import request_log as request_logger

    request_logger.clear_request_log_buffers()


@pytest.fixture(autouse=True)
def fake_prefix_cache_redis():
    # The prod chooser dials Redis (prefix cache) on every proxied request.
    # Tests run without a Redis server, and redis-py's default retry policy
    # (10 retries with exponential backoff) turns each dead-socket command
    # into a ~4s stall (issue #269). Install an in-memory fake client so the
    # chooser exercises its normal code path instantly; storage starts empty,
    # so probes return no matches and selection falls back to least-loaded,
    # exactly like prod against an empty Redis. redis.Redis is patched as a
    # safety net so no test can ever construct a real client.
    with patch("redis.Redis") as mock:
        client = MagicMock()
        mock.return_value = client
        storage = {}
        queued_reads = []

        def mock_hset(key, field=None, value=None, mapping=None):
            store = storage.setdefault(key, {})
            if mapping:
                store.update(mapping)
            else:
                store[field] = value
            return True

        def mock_hgetall(key):
            return dict(storage.get(key, {}))

        def mock_expire(key, seconds):
            return True

        def mock_hdel(key, *fields):
            store = storage.get(key, {})
            return sum(1 for field in fields if store.pop(field, None) is not None)

        def pipe_hgetall(key):
            queued_reads.append(mock_hgetall(key))
            return True

        def pipe_execute():
            results = list(queued_reads)
            queued_reads.clear()
            return results

        client.hset.side_effect = mock_hset
        client.hgetall.side_effect = mock_hgetall
        client.expire.side_effect = mock_expire
        client.hdel.side_effect = mock_hdel

        # Pipeline mock: writes apply immediately; reads are queued and
        # returned by execute(), so call_count assertions still work.
        pipe = MagicMock()
        client.pipeline.return_value = pipe
        pipe.hset.side_effect = mock_hset
        pipe.expire.side_effect = mock_expire
        pipe.hdel.side_effect = mock_hdel
        pipe.hgetall.side_effect = pipe_hgetall
        pipe.execute.side_effect = pipe_execute

        PrefixCachePrebleServerChooser._redis_client = client
        yield client
        PrefixCachePrebleServerChooser._redis_client = None


@pytest.fixture(autouse=True)
def clean_api_tables(api_test_tables):
    # Background daemon threads (e.g. CMDB IP provisioning at views.py proxy
    # entry) may briefly hold the sqlite file when a test ends; retry the
    # cleanup so the next test does not fail with "database table is locked".
    import time
    from django.db import OperationalError

    for attempt in range(3):
        try:
            RequestRecord.objects.all().delete()
            Ips.objects.all().delete()
            Server.objects.all().delete()
            Whitelist.objects.all().delete()
            Model.objects.all().delete()
            ServerOperation.objects.all().delete()
            MrLiveReview.objects.all().delete()
            DailyMrReview.objects.all().delete()
            UserIP.objects.all().delete()
            Department.objects.all().delete()
            CodehubReview.objects.all().delete()
            ExternalRoute.objects.all().delete()
            ExternalModelMapping.objects.all().delete()
            break
        except OperationalError:
            if attempt == 2:
                raise
            time.sleep(0.2)
