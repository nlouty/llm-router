# Management Commands

All commands are invoked via `python manage.py <env> <command>`, where `<env>` is `prod` or `test`. The token is required (except for `help`/`--help`) and selects DB port `5431` / `5432` before delegating to Django.

## `init_db`

Verifies DB connectivity and that all required tables exist; exits non-zero if any are missing.

```bash
python manage.py test init_db
```

## `check_db_schema`

Diffs the live PostgreSQL schema against every model in `router/models.py`: missing tables/columns, extra columns, extra defaults, missing auto-increment identity on auto primary keys, NULL/NOT NULL mismatches, type mismatches, single-column unique-constraint mismatches, unique indexes no model declares (leftovers of retired constraints), missing model-declared indexes, and definition drift of declared indexes and partial unique constraints (same name, different column list or `WHERE` condition — reported as "Index definition drift" and recreated by `--fix`, instead of silently staying in place under a name the models still declare).

```bash
python manage.py test check_db_schema --dry-run
python manage.py test check_db_schema --fix
```

Use `--dry-run` first in production. `--fix` emits and executes corrective DDL, including concurrent index creation on PostgreSQL.

## `check_server_health`

Issues HTTP health probes against active servers, updating circuit-breaker state. `--recover-offline` brings passing offline servers back online.

```bash
python manage.py prod check_server_health --recover-offline
python manage.py prod check_server_health --server-id 12
```

## `cleanup_stale_processing`

Flips `processing` rows older than the threshold to `incomplete` with `fail_reason="stale processing"` and decrements upstream workload counters. The default threshold comes from `proxy.stale_processing_minutes` (66 minutes — request timeout plus 5 minutes, issue #305), so a cron run with no arguments never reaps requests that are still within the timeout budget.

```bash
python manage.py prod cleanup_stale_processing
python manage.py prod cleanup_stale_processing --threshold 66 --dry-run
```

## `release_vip_cooldowns`

Demotes VIP servers whose `vip_cooldown` timestamp is older than the configured cooldown period (default 300 seconds). Useful for cron when VIP traffic is idle for long periods.

```bash
python manage.py prod release_vip_cooldowns
python manage.py prod release_vip_cooldowns --cooldown 600 --dry-run
```

## `refresh_user_info`

Refresh `user_ips` table from the CMDB source. Requires `cmdb.enabled` to be true in `config.yaml` and a CMDB adapter that implements the lookup methods in `CMDBService`. The full refresh walks both row kinds:

- **IP-backed rows** (`ip`/`ip_id` fixed, `apikey` empty): iterates active IPs, calls `CMDBService.fetch_user_data(ip) -> dict`.
- **API-key-backed rows** (`apikey`/`employee_no` fixed, `ip_id = 0`): iterates active API-key rows, calls `CMDBService.fetch_user_data_by_employee_no(employee_no) -> dict`.

Both lookups return `user_name`, `user_charge`, `employee_no`, `department_id`, and `vip`; `None` when there is no CMDB record. The public adapter is a dummy, so each pass exits with an explanatory error until an internal adapter provides the corresponding method. Supports dry-run mode to generate SQL without applying changes. Row-kind flags select which passes run: bare `--ip` refreshes every active IP-backed row, `--ip <address>` a single IP-backed address, and `--apikey` every API-key-backed row; with no flags both passes run. The flags compose — `--ip --apikey` behaves like the default full refresh, and `--ip <address> --apikey` refreshes that one address plus the API-key rows.

**Deactivation.** A refresh does not only overwrite fields; it also converges `is_valid` on whether the holder may use the router. After the upsert the row's holder is checked exactly like a key at registration (`AdmissionService.verify_row_authorization`): an allowed department passes, otherwise an active whitelist entry must rescue — `employee_no` against `whitelist.employee_no`, or `user_charge` against `whitelist.user_name`. A row that fails is deactivated in place (`is_valid = false`, kept as a tombstone with the freshly refreshed data, same id). A `None` lookup — no CMDB record for the IP or employee — deactivates the row too, unless the recorded employee is whitelisted (by `employee_no` or `user_charge`): a whitelisted employee must keep the row, because an invalidated IP resolves to an identity without `employee_no`/`user_charge`, which the request-time whitelist match could no longer see, and whitelist-bypass key rows (`department_id = 0`) exist precisely because CMDB has no record for those employees. The two row kinds differ in why deactivation matters:

- **IP-backed rows**: a stale valid row would lend the previous holder's department (and VIP flag) to whoever sits at the IP now. A deactivated row is invisible to identity resolution (`get_by_ip_id` filters `is_valid = true`), so the IP behaves like one CMDB never knew: denied unless whitelisted or `admission.allow_when_user_info_missing` is `true`. **This is why the shipped config sets that toggle to `false`** — with `true`, deactivating an IP row whose holder moved to a denied department would *loosen* access (anonymous admission instead of the department chain's 403), and the command prints a warning to that effect. A deactivated IP row is revived by the next refresh that reports an authorized holder (the upsert sets `is_valid = true` again); a department later granted access is picked up per request for valid rows but needs a refresh for deactivated ones.
- **API-key-backed rows**: a valid key is never re-checked at request time, so this is the only place a key loses validity when its holder leaves CMDB or moves to a department that may not use the router. Only active key rows are walked — a key revoked by hand (`DELETE /api/apikey`) is never resurrected by a refresh; revival is by re-registration.

An adapter exception is not a `None`: the row is skipped with a warning and the crawl continues, so a CMDB outage never deactivates anybody. Dry-run prints a `Would deactivate …` line per affected row and emits the matching `UPDATE user_ips SET is_valid = false … WHERE ip_id = … / apikey = …` after the upsert statement; the generated upserts also carry `is_valid = EXCLUDED.is_valid` so the SQL path revives rows like the ORM path does.

```bash
python manage.py prod refresh_user_info --dry-run
python manage.py prod refresh_user_info --ip            # all IP-backed rows
python manage.py prod refresh_user_info --ip 127.0.0.1  # one IP-backed row
python manage.py prod refresh_user_info --apikey        # all API-key-backed rows
```
