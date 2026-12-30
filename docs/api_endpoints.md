# API Endpoints

All endpoints are served by the same gunicorn process as the proxy. Management and statistics endpoints live under `/api/`; the proxied LLM API lives under `/v1/`.

## Conventions

- **Response envelope.** Management and statistics endpoints return JSON with a `code` field mirroring the HTTP status (`200` on success) and either the payload (`data`, or endpoint-specific fields such as `total_count`) or an `error` message. File downloads and the proxied `/v1/*` responses are the exceptions: they return the file or the upstream's body verbatim.
- **Authentication.** The management API is unauthenticated and intended for an internal network; do not expose it to untrusted callers.
- **Time ranges.** Statistics endpoints require Beijing-local query parameters:

  ```text
  start_time=YYYY-MM-DD HH:mm:ss
  end_time=YYYY-MM-DD HH:mm:ss
  ```

  The range is inclusive. Bucketed endpoints choose granularity automatically: hour for ranges up to 2 days, day for up to 31 days, month for longer ranges. Missing or invalid parameters return HTTP 400 (`{"code": 400, "error": "..."}`); an unknown `model_name` returns HTTP 404.
- **Internal rows.** Internal routing-LLM calls are recorded with `ip_id = 0` and excluded from every statistic.
- **`zone` filter.** Every statistics endpoint accepts an optional `zone` parameter, matched case-insensitively and exactly against `requests.zone` (`green` matches `GREEN`); valid values are `GREEN` / `YELLOW`.
- **`provider` filter.** Every statistics endpoint accepts an optional `provider` parameter: `provider=internal` keeps only requests served by the `servers` table (self-hosted); any other value is an `external_routes.name` label — e.g. `provider=Turing` — matched case-insensitively (surrounding whitespace ignored) against the `external:<provider>:` prefix of `requests.router_result`. A row counts for the resource that actually served it (backup overflow and forced rules included), whatever its `zone`; an unknown label yields empty results. The parameter combines with `zone`; without it every row a model served is counted.

## Health

```http
GET /healthy
```

Returns `200` with `{"status": "healthy"}` when the app and database are healthy, `503` with `{"status": "unhealthy"}` when the database check fails.

## Proxy

```http
ANY /v1/<path>
```

All `/v1/*` requests are proxied to an online upstream server. The router preserves the incoming path and query string and appends them to the selected server `base_url`. The allow-list covers `chat/completions`, `models` and `embeddings`; other paths get `501`.

Request handling includes:

- client IP creation from `X-Forwarded-For` or `REMOTE_ADDR`, identity from `Authorization: Bearer <apikey>` or the IP
- permission checks through `user_ips`, `departments` and `whitelist`
- opencode version blocking
- JSON body parsing, `max_tokens` defaulting (sent on both `max_tokens` and `max_completion_tokens`), streaming `include_usage` injection
- exact `model: auto` and concrete-model auto routing, normal-port small-request routing and forced sessions
- VIP-channel eligibility and pool scaling
- retry, circuit breaker, workload accounting and request lifecycle logging
- external-provider routing by the resolved model's policy: `primary` — the provider is the only service — forwards every request (model name and API key rewritten; the key is the one holding the conversation's prefix, else the least-loaded); `backup` forwards new conversations (prefix hit rate below 50 %) once the model's in-flight workload exceeds 70 % of its designed workload and keeps continuations where their cache lives; a forced rule (`external.forced_rules`, e.g. all GREEN-zone traffic) forwards regardless; `never` and names without a policy serve internally. `model: auto` routes internally first and the resolved model's policy then applies; VIP-port requests always stay internal.

```bash
curl -i http://localhost:8001/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"test-model","messages":[{"role":"user","content":"hi"}]}'

curl -i http://localhost:8001/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Summarize this design risk"}]}'
```

Per attempt the router records on the `requests` row: `target_pod_ip` (selected server target string, or `<base_url>#k<id>` for a provider key), `attempt_count`, `prefix_cache` (match ratio of the recorded prefix-cache entry) and `last_match` (the request id whose cached entry produced `prefix_cache`) — for an external request, the chosen key's own entry, or `0` / `NULL` when the key was not picked by prefix affinity. The pair is written at dispatch; the cache entries it describes are written only after a successful upstream response. Candidates are filtered by model, VIP pool, online state, soft delete and circuit-breaker state — never by estimated request size (`servers.context_window` only gates the context-overflow retry). See [Database Schema](database_schema.md#requests).

### `GET /v1/models`

Answered locally by the gateway with a per-caller, per-port capability payload. It reflects the caller's client IP and identity (Bearer apikey when present):

- `data[].id`: model name, plus a synthetic `auto` entry for the auto-routing entrance.
- `data[].max_context`: largest `servers.context_window` among the model's online servers (`null` = unlimited). For `auto`, the smallest such value among all models auto may redirect to, so the advertised ceiling holds whichever target auto picks.
- `data[].max_output_tokens`: output-token ceiling enforced by admission (`models.max_tokens`; `auto_max_tokens` for `auto`).
- `data[].concurrent_limit`: concurrency ceiling admission enforces right now (base `concurrent_limit`, ×4 during the off-peak boost window); `null` when there is no ceiling — the VIP port, or a VIP identity (`user_ips.vip`). Concurrency is counted per employee: in-flight requests on any of his `user_ips` rows or from his bound IPs share one bucket; anonymous traffic is counted per client IP.
- Top-level `ip`, and `employee_no` when the identity resolved.

A model whose external policy is `primary` is served only by its provider, so the normal-port list shows it as that provider's for every caller (owned_by `external:{provider}`, null capability limits), shadowing the internal entry; models with a `backup` or `never` policy keep their gateway entry, and `auto` is kept. The VIP-port list stays internal-only. Gateway internals (port, VIP channel state, boost window) are not exposed. Deprecated models (`models.deprecation` set) are hidden on the normal port but listed on the VIP port. The response is OpenAI-compatible (`object: "list"`) so existing clients keep working. Other methods on `/v1/models` are proxied to a random online routable server.

```bash
curl -i http://localhost:8001/v1/models
```

```json
{
  "object": "list",
  "data": [
    {
      "id": "model-a",
      "object": "model",
      "created": 0,
      "owned_by": "gateway",
      "max_context": 200000,
      "max_output_tokens": 20480,
      "concurrent_limit": 3
    },
    {
      "id": "auto",
      "object": "model",
      "created": 0,
      "owned_by": "gateway",
      "max_context": 200000,
      "max_output_tokens": 40000,
      "concurrent_limit": 6
    }
  ],
  "ip": "10.0.0.1"
}
```

## Statistics APIs

| Endpoint | Method | Required params | Optional params | Description |
|---|---|---|---|---|
| `/api/request_stats` | GET | `start_time`, `end_time` | `zone`, `provider` | Distinct successful requesting IP count (`total_count`). |
| `/api/total_request_count` | GET | `start_time`, `end_time` | `zone`, `provider` | Successful request count (`total_count`). |
| `/api/input_token` | GET | `start_time`, `end_time` | `model_name` (omit or `total` for all models); `zone`, `provider` | Sum of input tokens with cache hit/miss breakdown. |
| `/api/output_token` | GET | `start_time`, `end_time` | `model_name`; `zone`, `provider` | Sum of output tokens. |
| `/api/token_summary` | GET | `start_time`, `end_time` | `model_name`; `zone`, `provider` | Token summary: a single aggregate for ranges ≤ 2 days, bucketed `stats` otherwise, each with `hit_rate`. |
| `/api/model_request_stats` | GET | `start_time`, `end_time`, `model_name` | `zone`, `provider` | Successful request count for one model. |
| `/api/all_model_request_stats` | GET | `start_time`, `end_time` | `model_name`; `zone`, `provider` | Successful request counts grouped by model, or one model when provided. |
| `/api/request_time_stats` | GET | `start_time`, `end_time` | `zone`, `provider` | Average latency series for all models. |
| `/api/model_request_time_stats` | GET | `start_time`, `end_time`, `model_name` | `zone`, `provider` | Average latency series for one model. |
| `/api/model_request_count_by_period` | GET | `start_time`, `end_time` | `model_name` (omit for all); `zone`, `provider` | Bucketed successful request count, optionally filtered by model. |
| `/api/model_ip_count_by_period` | GET | `start_time`, `end_time` | `model_name` (omit for all); `zone`, `provider` | Bucketed distinct IP count, optionally filtered by model. |
| `/api/model_latency_boxplot` | GET | `start_time`, `end_time`, `model_names` (comma list) | `zone`, `provider` | Per-model, per-bucket latency boxes `[min, Q1, median, Q3, max]` with over-limit counts and ratios. Drops latencies above 890 s from the quartiles and trims the top 1 %. |
| `/api/model_latency_stats` | GET | `start_time`, `end_time`, `model_names` (comma list) | `zone`, `provider` | Per-model latency percentile map (`100%` / `99%` / `95%` / `90%` / `75%` / `50%` / `25%` / `0%`) over the whole range. No bucketing, no 890 s drop, no trim. |
| `/api/user_agent_stats` | GET | `start_time`, `end_time` | `employee` (employee number); `zone`, `provider` | Successful request counts grouped by raw `user_agent`, `{user_agent: count}`, descending. |
| `/api/user_agent_usage_stats` | GET | `start_time`, `end_time` | `zone`, `provider` | Per-`user_agent` token sums, distinct user count and request count. |
| `/api/user_token_stats` | GET | `start_time`, `end_time` | `user_agent` (case-insensitive substring); `zone`, `provider` | Per-user (employee number) token sums. |
| `/api/non_ok_requests` | GET | `start_time`, `end_time` | `zone`, `provider` | All request columns for rows whose `status` is not `"200 OK"`, enriched with ip / model / employee / name. |
| `/api/access_stats_by_department` | GET | `start_time`, `end_time` | `dept1`–`dept4`, `employee_no`, `user_name`, `ip` (multi-valued), `zone`, `provider` | Successful requests aggregated by `<employee_no, ip>` with token usage. |

```bash
curl 'http://localhost:8001/api/model_request_count_by_period?model_name=test-model&start_time=2026-06-01%2000:00:00&end_time=2026-06-02%2023:59:59'
curl 'http://localhost:8001/api/model_latency_stats?model_names=test-model,test-model-b&start_time=2026-06-01%2000:00:00&end_time=2026-06-30%2023:59:59&provider=internal'
```

### Input token cache statistics

`/api/input_token` returns prefix-cache statistics alongside total input tokens: `total_input_tokens` (sum of `input_token_cnt`), `cache_hit` (sum of `final_prefix_cache`) and `cache_miss` (`total_input_tokens - cache_hit`). With a `model_name` the response also carries `model_name`.

```json
{
  "code": 200,
  "total_input_tokens": 1250000,
  "cache_hit": 280000,
  "cache_miss": 970000
}
```

### User agent usage statistics

```http
GET /api/user_agent_usage_stats?start_time=...&end_time=...
```

Aggregates successful external requests in the range by raw `user_agent`. Per agent: `input_token_cnt`, `output_token_cnt`, `final_prefix_cache`, `user_count` (distinct users, deduplicated by resolved employee number — the apikey row's first, then the IP's `user_ips` row, else `"stale"`) and `request_count`.

```json
{
  "code": 200,
  "start_time": "2026-06-24 00:00:00",
  "end_time": "2026-06-25 23:59:59",
  "stats": {
    "opencode/1.2.3": {
      "input_token_cnt": 1250000,
      "output_token_cnt": 380000,
      "final_prefix_cache": 940000,
      "user_count": 12,
      "request_count": 1520
    }
  }
}
```

### User token statistics

```http
GET /api/user_token_stats?start_time=...&end_time=...[&user_agent=opencode]
```

Per-user token sums (`input_token_cnt`, `output_token_cnt`, `final_prefix_cache`), where a user is the resolved employee number as above. `user_agent` is an optional case-insensitive substring filter.

```json
{
  "code": 200,
  "start_time": "2026-06-24 00:00:00",
  "end_time": "2026-06-25 23:59:59",
  "user_agent": "opencode",
  "stats": {
    "EMP001": {"input_token_cnt": 1250000, "output_token_cnt": 380000, "final_prefix_cache": 940000}
  }
}
```

### Non-OK requests

```http
GET /api/non_ok_requests?start_time=...&end_time=...
```

Returns requests in the range (`send_time`) whose `status` is not `"200 OK"` (rows with `status = NULL` included), ordered by `send_time` descending. Each record includes every `requests` column verbatim, enriched with `ip` (from `ips`), `model_name` (from `models`) and `employee_no` / `user_name` (resolved from the request's apikey row first, then the IP's valid `user_ips` row; empty strings when unresolved). Datetime columns are rendered in Beijing time as `YYYY-MM-DD HH:mm:ss`.

```json
{
  "code": 200,
  "start_time": "2026-06-24 00:00:00",
  "end_time": "2026-06-25 23:59:59",
  "total": 1,
  "data": [
    {
      "id": 105001,
      "user_ip_id": 12,
      "vip": false,
      "ip_id": 34,
      "send_time": "2026-06-24 12:30:05",
      "end_time": "2026-06-24 12:30:06",
      "latency": 1234,
      "ttft": 210,
      "model_id": 7,
      "input_token_cnt": 128,
      "output_token_cnt": 64,
      "task_status": "failed",
      "status": "500 Internal Server Error",
      "fail_reason": "upstream error",
      "is_stream": true,
      "user_agent": "opencode/1.2.3",
      "target_pod_ip": "http://10.0.0.20:8000",
      "attempt_count": 2,
      "prefix_cache": 0.5,
      "final_prefix_cache": 96,
      "last_match": null,
      "router_result": "auto:model-a",
      "estimate_tokens": 256,
      "model_choosing_latency": 35,
      "prefill_latency": 400,
      "decode_latency": 834,
      "session": "sess-abc123",
      "zone": "YELLOW",
      "vllm_id": "P: req-p1 -- D: req-d1",
      "created_at": "2026-06-24 12:30:05",
      "updated_at": "2026-06-24 12:30:06",
      "deleted_at": null,
      "ip": "192.168.1.100",
      "model_name": "test-model",
      "employee_no": "EMP001",
      "user_name": "张三"
    }
  ]
}
```

## Model catalog

```http
GET /api/models
GET /api/model_online_list
GET /api/model_info?model_name=<name>
```

`/api/models` returns all model rows with `id`, `model_name` and `concurrent_limit`.

`/api/model_online_list` returns the models the router can serve right now: models backed by at least one online server, plus models with an external policy (`mode` not `never`) whose provider has at least one active key — a `primary` model has no servers at all and stays selectable on the dashboard. A model with only offline or deleted servers, or whose provider keys are all deactivated, is not listed; `deprecation` is not considered.

`/api/model_info` returns `model_name` and `concurrent_limit` for a single model, or `404` when it is not found.

## Download

```http
GET /api/download/ai_assistant
```

Downloads `/home/AI_Assistant/AI_Assistant.exe` as `application/octet-stream`; `404` when the file is missing.

## Whitelist

### Update

```http
POST /api/whitelist/update
```

Upserts a whitelist entry by `employee_no`.

```bash
curl -i -X POST http://localhost:8001/api/whitelist/update \
  -H 'Content-Type: application/json' \
  -d '{"employee_no":"E001","is_allowed":1,"expire_time":"2026-12-31 23:59:59"}'
```

`is_allowed` must be `0` or `1`. Optional `user_name` sets the person-in-charge name matched against `user_ips.user_charge` by admission. `expire_time` is the entry's due time: the entry only grants access **before** this time. It accepts ISO 8601 or `YYYY-MM-DD HH:MM:SS` (router timezone when no offset is given). Omitting the field keeps the stored value; sending an empty value clears it (never expires); an unparseable datetime returns HTTP 400.

### List

```http
GET /api/whitelist/list[?page=1&page_size=10]
```

Retrieves whitelist entries ordered by `update_time` descending. With both `page` and `page_size` (`page_size` ≤ 100) the response is paginated and carries `total`, `page` and `page_size`; otherwise all records are returned with `total`.

```json
{
  "code": 200,
  "data": [
    {"id": 1, "employee_no": "E001", "user_name": "张三", "is_allowed": 1, "expire_time": "2026-12-31 23:59:59", "update_time": "2026-06-25 10:00:00"}
  ],
  "total": 50,
  "page": 1,
  "page_size": 10
}
```

## API keys

### Registration

```http
POST /api/apikey
```

Registers an employee API key. Keys are never returned in plaintext; the only response field carrying key material is the Fernet-encrypted `encrypted_apikey` of the encrypted lookup below.

```bash
curl -i -X POST http://localhost:8001/api/apikey \
  -H 'Content-Type: application/json' \
  -d '{"apikey":"employee-key","employee_no":"E001"}'
```

Processing order:

1. `employee_no` with an active apikey → HTTP 409 (`employee already has an active apikey`).
2. The key string is checked against every `user_ips` key row ever stored (valid, invalidated or soft-deleted). A row owned by a different `employee_no` is a collision → HTTP 409 (`apikey is already registered to another employee`). A row owned by the same employee means a known key is re-registered: it is revived in place (`is_valid = true`, `deleted_at` cleared, same row id) and re-verified like a fresh registration.
3. A new key string for an employee with an active (unexpired) whitelist entry bypasses CMDB: the `user_ips` key row is inserted directly with `department_id = 0` and the whitelist `user_name`. The CMDB sync overwrites the department once it can resolve one. Such a row is re-checked against the whitelist on every proxy request: once no entry rescues it any more it is deactivated and refused.
4. Otherwise the lookup and all database writes are delegated to `CMDBService.fetch_and_save_apikey(apikey, employee_no)`. The shipped public adapter does not implement it, so the endpoint returns HTTP 404 for non-whitelisted employees until an internal adapter is configured (`cmdb.enabled`).
5. After the CMDB write the saved row is verified: an allowed department passes; a denied or unresolvable department is rescued only by the whitelist (`employee_no` against `whitelist.employee_no`, or `user_charge` against `whitelist.user_name`; allowed and unexpired entries only). When both fail the row is kept with `is_valid = false` and the endpoint responds HTTP 403.

`employee_no` matching is case-insensitive.

```json
{"code": 200, "message": "success", "data": {"employee_no": "E001"}}
```

```json
{"code": 409, "error": "employee already has an active apikey"}
{"code": 409, "error": "apikey is already registered to another employee"}
{"code": 403, "error": "department is not allowed and employee is not whitelisted"}
```

**Use at proxy time.** `Authorization: Bearer <apikey>` is resolved against active `user_ips` key rows. A valid key authorizes the request on its own (it skips the VIP-port gate and the permission check), except a `department_id = 0` whitelist-bypass row, whose whitelist entry is re-checked on every request. A key whose row exists but has `is_valid = false` is refused with HTTP 403 (`invalid_apikey`); it does not fall back to IP-based admission. Unknown keys (no row at all) fall back to the IP identity and normal admission.

### Lookup

```http
GET /api/apikey?employee_no=E001
GET /api/apikey?encrypted_employee_no=<fernet-token>
```

Looks up a single employee's active apikey. Exactly one of `employee_no` or `encrypted_employee_no` is required; neither or both returns HTTP 400; an unknown employee returns HTTP 404.

**Plain mode** never returns the key — only a masked preview of its first and last four characters:

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "employee_no": "E001",
    "apikey_preview": "abcd…wxyz",
    "is_valid": true,
    "created_at": "2026-08-05T06:42:47+00:00",
    "updated_at": "2026-08-05T06:42:47+00:00"
  }
}
```

**Encrypted mode** is the variant for untrusted callers: `encrypted_employee_no` is a Fernet token of the employee number produced by the caller with the shared key `encryption.emp_token_secret_key` (see [Configuration](configuration.md#encryption)). The router decrypts it locally — Fernet packs AES encryption plus HMAC verification into one primitive, so tampered ciphertext or a token signed with a different key fails verification and returns HTTP 403 — and answers with the active apikey **Fernet-encrypted under the same key** as `encrypted_apikey`, readable only by holders of the shared key. The token's embedded timestamp is not validated (`decrypt` runs without `ttl`), so clock drift between the two sides never rejects a legitimate request. An unset or malformed shared key returns HTTP 500. Fernet encryption is randomized, so `encrypted_apikey` differs on every call.

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "employee_no": "E001",
    "encrypted_apikey": "gAAAAABk…",
    "is_valid": true,
    "created_at": "2026-08-05T06:42:47+00:00",
    "updated_at": "2026-08-05T06:42:47+00:00"
  }
}
```

### Invalidation

```http
POST /api/apikey/invalidate
```

Invalidates an employee's active apikey. The row is kept as a tombstone (`is_valid = false`, same row id) so historical `requests.user_ip_id` values keep resolving the employee in statistics, and a client still presenting the key is refused with HTTP 403 (`invalid_apikey`) rather than falling back to IP-based admission. The per-employee slot is released so a new key can be registered; re-registering the same key string revives the tombstone.

```bash
curl -i -X POST http://localhost:8001/api/apikey/invalidate \
  -H 'Content-Type: application/json' \
  -d '{"employee_no":"E001"}'
```

```json
{"code": 200, "message": "success", "data": {"employee_no": "E001"}}
```

HTTP 404 when the employee has no active apikey.

## IP list with user info

```http
GET /api/ip/list[?page=1&page_size=10][&employee_no=...][&ip=...]
```

Retrieves IP addresses with associated user and department information. Filters are partial, case-insensitive matches on `employee_no` and `ip`. With both `page` and `page_size` (`page_size` ≤ 100) the response is paginated (`total`, `page`, `page_size`); otherwise all matching records are returned with `total`. Results are ordered by IP id ascending. IPs without associated user records have empty user and department fields. `concurrent_multiplier` is reported for compatibility and has no effect on admission.

```json
{
  "code": 200,
  "data": [
    {
      "id": 1,
      "ip": "192.168.1.100",
      "concurrent_multiplier": 1.0,
      "vip": false,
      "employee_no": "EMP001",
      "user_name": "张三",
      "user_charge": "产品经理",
      "dept1": "技术部",
      "dept2": "研发中心",
      "dept3": "后端组",
      "dept4": "平台研发"
    }
  ],
  "total": 50,
  "page": 1,
  "page_size": 10
}
```

## Refresh user info

```http
POST /api/refresh_user_info
```

Starts the CMDB user refresh flow in a background thread (the same crawl as `manage.py refresh_user_info`). Requires `cmdb.enabled: true`; otherwise returns `403`.

## Add server

```http
POST /api/add_server
```

Registers one or more upstream servers. The endpoint verifies that `<base_url>/models` advertises the requested `model_name` before persisting the row; `base_url` must end with `/v1`. Every operation is logged to `server_operations`.

Single request body:

```json
{"base_url": "http://10.1.2.3:8000/v1", "model_name": "gpt-3.5-turbo"}
```

Optional fields:

- `role` / `group_id` — PD-disaggregation role (`mixed`, `prefiller`, `prefix-prefiller`, `decoder`) and its cluster group (`prefix-prefiller` requires `group_id`).
- `model_path` — tokenizer artifact location for the model.
- `api_key` — for servers managed by an external system that only accept one specific key. When set, the router authenticates upstream sends to this server (including the verification GET and health probes) with this key instead of the client's `Authorization` header. The response echoes it masked (`sk-1…wxyz`); the raw key is stored on the `servers` row.

A list payload registers several servers in one call; items succeed or fail independently. Rows are unique per `(model_name, base_url, api_key)`: several rows may share a `base_url` when each `api_key` dispatches to a different backend. Duplicate `base_url` values within a single request are rejected before any operation row is created; an existing tuple is rejected as well.

## Department access statistics

```http
GET /api/access_stats_by_department
GET /api/access_stats_by_department/export
```

Aggregates successful requests by `<employee_no, ip>` with token usage, joined with the resolved user's and department's information, sorted by `access_count` descending. The export returns the same rows as a CSV (UTF-8 with BOM, file name `access_stats_{start}_{end}.csv`, no pagination).

Employee number resolution priority: the employee number of the apikey used by the request (`requests.user_ip_id` → an apikey-backed `user_ips` row); else the employee number of the request IP's `user_ips` row; else the literal `"stale"`.

Query parameters:

- `start_time`, `end_time` (required, Beijing time).
- `dept1`–`dept4` (optional; `all` or omitted includes all). Exact matches combined with AND.
- `employee_no`, `user_name`, `ip` (optional; exact match). Each supports multiple values via comma-separated (`employee_no=EMP001,EMP002`) or repeated parameters (`employee_no=EMP001&employee_no=EMP002`); values are combined with OR.
- `zone`, `provider` (optional, as for every statistics endpoint).

```bash
curl 'http://localhost:8001/api/access_stats_by_department?start_time=2026-06-24%2000:00:00&end_time=2026-06-25%2023:59:59&dept1=技术部&employee_no=EMP001,EMP002'
curl 'http://localhost:8001/api/access_stats_by_department/export?start_time=2026-06-24%2000:00:00&end_time=2026-06-25%2023:59:59' -o access_stats.csv
```

```json
{
  "code": 200,
  "data": [
    {
      "ip": "192.168.1.100",
      "access_count": 1520,
      "input_token": 1250000,
      "output_token": 380000,
      "prefix_cache": 940000,
      "user_name": "张三",
      "user_charge": "王五",
      "employee_no": "EMP001",
      "ip_employee_no": "EMP001",
      "dept1": "技术部",
      "dept2": "研发中心",
      "dept3": "后端组",
      "dept4": "平台研发"
    }
  ],
  "total": 1,
  "start_time": "2026-06-24 00:00:00",
  "end_time": "2026-06-25 23:59:59"
}
```

Fields: `ip`, `access_count`, `input_token` (`input_token_cnt`), `output_token` (`output_token_cnt`), `prefix_cache` (`final_prefix_cache`), `user_name`, `user_charge` (asset charge person), `employee_no` (resolved: apikey's → IP's → `stale`), `ip_employee_no` (the IP's `user_ips` row, to verify whether apikey and IP belong to the same person), `dept1`–`dept4` (hierarchy of the resolved employee). Rows are keyed by `(employee_no, ip)`, so one IP can appear in several rows. The IP's `user_ips` row must be valid and non-deleted to contribute `ip_employee_no` or act as the fallback; a soft-deleted apikey row is treated as "apikey does not exist".

CSV columns: `IP地址`, `访问次数`, `输入Token`, `输出Token`, `用户姓名`, `资产挂账人`, `员工工号`, `一级部门`, `二级部门`, `三级部门`, `四级部门`, `IP工号`, `前缀缓存Token`.

### Department cascade

```http
GET /api/department/cascade[?start_time=...&end_time=...]
```

Returns the department hierarchy as nested `{value, label, children}` options for cascading selectors, sorted alphabetically at each level; empty department fields are excluded. Without time parameters every valid department is returned; with them, only departments whose IPs have successful requests in the range.

## Concurrent multiplier update (deprecated)

```http
POST /api/concurrent_multiplier/update
```

Updates `ips.concurrent_multiplier` for an IP address. Requires either `employee_no` or `ip` (not both) and `concurrent_multiplier` (≥ 1.0). **Admission does not read this column** — concurrency is scoped by `user_ips` (VIP employees unlimited, others the model's base limit) — so the update has no effect on admission.

## MR live review

```http
POST /api/mr_live_review
GET /api/mr_live_review/stats?project_name=<project>
GET /api/mr_live_review/stats_by_confidence?project_name=<project>
GET /api/mr_live_review/stats_by_date
GET /api/mr_live_review/list
GET /api/mr_live_review/list_by_confidence
```

`POST /api/mr_live_review` upserts by the unique `discussion_id`: an existing row whose `state` is unchanged is skipped; a changed `state` updates all provided fields. Payload keys must match `MrLiveReview` model fields except `id`.

Stats endpoints:

- `/stats` groups valid, invalid and no-reply counts and the accept rate by `target_branch` for a required `project_name`.
- `/stats_by_confidence` groups the same by `confidence_score` for a required `project_name`.
- `/stats_by_date` requires `project_name`, `target_branch`, `stats` (`valid`, `invalid`, `no_reply`, `total` or `accept_rate`), `start_date` and `end_date` (`YYYY-MM-DD`).

List endpoints:

- `/list` requires `project_name`, `target_branch` and `type` (`valid`, `invalid` or `no_reply`).
- `/list_by_confidence` requires `project_name` and `type`; `confidence_score` is optional.
- `page` defaults to `1`; `page_size` defaults to `10` and is at most `100`.

## Daily MR review

```http
POST /api/daily_mr_review
```

Creates a daily MR review row when `issue_hash` is new; an existing `issue_hash` is skipped and returns success without modification.

Required fields: `project_id`, `branch`, `issue_hash`, `mr_hash`, `file_path`, `line`, `body`, `review_comment`, `severity`, `categories`, `fix_suggestion`, `created_at` (timestamp string), `confidence_score`, `issue_url`.

```bash
curl -i -X POST http://localhost:8001/api/daily_mr_review \
  -H 'Content-Type: application/json' \
  -d '{
    "project_id": 123,
    "branch": "main",
    "issue_hash": "abc123def456",
    "mr_hash": "mr789",
    "file_path": "src/utils.py",
    "line": 42,
    "body": "def calculate(): return x / y",
    "review_comment": "Potential division by zero",
    "severity": "high",
    "categories": "bug,safety",
    "fix_suggestion": "Add zero check before division",
    "created_at": "2026-06-25 10:00:00",
    "confidence_score": "0.95",
    "issue_url": "https://gitlab.example.com/issues/123"
  }'
```

## Live review request

```http
POST /api/live_review_requests
```

Creates a live review request record. `duration_seconds` is calculated automatically when `start_time` and `end_time` are both given; the model fields accept either integer model ids or model names, resolved to ids.

Required: `project_name`, `merge_requests_id`, `merge_url`, `start_time` (`YYYY-MM-DD HH:mm:ss`).
Optional: `end_time`, `expert_model_id`, `reflect_model_id`, `review_file_num` (default 0), `diff_part_num` (default 0), `review_num` (default 0).

```bash
curl -i -X POST http://localhost:8001/api/live_review_requests \
  -H 'Content-Type: application/json' \
  -d '{
    "project_name": "llm-router",
    "merge_requests_id": 456,
    "merge_url": "https://gitlab.example.com/project/llm-router/-/merge_requests/456",
    "start_time": "2026-06-25 09:00:00",
    "end_time": "2026-06-25 09:15:00",
    "expert_model_id": "gpt-4",
    "reflect_model_id": "claude-3-opus",
    "review_file_num": 5,
    "diff_part_num": 12,
    "review_num": 8
  }'
```

## CodeHub review

### Create

```http
POST /api/codehub_review
```

Creates a CodeHub review row. Payload keys must match `CodehubReview` model fields.

| Field | Meaning |
|---|---|
| `project_id`, `project_name`, `branch_name` | Project and branch. |
| `scan_commit_id`, `scan_date` (`YYYY-MM-DD HH:mm:ss`), `completion_date` (optional) | Scan identity and dates. |
| `relative_path`, `line` | Location of the issue. |
| `issue_description`, `severity`, `issue_category`, `module` | Issue details. |
| `first_level_confirmer`, `second_level_confirmer` | Optional confirmers. |
| `is_modified`, `is_valid_issue` | Flags (default `false`). |
| `is_modified_completed` | Default `false`; `false` when omitted. |
| `need_analysis`, `conclusion`, `notes` | Optional analysis tracking. |

```bash
curl -i -X POST http://localhost:8001/api/codehub_review \
  -H 'Content-Type: application/json' \
  -d '{
    "project_id": 123,
    "project_name": "my-project",
    "branch_name": "main",
    "scan_commit_id": "abc123",
    "scan_date": "2026-06-25 10:00:00",
    "relative_path": "src/main.py",
    "line": 42,
    "issue_description": "Potential null pointer",
    "severity": "high",
    "issue_category": "bug",
    "module": "core",
    "is_modified": false,
    "is_valid_issue": true
  }'
```

Invalid field names and invalid date formats are rejected with HTTP 400.

### Update

```http
POST /api/codehub_review/update
```

Updates a record. `id` is required and at least one of the other fields must be provided: `module`, `first_level_confirmer`, `second_level_confirmer`, `is_valid_issue`, `is_modified`, `is_modified_completed`, `need_analysis`, `conclusion`, `notes`. `updated_at` is set automatically. Responses: `200` with the updated record (`message: "updated"`), `404` when the id is unknown, `400` when no field to update is given.

```bash
curl -i -X POST http://localhost:8001/api/codehub_review/update \
  -H 'Content-Type: application/json' \
  -d '{"id": 123, "is_valid_issue": true, "notes": "Issue confirmed and fixed"}'
```

### Statistics

```http
GET /api/codehub_review/stats
GET /api/codehub_review/category_stats
GET /api/codehub_review/severity_stats
```

All three accept the optional filters `project_name`, `branch_name` (exact match) and `start_time` / `end_time` (on `scan_date`, `YYYY-MM-DD HH:mm:ss`); without parameters they cover every record.

- `/stats` returns `total_count`, `valid_issue_count`, `invalid_issue_count`, `modified_completed_count`, a `severity` map (`{severity: count}`) and `latest_scan_commit_id` (by `scan_date`, or `null`).
- `/category_stats` returns, per `issue_category`, `{count, valid_issue_count, invalid_issue_count, modified_completed_count}`.
- `/severity_stats` returns the same per `severity`.

```bash
curl 'http://localhost:8001/api/codehub_review/stats?project_name=my-project&start_time=2026-06-01%2000:00:00&end_time=2026-06-30%2023:59:59'
curl 'http://localhost:8001/api/codehub_review/category_stats?project_name=my-project'
```

```json
{
  "code": 200,
  "data": {
    "total_count": 150,
    "valid_issue_count": 80,
    "invalid_issue_count": 70,
    "modified_completed_count": 45,
    "severity": {"high": 25, "medium": 60, "low": 50, "critical": 15},
    "latest_scan_commit_id": "abc123def456"
  }
}
```

### List

```http
GET /api/codehub_review/list
```

Lists review records with optional filters:

| Parameter | Match |
|---|---|
| `project_name`, `branch_name` | Exact. |
| `relative_path` | Substring; multi-valued. |
| `severity`, `issue_category` | Exact; multi-valued. |
| `start_time`, `end_time` | On `scan_date`. |
| `page` (default 1), `page_size` (default 10, max 100) | Pagination. |

Multi-valued parameters accept comma-separated values (`severity=critical,high`) or repeated parameters (`severity=critical&severity=high`); both forms can be mixed and are combined with OR. Without `page` and `page_size` the full result set is returned as `{total_count, items}`; with pagination the response adds `total_pages`, `current_page`, `has_next` and `has_previous`.

```bash
curl 'http://localhost:8001/api/codehub_review/list?project_name=my-project&severity=critical,high&page=1&page_size=20'
```

```json
{
  "code": 200,
  "data": {
    "total_count": 150,
    "total_pages": 15,
    "current_page": 1,
    "page_size": 20,
    "has_next": true,
    "has_previous": false,
    "items": [
      {
        "id": 123,
        "project_id": 123,
        "project_name": "my-project",
        "branch_name": "main",
        "scan_commit_id": "abc123",
        "scan_date": "2026-06-15T10:30:00+08:00",
        "completion_date": "2026-06-16T15:00:00+08:00",
        "relative_path": "src/main.py",
        "line": 42,
        "issue_description": "Potential null pointer dereference",
        "severity": "critical",
        "issue_category": "security",
        "module": "core",
        "first_level_confirmer": "user1",
        "second_level_confirmer": "user2",
        "is_modified": false,
        "is_valid_issue": true,
        "is_modified_completed": false,
        "need_analysis": true,
        "conclusion": "Analysis completed, requires refactoring",
        "notes": null,
        "created_at": "2026-06-15T10:30:00+08:00",
        "updated_at": "2026-06-15T10:30:00+08:00"
      }
    ]
  }
}
```

### Facet lists

```http
GET /api/codehub_review/relative_path_list
GET /api/codehub_review/severity_list
GET /api/codehub_review/issue_category_list
```

Return the distinct values of one column (`relative_paths`, `severities` or `issue_categories`, sorted alphabetically) together with `total_count`, after applying the optional filters `project_name`, `branch_name`, `start_time`, `end_time` and the other two facets (`relative_path` is a substring match; `severity` and `issue_category` exact).

```bash
curl 'http://localhost:8001/api/codehub_review/severity_list?project_name=my-project&relative_path=src/auth'
```

```json
{"code": 200, "data": {"total_count": 4, "severities": ["critical", "high", "low", "medium"]}}
```

## Review slice and summary

```http
POST /api/review_slice
POST /api/review_summary
```

Create one `review_slices` or `review_summary` row for the MR live review process; payload keys match the model fields (see [Database Schema](database_schema.md#review_slices-and-review_summary)). Both return `{"code": 200, "message": "created", "data": {"id": <id>}}`.

`review_slice` requires `project_id`, `mr_iid`, `start_time` (`YYYY-MM-DD HH:mm:ss`), `review_id`, `expert_model_name` and `reflector_model_name`; the durations, counts and `result` are optional.

`review_summary` requires `project_id`, `mr_iid`, `start_time`, `review_id`, `expert_model_name` and `reflector_model_name`; the aggregated counters, durations and `timeout` (default `false`) are optional.

```bash
curl -i -X POST http://localhost:8001/api/review_slice \
  -H 'Content-Type: application/json' \
  -d '{
    "project_id": "my-project",
    "mr_iid": "123",
    "start_time": "2026-06-30 10:00:00",
    "review_id": "review-001",
    "expert_model_name": "gpt-4",
    "reflector_model_name": "gpt-3.5-turbo",
    "expert_duration": 15.5,
    "reflector_duration": 8.2,
    "expert_comments": 5,
    "reflector_passed": 3,
    "expert_retries": 1,
    "result": "passed"
  }'
```

## AI Assistant user feedback

```http
POST /api/ai_assistant_user_feedback
POST /api/ai_assistant_user_feedback/update
GET  /api/ai_assistant_user_feedback/list
```

**Create.** Required: `domain` (one of `知识管理`, `辅助设计`, `代码分析`, `问题定位`, `Agent`, `公共`), `issue_description`, `reporter`, `reported_at` (`YYYY-MM-DD HH:mm:ss`), `status` (one of `open`, `close`, `cancel`). Optional: `tool_version`, `priority` (`高` / `中` / `低`), `assignee`, `estimated_resolution_at`, `actual_resolution_at`, `bugfix_version`, `progress_tracking`, `remarks`.

**Update.** Requires `id` and at least one of the other fields; `updated_at` is set automatically. Responses: `200` with the updated record, `400` for a missing id, invalid values or no fields, `404` when the record does not exist.

```bash
curl -i -X POST http://localhost:8001/api/ai_assistant_user_feedback \
  -H 'Content-Type: application/json' \
  -d '{
    "domain": "代码分析",
    "issue_description": "代码分析功能响应缓慢",
    "reporter": "张三",
    "reported_at": "2026-06-25 10:00:00",
    "status": "open",
    "priority": "高"
  }'

curl -i -X POST http://localhost:8001/api/ai_assistant_user_feedback/update \
  -H 'Content-Type: application/json' \
  -d '{"id": 1, "status": "close", "assignee": "李四", "actual_resolution_at": "2026-06-28 16:30:00"}'
```

**List.** All parameters optional: `create_start_time` / `create_end_time` (on `created_at`), `domain`, `status`, `priority` (exact), `reporter`, `assignee` (substring), `page` (default 1), `page_size` (default 10, max 100). The response is paginated (`total_count`, `total_pages`, `current_page`, `page_size`, `has_next`, `has_previous`, `items`).

```bash
curl 'http://localhost:8001/api/ai_assistant_user_feedback/list?domain=知识管理&status=open&page=1&page_size=20'
```

```json
{
  "code": 200,
  "data": {
    "total_count": 50,
    "total_pages": 5,
    "current_page": 1,
    "page_size": 20,
    "has_next": true,
    "has_previous": false,
    "items": [
      {
        "id": 1,
        "domain": "知识管理",
        "tool_version": "v1.2.0",
        "issue_description": "搜索功能响应慢",
        "reporter": "张三",
        "reported_at": "2026-06-15T10:30:00+08:00",
        "priority": "高",
        "assignee": "李四",
        "status": "open",
        "estimated_resolution_at": "2026-06-20T18:00:00+08:00",
        "actual_resolution_at": null,
        "bugfix_version": null,
        "progress_tracking": "已定位问题，正在优化",
        "remarks": "优先处理",
        "created_at": "2026-06-15T10:30:00+08:00",
        "updated_at": "2026-06-16T09:00:00+08:00"
      }
    ]
  }
}
```
