import logging

from django.core.management.base import BaseCommand
from django.utils import timezone

from router.admission.checks import AdmissionService
from router.admission.cmdb import CMDBService
from router.config import APP_CONFIG
from router.models import UserIP
from router.repositories.ips import IPRepository
from router.repositories.user_ips import UserIPRepository

logger = logging.getLogger(__name__)

MISSING_REASON = "no data from CMDB and employee is not whitelisted"
DENIED_REASON = "department is not allowed and employee is not whitelisted"


class Command(BaseCommand):
    help = (
        "Refresh user_ips table from CMDB source. Supports dry-run to generate SQL. "
        "A row whose holder is no longer authorized — no CMDB record, or a department "
        "that may not use the router without a whitelist rescue — is deactivated "
        "(is_valid = false, kept as a tombstone)."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Do not update DB, just print the SQL commands.")
        parser.add_argument(
            "--ip",
            nargs="?",
            const="all",
            help="Refresh only IP-backed rows: every active IP when bare, or one address with --ip <address>.",
        )
        parser.add_argument("--apikey", action="store_true", help="Refresh only API-key-backed rows.")

    def handle(self, *args, **options):
        if not APP_CONFIG.get("cmdb", {}).get("enabled", False):
            self.stdout.write(self.style.ERROR("CMDB is not enabled in config.yaml"))
            return

        dry_run = options.get("dry_run")
        ip_filter = options.get("ip")
        apikey_only = bool(options.get("apikey"))
        single_ip = bool(ip_filter) and ip_filter != "all"

        if single_ip:
            ip_rows = [ip for ip in IPRepository.all_active() if ip.ip == ip_filter]
            if not ip_rows:
                self.stdout.write(self.style.WARNING(f"IP {ip_filter} not found or inactive."))
                return
        elif ip_filter or not apikey_only:
            ip_rows = IPRepository.all_active()
        else:
            ip_rows = []

        if ip_rows and APP_CONFIG.get("admission", {}).get("allow_when_user_info_missing", True):
            self.stdout.write(self.style.WARNING(
                "admission.allow_when_user_info_missing is true: a deactivated IP-backed row is "
                "admitted as an anonymous IP instead of being denied — set it to false so that "
                "deactivation actually revokes access."
            ))

        service = CMDBService()
        now = timezone.now().strftime("%Y-%m-%d %H:%M:%S")
        sql_commands = []

        # IP-backed rows: ip / ip_id fixed, apikey empty
        if not self._refresh_ip_backed(service, ip_rows, dry_run, now, sql_commands):
            return

        # API-key-backed rows: apikey / employee_no fixed, ip_id = 0
        # (full refresh with no --ip, or on explicit --apikey request)
        if apikey_only or not ip_filter:
            if not self._refresh_apikey_backed(service, dry_run, now, sql_commands):
                return

        if dry_run and sql_commands:
            self.stdout.write("\n-- GENERATED SQL COMMANDS --")
            for cmd in sql_commands:
                self.stdout.write(cmd)

            self.stdout.write("\n" + "=" * 40)
            self.stdout.write("To run these commands manually against the database:")
            self.stdout.write("1. Save the SQL to a file (e.g., updates.sql)")
            self.stdout.write("2. Run: psql -h <db_host> -p <db_port> -U <user> -d <db_name> -f updates.sql")
            self.stdout.write("=" * 40)
        elif dry_run:
            self.stdout.write("No updates needed or no data found to generate SQL.")

    def _refresh_ip_backed(self, service, ip_rows, dry_run, now_str, sql_commands) -> bool:
        for ip_row in ip_rows:
            try:
                user_data = service.fetch_user_data(ip_row.ip)
            except NotImplementedError:
                self.stdout.write(self.style.ERROR(
                    "CMDBService does not implement 'fetch_user_data(ip) -> dict'. "
                    "Implement it in 'router/admission/cmdb.py' to refresh IP-backed rows."
                ))
                return False
            except Exception as exc:  # noqa: BLE001 — one failed lookup must not abort the crawl
                self._lookup_failed(ip_row.ip, exc)
                continue

            existing = UserIPRepository.get_any_by_ip_id(ip_row.id)

            if not user_data:
                # No holder in CMDB any more. Left valid, the stale row would
                # lend the previous holder's department (and VIP flag) to
                # whoever sits at the IP now, so it is deactivated — unless a
                # whitelist entry still rescues the recorded employee: an IP
                # without a valid row resolves to an identity with no
                # employee_no/user_charge, which the whitelist can no longer
                # match at request time.
                if existing is None or not existing.is_valid:
                    self.stdout.write(f"Skipping {ip_row.ip}: no data from CMDB")
                elif AdmissionService.whitelist_rescues(existing.employee_no, existing.user_charge):
                    self.stdout.write(f"Kept {ip_row.ip}: no data from CMDB, employee is whitelisted")
                else:
                    self._deactivate(existing, ip_row.ip, MISSING_REASON, dry_run, now_str, sql_commands)
                continue

            authorized = AdmissionService.verify_row_authorization(
                user_data.get("department_id"),
                user_data.get("employee_no", ""),
                user_data.get("user_charge", ""),
            )

            if dry_run:
                sql_commands.append(self._generate_ip_upsert_sql(ip_row.id, user_data, now_str))
                if not authorized:
                    # The upsert above revives the row; this revokes it again.
                    self._deactivate(existing or UserIP(ip_id=ip_row.id), ip_row.ip, DENIED_REASON, True, now_str, sql_commands)
                continue

            obj = UserIPRepository.create_or_update(
                ip_id=ip_row.id,
                user_name=user_data.get("user_name", ""),
                user_charge=user_data.get("user_charge", ""),
                employee_no=user_data.get("employee_no", ""),
                department_id=user_data.get("department_id"),
                vip=bool(user_data.get("vip")),
            )
            if authorized:
                self.stdout.write(f"Successfully refreshed {ip_row.ip}")
            else:
                self._deactivate(obj, ip_row.ip, DENIED_REASON, False, now_str, sql_commands)
        return True

    def _refresh_apikey_backed(self, service, dry_run, now_str, sql_commands) -> bool:
        for row in UserIPRepository.all_active_apikeys():
            label = f"apikey for {row.employee_no}"
            try:
                user_data = service.fetch_user_data_by_employee_no(row.employee_no)
            except NotImplementedError:
                self.stdout.write(self.style.ERROR(
                    "CMDBService does not implement 'fetch_user_data_by_employee_no(employee_no) -> dict'. "
                    "Implement it in 'router/admission/cmdb.py' to refresh API-key-backed rows."
                ))
                return False
            except Exception as exc:  # noqa: BLE001 — one failed lookup must not abort the crawl
                self._lookup_failed(label, exc)
                continue

            if not user_data:
                # The employee has no CMDB record. A valid key is never
                # re-checked at request time, so it is revoked here — unless
                # whitelisted: whitelist-bypass rows (department_id = 0) exist
                # precisely because CMDB has no record for those employees.
                if AdmissionService.whitelist_rescues(row.employee_no, row.user_charge):
                    self.stdout.write(f"Kept {label}: no data from CMDB, employee is whitelisted")
                else:
                    self._deactivate(row, label, MISSING_REASON, dry_run, now_str, sql_commands)
                continue

            # employee_no is the row's fixed key (the upsert below keeps it),
            # so the whitelist check runs against the stored value.
            authorized = AdmissionService.verify_row_authorization(
                user_data.get("department_id"),
                row.employee_no,
                user_data.get("user_charge", ""),
            )

            if dry_run:
                sql_commands.append(self._generate_apikey_upsert_sql(row, user_data, now_str))
                if not authorized:
                    self._deactivate(row, label, DENIED_REASON, True, now_str, sql_commands)
                continue

            obj = UserIPRepository.create_or_update_apikey(
                apikey=row.apikey,
                employee_no=row.employee_no,
                user_name=user_data.get("user_name", ""),
                user_charge=user_data.get("user_charge", ""),
                department_id=user_data.get("department_id"),
                vip=bool(user_data.get("vip")),
            )
            if authorized:
                self.stdout.write(f"Successfully refreshed {label}")
            else:
                self._deactivate(obj, label, DENIED_REASON, False, now_str, sql_commands)
        return True

    def _deactivate(self, row: UserIP, label: str, reason: str, dry_run: bool, now_str: str, sql_commands) -> None:
        """Revoke ``row`` (``is_valid = false``, tombstone kept) — or plan it in dry-run mode.

        Dry-run keys the UPDATE by the row's natural key (``ip_id`` or
        ``apikey``) rather than its id, because the row may not exist yet:
        it is created by the upsert statement planned just before.
        """
        if dry_run:
            sql_commands.append(self._generate_deactivate_sql(now_str, ip_id=row.ip_id or None, apikey=row.apikey or None))
            self.stdout.write(self.style.WARNING(f"Would deactivate {label}: {reason}"))
            return
        UserIPRepository.deactivate_by_id(row.id)
        self.stdout.write(self.style.WARNING(f"Deactivated {label}: {reason}"))

    def _lookup_failed(self, label: str, exc: Exception) -> None:
        # Only an explicit ``None`` from the adapter means "no record"; an
        # exception leaves the row untouched so a CMDB outage never revokes
        # anybody.
        logger.exception("CMDB lookup failed for %s", label)
        self.stdout.write(self.style.WARNING(
            f"Skipping {label}: CMDB lookup failed ({type(exc).__name__}: {str(exc)[:200]})"
        ))

    def _generate_ip_upsert_sql(self, ip_id, user_data, now_str):
        user_name = user_data.get("user_name", "").replace("'", "''")
        user_charge = user_data.get("user_charge", "").replace("'", "''")
        employee_no = user_data.get("employee_no", "").replace("'", "''")
        dept_id = user_data.get("department_id")
        dept_val = str(dept_id) if dept_id is not None else "NULL"
        vip = "true" if user_data.get("vip") else "false"

        return (
            f"INSERT INTO user_ips (ip_id, user_name, user_charge, employee_no, department_id, vip, is_valid, created_at, updated_at) "
            f"VALUES ({ip_id}, '{user_name}', '{user_charge}', '{employee_no}', {dept_val}, {vip}, true, '{now_str}', '{now_str}') "
            f"ON CONFLICT (ip_id) WHERE ip_id > 0 DO UPDATE SET "
            f"user_name = EXCLUDED.user_name, "
            f"user_charge = EXCLUDED.user_charge, "
            f"employee_no = EXCLUDED.employee_no, "
            f"department_id = EXCLUDED.department_id, "
            f"vip = EXCLUDED.vip, "
            f"is_valid = EXCLUDED.is_valid, "
            f"updated_at = EXCLUDED.updated_at;\n"
        )

    def _generate_apikey_upsert_sql(self, row, user_data, now_str):
        apikey = row.apikey.replace("'", "''")
        employee_no = row.employee_no.replace("'", "''")
        user_name = user_data.get("user_name", "").replace("'", "''")
        user_charge = user_data.get("user_charge", "").replace("'", "''")
        dept_id = user_data.get("department_id")
        dept_val = str(dept_id) if dept_id is not None else "NULL"
        vip = "true" if user_data.get("vip") else "false"

        return (
            f"INSERT INTO user_ips (ip_id, apikey, employee_no, user_name, user_charge, department_id, vip, is_valid, created_at, updated_at) "
            f"VALUES (0, '{apikey}', '{employee_no}', '{user_name}', '{user_charge}', {dept_val}, {vip}, true, '{now_str}', '{now_str}') "
            f"ON CONFLICT (apikey) WHERE apikey <> '' DO UPDATE SET "
            f"user_name = EXCLUDED.user_name, "
            f"user_charge = EXCLUDED.user_charge, "
            f"department_id = EXCLUDED.department_id, "
            f"vip = EXCLUDED.vip, "
            f"is_valid = EXCLUDED.is_valid, "
            f"deleted_at = NULL, "
            f"updated_at = EXCLUDED.updated_at;\n"
        )

    def _generate_deactivate_sql(self, now_str, *, ip_id=None, apikey=None):
        where = f"ip_id = {int(ip_id)}" if ip_id else f"apikey = '{apikey.replace(chr(39), chr(39) * 2)}'"
        return f"UPDATE user_ips SET is_valid = false, updated_at = '{now_str}' WHERE {where} AND deleted_at IS NULL;\n"
