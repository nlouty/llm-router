import json
from datetime import timedelta

import pytest
from cryptography.fernet import Fernet
from django.db import IntegrityError, transaction
from django.utils import timezone

from router.config import APP_CONFIG
from router.models import Department, UserIP, Whitelist
from router.repositories.user_ips import UserIPRepository
from router.repositories.whitelist import WhitelistRepository
from router.admission.cmdb import CMDBService


def _allowed_department() -> Department:
    return Department.objects.create(dept1="allowed-dept", is_allowed=1)


def _post(client, apikey="key-1", employee_no="E001"):
    return client.post(
        "/api/apikey",
        data=json.dumps({"apikey": apikey, "employee_no": employee_no}),
        content_type="application/json",
    )


def _get(client, employee_no="E001"):
    return client.get(f"/api/apikey?employee_no={employee_no}")


def _invalidate(client, employee_no="E001"):
    return client.post(
        "/api/apikey/invalidate",
        data=json.dumps({"employee_no": employee_no}),
        content_type="application/json",
    )


@pytest.mark.django_db
def test_public_cmdb_adapter_returns_404(client):
    response = _post(client)

    assert response.status_code == 404
    assert response.json()["error"] == "API key registration is not implemented"


@pytest.mark.django_db
def test_register_apikey_delegates_write_to_cmdb(client, monkeypatch):
    calls = []
    dept = _allowed_department()

    def fetch_and_save(self, apikey, employee_no):
        calls.append((apikey, employee_no))
        UserIP.objects.create(
            ip_id=0, apikey=apikey, employee_no=employee_no, department_id=dept.id
        )

    monkeypatch.setattr(CMDBService, "fetch_and_save_apikey", fetch_and_save)

    response = _post(client)

    assert response.status_code == 200
    assert response.json() == {
        "code": 200,
        "message": "success",
        "data": {"employee_no": "E001"},
    }
    assert "key-1" not in response.content.decode()
    assert calls == [("key-1", "E001")]
    assert UserIP.objects.filter(apikey="key-1", employee_no="E001").exists()


@pytest.mark.django_db
def test_register_apikey_maps_cmdb_lookup_failure_to_404(client, monkeypatch):
    def fail(self, apikey, employee_no):
        raise LookupError(employee_no)

    monkeypatch.setattr(CMDBService, "fetch_and_save_apikey", fail)

    response = _post(client)

    assert response.status_code == 404
    assert response.json()["error"] == "employee_no not found"


@pytest.mark.django_db
def test_register_apikey_maps_cmdb_failure_to_502(client, monkeypatch):
    def fail(self, apikey, employee_no):
        raise RuntimeError("CMDB unavailable")

    monkeypatch.setattr(CMDBService, "fetch_and_save_apikey", fail)

    response = _post(client)

    assert response.status_code == 502


@pytest.mark.django_db
@pytest.mark.parametrize(
    "body",
    [
        {},
        {"apikey": "", "employee_no": "E001"},
        {"apikey": "key-1", "employee_no": ""},
        {"apikey": 123, "employee_no": "E001"},
    ],
)
def test_register_apikey_validates_body(client, body):
    response = client.post("/api/apikey", data=json.dumps(body), content_type="application/json")

    assert response.status_code == 400


@pytest.mark.django_db
def test_user_ip_credential_constraints():
    UserIP.objects.create(ip_id=10, employee_no="IP-1")
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E001")
    UserIP.objects.create(ip_id=0, apikey="key-2", employee_no="E002")

    with pytest.raises(IntegrityError), transaction.atomic():
        UserIP.objects.create(ip_id=10, employee_no="IP-2")

    with pytest.raises(IntegrityError), transaction.atomic():
        UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E003")

    with pytest.raises(IntegrityError), transaction.atomic():
        UserIP.objects.create(ip_id=11, apikey="both", employee_no="E004")

    with pytest.raises(IntegrityError), transaction.atomic():
        UserIP.objects.create(ip_id=0, apikey="key-3", employee_no="E001")


@pytest.mark.django_db
def test_register_apikey_rejects_duplicate_employee(client):
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E001")

    response = _post(client, apikey="key-2", employee_no="E001")

    assert response.status_code == 409
    assert response.json()["error"] == "employee already has an active apikey"


# --- whitelist bypass (issue #281) ---


@pytest.mark.django_db
def test_whitelisted_employee_registers_without_cmdb(client, monkeypatch):
    def fail(self, apikey, employee_no):
        pytest.fail("CMDB must not be called for a whitelisted employee")

    monkeypatch.setattr(CMDBService, "fetch_and_save_apikey", fail)
    Whitelist.objects.create(
        employee_no="E001", user_name="Alice", is_allowed=1, update_time=timezone.now()
    )

    response = _post(client)

    assert response.status_code == 200
    assert response.json() == {"code": 200, "message": "success", "data": {"employee_no": "E001"}}
    row = UserIP.objects.get(apikey="key-1")
    assert row.employee_no == "E001"
    assert row.ip_id == 0
    assert row.department_id == 0
    assert row.user_name == "Alice"
    assert row.is_valid is True


@pytest.mark.django_db
def test_expired_whitelist_entry_falls_back_to_cmdb(client):
    Whitelist.objects.create(
        employee_no="E001",
        is_allowed=1,
        expire_time=timezone.now() - timedelta(hours=1),
        update_time=timezone.now(),
    )

    response = _post(client)

    assert response.status_code == 404
    assert response.json()["error"] == "API key registration is not implemented"


@pytest.mark.django_db
def test_disallowed_whitelist_entry_falls_back_to_cmdb(client):
    Whitelist.objects.create(employee_no="E001", is_allowed=0, update_time=timezone.now())

    response = _post(client)

    assert response.status_code == 404


@pytest.mark.django_db
def test_whitelisted_employee_still_rejects_duplicate(client):
    Whitelist.objects.create(employee_no="E001", is_allowed=1, update_time=timezone.now())
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E001")

    response = _post(client, apikey="key-2")

    assert response.status_code == 409


@pytest.mark.django_db
def test_get_apikey_returns_masked_preview(client):
    UserIP.objects.create(ip_id=0, apikey="abcdEFGHwxyz", employee_no="E001")

    response = _get(client, "E001")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["employee_no"] == "E001"
    assert data["apikey_preview"] == "abcd…wxyz"
    assert data["is_valid"] is True
    assert "abcdEFGHwxyz" not in response.content.decode()


@pytest.mark.django_db
def test_get_apikey_requires_employee_no(client):
    response = client.get("/api/apikey")

    assert response.status_code == 400


@pytest.mark.django_db
def test_get_apikey_missing_returns_404(client):
    response = _get(client, "E999")

    assert response.status_code == 404


@pytest.mark.django_db
def test_invalidate_apikey_keeps_tombstone_row(client):
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E001")

    response = _invalidate(client, "E001")

    assert response.status_code == 200
    assert response.json()["data"]["employee_no"] == "E001"
    assert UserIPRepository.get_active_apikey_by_employee_no("E001") is None
    # The row survives as a tombstone: historical user_ip_id attribution must
    # keep resolving, and the old key stays known-but-invalid (403, not the
    # unknown-key IP fallback).
    row = UserIP.objects.get(apikey="key-1")
    assert row.is_valid is False
    assert UserIPRepository.get_by_apikey("key-1") == row


@pytest.mark.django_db
def test_invalidate_apikey_missing_returns_404(client):
    response = _invalidate(client, "E999")

    assert response.status_code == 404


@pytest.mark.django_db
def test_invalidate_then_rotate(client, monkeypatch):
    dept = _allowed_department()
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E001", department_id=dept.id)
    _invalidate(client, "E001")

    def fetch_and_save(self, apikey, employee_no):
        UserIP.objects.create(
            ip_id=0, apikey=apikey, employee_no=employee_no, department_id=dept.id
        )

    monkeypatch.setattr(CMDBService, "fetch_and_save_apikey", fetch_and_save)

    response = _post(client, apikey="key-2", employee_no="E001")

    assert response.status_code == 200
    assert UserIP.objects.filter(apikey="key-2", employee_no="E001").exists()
    # The old key stays behind as a tombstone; the new key gets its own row.
    assert UserIP.objects.get(apikey="key-1").is_valid is False


# --- key-string collision check at registration ---


@pytest.mark.django_db
def test_register_apikey_rejects_key_owned_by_another_employee(client):
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E002", is_valid=False)

    response = _post(client, apikey="key-1", employee_no="E001")

    assert response.status_code == 409
    assert response.json()["error"] == "apikey is already registered to another employee"
    # No row mutation: the string keeps its original owner and state.
    row = UserIP.objects.get(apikey="key-1")
    assert row.employee_no == "E002"
    assert row.is_valid is False


@pytest.mark.django_db
def test_register_apikey_revives_same_employee_tombstone(client, monkeypatch):
    def fail(self, apikey, employee_no):
        pytest.fail("CMDB must not be called when the key row already exists")

    monkeypatch.setattr(CMDBService, "fetch_and_save_apikey", fail)
    dept = _allowed_department()
    row = UserIP.objects.create(
        ip_id=0,
        apikey="abcdEFGHwxyz",
        employee_no="E001",
        department_id=dept.id,
        user_name="Alice",
        user_charge="Bob",
    )
    _invalidate(client, "E001")

    response = _post(client, apikey="abcdEFGHwxyz")

    assert response.status_code == 200
    revived = UserIP.objects.get(apikey="abcdEFGHwxyz")
    # Same row revived: historical user_ip_id values keep resolving.
    assert revived.id == row.id
    assert revived.is_valid is True
    assert revived.deleted_at is None
    # Fields are preserved, not blanked by the registration defaults.
    assert revived.user_name == "Alice"
    assert revived.user_charge == "Bob"
    assert UserIPRepository.get_active_apikey_by_employee_no("E001").id == row.id


@pytest.mark.django_db
def test_register_apikey_revives_soft_deleted_row_of_same_employee(client):
    dept = _allowed_department()
    row = UserIP.objects.create(
        ip_id=0, apikey="key-1", employee_no="E001", department_id=dept.id
    )
    row.deleted_at = timezone.now()
    row.save(update_fields=["deleted_at"])

    response = _post(client, apikey="key-1")

    assert response.status_code == 200
    revived = UserIP.objects.get(apikey="key-1")
    assert revived.id == row.id
    assert revived.is_valid is True
    assert revived.deleted_at is None


@pytest.mark.django_db
def test_revive_of_denied_key_returns_403_and_stays_invalid(client):
    dept = Department.objects.create(dept1="denied-dept", is_allowed=0)
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="E001", department_id=dept.id)

    _invalidate(client, "E001")
    response = _post(client)

    assert response.status_code == 403
    assert response.json()["error"] == "department is not allowed and employee is not whitelisted"
    assert UserIP.objects.get(apikey="key-1").is_valid is False


@pytest.mark.django_db
def test_get_apikey_404_after_invalidate_then_returns_revived_row(client):
    UserIP.objects.create(
        ip_id=0, apikey="abcdEFGHwxyz", employee_no="E001", department_id=_allowed_department().id
    )

    assert _get(client, "E001").status_code == 200
    _invalidate(client, "E001")
    assert _get(client, "E001").status_code == 404

    _post(client, apikey="abcdEFGHwxyz")
    response = _get(client, "E001")

    assert response.status_code == 200
    assert response.json()["data"]["apikey_preview"] == "abcd…wxyz"


# --- registration-time department/whitelist verification ---


def _cmdb_saving(department_id, user_charge=""):
    def fetch_and_save(self, apikey, employee_no):
        UserIP.objects.create(
            ip_id=0,
            apikey=apikey,
            employee_no=employee_no,
            department_id=department_id,
            user_charge=user_charge,
        )

    return fetch_and_save


@pytest.mark.django_db
def test_register_apikey_with_denied_department_returns_403_and_invalidates(client, monkeypatch):
    dept = Department.objects.create(dept1="denied-dept", is_allowed=0)
    monkeypatch.setattr(CMDBService, "fetch_and_save_apikey", _cmdb_saving(dept.id))

    response = _post(client)

    assert response.status_code == 403
    assert response.json()["error"] == "department is not allowed and employee is not whitelisted"
    # The row is kept but soft-invalidated: the key exists yet cannot authenticate.
    row = UserIP.objects.get(apikey="key-1", employee_no="E001")
    assert row.is_valid is False
    assert UserIPRepository.get_active_apikey_by_employee_no("E001") is None


@pytest.mark.django_db
def test_register_apikey_with_unresolvable_department_returns_403(client, monkeypatch):
    monkeypatch.setattr(CMDBService, "fetch_and_save_apikey", _cmdb_saving(None))

    response = _post(client)

    assert response.status_code == 403
    assert UserIP.objects.get(apikey="key-1").is_valid is False


@pytest.mark.django_db
def test_register_apikey_denied_department_whitelist_employee_rescued(client, monkeypatch):
    dept = Department.objects.create(dept1="denied-dept", is_allowed=0)
    Whitelist.objects.create(employee_no="E001", is_allowed=1, update_time=timezone.now())
    monkeypatch.setattr(CMDBService, "fetch_and_save_apikey", _cmdb_saving(dept.id))

    response = _post(client)

    assert response.status_code == 200
    assert UserIP.objects.get(apikey="key-1").is_valid is True


@pytest.mark.django_db
def test_register_apikey_denied_department_whitelist_user_charge_rescued(client, monkeypatch):
    dept = Department.objects.create(dept1="denied-dept", is_allowed=0)
    # user_ips.user_charge is matched against whitelist.user_name, not employee_no.
    Whitelist.objects.create(employee_no="E999", user_name="Alice", is_allowed=1, update_time=timezone.now())
    monkeypatch.setattr(
        CMDBService, "fetch_and_save_apikey", _cmdb_saving(dept.id, user_charge="Alice")
    )

    response = _post(client)

    assert response.status_code == 200
    assert UserIP.objects.get(apikey="key-1").is_valid is True


@pytest.mark.django_db
def test_deactivated_employee_slot_can_be_re_registered(client, monkeypatch):
    dept = Department.objects.create(dept1="denied-dept", is_allowed=0)
    allowed = _allowed_department()
    monkeypatch.setattr(CMDBService, "fetch_and_save_apikey", _cmdb_saving(dept.id))
    assert _post(client).status_code == 403

    monkeypatch.setattr(CMDBService, "fetch_and_save_apikey", _cmdb_saving(allowed.id))

    response = _post(client, apikey="key-2")

    assert response.status_code == 200
    assert UserIP.objects.get(apikey="key-2", employee_no="E001").is_valid is True


# --- case-insensitive employee_no (issue #322) ---
# employee_no may contain letters, and stored rows (whitelist, user_ips) may
# use a different case than the API receives.


@pytest.mark.django_db
def test_register_apikey_matches_whitelist_case_insensitively(client, monkeypatch):
    def fail(self, apikey, employee_no):
        pytest.fail("CMDB must not be called for a whitelisted employee")

    monkeypatch.setattr(CMDBService, "fetch_and_save_apikey", fail)
    Whitelist.objects.create(
        employee_no="e001", user_name="Alice", is_allowed=1, update_time=timezone.now()
    )

    response = _post(client, employee_no="E001")

    assert response.status_code == 200
    # The row is stored with the case the API sent, not the whitelist's.
    row = UserIP.objects.get(apikey="key-1")
    assert row.employee_no == "E001"
    assert row.user_name == "Alice"
    assert WhitelistRepository.is_allowed("E001") is True


@pytest.mark.django_db
def test_register_apikey_rejects_duplicate_employee_case_insensitively(client):
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="e001")

    response = _post(client, apikey="key-2", employee_no="E001")

    assert response.status_code == 409
    assert response.json()["error"] == "employee already has an active apikey"


@pytest.mark.django_db
def test_register_apikey_revives_own_key_with_mismatched_case(client, monkeypatch):
    def fail(self, apikey, employee_no):
        pytest.fail("CMDB must not be called when the key row already exists")

    monkeypatch.setattr(CMDBService, "fetch_and_save_apikey", fail)
    row = UserIP.objects.create(
        ip_id=0, apikey="key-1", employee_no="e001", department_id=_allowed_department().id
    )
    _invalidate(client, "e001")

    response = _post(client, apikey="key-1", employee_no="E001")

    assert response.status_code == 200
    revived = UserIP.objects.get(apikey="key-1")
    assert revived.id == row.id
    assert revived.employee_no == "e001"
    assert revived.is_valid is True


@pytest.mark.django_db
def test_get_apikey_matches_employee_no_case_insensitively(client):
    UserIP.objects.create(ip_id=0, apikey="abcdEFGHwxyz", employee_no="e001")

    response = _get(client, "E001")

    assert response.status_code == 200
    assert response.json()["data"]["employee_no"] == "e001"


@pytest.mark.django_db
def test_invalidate_apikey_matches_employee_no_case_insensitively(client):
    UserIP.objects.create(ip_id=0, apikey="key-1", employee_no="e001")

    response = _invalidate(client, "E001")

    assert response.status_code == 200
    assert UserIPRepository.get_active_apikey_by_employee_no("E001") is None


# --- encrypted lookup (issue #335) ---

FERNET_KEY = Fernet.generate_key().decode("utf-8")


def _fernet():
    return Fernet(FERNET_KEY.encode("utf-8"))


def _get_encrypted(client, employee_no="E001", cipher=None):
    token = (cipher or _fernet()).encrypt(employee_no.encode("utf-8")).decode("utf-8")
    return client.get(f"/api/apikey?encrypted_employee_no={token}")


@pytest.mark.django_db
def test_get_apikey_encrypted_returns_roundtrip_encrypted_apikey(client, monkeypatch):
    monkeypatch.setitem(APP_CONFIG, "encryption", {"emp_token_secret_key": FERNET_KEY})
    UserIP.objects.create(ip_id=0, apikey="abcdEFGHwxyz", employee_no="E001")

    response = _get_encrypted(client, "E001")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["employee_no"] == "E001"
    assert data["is_valid"] is True
    # Nullable columns: set by DB defaults in production, None under the SQLite
    # test schema — so assert the fields are carried, not their values.
    assert "created_at" in data
    assert "updated_at" in data
    decrypted = _fernet().decrypt(data["encrypted_apikey"].encode("utf-8")).decode("utf-8")
    assert decrypted == "abcdEFGHwxyz"
    # The plaintext key never travels over the wire.
    assert "abcdEFGHwxyz" not in response.content.decode()
    assert "apikey_preview" not in data


@pytest.mark.django_db
def test_get_apikey_encrypted_missing_employee_returns_404(client, monkeypatch):
    monkeypatch.setitem(APP_CONFIG, "encryption", {"emp_token_secret_key": FERNET_KEY})

    response = _get_encrypted(client, "E999")

    assert response.status_code == 404


@pytest.mark.django_db
def test_get_apikey_encrypted_tampered_token_returns_403(client, monkeypatch):
    monkeypatch.setitem(APP_CONFIG, "encryption", {"emp_token_secret_key": FERNET_KEY})
    token = _fernet().encrypt(b"E001").decode("utf-8")
    tampered = ("A" if token[0] != "A" else "B") + token[1:]

    response = client.get(f"/api/apikey?encrypted_employee_no={tampered}")

    assert response.status_code == 403


@pytest.mark.django_db
def test_get_apikey_encrypted_token_signed_with_other_key_returns_403(client, monkeypatch):
    monkeypatch.setitem(APP_CONFIG, "encryption", {"emp_token_secret_key": FERNET_KEY})

    response = _get_encrypted(client, "E001", cipher=Fernet(Fernet.generate_key()))

    assert response.status_code == 403


@pytest.mark.django_db
def test_get_apikey_rejects_employee_no_and_encrypted_employee_no_together(client, monkeypatch):
    monkeypatch.setitem(APP_CONFIG, "encryption", {"emp_token_secret_key": FERNET_KEY})
    token = _fernet().encrypt(b"E001").decode("utf-8")

    response = client.get(f"/api/apikey?employee_no=E001&encrypted_employee_no={token}")

    assert response.status_code == 400


@pytest.mark.django_db
def test_get_apikey_encrypted_without_configured_key_returns_500(client, monkeypatch):
    monkeypatch.setitem(APP_CONFIG, "encryption", {"emp_token_secret_key": ""})

    response = _get_encrypted(client, "E001")

    assert response.status_code == 500


@pytest.mark.django_db
def test_get_apikey_encrypted_with_malformed_key_returns_500(client, monkeypatch):
    monkeypatch.setitem(APP_CONFIG, "encryption", {"emp_token_secret_key": "not-a-fernet-key"})

    response = _get_encrypted(client, "E001")

    assert response.status_code == 500


@pytest.mark.django_db
def test_get_apikey_encrypted_matches_employee_no_case_insensitively(client, monkeypatch):
    monkeypatch.setitem(APP_CONFIG, "encryption", {"emp_token_secret_key": FERNET_KEY})
    UserIP.objects.create(ip_id=0, apikey="abcdEFGHwxyz", employee_no="e001")

    response = _get_encrypted(client, "E001")

    assert response.status_code == 200
    assert response.json()["data"]["employee_no"] == "e001"


@pytest.mark.django_db
def test_get_apikey_plain_mode_unchanged_when_encryption_configured(client, monkeypatch):
    monkeypatch.setitem(APP_CONFIG, "encryption", {"emp_token_secret_key": FERNET_KEY})
    UserIP.objects.create(ip_id=0, apikey="abcdEFGHwxyz", employee_no="E001")

    response = _get(client, "E001")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["apikey_preview"] == "abcd…wxyz"
    assert "encrypted_apikey" not in data
