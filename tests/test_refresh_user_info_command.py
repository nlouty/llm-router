import pytest
from django.core.management import call_command
from django.utils import timezone
from io import StringIO

from router.admission.cmdb import CMDBService
from router.config import APP_CONFIG
from router.models import Department, UserIP, Whitelist
from router.repositories.ips import IPRepository
from router.repositories.user_ips import UserIPRepository


def _enable_cmdb(monkeypatch):
    monkeypatch.setitem(APP_CONFIG, "cmdb", {"enabled": True, "dummy": True})


def _allowed_department():
    return Department.objects.create(dept1="allowed-dept", is_allowed=1)


def _denied_department():
    return Department.objects.create(dept1="denied-dept", is_allowed=0)


def _user_data(ip, department_id, *, employee_no=None, user_charge="lead"):
    return {
        "user_name": f"user_{ip.replace('.', '_')}",
        "user_charge": user_charge,
        "employee_no": employee_no or f"E{ip.split('.')[-1].zfill(5)}",
        "department_id": department_id,
        "vip": True,
    }


def _whitelist(**fields):
    return Whitelist.objects.create(is_allowed=1, update_time=timezone.now(), **fields)


def _run(*args):
    out = StringIO()
    call_command("refresh_user_info", *args, stdout=out)
    return out.getvalue()


@pytest.mark.django_db
def test_refresh_user_info_dry_run(monkeypatch):
    _enable_cmdb(monkeypatch)
    dept = _allowed_department()

    def mock_fetch(self, ip):
        return _user_data(ip, dept.id)

    monkeypatch.setattr(CMDBService, "fetch_user_data", mock_fetch, raising=False)

    # Create an IP to refresh
    IPRepository.get_or_create("127.0.0.1")

    output = _run("--dry-run")

    assert "-- GENERATED SQL COMMANDS --" in output
    assert "INSERT INTO user_ips" in output
    assert "ON CONFLICT (ip_id) WHERE ip_id > 0" in output
    assert "vip = EXCLUDED.vip" in output
    # The generated SQL revives a previously invalidated row like the ORM path does.
    assert "is_valid = EXCLUDED.is_valid" in output
    assert "127_0_0_1" in output
    assert "To run these commands manually against the database:" in output
    assert "psql -h <db_host>" in output
    # An authorized holder is not revoked.
    assert "UPDATE user_ips SET is_valid = false" not in output


@pytest.mark.django_db
def test_refresh_user_info_actual_update(monkeypatch):
    _enable_cmdb(monkeypatch)
    dept = _allowed_department()

    def mock_fetch(self, ip):
        return _user_data(ip, dept.id)

    monkeypatch.setattr(CMDBService, "fetch_user_data", mock_fetch, raising=False)

    # Create an IP
    ip_row, _ = IPRepository.get_or_create("192.168.1.1")

    output = _run()

    user_ip = UserIP.objects.get(ip_id=ip_row.id)
    assert user_ip.user_name == "user_192_168_1_1"
    assert user_ip.vip is True
    assert user_ip.is_valid is True
    assert "Successfully refreshed 192.168.1.1" in output


@pytest.mark.django_db
def test_refresh_user_info_reports_unimplemented_adapter(monkeypatch):
    # The public CMDB adapter leaves fetch_user_data unimplemented.
    _enable_cmdb(monkeypatch)

    IPRepository.get_or_create("10.0.0.1")

    output = _run()

    assert "does not implement 'fetch_user_data(ip) -> dict'" in output
    assert "Implement it in 'router/admission/cmdb.py'" in output

    assert UserIP.objects.filter(ip_id__gt=0).count() == 0


# --- IP-backed rows: deactivation and revival ---


@pytest.mark.django_db
def test_refresh_user_info_ip_without_cmdb_owner_is_deactivated(monkeypatch):
    # The previous holder left. Left valid, the stale row would lend his
    # department (and VIP flag) to whoever sits at the IP now, so the row is
    # revoked in place and kept as a tombstone.
    _enable_cmdb(monkeypatch)
    monkeypatch.setattr(CMDBService, "fetch_user_data", lambda self, ip: None, raising=False)
    ip_row, _ = IPRepository.get_or_create("192.168.1.1")
    UserIP.objects.create(ip_id=ip_row.id, employee_no="E0001", user_name="Alice", department_id=1)

    output = _run("--ip")

    row = UserIP.objects.get(ip_id=ip_row.id)
    assert row.is_valid is False
    # Last known holder stays on the tombstone; admission no longer sees the row.
    assert row.employee_no == "E0001"
    assert UserIPRepository.get_by_ip_id(ip_row.id) is None
    assert "Deactivated 192.168.1.1: no data from CMDB and employee is not whitelisted" in output


@pytest.mark.django_db
@pytest.mark.parametrize("whitelist_field", ["employee_no", "user_name"])
def test_refresh_user_info_ip_without_cmdb_owner_whitelisted_is_kept(monkeypatch, whitelist_field):
    # A whitelist entry must keep rescuing the employee: an invalidated IP row
    # resolves to an identity without employee_no/user_charge, which the
    # request-time whitelist match could no longer see.
    _enable_cmdb(monkeypatch)
    monkeypatch.setattr(CMDBService, "fetch_user_data", lambda self, ip: None, raising=False)
    ip_row, _ = IPRepository.get_or_create("192.168.1.1")
    UserIP.objects.create(ip_id=ip_row.id, employee_no="E0001", user_charge="Alice", department_id=1)
    _whitelist(**{whitelist_field: "E0001" if whitelist_field == "employee_no" else "Alice"})

    output = _run("--ip")

    assert UserIP.objects.get(ip_id=ip_row.id).is_valid is True
    assert "Kept 192.168.1.1: no data from CMDB, employee is whitelisted" in output


@pytest.mark.django_db
def test_refresh_user_info_ip_without_cmdb_owner_and_without_row_creates_nothing(monkeypatch):
    _enable_cmdb(monkeypatch)
    monkeypatch.setattr(CMDBService, "fetch_user_data", lambda self, ip: None, raising=False)
    IPRepository.get_or_create("192.168.1.1")

    output = _run("--ip")

    assert UserIP.objects.filter(ip_id__gt=0).count() == 0
    assert "Skipping 192.168.1.1: no data from CMDB" in output


@pytest.mark.django_db
def test_refresh_user_info_ip_without_cmdb_owner_leaves_invalid_row_alone(monkeypatch):
    _enable_cmdb(monkeypatch)
    monkeypatch.setattr(CMDBService, "fetch_user_data", lambda self, ip: None, raising=False)
    ip_row, _ = IPRepository.get_or_create("192.168.1.1")
    UserIP.objects.create(ip_id=ip_row.id, employee_no="E0001", is_valid=False)

    output = _run("--ip")

    # Not deleted, not revived, not re-reported as a fresh deactivation.
    assert UserIP.objects.get(ip_id=ip_row.id).is_valid is False
    assert "Skipping 192.168.1.1: no data from CMDB" in output
    assert "Deactivated" not in output


@pytest.mark.django_db
def test_refresh_user_info_revives_invalid_ip_row(monkeypatch):
    # Re-admission after a deactivation comes from the next refresh: the
    # upsert sets is_valid = true again once CMDB reports an authorized holder.
    _enable_cmdb(monkeypatch)
    dept = _allowed_department()
    monkeypatch.setattr(CMDBService, "fetch_user_data", lambda self, ip: _user_data(ip, dept.id), raising=False)
    ip_row, _ = IPRepository.get_or_create("192.168.1.1")
    UserIP.objects.create(ip_id=ip_row.id, employee_no="E0001", is_valid=False)

    output = _run("--ip")

    row = UserIP.objects.get(ip_id=ip_row.id)
    assert row.is_valid is True
    assert row.department_id == dept.id
    assert "Successfully refreshed 192.168.1.1" in output


@pytest.mark.django_db
def test_refresh_user_info_ip_denied_department_is_deactivated(monkeypatch):
    # CMDB reports a holder whose department may not use the router and who is
    # not whitelisted: the row is updated to the new holder, then revoked.
    _enable_cmdb(monkeypatch)
    dept = _denied_department()
    monkeypatch.setattr(CMDBService, "fetch_user_data", lambda self, ip: _user_data(ip, dept.id), raising=False)
    ip_row, _ = IPRepository.get_or_create("192.168.1.1")
    UserIP.objects.create(ip_id=ip_row.id, employee_no="E0001", user_name="Alice", department_id=1)

    output = _run("--ip")

    row = UserIP.objects.get(ip_id=ip_row.id)
    assert row.is_valid is False
    # The data is refreshed first, so the tombstone names the actual holder.
    assert row.user_name == "user_192_168_1_1"
    assert row.department_id == dept.id
    assert "Deactivated 192.168.1.1: department is not allowed and employee is not whitelisted" in output


@pytest.mark.django_db
def test_refresh_user_info_ip_denied_department_whitelisted_is_kept(monkeypatch):
    _enable_cmdb(monkeypatch)
    dept = _denied_department()
    monkeypatch.setattr(
        CMDBService,
        "fetch_user_data",
        lambda self, ip: _user_data(ip, dept.id, employee_no="E0001", user_charge="Alice"),
        raising=False,
    )
    _whitelist(user_name="Alice")
    ip_row, _ = IPRepository.get_or_create("192.168.1.1")

    output = _run("--ip")

    assert UserIP.objects.get(ip_id=ip_row.id).is_valid is True
    assert "Successfully refreshed 192.168.1.1" in output


@pytest.mark.django_db
def test_refresh_user_info_ip_unresolvable_department_is_deactivated(monkeypatch):
    # A department id no departments row resolves to is not an allowed one.
    _enable_cmdb(monkeypatch)
    monkeypatch.setattr(CMDBService, "fetch_user_data", lambda self, ip: _user_data(ip, 9999), raising=False)
    ip_row, _ = IPRepository.get_or_create("192.168.1.1")

    output = _run("--ip")

    assert UserIP.objects.get(ip_id=ip_row.id).is_valid is False
    assert "Deactivated 192.168.1.1" in output


# --- API-key-backed rows: deactivation ---


@pytest.mark.django_db
def test_refresh_user_info_apikey_actual_update(monkeypatch):
    # No active IPs, so the IP-backed pass is skipped; only the apikey pass runs.
    _enable_cmdb(monkeypatch)
    dept = _allowed_department()

    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E0001", user_name="old")

    def mock_fetch_by_emp(self, employee_no):
        return {
            "user_name": "Alice",
            "user_charge": "lead",
            "employee_no": employee_no,
            "department_id": dept.id,
            "vip": True,
        }
    monkeypatch.setattr(CMDBService, "fetch_user_data_by_employee_no", mock_fetch_by_emp, raising=False)

    output = _run()

    user_ip = UserIP.objects.get(apikey="key-1")
    assert user_ip.user_name == "Alice"
    assert user_ip.user_charge == "lead"
    assert user_ip.department_id == dept.id
    assert user_ip.vip is True
    assert user_ip.is_valid is True
    # apikey and employee_no stay fixed
    assert user_ip.apikey == "key-1"
    assert user_ip.employee_no == "E0001"
    assert "Successfully refreshed apikey for E0001" in output


@pytest.mark.django_db
def test_refresh_user_info_apikey_dry_run(monkeypatch):
    _enable_cmdb(monkeypatch)
    dept = _allowed_department()

    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E0001")

    def mock_fetch_by_emp(self, employee_no):
        return {
            "user_name": "Alice",
            "user_charge": "lead",
            "employee_no": employee_no,
            "department_id": dept.id,
            "vip": True,
        }
    monkeypatch.setattr(CMDBService, "fetch_user_data_by_employee_no", mock_fetch_by_emp, raising=False)

    output = _run("--dry-run")

    assert "ON CONFLICT (apikey) WHERE apikey <> ''" in output
    assert "vip = EXCLUDED.vip" in output
    assert "is_valid = EXCLUDED.is_valid" in output
    assert "deleted_at = NULL" in output
    assert "'key-1'" in output
    assert "UPDATE user_ips SET is_valid = false" not in output


@pytest.mark.django_db
def test_refresh_user_info_apikey_reports_unimplemented(monkeypatch):
    # IP-backed lookup is implemented (returns no data); apikey-backed lookup is not.
    _enable_cmdb(monkeypatch)

    monkeypatch.setattr(CMDBService, "fetch_user_data", lambda self, ip: None, raising=False)

    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E0001")

    output = _run()

    assert "does not implement 'fetch_user_data_by_employee_no(employee_no) -> dict'" in output
    assert "Implement it in 'router/admission/cmdb.py'" in output


@pytest.mark.django_db
def test_refresh_user_info_apikey_without_cmdb_record_is_deactivated(monkeypatch):
    # A valid key is never re-checked at request time, so an employee who has
    # no CMDB record (any more) and is not whitelisted loses it here.
    _enable_cmdb(monkeypatch)
    monkeypatch.setattr(CMDBService, "fetch_user_data_by_employee_no", lambda self, employee_no: None, raising=False)
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E0001", user_name="Alice", department_id=1)

    output = _run("--apikey")

    row = UserIP.objects.get(apikey="key-1")
    assert row.is_valid is False
    assert row.user_name == "Alice"  # tombstone keeps the last known holder
    assert UserIPRepository.get_active_by_apikey("key-1") is None
    assert "Deactivated apikey for E0001: no data from CMDB and employee is not whitelisted" in output


@pytest.mark.django_db
@pytest.mark.parametrize("whitelist_field", ["employee_no", "user_name"])
def test_refresh_user_info_apikey_without_cmdb_record_whitelisted_is_kept(monkeypatch, whitelist_field):
    # Whitelist-bypass rows (department_id = 0) exist precisely because CMDB
    # has no record for those employees; the refresh must not kill them.
    _enable_cmdb(monkeypatch)
    monkeypatch.setattr(CMDBService, "fetch_user_data_by_employee_no", lambda self, employee_no: None, raising=False)
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E0001", user_charge="Alice", department_id=0)
    _whitelist(**{whitelist_field: "E0001" if whitelist_field == "employee_no" else "Alice"})

    output = _run("--apikey")

    assert UserIP.objects.get(apikey="key-1").is_valid is True
    assert "Kept apikey for E0001: no data from CMDB, employee is whitelisted" in output


@pytest.mark.django_db
def test_refresh_user_info_apikey_denied_department_is_deactivated(monkeypatch):
    _enable_cmdb(monkeypatch)
    denied = _denied_department()
    monkeypatch.setattr(
        CMDBService,
        "fetch_user_data_by_employee_no",
        lambda self, employee_no: {"user_name": "Alice", "user_charge": "lead", "employee_no": employee_no, "department_id": denied.id, "vip": False},
        raising=False,
    )
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E0001", user_name="old", department_id=1)

    output = _run("--apikey")

    row = UserIP.objects.get(apikey="key-1")
    assert row.is_valid is False
    assert row.department_id == denied.id  # refreshed first, then revoked
    assert UserIPRepository.get_active_by_apikey("key-1") is None
    assert "Deactivated apikey for E0001: department is not allowed and employee is not whitelisted" in output


@pytest.mark.django_db
def test_refresh_user_info_apikey_denied_department_whitelisted_is_kept(monkeypatch):
    _enable_cmdb(monkeypatch)
    denied = _denied_department()
    monkeypatch.setattr(
        CMDBService,
        "fetch_user_data_by_employee_no",
        lambda self, employee_no: {"user_name": "Alice", "user_charge": "Alice", "employee_no": employee_no, "department_id": denied.id, "vip": False},
        raising=False,
    )
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E0001", user_name="old")
    _whitelist(user_name="Alice")

    output = _run("--apikey")

    assert UserIP.objects.get(apikey="key-1").is_valid is True
    assert "Successfully refreshed apikey for E0001" in output


@pytest.mark.django_db
def test_refresh_user_info_does_not_resurrect_revoked_apikey(monkeypatch):
    # Only active key rows are walked: a key revoked by hand (DELETE /api/apikey)
    # must not come back because its holder's department happens to be allowed.
    _enable_cmdb(monkeypatch)
    dept = _allowed_department()
    monkeypatch.setattr(
        CMDBService,
        "fetch_user_data_by_employee_no",
        lambda self, employee_no: {"user_name": "Alice", "user_charge": "lead", "employee_no": employee_no, "department_id": dept.id, "vip": False},
        raising=False,
    )
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E0001", is_valid=False)

    output = _run("--apikey")

    assert UserIP.objects.get(apikey="key-1").is_valid is False
    assert "E0001" not in output


# --- pass selection ---


@pytest.mark.django_db
def test_refresh_user_info_apikey_flag_skips_ip_pass(monkeypatch):
    # --apikey refreshes only API-key-backed rows, even with active IPs present.
    _enable_cmdb(monkeypatch)
    dept = _allowed_department()

    def mock_fetch_by_emp(self, employee_no):
        return {
            "user_name": "Alice",
            "user_charge": "lead",
            "employee_no": employee_no,
            "department_id": dept.id,
            "vip": True,
        }

    monkeypatch.setattr(CMDBService, "fetch_user_data_by_employee_no", mock_fetch_by_emp, raising=False)

    IPRepository.get_or_create("192.168.1.1")
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E0001", user_name="old")

    output = _run("--apikey")

    # If the IP pass had run, the dummy adapter's unimplemented fetch_user_data
    # would abort the command before the apikey row was refreshed.
    assert UserIP.objects.get(apikey="key-1").user_name == "Alice"
    assert UserIP.objects.filter(ip_id__gt=0).count() == 0


@pytest.mark.django_db
def test_refresh_user_info_ip_flag_refreshes_all_ips_only(monkeypatch):
    # Bare --ip refreshes every IP-backed row and skips the API-key pass.
    _enable_cmdb(monkeypatch)
    dept = _allowed_department()

    def mock_fetch(self, ip):
        return _user_data(ip, dept.id)

    monkeypatch.setattr(CMDBService, "fetch_user_data", mock_fetch, raising=False)

    IPRepository.get_or_create("192.168.1.1")
    IPRepository.get_or_create("192.168.1.2")
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E0001", user_name="old")

    output = _run("--ip")

    # If the apikey pass had run, the dummy adapter's unimplemented
    # fetch_user_data_by_employee_no would abort the command.
    assert "Successfully refreshed 192.168.1.1" in output
    assert "Successfully refreshed 192.168.1.2" in output
    assert UserIP.objects.filter(ip_id__gt=0).count() == 2
    assert UserIP.objects.get(apikey="key-1").user_name == "old"


@pytest.mark.django_db
def test_refresh_user_info_ip_flag_single_address(monkeypatch):
    _enable_cmdb(monkeypatch)
    dept = _allowed_department()

    def mock_fetch(self, ip):
        return _user_data(ip, dept.id)

    monkeypatch.setattr(CMDBService, "fetch_user_data", mock_fetch, raising=False)

    ip_row, _ = IPRepository.get_or_create("192.168.1.1")
    IPRepository.get_or_create("192.168.1.2")

    output = _run("--ip", "192.168.1.1")

    assert UserIP.objects.get(ip_id=ip_row.id).user_name == "user_192_168_1_1"
    assert UserIP.objects.filter(ip_id__gt=0).count() == 1
    assert "Successfully refreshed 192.168.1.1" in output


@pytest.mark.django_db
def test_refresh_user_info_ip_and_apikey_flags_run_both_passes(monkeypatch):
    _enable_cmdb(monkeypatch)
    dept = _allowed_department()

    def mock_fetch(self, ip):
        return {
            "user_name": "Bob",
            "user_charge": "lead",
            "employee_no": "E0002",
            "department_id": dept.id,
            "vip": False,
        }

    def mock_fetch_by_emp(self, employee_no):
        return {
            "user_name": "Alice",
            "user_charge": "lead",
            "employee_no": employee_no,
            "department_id": dept.id,
            "vip": True,
        }

    monkeypatch.setattr(CMDBService, "fetch_user_data", mock_fetch, raising=False)
    monkeypatch.setattr(CMDBService, "fetch_user_data_by_employee_no", mock_fetch_by_emp, raising=False)

    ip_row, _ = IPRepository.get_or_create("192.168.1.1")
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E0001", user_name="old")

    output = _run("--ip", "--apikey")

    assert UserIP.objects.get(ip_id=ip_row.id).user_name == "Bob"
    assert UserIP.objects.get(apikey="key-1").user_name == "Alice"


# --- robustness and dry-run ---


@pytest.mark.django_db
def test_refresh_user_info_lookup_error_leaves_row_untouched(monkeypatch):
    # Only an explicit None means "no record": an adapter exception skips the
    # row (and the crawl goes on), so a CMDB outage never revokes anybody.
    _enable_cmdb(monkeypatch)
    dept = _allowed_department()

    def fetch(self, ip):
        if ip == "192.168.1.1":
            raise RuntimeError("CMDB unavailable")
        return _user_data(ip, dept.id)

    monkeypatch.setattr(CMDBService, "fetch_user_data", fetch, raising=False)
    ip_row, _ = IPRepository.get_or_create("192.168.1.1")
    IPRepository.get_or_create("192.168.1.2")
    UserIP.objects.create(ip_id=ip_row.id, employee_no="E0001", user_name="Alice")

    output = _run("--ip")

    row = UserIP.objects.get(ip_id=ip_row.id)
    assert row.is_valid is True
    assert row.user_name == "Alice"
    assert "Skipping 192.168.1.1: CMDB lookup failed (RuntimeError: CMDB unavailable)" in output
    assert "Successfully refreshed 192.168.1.2" in output


@pytest.mark.django_db
def test_refresh_user_info_apikey_lookup_error_leaves_key_valid(monkeypatch):
    _enable_cmdb(monkeypatch)

    def fetch(self, employee_no):
        raise RuntimeError("CMDB unavailable")

    monkeypatch.setattr(CMDBService, "fetch_user_data_by_employee_no", fetch, raising=False)
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E0001", department_id=0)

    output = _run("--apikey")

    assert UserIP.objects.get(apikey="key-1").is_valid is True
    assert "Skipping apikey for E0001: CMDB lookup failed (RuntimeError: CMDB unavailable)" in output


@pytest.mark.django_db
def test_refresh_user_info_dry_run_plans_deactivations_without_touching_db(monkeypatch):
    _enable_cmdb(monkeypatch)
    denied = _denied_department()

    def fetch(self, ip):
        if ip == "192.168.1.1":
            return None  # no holder any more
        return _user_data(ip, denied.id)  # holder moved to a denied department

    monkeypatch.setattr(CMDBService, "fetch_user_data", fetch, raising=False)
    ip_row, _ = IPRepository.get_or_create("192.168.1.1")
    ip_row_2, _ = IPRepository.get_or_create("192.168.1.2")
    UserIP.objects.create(ip_id=ip_row.id, employee_no="E0001")

    output = _run("--ip", "--dry-run")

    revoke = "UPDATE user_ips SET is_valid = false"
    # Per-row plans come first, then the generated SQL in execution order.
    assert "Would deactivate 192.168.1.1: no data from CMDB" in output
    assert "Would deactivate 192.168.1.2: department is not allowed" in output
    sql = output[output.index("-- GENERATED SQL COMMANDS --"):]
    assert f"{revoke}, updated_at = '" in sql
    assert f"WHERE ip_id = {ip_row.id} AND deleted_at IS NULL" in sql
    assert f"WHERE ip_id = {ip_row_2.id} AND deleted_at IS NULL" in sql
    # The IP without a holder gets only the revoke — no upsert is planned for it.
    assert f"VALUES ({ip_row.id}, " not in sql
    # For the refreshed holder the upsert (which revives) precedes the revoke.
    assert sql.index("INSERT INTO user_ips") < sql.index(f"WHERE ip_id = {ip_row_2.id} AND deleted_at IS NULL")
    # Nothing applied: the stale row stays valid and the second IP gets no row.
    assert UserIP.objects.get(ip_id=ip_row.id).is_valid is True
    assert UserIP.objects.filter(ip_id=ip_row_2.id).count() == 0


@pytest.mark.django_db
def test_refresh_user_info_apikey_dry_run_plans_deactivation(monkeypatch):
    _enable_cmdb(monkeypatch)
    monkeypatch.setattr(CMDBService, "fetch_user_data_by_employee_no", lambda self, employee_no: None, raising=False)
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E0001")

    output = _run("--apikey", "--dry-run")

    assert "UPDATE user_ips SET is_valid = false, updated_at = '" in output
    assert "WHERE apikey = 'key-1' AND deleted_at IS NULL" in output
    assert "Would deactivate apikey for E0001: no data from CMDB" in output
    assert UserIP.objects.get(apikey="key-1").is_valid is True


@pytest.mark.django_db
def test_refresh_user_info_warns_when_missing_user_info_is_allowed(monkeypatch):
    # With allow_when_user_info_missing = true a deactivated IP-backed row is
    # admitted anonymously, so the command flags the coupling once per run.
    _enable_cmdb(monkeypatch)
    monkeypatch.setattr(CMDBService, "fetch_user_data", lambda self, ip: None, raising=False)
    IPRepository.get_or_create("192.168.1.1")

    monkeypatch.setitem(APP_CONFIG["admission"], "allow_when_user_info_missing", True)
    assert "admission.allow_when_user_info_missing is true" in _run("--ip")

    monkeypatch.setitem(APP_CONFIG["admission"], "allow_when_user_info_missing", False)
    assert "admission.allow_when_user_info_missing is true" not in _run("--ip")
