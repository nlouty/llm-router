import pytest
from django.apps import apps
from django.conf import settings
from django.core.management import call_command
from django.db import connection

from router.models import ExternalModelMapping, RequestRecord, RETIRED_INDEXES, Server

postgres_only = pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="requires PostgreSQL (uses DROP CONSTRAINT / pg_index)",
)


@pytest.fixture(scope="module", autouse=True)
def all_router_tables():
    models = list(apps.get_app_config("router").get_models())
    existing_tables = connection.introspection.table_names()
    with connection.schema_editor() as schema_editor:
        for model in models:
            if model._meta.db_table not in existing_tables:
                schema_editor.create_model(model)
        # A persisted test database created before issue #310 lacks the
        # servers tuple-unique constraint; add it like --fix would, so the
        # "schema matches" assertions below compare against a complete schema.
        if Server._meta.db_table in existing_tables and connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                constraints = connection.introspection.get_constraints(cursor, "servers")
            constraint = next(
                c for c in Server._meta.constraints
                if c.name == "uniq_servers_model_base_url_api_key"
            )
            if constraint.name not in constraints:
                schema_editor.add_constraint(Server, constraint)
    yield


@pytest.fixture(autouse=True)
def remove_metrics_port():
    drop_metrics_port()
    yield
    drop_metrics_port()


def drop_metrics_port():
    if has_column("servers", "metrics_port"):
        if connection.vendor == "sqlite":
            recreate_sqlite_table_without_extra_column(Server, "metrics_port")
            return
        with connection.schema_editor() as schema_editor:
            schema_editor.execute('ALTER TABLE "servers" DROP COLUMN "metrics_port";')


def add_metrics_port():
    with connection.cursor() as cursor:
        cursor.execute('ALTER TABLE "servers" ADD COLUMN "metrics_port" INTEGER;')


def drop_index(index_name):
    with connection.schema_editor() as schema_editor:
        schema_editor.execute(f'DROP INDEX IF EXISTS "{index_name}";')


def create_request_index(index_name):
    index = next(index for index in RequestRecord._meta.indexes if index.name == index_name)
    with connection.schema_editor() as schema_editor:
        schema_editor.execute(str(index.create_sql(RequestRecord, schema_editor)))


def create_request_index_with_old_predicate(index_name):
    """Recreate an index under the right name with the pre-PD single-status
    predicate - the exact drift that disabled the processing indexes."""
    with connection.schema_editor() as schema_editor:
        schema_editor.execute(f'DROP INDEX IF EXISTS "{index_name}";')
        schema_editor.execute(
            f'CREATE INDEX "{index_name}" ON requests (target_pod_ip) '
            "WHERE task_status = 'processing';"
        )


def create_undeclared_request_index(index_name, definition):
    """Create an index no model declares, as a database that predates a
    retirement (or an administrator's hand-made tuning) would carry it."""
    with connection.schema_editor() as schema_editor:
        schema_editor.execute(f'DROP INDEX IF EXISTS "{index_name}";')
        schema_editor.execute(f'CREATE INDEX "{index_name}" ON requests {definition};')


RETIRED_MODEL_SEND_IP = (
    "idx_requests_model_send_ip",
    "(model_id, send_time, ip_id) WHERE ip_id IS NOT NULL",
)


def live_index_predicate(index_name):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT pg_get_expr(i.indpred, i.indrelid)
            FROM pg_index i
            JOIN pg_class c ON c.oid = i.indexrelid
            WHERE c.relname = %s AND c.relnamespace = current_schema()::regnamespace
            """,
            [index_name],
        )
        row = cursor.fetchone()
        return row[0] if row else None


def has_index(index_name):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT 1
            FROM pg_indexes
            WHERE schemaname = current_schema()
              AND indexname = %s
            """,
            [index_name],
        )
        return cursor.fetchone() is not None


def index_columns(index_name):
    """Key columns of a live index, in order (None when it does not exist)."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT array_agg(a.attname ORDER BY k.ord)
            FROM pg_index i
            JOIN pg_class c ON c.oid = i.indexrelid
            JOIN unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) ON true
            JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
            WHERE c.relname = %s AND c.relnamespace = current_schema()::regnamespace
            """,
            [index_name],
        )
        row = cursor.fetchone()
        return tuple(row[0]) if row and row[0] is not None else None


MAPPINGS_UNIQUE = "uniq_external_model_mappings_active"


def create_mappings_unique_with_old_columns():
    """The issue #287 definition of the per-model policy's unique: per
    (policy_id, internal_model_name). Issue #373 kept the name and narrowed
    it to the model name — the exact "same name, new definition" drift the
    name-only constraint check cannot see."""
    with connection.schema_editor() as schema_editor:
        schema_editor.execute(f'DROP INDEX IF EXISTS "{MAPPINGS_UNIQUE}";')
        schema_editor.execute(
            f'CREATE UNIQUE INDEX "{MAPPINGS_UNIQUE}" ON external_model_mappings '
            "(policy_id, internal_model_name) WHERE deleted_at IS NULL;"
        )


def restore_mappings_unique():
    constraint = next(
        c for c in ExternalModelMapping._meta.constraints if c.name == MAPPINGS_UNIQUE
    )
    if index_columns(MAPPINGS_UNIQUE) != ("internal_model_name",):
        with connection.schema_editor() as schema_editor:
            schema_editor.execute(f'DROP INDEX IF EXISTS "{MAPPINGS_UNIQUE}";')
            schema_editor.execute(str(constraint.create_sql(ExternalModelMapping, schema_editor)))


RETIRED_ROUTES_UNIQUE = "uniq_external_routes_active"


def create_retired_routes_unique():
    """The issue #287 per-employee unique on external_routes: partial, single
    column, and declared by no model any more (issue #373 keeps employee_no
    as a record only). It is beyond the plain single-column check and must
    be reported as an undeclared unique index."""
    with connection.schema_editor() as schema_editor:
        schema_editor.execute(f'DROP INDEX IF EXISTS "{RETIRED_ROUTES_UNIQUE}";')
        schema_editor.execute(
            f'CREATE UNIQUE INDEX "{RETIRED_ROUTES_UNIQUE}" ON external_routes (employee_no) '
            "WHERE is_active AND deleted_at IS NULL;"
        )


def has_column(table, column):
    with connection.cursor() as cursor:
        description = connection.introspection.get_table_description(cursor, table)
    return column in {item.name for item in description}


def recreate_sqlite_table_without_extra_column(model, extra_column):
    table = model._meta.db_table
    temp_table = f"{table}_without_{extra_column}"
    quote_name = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(f"DROP TABLE IF EXISTS {quote_name(temp_table)}")

    old_table = model._meta.db_table
    model._meta.db_table = temp_table
    try:
        with connection.schema_editor() as schema_editor:
            schema_editor.create_model(model)
    finally:
        model._meta.db_table = old_table

    columns = [
        field.column
        for field in model._meta.local_concrete_fields
        if has_column(table, field.column)
    ]
    quoted_columns = ", ".join(quote_name(column) for column in columns)
    with connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO {quote_name(temp_table)} ({quoted_columns}) "
            f"SELECT {quoted_columns} FROM {quote_name(table)}"
        )
        cursor.execute(f"DROP TABLE {quote_name(table)}")
        cursor.execute(f"ALTER TABLE {quote_name(temp_table)} RENAME TO {quote_name(table)}")


def test_check_db_schema_succeeds_when_schema_matches(capsys):
    call_command("check_db_schema")

    output = capsys.readouterr()
    assert "Database schema matches Django model definitions" in output.out


def test_check_db_schema_reports_validated_database_target(capsys):
    call_command("check_db_schema")

    output = capsys.readouterr()
    # A "matches" verdict must be attributable: which database and which
    # model definitions were actually compared.
    assert "Validating schema of database" in output.out
    assert settings.DATABASES["default"]["NAME"] in output.out
    assert "models defined in" in output.out
    assert "router/models.py" in output.out


def test_request_indexes_for_issue_396():
    # The periodic failure aggregation (failed rows inside an end_time
    # window) needs a thin partial index, and the planner-never-chosen
    # idx_requests_model_send_ip must stay retired: undeclared, so
    # check_db_schema never recreates it, and registered, so --fix drops the
    # live one.
    declared = {index.name: index for index in RequestRecord._meta.indexes}
    failed = declared["idx_requests_failed_end"]
    assert list(failed.fields) == ["end_time"]
    assert ("task_status", "failed") in failed.condition.children
    assert "idx_requests_model_send_ip" not in declared
    assert RETIRED_INDEXES["requests"] == ("idx_requests_model_send_ip",)
    # A registered name that is also declared would be created and dropped
    # in a loop by --fix; the registry must only name retired indexes.
    for table, names in RETIRED_INDEXES.items():
        model = next(m for m in apps.get_models() if m._meta.db_table == table)
        still_declared = {index.name for index in model._meta.indexes}
        still_declared.update(constraint.name for constraint in model._meta.constraints)
        assert not still_declared & set(names)


@postgres_only
def test_check_db_schema_bare_dry_run_previews_fix_sql(capsys):
    # With drift present, plain `--dry-run` (no --fix) prints the SQL that
    # would be applied, without touching the database.
    index_name = "idx_requests_processing_target"
    drop_index(index_name)
    try:
        with pytest.raises(SystemExit):
            call_command("check_db_schema", "--dry-run")

        output = capsys.readouterr()
        assert f"Missing index in requests: {index_name}" in output.err
        assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS" in output.out
        assert not has_index(index_name)
    finally:
        if not has_index(index_name):
            create_request_index(index_name)


def test_user_visit_counts_is_not_required(capsys):
    assert "user_visit_counts" not in connection.introspection.table_names()

    call_command("check_db_schema")

    output = capsys.readouterr()
    assert "Database schema matches Django model definitions" in output.out


@postgres_only
def test_check_db_schema_reports_extra_column(capsys):
    add_metrics_port()

    with pytest.raises(SystemExit):
        call_command("check_db_schema")

    output = capsys.readouterr()
    assert "Extra columns in servers: metrics_port" in output.err
    assert has_column("servers", "metrics_port")


@postgres_only
def test_check_db_schema_dry_run_does_not_drop_extra_column(capsys):
    add_metrics_port()

    with pytest.raises(SystemExit):
        call_command("check_db_schema", "--fix", "--dry-run")

    output = capsys.readouterr()
    assert "Extra columns in servers: metrics_port" in output.err
    assert 'ALTER TABLE "servers" DROP COLUMN "metrics_port";' in output.out
    assert has_column("servers", "metrics_port")


@postgres_only
def test_check_db_schema_fix_drops_extra_column(capsys):
    add_metrics_port()

    call_command("check_db_schema", "--fix")

    output = capsys.readouterr()
    assert "Extra columns in servers: metrics_port" in output.err
    assert 'ALTER TABLE "servers" DROP COLUMN "metrics_port";' in output.out
    assert not has_column("servers", "metrics_port")


@postgres_only
def test_check_db_schema_reports_missing_unique_constraint(capsys):
    # servers.base_url is no longer unique (issue #310); models.model_name
    # still is, so it stands in for the single-column unique check.
    with connection.schema_editor() as schema_editor:
        schema_editor.execute('ALTER TABLE "models" DROP CONSTRAINT IF EXISTS "models_model_name_key";')

    with pytest.raises(SystemExit):
        call_command("check_db_schema")

    output = capsys.readouterr()
    assert "Missing unique constraint in models.model_name" in output.err

    # Restore
    with connection.schema_editor() as schema_editor:
        schema_editor.execute('ALTER TABLE "models" ADD CONSTRAINT "models_model_name_key" UNIQUE ("model_name");')


@postgres_only
def test_check_db_schema_fix_adds_missing_unique_constraint(capsys):
    with connection.schema_editor() as schema_editor:
        schema_editor.execute('ALTER TABLE "models" DROP CONSTRAINT IF EXISTS "models_model_name_key";')

    call_command("check_db_schema", "--fix")

    output = capsys.readouterr()
    assert 'ADD CONSTRAINT "models_model_name_key" UNIQUE ("model_name")' in output.out

    # Verify constraint was added
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT 1 FROM pg_index i
            JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
            JOIN pg_class c ON c.oid = i.indrelid
            WHERE c.relname = 'models' AND a.attname = 'model_name'
              AND i.indisunique = true AND i.indisprimary = false
            """
        )
        assert cursor.fetchone() is not None


@postgres_only
def test_check_db_schema_reports_extra_unique_constraint(capsys):
    # issue #310: the live servers.base_url unique outlived the model
    # definition that declared it.
    with connection.schema_editor() as schema_editor:
        schema_editor.execute('ALTER TABLE "servers" DROP CONSTRAINT IF EXISTS "servers_base_url_key";')
        schema_editor.execute('ALTER TABLE "servers" ADD CONSTRAINT "servers_base_url_key" UNIQUE ("base_url");')

    try:
        with pytest.raises(SystemExit):
            call_command("check_db_schema")

        output = capsys.readouterr()
        assert "Extra unique constraint in servers.base_url" in output.err
    finally:
        with connection.schema_editor() as schema_editor:
            schema_editor.execute('ALTER TABLE "servers" DROP CONSTRAINT IF EXISTS "servers_base_url_key";')


@postgres_only
def test_check_db_schema_fix_drops_extra_unique_constraint(capsys):
    with connection.schema_editor() as schema_editor:
        schema_editor.execute('ALTER TABLE "servers" DROP CONSTRAINT IF EXISTS "servers_base_url_key";')
        schema_editor.execute('ALTER TABLE "servers" ADD CONSTRAINT "servers_base_url_key" UNIQUE ("base_url");')

    call_command("check_db_schema", "--fix")

    output = capsys.readouterr()
    assert 'DROP CONSTRAINT IF EXISTS "servers_base_url_key"' in output.out
    assert not _has_single_column_unique("servers", "base_url")


@postgres_only
def test_check_db_schema_fix_drops_extra_unique_bare_index(capsys):
    # The unique may exist as a bare CREATE UNIQUE INDEX under another name:
    # dropping only the derived constraint name would silently no-op.
    index_name = "uq_servers_base_url_drift"
    with connection.schema_editor() as schema_editor:
        schema_editor.execute(f'DROP INDEX IF EXISTS "{index_name}";')
        schema_editor.execute(f'CREATE UNIQUE INDEX "{index_name}" ON "servers" ("base_url");')

    try:
        call_command("check_db_schema", "--fix")

        output = capsys.readouterr()
        assert f'DROP INDEX CONCURRENTLY IF EXISTS "{index_name}"' in output.out
        assert not _has_single_column_unique("servers", "base_url")
    finally:
        with connection.schema_editor() as schema_editor:
            schema_editor.execute(f'DROP INDEX IF EXISTS "{index_name}";')


def _has_single_column_unique(table: str, column: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT 1 FROM pg_index i
            JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
            JOIN pg_class c ON c.oid = i.indrelid
            WHERE c.relname = %s AND a.attname = %s
              AND i.indisunique = true AND i.indisprimary = false
              AND array_length(i.indkey, 1) = 1
            """,
            [table, column],
        )
        return cursor.fetchone() is not None


@postgres_only
def test_check_db_schema_reports_missing_request_index(capsys):
    index_name = "idx_requests_processing_target"
    drop_index(index_name)

    try:
        with pytest.raises(SystemExit):
            call_command("check_db_schema", "--dry-run")

        output = capsys.readouterr()
        assert f"Missing index in requests: {index_name}" in output.err
        assert not has_index(index_name)
    finally:
        if not has_index(index_name):
            create_request_index(index_name)


@postgres_only
def test_check_db_schema_fix_dry_run_does_not_create_missing_request_index(capsys):
    index_name = "idx_requests_processing_target"
    drop_index(index_name)

    try:
        with pytest.raises(SystemExit):
            call_command("check_db_schema", "--fix", "--dry-run")

        output = capsys.readouterr()
        assert f"Missing index in requests: {index_name}" in output.err
        assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS" in output.out
        assert f'"{index_name}"' in output.out
        assert not has_index(index_name)
    finally:
        if not has_index(index_name):
            create_request_index(index_name)


@postgres_only
def test_check_db_schema_fix_creates_missing_request_index(capsys):
    index_name = "idx_requests_processing_target"
    drop_index(index_name)

    call_command("check_db_schema", "--fix")

    output = capsys.readouterr()
    assert f"Missing index in requests: {index_name}" in output.err
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS" in output.out
    assert f'"{index_name}"' in output.out
    assert has_index(index_name)


@postgres_only
def test_check_db_schema_reports_retired_index(capsys):
    # A database that lived through issue #396 still carries the retired
    # index; no model declares it any more, only RETIRED_INDEXES names it.
    index_name, definition = RETIRED_MODEL_SEND_IP
    create_undeclared_request_index(index_name, definition)
    try:
        with pytest.raises(SystemExit):
            call_command("check_db_schema", "--fix", "--dry-run")

        output = capsys.readouterr()
        assert f"Retired index in requests: {index_name}" in output.err
        # The report carries the live definition, so the operator can see
        # exactly what --fix will drop.
        assert "(model_id, send_time, ip_id)" in output.err
        assert f'DROP INDEX CONCURRENTLY IF EXISTS "{index_name}"' in output.out
        assert f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{index_name}"' not in output.out
        # Preview only: the retired index is untouched.
        assert has_index(index_name)
    finally:
        drop_index(index_name)


@postgres_only
def test_check_db_schema_fix_drops_retired_index(capsys):
    index_name, definition = RETIRED_MODEL_SEND_IP
    create_undeclared_request_index(index_name, definition)

    call_command("check_db_schema", "--fix")

    output = capsys.readouterr()
    assert f"Retired index in requests: {index_name}" in output.err
    assert f'DROP INDEX CONCURRENTLY IF EXISTS "{index_name}"' in output.out
    assert not has_index(index_name)


@postgres_only
def test_check_db_schema_leaves_undeclared_unregistered_indexes_alone(capsys):
    # Not every undeclared index is drift: an administrator's hand-made one
    # is left alone unless a model registers its name as retired.
    index_name = "idx_requests_adhoc_tuning"
    create_undeclared_request_index(index_name, "(user_agent)")
    try:
        call_command("check_db_schema")

        output = capsys.readouterr()
        assert "Database schema matches Django model definitions" in output.out
        assert "Retired index" not in output.err
        assert has_index(index_name)
    finally:
        drop_index(index_name)


@postgres_only
def test_check_db_schema_reports_index_condition_drift(capsys):
    # Same index name, old single-status predicate: present by name, unusable
    # by the live queries. Name-only validation reports "matches"; the
    # definition check must flag it.
    index_name = "idx_requests_processing_target"
    create_request_index_with_old_predicate(index_name)

    try:
        with pytest.raises(SystemExit):
            call_command("check_db_schema", "--dry-run")

        output = capsys.readouterr()
        assert f"Index definition drift in requests: {index_name}" in output.err
        assert f"DROP INDEX CONCURRENTLY IF EXISTS" in output.out
        assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS" in output.out
        # Preview only: the drifted index is untouched.
        assert has_index(index_name)
        assert "'prefilling'" not in (live_index_predicate(index_name) or "")
    finally:
        if "'prefilling'" not in (live_index_predicate(index_name) or ""):
            drop_index(index_name)
            create_request_index(index_name)


@postgres_only
def test_check_db_schema_fix_recreates_drifted_index(capsys):
    index_name = "idx_requests_processing_target"
    create_request_index_with_old_predicate(index_name)

    call_command("check_db_schema", "--fix")

    output = capsys.readouterr()
    assert f"Index definition drift in requests: {index_name}" in output.err
    assert f"DROP INDEX CONCURRENTLY IF EXISTS" in output.out
    assert f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{index_name}"' in output.out
    # The recreated index now carries the multi-status predicate.
    assert "'prefilling'" in (live_index_predicate(index_name) or "")
    assert has_index(index_name)


@postgres_only
def test_check_db_schema_accepts_matching_partial_index_condition(capsys):
    # An index created from the current model definition must NOT be flagged:
    # the canonicalized signatures (predicate printed by pg_get_expr on both
    # sides) have to compare equal.
    index_name = "idx_requests_proc_sendtime"
    drop_index(index_name)
    try:
        create_request_index(index_name)

        call_command("check_db_schema")

        output = capsys.readouterr()
        assert "Database schema matches Django model definitions" in output.out
        assert "Index definition drift" not in output.err
    finally:
        if not has_index(index_name):
            create_request_index(index_name)


@postgres_only
def test_check_db_schema_reports_unique_constraint_definition_drift(capsys):
    # Issue #373: a partial UniqueConstraint that kept its name but changed
    # its column list is "present" for the name check — only the definition
    # check sees that the live index still enforces the old columns.
    create_mappings_unique_with_old_columns()
    try:
        with pytest.raises(SystemExit):
            call_command("check_db_schema", "--dry-run")

        output = capsys.readouterr()
        assert f"Index definition drift in external_model_mappings: {MAPPINGS_UNIQUE}" in output.err
        assert f'DROP INDEX CONCURRENTLY IF EXISTS "{MAPPINGS_UNIQUE}"' in output.out
        assert (
            f'CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "{MAPPINGS_UNIQUE}" '
            'ON "external_model_mappings" ("internal_model_name")'
        ) in output.out
        # Preview only: the drifted constraint is untouched.
        assert index_columns(MAPPINGS_UNIQUE) == ("policy_id", "internal_model_name")
    finally:
        restore_mappings_unique()


@postgres_only
def test_check_db_schema_fix_recreates_drifted_unique_constraint(capsys):
    create_mappings_unique_with_old_columns()

    call_command("check_db_schema", "--fix")

    output = capsys.readouterr()
    assert f"Index definition drift in external_model_mappings: {MAPPINGS_UNIQUE}" in output.err
    assert index_columns(MAPPINGS_UNIQUE) == ("internal_model_name",)
    assert has_index(MAPPINGS_UNIQUE)

    call_command("check_db_schema")
    assert "Database schema matches Django model definitions" in capsys.readouterr().out


@postgres_only
def test_check_db_schema_reports_undeclared_unique_index(capsys):
    create_retired_routes_unique()
    try:
        with pytest.raises(SystemExit):
            call_command("check_db_schema", "--dry-run")

        output = capsys.readouterr()
        assert f"Extra unique index in external_routes: {RETIRED_ROUTES_UNIQUE}" in output.err
        assert f'DROP INDEX CONCURRENTLY IF EXISTS "{RETIRED_ROUTES_UNIQUE}"' in output.out
        # Preview only: the leftover index is untouched.
        assert has_index(RETIRED_ROUTES_UNIQUE)
    finally:
        drop_index(RETIRED_ROUTES_UNIQUE)


@postgres_only
def test_check_db_schema_fix_drops_undeclared_unique_index(capsys):
    create_retired_routes_unique()

    call_command("check_db_schema", "--fix")

    assert f"Extra unique index in external_routes: {RETIRED_ROUTES_UNIQUE}" in capsys.readouterr().err
    assert not has_index(RETIRED_ROUTES_UNIQUE)
    # employee_no itself stays: it is a record column the model still declares.
    assert has_column("external_routes", "employee_no")

    call_command("check_db_schema")
    assert "Database schema matches Django model definitions" in capsys.readouterr().out


@postgres_only
def test_check_db_schema_keeps_unique_together_constraint(capsys):
    # Meta.unique_together is declared too, just not through Meta.constraints:
    # its Django-generated name must not be mistaken for a retired unique.
    together = "departments_dept1_dept2_dept3_dept4_key"
    assert has_index(together)

    call_command("check_db_schema")

    output = capsys.readouterr()
    assert "Extra unique index in departments" not in output.err
    assert has_index(together)
