# Management Commands

All commands are invoked as `python manage.py <env> <command> [options]`, where `<env>` is `prod` or `test`. The environment is required (except for `help` / `--help`) and selects the default DB port `5431` / `5432` before delegating to Django; an explicit `DB_PORT` is preserved.

Commands that write to the database offer `--dry-run`.

## `init_db`

Verifies database connectivity and that the core tables exist (`ips`, `departments`, `user_ips`, `models`, `requests`, `whitelist`, `servers`, `server_operations`, `mr_live_review`, `daily_mr_review`); exits non-zero if any are missing.

```bash
python manage.py test init_db
```

## `check_db_schema`

Diffs the live PostgreSQL schema against every model in `router/models.py`: missing tables and columns, extra columns and defaults, missing auto-increment identity on auto primary keys, NULL/NOT NULL mismatches, type mismatches, single-column unique-constraint mismatches, unique indexes no model declares, missing model-declared indexes, and definition drift of declared indexes and partial unique constraints (same name, different column list or `WHERE` condition).

```bash
python manage.py test check_db_schema --dry-run   # report only
python manage.py test check_db_schema --fix       # emit and execute the corrective DDL
```

`--fix` creates indexes `CONCURRENTLY` on PostgreSQL and drops the indexes registered as retired in `router/models.py` (`RETIRED_INDEXES`); an undeclared index that is not registered is left alone. Use `--dry-run` first in production.

## `check_server_health`

Probes each active server's `GET <base_url>/<health_path>` and updates its circuit-breaker state. `--recover-offline` also probes offline servers and brings passing ones back online; `--server-id` limits the run to one server.

```bash
python manage.py prod check_server_health --recover-offline
python manage.py prod check_server_health --server-id 12
```

## `cleanup_stale_processing`

Flips `processing` / `prefilling` / `decoding` rows older than the threshold to `incomplete` with `fail_reason="stale processing"` and releases the workload they reserved (servers' `workload`, decoders' `active_tokens`, provider keys' `workload`). The default threshold is `proxy.stale_processing_minutes` (66 minutes — the request timeout plus 5 minutes), so a cron run with no arguments never reaps requests that are still within the timeout budget.

```bash
python manage.py prod cleanup_stale_processing
python manage.py prod cleanup_stale_processing --threshold 66 --dry-run
```

## `correct_workload`

Reconciles `servers.workload` and decoder `active_tokens` against the in-flight `requests` rows, per server row (target strings carrying a `#s<id>` suffix are attributed to that row). Reports every planned change and the in-flight targets that match no active server, and exits non-zero when drift was found without `--fix`.

```bash
python manage.py prod correct_workload                 # report; exit 1 when drift exists
python manage.py prod correct_workload --fix           # persist the corrected counters
python manage.py prod correct_workload --offline       # include offline servers
```

`--fix` and `--dry-run` are mutually exclusive.

## `release_vip_cooldowns`

Demotes VIP servers whose `vip_cooldown` is older than the cooldown period (`vip.cooldown_seconds`, default 300) back to the normal pool. Useful for cron when VIP traffic is idle for long periods, since cooldowns are otherwise only re-evaluated on VIP traffic.

```bash
python manage.py prod release_vip_cooldowns
python manage.py prod release_vip_cooldowns --cooldown 600 --dry-run
```

## `refresh_user_info`

Refreshes `user_ips` from the CMDB source. Requires `cmdb.enabled` and an adapter that implements the lookup methods in `CMDBService`; the shipped adapter is a dummy and exits with an explanatory error. The full refresh walks both row kinds:

- **IP-backed rows** (`ip`/`ip_id` fixed, `apikey` empty): `CMDBService.fetch_user_data(ip) -> dict | None`.
- **API-key-backed rows** (`apikey`/`employee_no` fixed, `ip_id = 0`): `CMDBService.fetch_user_data_by_employee_no(employee_no) -> dict | None`.

Both lookups return `user_name`, `user_charge`, `employee_no`, `department_id` and `vip`; `None` means there is no CMDB record, while an exception skips the row (a CMDB outage never deactivates anybody).

Row-kind flags select which passes run: bare `--ip` refreshes every active IP-backed row, `--ip <address>` a single IP-backed address, `--apikey` every active API-key-backed row; with no flags both passes run, and the flags compose. `--dry-run` prints the SQL (upserts plus planned revokes) without applying it.

```bash
python manage.py prod refresh_user_info --dry-run
python manage.py prod refresh_user_info --ip            # all IP-backed rows
python manage.py prod refresh_user_info --ip 127.0.0.1  # one IP-backed row
python manage.py prod refresh_user_info --apikey        # all API-key-backed rows
```

**Deactivation.** A refresh does not only overwrite fields; it also converges `is_valid` on whether the holder may use the router. After the upsert the row's holder is checked exactly like a key at registration (`AdmissionService.verify_row_authorization`): an allowed department passes, otherwise an active whitelist entry must rescue — `employee_no` against `whitelist.employee_no`, or `user_charge` against `whitelist.user_name`. A row that fails is deactivated in place (`is_valid = false`, kept as a tombstone with the freshly refreshed data, same id). A `None` lookup deactivates the row too, unless the recorded employee is whitelisted (by `employee_no` or `user_charge`): a whitelisted employee must keep the row, because an invalidated IP resolves to an identity without `employee_no`/`user_charge`, which the request-time whitelist match could not see, and whitelist-bypass key rows (`department_id = 0`) exist precisely because CMDB has no record for those employees. The two row kinds differ in why deactivation matters:

- **IP-backed rows**: a stale valid row would lend the previous holder's department (and VIP flag) to whoever sits at the IP now. A deactivated row is invisible to identity resolution (`get_by_ip_id` filters `is_valid = true`), so the IP behaves like one CMDB never knew: denied unless whitelisted or `admission.allow_when_user_info_missing` is `true`. Keep that toggle at `false` when running the refresh — with `true`, deactivating an IP row whose holder moved to a denied department would admit the IP anonymously instead of denying it, and the command prints a warning to that effect. A deactivated IP row is revived by the next refresh that reports an authorized holder; a department later granted access is picked up per request for valid rows but needs a refresh for deactivated ones.
- **API-key-backed rows**: a valid key is never re-checked at request time, so this is the only place a key loses validity when its holder leaves CMDB or moves to a department that may not use the router. Only active key rows are walked — a key revoked by hand (`POST /api/apikey/invalidate`) is never resurrected by a refresh; revival is by re-registration.

Dry-run prints a `Would deactivate …` line per affected row and emits the matching `UPDATE user_ips SET is_valid = false … WHERE ip_id = … / apikey = …` after the upsert statement; the generated upserts also carry `is_valid = EXCLUDED.is_valid` so the SQL path revives rows like the ORM path does.
