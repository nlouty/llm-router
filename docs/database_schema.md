# Database Schema

The database schema is not owned by Django migrations. Router models use `managed = False`; `router/models.py` is the declaration of the expected schema and `check_db_schema` converges the live PostgreSQL database to it. Do not run `makemigrations` for schema changes — change the model and let the command apply the DDL.

```bash
python manage.py prod check_db_schema --dry-run   # report drift
python manage.py prod check_db_schema --fix       # apply it (indexes are created CONCURRENTLY)
```

`init_db` checks connectivity and the core tables only; `check_db_schema` compares every model.

## Tables

| Table | Model | Role |
|---|---|---|
| `ips` | `Ips` | Client IP registry (`vip` flag) |
| `departments` | `Department` | Department hierarchy and `is_allowed` |
| `user_ips` | `UserIP` | Identities: IP-backed rows and API-key rows |
| `whitelist` | `Whitelist` | Per-employee access rescue with expiry |
| `models` | `Model` | Model catalog and routing policy |
| `servers` | `Server` | Upstream servers and their runtime state |
| `external_routes` | `ExternalRoute` | External providers' API keys |
| `external_model_mappings` | `ExternalModelMapping` | Per-model external policy |
| `requests` | `RequestRecord` | One row per proxied request |
| `server_operations` | `ServerOperation` | Audit log of `/api/add_server` |
| `mr_live_review` | `MrLiveReview` | MR live review ingestion and reporting |
| `daily_mr_review` | `DailyMrReview` | Daily MR review issues |
| `live_review_requests` | `LiveReviewRequest` | Live review session metadata |
| `ai_assistant_user_feedback` | `AiAssistantUserFeedback` | AI Assistant user feedback |
| `review_slices` | `ReviewSlices` | Review slice metrics |
| `review_summary` | `ReviewSummary` | Aggregated review summary |
| `codehub_review` | `CodehubReview` | CodeHub review issues |

All tables except `models`, `whitelist`, `mr_live_review` and `daily_mr_review` carry `created_at` / `updated_at` / `deleted_at` (soft delete); the unique constraints on `servers`, `external_routes` and `external_model_mappings` are partial (`WHERE deleted_at IS NULL`).

## Scale and performance rules

The production `requests` table holds tens of millions of rows and grows by roughly ten thousand per hour with no retention job; the other tables are small (models < 10, servers / departments / whitelist < 100, `ips` / `user_ips` ~ 1,000). Design every schema or query change against these magnitudes:

- Every hot-path query against `requests` must be index-backed (verify with `EXPLAIN` before shipping). One sequential scan costs seconds of CPU, and hot-path queries run per request.
- Assume ~10⁸ `requests` rows when adding columns or indexes; `CREATE INDEX CONCURRENTLY` (what `check_db_schema --fix` emits) is mandatory for live creation.
- Small tables are fully cached, so per-request reads are cheap — but per-request `UPDATE`s on the same `servers` rows still cause row-lock contention and dead-tuple churn.
- Every index on `requests` costs write work: a row is inserted as `processing` and updated several times before it finishes, and each non-HOT update inserts a new entry into every index the row belongs to. Keep indexes thin and partial where the query allows it; the in-flight partial indexes hold only the few hundred active rows and are nearly free, while the full-width ones (`idx_requests_session_send`, `idx_req_succ_model_send`, `idx_requests_success_send`) are the expensive ones.

## Timezone

Datetime columns are `TIMESTAMPTZ`. The router runs with `TIME_ZONE = Asia/Shanghai` and sets the database connection time zone to `Asia/Shanghai`, so request lifecycle times such as `send_time` and `end_time` are saved and read in Beijing time. Statistics API time ranges are interpreted in Beijing time as well.

## Core access tables

### `ips`

| Column | Type | Notes |
|---|---|---|
| `ip` | VARCHAR(50) NOT NULL | Unique. |
| `vip` | BOOLEAN NOT NULL DEFAULT FALSE | Admin-managed. `TRUE` allows the IP to use the VIP port (`server.vip_port`); non-VIP IPs on that port receive HTTP 503. |
| `concurrent_multiplier` | FLOAT NOT NULL DEFAULT 1.0 | **Deprecated.** Admission does not read it: concurrency is scoped by `user_ips`. Kept for `/api/concurrent_multiplier/update` and the `/api/ip/list` payload. |
| `created_at` / `updated_at` / `deleted_at` | TIMESTAMPTZ | |

Rows are created automatically on the first request from an address.

### `departments`

| Column | Type | Notes |
|---|---|---|
| `dept1` … `dept4` | VARCHAR(100) NOT NULL DEFAULT '' | Four-level hierarchy; unique together. |
| `manager` | VARCHAR(100) NOT NULL DEFAULT '' | Admin-managed; informational. |
| `is_allowed` | INTEGER NULL | The permission decision of the department chain. |

### `user_ips`

One row per identity. An **IP-backed** row has `ip_id > 0` and an empty `apikey`; an **API-key-backed** row has `ip_id = 0` and a non-empty `apikey`. The two kinds are mutually exclusive (`user_ips_credential_xor`).

| Column | Type | Notes |
|---|---|---|
| `ip_id` | INTEGER NOT NULL DEFAULT 0 | `ips.id` for IP-backed rows; `0` for key rows. Unique where `> 0` (`uniq_user_ips_nonzero_ip`). |
| `apikey` | VARCHAR(255) NOT NULL DEFAULT '' | The key string. Unique where non-empty (`uniq_user_ips_nonempty_apikey`). |
| `vip` | BOOLEAN NOT NULL DEFAULT FALSE | A VIP identity: routed through the VIP pool on the normal port and exempt from concurrency limits. |
| `user_name` | VARCHAR(100) NOT NULL DEFAULT '' | Display name from CMDB (or the whitelist on a bypass registration). |
| `user_charge` | VARCHAR(100) NOT NULL DEFAULT '' | Person in charge recorded by CMDB; matched against `whitelist.user_name`. |
| `department_id` | INTEGER NULL | `departments.id`; `NULL` or `0` means unresolved (`0` is the whitelist-bypass value). |
| `employee_no` | VARCHAR(50) NOT NULL DEFAULT '' | Unique per active key row (`uniq_user_ips_active_emp_key`: `apikey <> '' AND is_valid AND deleted_at IS NULL`). Indexed (`idx_user_ips_employee_no`). |
| `is_valid` | BOOLEAN NOT NULL DEFAULT TRUE | `FALSE` marks a tombstone: ignored by identity resolution and refused when presented as a Bearer key. |
| `created_at` / `updated_at` / `deleted_at` | TIMESTAMPTZ | |

Identity and lifecycle rules:

- `employee_no` resolution is apikey-first: a valid Bearer key makes the key row the identity and its `employee_no` wins over the IP-backed row's. A key row stored without an `employee_no` borrows the IP-backed row's, so admission and whitelist matching still resolve one. A Bearer key matching no row falls back to the IP-backed identity, with a warning logged.
- Key rows are never hard-deleted. Invalidation (and a denied registration) store `is_valid = false` and keep the row, so `requests.user_ip_id` keeps resolving the employee for statistics. Registration checks the key string against every stored row: one owned by the same `employee_no` is revived in place (same id), one owned by a different employee is rejected with HTTP 409, and a fresh string inserts a new row.
- IP-backed rows can be deactivated the same way by `manage.py refresh_user_info`: when CMDB reports no holder for the IP, or a holder whose department may not use the router with no whitelist rescue, the row gets `is_valid = false` (data refreshed first, row id kept). Identity resolution ignores such a row, so the IP is treated like one CMDB never knew — a stale valid row would otherwise lend the previous holder's department and VIP flag to whoever sits at the IP now. The next refresh that reports an authorized holder revives the row; whitelisted employees are never deactivated this way.
- `user_ips.vip` drives identity-based VIP routing on the normal port; `ips.vip` gates VIP-port admission. VIP load accounting uses `requests.vip`; `requests.user_ip_id` holds the real backing `user_ips.id`, or `0` when no identity resolves.

### `whitelist`

| Column | Type | Notes |
|---|---|---|
| `employee_no` | VARCHAR(50) NOT NULL DEFAULT '' | Matched against `user_ips.employee_no`. |
| `user_name` | VARCHAR(100) NOT NULL DEFAULT '' | Matched against `user_ips.user_charge` (some IPs resolve a `user_charge` but no department). |
| `is_allowed` | INTEGER NULL | Only `1` grants access. |
| `expire_time` | TIMESTAMPTZ NULL | The entry grants access only before this time; `NULL` never expires. |
| `update_time` | TIMESTAMPTZ NULL | Set by `POST /api/whitelist/update`; `/api/whitelist/list` orders by it. |

### Permission chain

```text
user_ips → departments.is_allowed → whitelist (expire_time, user_name) → admission.allow_when_user_info_missing
```

- **Complete identities** (a `user_ips` row with `employee_no` and a resolvable department) follow the department chain; an explicitly disallowed department is denied unless whitelisted.
- **Incomplete identities** — no `user_ips` row for the IP (including one deactivated by the CMDB refresh), no `employee_no`, or a department CMDB could not resolve — are rescued only by the whitelist, then admitted or denied by `admission.allow_when_user_info_missing` (`false` in the shipped config).
- **Registered API keys** skip the permission check at request time (a valid key authorizes on its own); their gate is registration-time and is re-applied by the CMDB refresh: after CMDB writes the key row, an allowed department passes, otherwise only a whitelist entry rescues, and a key that fails both is stored with `is_valid = false`. The proxy refuses such a key with HTTP 403 (`invalid_apikey`) instead of falling back to IP-based admission.
- **Whitelist-bypass keys**: a whitelisted employee may register an apikey without CMDB (`POST /api/apikey`); the key row is inserted directly with `department_id = 0` and the CMDB sync overwrites the department once it can resolve one. Until then the whitelist entry is the key's only authorization basis, so a `department_id = 0` row is re-checked against the whitelist on every proxy request: once no active entry rescues it (removed, `is_allowed = 0`, or past `expire_time`), the row is deactivated and the key refused with HTTP 403.

## `models`

| Column | Type | Notes |
|---|---|---|
| `model_name` | VARCHAR(100) NOT NULL | Unique; the name clients request. |
| `concurrent_limit` | INTEGER NULL DEFAULT 3 | Base per-employee concurrency limit; `NULL` = no ceiling. Multiplied by 4 in the off-peak boost window. |
| `max_tokens` | INTEGER NOT NULL DEFAULT 20480 | `max_tokens` ceiling enforced by admission. |
| `vip` | INTEGER NULL | Admin-managed. A positive value enables VIP routing for the model; it is the per-active-VIP-server workload threshold above which the router promotes another normal server into the VIP pool. `NULL` or `0` disables VIP routing. |
| `deprecation` | VARCHAR(500) NULL | Admin-managed. When set, the normal port returns HTTP 400 with this value as the error message, followed by an English suffix listing the models currently served (same list as `/api/model_online_list`). VIP-port requests for a concrete model are still served. Auto-routing target eligibility is unaffected: a deprecated model with complexity bounds can still serve `auto` requests. |
| `is_routing_model` | BOOLEAN NOT NULL DEFAULT FALSE | Marks models that receive internal complexity-classification requests, normal-port small-request routing (auto requests only) and forced-session requests whatever model they name. |
| `auto` | BOOLEAN NOT NULL DEFAULT FALSE | Auto-routing entrance for a concrete name on the normal port. Not required for target eligibility. |
| `complexity_min` / `complexity_max` | INTEGER NULL | Text auto-routing target bounds: both non-NULL, within 1–10, `min <= max`. A returned complexity must match exactly one target; otherwise the request is routed as complexity 1 and the reason is recorded in `requests.router_result`. |
| `multimodal` | BOOLEAN NOT NULL DEFAULT FALSE | Target for auto-routed requests that contain `image_url` chat parts. |
| `model_path` | VARCHAR(500) NULL | Tokenizer artifact (local directory or Hugging Face repo id) used when `tokenizer.enabled` is on; set via `/api/add_server`. |

## `servers`

```sql
CREATE TABLE servers (
    id BIGSERIAL PRIMARY KEY,
    model_id INTEGER NULL,
    base_url VARCHAR(500) NOT NULL,
    is_online BOOLEAN NOT NULL DEFAULT TRUE,
    weight INTEGER NOT NULL DEFAULT 1,
    health_path VARCHAR(200) NOT NULL DEFAULT '/healthy',
    last_checked_at TIMESTAMPTZ NULL,
    last_failure_at TIMESTAMPTZ NULL,
    cache_time INTEGER NOT NULL DEFAULT 3600,
    csb_token VARCHAR(500) NULL,
    api_key VARCHAR(500) NULL,
    circuit_state VARCHAR(20) NOT NULL DEFAULT 'closed',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_state_change_at TIMESTAMPTZ NULL,
    cooldown_seconds INTEGER NOT NULL DEFAULT 30,
    workload INTEGER NOT NULL DEFAULT 0,
    vip BOOLEAN NOT NULL DEFAULT FALSE,
    vip_cooldown TIMESTAMPTZ NULL,
    context_window INTEGER NULL,
    role VARCHAR(32) NOT NULL DEFAULT 'mixed',
    group_id VARCHAR(64) NULL,
    active_tokens DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NULL,
    updated_at TIMESTAMPTZ NULL,
    deleted_at TIMESTAMPTZ NULL
);

CREATE UNIQUE INDEX uniq_servers_model_base_url_api_key
    ON servers (model_id, base_url, api_key)
    WHERE deleted_at IS NULL;
```

`servers_online_model_idx (is_online, model_id) WHERE deleted_at IS NULL` is an administrator-maintained index; the router does not declare it.

| Column | Written by | Meaning |
|---|---|---|
| `model_id` | admin (`/api/add_server`) | The model served. |
| `base_url` | admin | Upstream endpoint including the API prefix, normally `/v1`; the proxy appends the incoming path. Several rows may share one `base_url` when the endpoint dispatches each `api_key` to a different backend: a row's identity is the `(model_id, base_url, api_key)` tuple and each such row is an independent routing target with its own workload, circuit state, health probe and prefix-cache affinity (Postgres treats NULLs as distinct, so key-less duplicates are rejected by `/api/add_server`). |
| `is_online` | health probes (`check_server_health`, `--recover-offline`) | Offline servers are never routed, whatever their circuit state. |
| `weight` | admin | Capacity multiplier and suggested workload. Server selection compares normalized load `workload / weight`; decoders are chosen by least `active_tokens / weight` within their cluster. It is also the per-server overload threshold for prefix-cache affinity (see `weight` semantics below). Set it to the server's suggested concurrent request count. VIP channel candidates are restricted to weight-1 servers. |
| `health_path` | admin | Path probed by `GET <base_url>/<health_path>`. |
| `last_checked_at` / `last_failure_at` | health probes | Probe bookkeeping. |
| `cache_time` | admin | Lifetime of this server's successful prefix-cache entries in Redis. |
| `csb_token` | admin | Injected into upstream requests as the `csb-token` header. |
| `api_key` | admin (`/api/add_server`, optional) | Credential for servers that only accept one specific key. When present, every upstream send to that server — normal, stream, retries, PD prefill and decode, health probes, add-server verification — strips the client's `Authorization` / `x-api-key` / `api-key` headers and sends `Authorization: Bearer <api_key>` (`build_upstream_headers` in `router/utils/headers.py`). `NULL` forwards the client's own `Authorization`. Masked in API responses. |
| `circuit_state`, `consecutive_failures`, `last_state_change_at`, `cooldown_seconds` | router (breaker) | Circuit breaker. `closed` servers are routable; `open` servers become `half_open` after the cooldown; `half_open` servers are routable for probe traffic. |
| `workload` | router (ledger) | In-flight attempts: incremented before an upstream send, decremented when the request finishes or stale cleanup runs. Also the signal for routing-model selection. |
| `vip`, `vip_cooldown` | router (VIP service) | Pool membership and cooldown timestamp; promoted and demoted automatically from VIP load. |
| `context_window` | admin | Optional per-server context-window ceiling (set it to the server's real limit, e.g. vLLM's `--max-model-len`). Not used to pre-filter candidates. When an upstream rejects a request with an overflow error whose message contains this value, the router retries on a larger-window server of the same model — single-node on the main path, PD clusters on the prefill phase. `NULL` means unlimited and disables the overflow retry for that server. Keep decoder windows `NULL` or strictly larger than their prefiller's: the larger-window candidate query drops any server — including a cluster's decoders — whose window is not larger than the failed prefiller's. |
| `role` | admin | PD-disaggregation style (below). |
| `group_id` | admin | Cluster name; required for `prefiller` / `prefix-prefiller` / `decoder`, must stay `NULL` for `mixed`. |
| `active_tokens` | router (ledger) | Decoder-only load estimate: reserved with the prefiller's exact `prompt_tokens` when a decoder is chosen, released when its decode phase ends. |

### Roles

- `mixed` — single-node server handling both prefill and decode. Never a cluster member.
- `prefiller` (n-prefiller) — PD prefiller taking **new** requests (< 90 % prefix match). Also serves prefix-cached requests when it has no new prefill in flight.
- `prefix-prefiller` (p-prefiller) — PD prefiller for **prefix-cached** requests (> 90 % prefix match; KV pulled from the cluster pool via RDMA when every holder is busy with a new prefill or overloaded). Requires `group_id`.
- `decoder` — PD decoder, chosen after prefill by least weight-normalized `active_tokens` within its cluster. Never directly routable.

A **cluster** is the prefiller-role servers sharing a non-empty `group_id` plus its decoders. Whether the cluster's prefillers share one KV-cache pool is decided by composition: a group is a shared pool iff it has at least one `prefix-prefiller` (membership ignores online / circuit state so a pool's scope cannot flip while a p-prefiller restarts). An all-`prefiller` group has no intra-cluster KV transfer: each of its prefillers is a standalone affinity scope, and cached and partial requests stick to the server that actually holds the prefix. Prefillers and decoders require `group_id`; blank-`group_id` prefillers keep server-based (non-cluster) routing.

### Selection semantics of `weight` and `active_tokens`

- Server selection compares `workload / weight`. A server with weight 2 is chosen over a weight-1 server as long as its own workload is below twice the other's; a weight-2 decoder absorbs about twice the tokens of a weight-1 one.
- The prefix-cache chooser escapes an affinity-matched server — cached, partial, or busy holder — only when its in-flight workload has reached its `weight` **and** exceeds twice the lightest candidate's workload, so affinity is kept unless a materially lighter server exists. Within a cluster this comparison uses the prefillers' own prefill-side workloads.
- A cluster's decode-side pressure — the average of its decoders' weight-normalized workloads — floors each prefiller's effective load during cross-scope ranking (cold / new placement and the escape's global fallback): the prefiller competes as `max(workload / weight, avg(decoder workload / decoder weight))`, so a decode-saturated cluster is not mistaken for an idle prefiller. Within a cluster the floor is a constant offset shared by every prefiller, so the overload escape and the in-cluster least-loaded ranking compare prefillers' own prefill-side workloads.

## External routing tables

Models served by third-party OpenAI-compatible providers are configured in two tables, separate from `servers`: providers never join server selection, health probing or VIP logic. `external_routes` holds the providers' **API keys** (one row per key); `external_model_mappings` holds the **per-model policy**. `requests` is unchanged: external requests reuse its columns with the conventions at the end of this section.

A *provider* is the set of `external_routes` rows sharing one `base_url` and one `model_mapping_policy`; the rows are that provider's keys. The provider fields (`name`, `base_url`, `model_mapping_policy`) and the circuit-breaker fields are denormalized per row and always written for the whole `base_url` group, so every key of a provider sees the same circuit state — insert a new key row with the group's current breaker values.

```sql
CREATE TABLE external_routes (
    id BIGSERIAL PRIMARY KEY,
    name VARCHAR(100) NOT NULL,                 -- provider label; appears in router_result, keep short
    base_url VARCHAR(500) NOT NULL,             -- provider endpoint; ends with /v1, same convention as servers
    api_key VARCHAR(500) NOT NULL,              -- the key: the credential sent upstream (never empty)
    employee_no VARCHAR(50) NOT NULL DEFAULT '', -- record only: who the key was issued to; no routing effect, not unique
    is_active BOOLEAN NOT NULL DEFAULT TRUE,    -- per-key admin kill-switch; FALSE => the key is never picked
    model_mapping_policy INTEGER NOT NULL,      -- the provider id: == external_model_mappings.policy_id of its models
    workload INTEGER NOT NULL DEFAULT 0,        -- in-flight requests on the key (router-managed; least-loaded pick)
    blocked_until TIMESTAMPTZ NULL,             -- router-managed: new requests skip the key until then (RPH exhausted)
    circuit_state VARCHAR(20) NOT NULL DEFAULT 'closed',   -- provider circuit (written for the whole base_url group)
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_state_change_at TIMESTAMPTZ NULL,
    cooldown_seconds INTEGER NOT NULL DEFAULT 30,
    created_at TIMESTAMPTZ NULL,
    updated_at TIMESTAMPTZ NULL,
    deleted_at TIMESTAMPTZ NULL
);
CREATE UNIQUE INDEX uniq_external_routes_key
    ON external_routes (base_url, api_key) WHERE deleted_at IS NULL;
-- CHECK (api_key <> '')  (external_routes_api_key_nonempty)

CREATE TABLE external_model_mappings (
    id BIGSERIAL PRIMARY KEY,
    policy_id INTEGER NOT NULL,                 -- the provider (external_routes.model_mapping_policy)
    internal_model_name VARCHAR(100) NOT NULL,  -- name clients request; == models.model_name when served internally
    external_model_name VARCHAR(200) NOT NULL,  -- exact name this provider expects (case-sensitive)
    mode VARCHAR(16) NOT NULL DEFAULT 'never',  -- primary | backup | never
    created_at TIMESTAMPTZ NULL,
    updated_at TIMESTAMPTZ NULL,
    deleted_at TIMESTAMPTZ NULL
);
CREATE UNIQUE INDEX uniq_external_model_mappings_active
    ON external_model_mappings (internal_model_name) WHERE deleted_at IS NULL;
-- CHECK (mode IN ('primary', 'backup', 'never'))  (external_model_mappings_mode_valid)
```

### Modes

| Mode | Meaning |
|---|---|
| `primary` | The provider is the only service (there is no internal deployment): every normal-port chat request for the name goes there. |
| `backup` | Internal servers serve. A **new conversation** — best cached prefix ratio below `external.continuation_prefix_hit` (default 0.5) — goes to the provider once the model's in-flight workload exceeds `external.overflow_ratio` (default 70 %) of its **designed workload** (pd-mix server: its `weight`; PD cluster: `min(Σ prefiller weights, Σ decoder weights)`; servers that are down — offline or circuit-open — are not routable and count for nothing; no routable server at all means every request overflows). A **continuation** stays where its prefix cache lives: with the internal server that holds it, or with the provider key that holds it. The internal admission checks (`max_tokens`, concurrency) apply before the decision. |
| `never` | The mapping is kept but never used (internal only; provider-only names then get the unknown-model 400). |

A **forced rule** (`external.forced_rules`, e.g. `[{zone: GREEN}]` for all GREEN-zone traffic) sends a request to its model's provider whatever the workload says — new conversation or continuation alike — on the normal port only; a `never` policy still wins. A forced request, like a `primary` one, skips the internal capacity checks at admission.

Model-name resolution is exact-match only — `GLM-5.2` and `glm-5.2` are two different names, each needing its own policy row. `internal_model_name` must equal `models.model_name` exactly whenever the model is also served internally; provider-only models have no `models` row and their `internal_model_name` is simply the exposed alias (there is no FK, so admin tooling validates the exact-match rule on insert). A model has at most one policy.

### Routing rules for a diverting decision

VIP-port requests never go external; identity VIP does not matter on the normal port.

- Concrete model name → forwarded to the provider: body `model` rewritten to `external_model_name`, client `Authorization` / `x-api-key` / `api-key` stripped, `Authorization: Bearer <api_key>` sent. Deprecation / `max_tokens` / concurrency checks are skipped for `primary` and forced requests (they govern internal capacity). The divert depends on the model (and, for forced rules, on the request's zone / identity), never on who a key was issued to.
- Key choice: the key that holds the conversation's prefix when the decision follows a holder (`k<id>` entry in the prefix cache, written by the previous turn's success for `external.prefix_cache_ttl_seconds`), else a random one among the provider's *usable* keys — `is_active`, `blocked_until` NULL or past, provider circuit routable — with the fewest in-flight requests (`workload`), so ties spread over the keys. The request row's `prefix_cache` / `last_match` describe the chosen key's own prefix-cache entry (Prefix-cache columns below): the matched ratio and its writer for a key picked by affinity, `0` / `NULL` for a key picked without one. The key's `workload` is reserved at dispatch and released at completion (eager) or at the end of the stream, through the same ledger gate as `servers.workload`.
- Provider rate limits (429): an error containing *RPM limit exceeded* → wait `external.rpm_retry_delay_seconds` and retry the **same** key, at most `external.rpm_max_retries` times, then surface the 429; an error containing *RPH limit exceeded* → set the key's `blocked_until` to now + `external.rph_key_cooldown_seconds` and continue with the least-loaded other usable key (the reservation is handed over and the request row re-recorded with the new key's target); no key left → surface the 429. Any other 429, and any other 4xx, surfaces immediately. Rate limits never count toward the provider breaker.
- Concrete name whose model has `auto = TRUE` → the policy wins; without one, the request enters auto routing as usual.
- `model: auto` → auto routing runs first; the *resolved* model's policy then applies.
- No usable key (circuit open, every key inactive or blocked) → the request falls back to the internal pipeline (provider-only names then get the standard 400).

The provider circuit mirrors `servers` (`load_balancer.circuit_breaker.*` thresholds): transport errors and HTTP ≥ 500 count as failures; 4xx passes through without tripping (a bad key must not open the circuit for the provider's other keys). Open → half-open probe after `cooldown_seconds` (no probe limit — the key pool says nothing about the provider's health; a failed probe doubles the cooldown), success closes. On a failure the whole `base_url` group is updated in one statement.

### Recording conventions

- `router_result = "external:{name}:{internal_model_name}"` — the `external:` prefix stays first because `AdmissionService` buckets in-flight rows by the prefix before the first colon; it is persisted at dispatch and never NULL in flight.
- `target_pod_ip` stores `"<base_url>#k<external_routes.id>"` — the key that served the request, so `cleanup_stale_processing` releases the key's `workload` from in-flight rows the same way it releases servers'.
- `model_id` is the internal model's id when one exists, else 0 — provider-only names never get a `models` row created.
- `GET /v1/models` lists every `primary` name as its provider's (owned_by `external:<name>`, null capability limits) for every caller on the normal port, shadowing the internal entry; `backup` and `never` policies keep the gateway entry.

Statistics: the `external:` prefix lets the stats API tell provider rows from internal ones. Every endpoint takes `provider`: `provider=internal` keeps the rows served by the `servers` table (`internal_only_q()` in `router/repositories/requests.py`, NULL-safe: a NULL or non-`external:` `router_result` counts as internally served), a provider label keeps that provider's rows, and no parameter keeps everything. `GET /api/model_online_list` lists the models the router can serve: online servers, or an external policy whose provider has an active key.

## `requests`

One row per proxied request (client requests and internal routing-LLM calls).

| Column | Type | Notes |
|---|---|---|
| `user_ip_id` | INTEGER NOT NULL | Backing `user_ips.id`, or `0` when no identity resolves (and for internal routing rows). |
| `vip` | BOOLEAN NOT NULL DEFAULT FALSE | Set for VIP-channel and VIP-identity requests; keeps VIP traffic out of everyone's concurrency counts and feeds VIP scaling. |
| `ip_id` | INTEGER NULL | `ips.id`; `0` for internal routing-LLM rows. |
| `send_time` | TIMESTAMPTZ NOT NULL | Request receipt (Beijing time). |
| `end_time` | TIMESTAMPTZ NULL | Terminal time. |
| `latency` | BIGINT NULL | End-to-end milliseconds. |
| `ttft` | BIGINT NULL | Time to first token in milliseconds from `send_time` (see below). |
| `model_id` | INTEGER NOT NULL | Requested model; updated to the resolved model by auto routing. `0` while an exact `auto` request is unresolved. |
| `input_token_cnt` / `output_token_cnt` | INTEGER NOT NULL DEFAULT 0 | Usage from the upstream response. |
| `task_status` | VARCHAR(20) NOT NULL | Lifecycle state (below). |
| `status` | VARCHAR(50) NULL | HTTP status phrase, e.g. `200 OK`, `499 Client Closed Request`. |
| `fail_reason` | VARCHAR(200) NULL | Failure detail (`fail_reason` on a failed row, a note on a success row). |
| `is_stream` | BOOLEAN NULL | |
| `user_agent` | VARCHAR(500) NULL | Raw client `User-Agent`; `llm-choosing` for internal routing rows. |
| `target_pod_ip` | VARCHAR(500) NULL | Target string of the last attempt (grammar below). |
| `attempt_count` | INTEGER NOT NULL DEFAULT 0 | Attempts so far. |
| `prefix_cache` | FLOAT NOT NULL DEFAULT 0 | Match ratio of the recorded prefix-cache entry (below). |
| `final_prefix_cache` | INTEGER NOT NULL DEFAULT 0 | Cached tokens reported by the upstream. |
| `last_match` | BIGINT NULL | `requests.id` that wrote the matched prefix-cache entry. |
| `router_result` | VARCHAR(300) NULL | Routing decision (grammar below). |
| `estimate_tokens` | INTEGER NOT NULL DEFAULT 0 | Fast heuristic estimate; replaced by a tokenizer count when `tokenizer.enabled` is on. |
| `model_choosing_latency` | BIGINT NULL | Milliseconds from `send_time` to the first upstream send. |
| `prefill_latency` / `decode_latency` | BIGINT NULL | PD phase durations in milliseconds. |
| `session` | VARCHAR(255) NULL | Client session id from the session headers (capped at 255 chars). |
| `zone` | VARCHAR(10) NOT NULL DEFAULT 'YELLOW' | `GREEN` when the request carries `AI-SSSC-ZONE: GREEN`, otherwise `YELLOW`. Recorded metadata only; it does not affect routing or admission. |
| `vllm_id` | VARCHAR(200) NULL | Upstream response `id`(s) for tracing on the vllm-ascend side. |
| `created_at` / `updated_at` / `deleted_at` | TIMESTAMPTZ | |

### Lifecycle

`task_status` is `processing` / `prefilling` / `decoding` while in flight, then one of `success` / `failed` / `agent_disconnected` (the client went away: HTTP 499) / `incomplete` (set by `cleanup_stale_processing` for rows older than `proxy.stale_processing_minutes`). A row is inserted as `processing` at admission (denials are inserted directly as `failed` with the denial status) and updated per attempt; phase metrics are written the moment they are known and never reset by a later failure.

### Target string grammar (`target_pod_ip`)

Requests are linked to servers by string, not by foreign key. Formats, all produced by the `Target` factories and parsed back by `router/utils/target.py`:

| Format | Meaning |
|---|---|
| `<base_url>` | Single-node attempt on that server. |
| `<base_url>#s<id>` | Same, when several active rows share a `base_url`; readers without a suffix fall back to `base_url` attribution. |
| `P: <prefiller target>` | PD request in its prefill phase. |
| `P: <prefiller target> -- D: <decoder target>[ -- KV_TRANS_FAIL]` | PD request in its decode phase (suffix: re-dispatched after a KV-transfer failure). |
| `<base_url>#k<external_routes.id>` | External request, sent with that provider key. |

`cleanup_stale_processing` and `correct_workload` resolve these strings to release `servers.workload`, decoder `active_tokens` and provider-key `workload`.

### `router_result` grammar

`<origin model>:<decision>` for internal routing — `auto:complexity:5`, `AUTO:cache_hit`, `source-model:small_request_routing`, `user-model:forced_session_routing`, `auto:complexity:1:fallback:routing_failed:...` — and `external:<provider>:<internal model>` for providers. The prefix before the first `:` is the *entrance* model: `AdmissionService.check_concurrency` buckets in-flight rows by it, so it must not be removed or reordered. The value is persisted as soon as a model is resolved, not only at finish. See [Auto Routing](auto_routing.md#request-records) for the decision vocabulary.

### `vllm_id`

The upstream response `id`s, following the `target_pod_ip` grammar with ids in place of targets: a single-node or external request stores the bare id; a PD request stores `P: <prefill id>` once its prefill probe answered and `P: <prefill id> -- D: <decode id>` once the decoder answered (the prefill probe is a real completion with its own `id`). Each part is written the moment it is known — the prefill id together with `input_token_cnt` / `prefill_latency`, the decode id of a streaming decode with the first `data:` frame of the round, the id of an eager response with the terminal write — and a later failure never clears a value already written. `NULL` for admission denials, requests that failed before any upstream response existed (connect failure, read timeout), and error bodies, which carry no `id`.

### Prefix-cache columns

`prefix_cache` and `last_match` always describe the same Redis prefix-cache entry: `prefix_cache` is that entry's match ratio for the request's rendered prompt text and `last_match` the request id that wrote it. On PD clusters the recorded entry is the winning cluster scope's best-matching entry while the placement stays inside that cluster; when the overload escape leaves the cluster, or on standalone servers, it is the selected server's own best entry. An external request records the chosen provider key's own entry the same way (`record_key_entry`): the entry of the key the prefix holder picked — `prefix_cache` is then how much of the prompt the provider reuses for that key — or `0` / `NULL` for a key chosen without affinity (new conversation, overflow, forced rule, a continuation whose holder is an internal server, or the key an RPH 429 switched to), since the provider keeps its prefix cache per key. The pair is written at dispatch and re-recorded on a key switch; the `external_route` request-log event carries it too. `prefix_cache` also classifies the row for `count_processing_by_targets`, so an escaped placement records its own low ratio and counts as a new prefill on the escaping server.

`final_prefix_cache` stores cached-token usage parsed from successful upstream responses. On PD requests it is written when prefill completes — together with `input_token_cnt` and `prefill_latency` — and `finish()` only overwrites `input_token_cnt` / `output_token_cnt` / `final_prefix_cache` when the terminal write carries a non-zero count, so a decode failure never resets the prefill counts to 0.

### Timing columns

- `model_choosing_latency` — `send_time` to the first send to an LLM server (the prefill probe for PD requests). Recorded once per request, for every request that reaches a server; requests that fail before dispatch leave it NULL. `ttft - model_choosing_latency` is the LLM-side time to first token.
- `ttft` — `send_time` to the first non-empty chunk for streams (PD streams include the prefill phase); for non-streaming PD requests it ends when the prefill probe completes; single-node non-streaming requests leave it NULL. Persisted at the first-token moment itself, so a request that later fails keeps its `ttft`.
- `prefill_latency` — wall time of the prefill probe; persisted at prefill completion. `decode_latency` — wall time of the decode phase from the first decoder dispatch to the end of the phase, including KV-transfer wait, decoder re-selection and recompute rounds; persisted when the phase ends. Both record the last PD attempt. On a streaming PD row, `ttft - model_choosing_latency - prefill_latency` is the KV-transfer + decoder-queue + recompute overhead before the first delivered token.

### `session`

The client session id extracted from the request headers (`x-session-id` and friends; see `router/utils/session.py`). A request of a trivial chrys role — a role covered by a `role/*` entry of `router.forced_routing_sessions` — is stored as `{role}/{id}`, where `id` is the value of the session header; every other request keeps the id as sent. Auto-routing reads the column for session-sticky model selection: the most recent committed `router_result` for the session wins with no time bound, which relies on `requests` rows persisting (there is no retention job; a future purge would cap stickiness at its cutoff). Server selection reads the same column for the `AI-SSSC-HARNESS: RETRY-WITH-NEW-SERVER` header: the newest dispatched row of the session names the server (or cluster) to avoid.

### Internal routing rows

Routing-model calls used to classify auto-routed targets are recorded in `requests` with `ip_id = 0`, `user_agent = "llm-choosing"`, `is_stream = FALSE` and the routing model's `model_id`. Statistics APIs exclude `ip_id = 0` rows.

### Indexes

Declared in `RequestRecord._meta.indexes` and created by `check_db_schema`:

| Index | Definition | Backs |
|---|---|---|
| `idx_requests_concurrent_count` | `(ip_id, model_id)` WHERE in flight | Per-IP, per-model concurrency counting. |
| `idx_req_proc_model_send` | `(model_id, send_time)` WHERE in flight | In-flight workload per model (external overflow, VIP scaling, routing-model choice). |
| `idx_requests_processing_target` | `(target_pod_ip)` WHERE in flight | Counting in-flight rows per target (`count_processing_by_targets`). |
| `idx_requests_proc_sendtime` | `(send_time)` WHERE in flight | Stale-processing cleanup by age. |
| `idx_req_vip_proc_model` | `(model_id)` WHERE in flight AND `vip` | VIP load counting. |
| `idx_requests_success_send` | `(send_time)` WHERE `task_status = 'success'` | Success-count statistics over a time range. |
| `idx_req_succ_model_send` | `(model_id, send_time)` WHERE `task_status = 'success'` | Per-model success statistics and distinct-IP buckets. |
| `idx_requests_failed_end` | `(end_time)` WHERE `task_status = 'failed'` | Failure aggregation over an `end_time` window grouped by model / pod / user from the heap; intentionally a bare key so no wide column is duplicated into the index. |
| `idx_requests_session_send` | `(session, send_time)` | Session-sticky lookup (`list_recent_session_choices`) and the harness header's `last_session_target`. |

"In flight" means `task_status IN ('processing', 'prefilling', 'decoding')`.

Two mechanisms keep the live index set equal to the declared one:

- **Definition drift.** `check_db_schema` detects an index that exists under the declared name but with a different column list or partial-index `WHERE` condition (it builds the expected index on a temporary empty copy of the table and compares the canonicalized definitions) and `--fix` recreates it (`DROP INDEX CONCURRENTLY` + `CREATE INDEX CONCURRENTLY`). This matters because Postgres silently stops using a partial index when the query predicate stops implying the index predicate — a query filtering `task_status IN ('processing','prefilling','decoding')` cannot use a partial index whose predicate is `task_status = 'processing'`.
- **Retired indexes.** Removing an index from the model and registering its name in `RETIRED_INDEXES` (`router/models.py`) makes `check_db_schema` report it and `--fix` drop it with `DROP INDEX CONCURRENTLY IF EXISTS`. An undeclared index that is *not* registered is left alone — it may be an administrator's hand-made tuning. Register a name only after `EXPLAIN` shows no query needs it and `pg_stat_user_indexes.idx_scan` (read together with `pg_stat_database.stats_reset`) confirms nothing on the live database used it.

## Admin and review tables

### `server_operations`

Audit log of `/api/add_server`.

```sql
CREATE TABLE server_operations (
    id BIGSERIAL PRIMARY KEY,
    server_id INTEGER NULL,
    operation_type VARCHAR(50) NOT NULL,
    request_data JSONB NULL,
    response_data JSONB NULL,
    status VARCHAR(20) NOT NULL,
    error_message TEXT NULL,
    created_at TIMESTAMPTZ NULL,
    updated_at TIMESTAMPTZ NULL,
    deleted_at TIMESTAMPTZ NULL
);
```

`request_data` holds the request body verbatim, including a supplied `api_key` (an internal audit table); `response_data` carries the masked key.

### `mr_live_review`

MR review ingestion and reporting; `discussion_id` is unique and `POST /api/mr_live_review` upserts by it. Columns: `project_name`, `source`, `discussion_id`, `is_ai_comment`, `is_valid_ai_comment`, `rejected`, `target_branch`, `state`, `merge_request_iid`, `merge_url`, `assignee`, `resolved_by_committer`, `diff_file`, `severity`, `severity_cn`, `body`, `code`, `comment`, `categories`, `fix_suggestion`, `confidence_score`, `line`, `old_path`, `new_path`, `patchset_iid`, `author_name`, `created_at` (VARCHAR(100), as sent by the source).

### `codehub_review`

CodeHub review issues. `POST /api/codehub_review` creates rows whose keys match the model fields; `POST /api/codehub_review/update` updates them.

| Column | Type | Notes |
|---|---|---|
| `project_id` / `project_name` | INTEGER / VARCHAR(200) | |
| `branch_name` | VARCHAR(200) | |
| `scan_commit_id` | VARCHAR(100) | Commit that was scanned. |
| `scan_date` / `completion_date` | TIMESTAMPTZ / NULL | |
| `relative_path` / `line` | VARCHAR(500) / INTEGER | Location of the issue. |
| `issue_description` | TEXT | |
| `severity` / `issue_category` / `module` | VARCHAR(50) / VARCHAR(200) / VARCHAR(200) | |
| `first_level_confirmer` / `second_level_confirmer` | VARCHAR(200) NULL | |
| `is_modified` / `is_valid_issue` / `is_modified_completed` | BOOLEAN NULL DEFAULT FALSE | `is_modified_completed` defaults to `FALSE` when the create request omits it. |
| `need_analysis` / `conclusion` / `notes` | BOOLEAN NULL / TEXT NULL / TEXT NULL | Analysis tracking. |

### `daily_mr_review`

Daily MR review issues; `issue_hash` is unique and prevents duplicates.

```sql
CREATE TABLE daily_mr_review (
    id BIGSERIAL PRIMARY KEY,
    project_id INTEGER NOT NULL,
    branch VARCHAR(200) NOT NULL,
    issue_hash VARCHAR(50) NOT NULL UNIQUE,
    mr_hash VARCHAR(50) NOT NULL,
    file_path VARCHAR(500) NOT NULL,
    line INTEGER NOT NULL,
    body TEXT NOT NULL,
    review_comment TEXT NOT NULL,
    severity VARCHAR(50) NOT NULL,
    categories VARCHAR(200) NOT NULL,
    fix_suggestion TEXT NOT NULL,
    created_at VARCHAR(100) NOT NULL,
    confidence_score VARCHAR(50) NOT NULL,
    issue_url TEXT NOT NULL
);
```

### `live_review_requests`

Live review session metadata. `duration_seconds` is computed from `start_time` / `end_time`; `expert_model_id` / `reflect_model_id` reference `models` and accept a model id or name on input.

```sql
CREATE TABLE live_review_requests (
    id BIGSERIAL PRIMARY KEY,
    project_name VARCHAR(200) NOT NULL,
    merge_requests_id INTEGER NOT NULL,
    merge_url TEXT NOT NULL,
    start_time TIMESTAMPTZ NOT NULL,
    end_time TIMESTAMPTZ NULL,
    duration_seconds INTEGER NULL,
    expert_model_id INTEGER NULL,
    reflect_model_id INTEGER NULL,
    review_file_num INTEGER NOT NULL DEFAULT 0,
    diff_part_num INTEGER NOT NULL DEFAULT 0,
    review_num INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NULL,
    updated_at TIMESTAMPTZ NULL,
    deleted_at TIMESTAMPTZ NULL
);
```

### `ai_assistant_user_feedback`

User feedback for AI Assistant features, tracking the issue from reporting to resolution.

```sql
CREATE TABLE ai_assistant_user_feedback (
    id BIGSERIAL PRIMARY KEY,
    domain VARCHAR(50) NOT NULL,
    tool_version VARCHAR(100) NULL,
    issue_description TEXT NOT NULL,
    reporter VARCHAR(200) NOT NULL,
    reported_at TIMESTAMPTZ NOT NULL,
    priority VARCHAR(20) NULL,
    assignee VARCHAR(200) NULL,
    status VARCHAR(20) NOT NULL,
    estimated_resolution_at TIMESTAMPTZ NULL,
    actual_resolution_at TIMESTAMPTZ NULL,
    bugfix_version VARCHAR(100) NULL,
    progress_tracking TEXT NULL,
    remarks TEXT NULL,
    created_at TIMESTAMPTZ NULL,
    updated_at TIMESTAMPTZ NULL,
    deleted_at TIMESTAMPTZ NULL
);
```

`domain` is one of `知识管理`, `辅助设计`, `代码分析`, `问题定位`, `Agent`, `公共`; `status` one of `open`, `close`, `cancel`; `priority` one of `高`, `中`, `低`.

### `review_slices` and `review_summary`

Per-slice and aggregated metrics of the MR live review process (expert and reflector model timings, comment counts, retries, pass counts).

```sql
CREATE TABLE review_slices (
    id BIGSERIAL PRIMARY KEY,
    project_id VARCHAR(100) NOT NULL,
    mr_iid VARCHAR(100) NOT NULL,
    start_time TIMESTAMPTZ NOT NULL,
    review_id VARCHAR(100) NOT NULL,
    expert_model_name VARCHAR(200) NOT NULL,
    reflector_model_name VARCHAR(200) NOT NULL,
    expert_duration DOUBLE PRECISION NULL,
    reflector_duration DOUBLE PRECISION NULL,
    expert_comments INTEGER NULL,
    reflector_passed INTEGER NULL,
    expert_retries INTEGER NULL,
    reflector_retries INTEGER NULL,
    result VARCHAR(500) NULL,
    created_at TIMESTAMPTZ NULL,
    updated_at TIMESTAMPTZ NULL,
    deleted_at TIMESTAMPTZ NULL
);

CREATE TABLE review_summary (
    id BIGSERIAL PRIMARY KEY,
    project_id VARCHAR(100) NOT NULL,
    mr_iid VARCHAR(100) NOT NULL,
    start_time TIMESTAMPTZ NOT NULL,
    review_id VARCHAR(100) NOT NULL,
    expert_model_name VARCHAR(200) NOT NULL,
    reflector_model_name VARCHAR(200) NOT NULL,
    file_modified_count INTEGER NULL,
    total_duration DOUBLE PRECISION NULL,
    slice_count INTEGER NULL,
    expert_avg_duration DOUBLE PRECISION NULL,
    expert_trigger_count INTEGER NULL,
    expert_total_comments INTEGER NULL,
    expert_avg_comments DOUBLE PRECISION NULL,
    expert_total_retries INTEGER NULL,
    reflector_avg_duration DOUBLE PRECISION NULL,
    reflector_trigger_count INTEGER NULL,
    reflector_total_comments INTEGER NULL,
    reflector_avg_comments DOUBLE PRECISION NULL,
    reflector_total_retries INTEGER NULL,
    reflector_total_passed INTEGER NULL,
    timeout BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NULL,
    updated_at TIMESTAMPTZ NULL,
    deleted_at TIMESTAMPTZ NULL
);
```

Durations are seconds, counters are integers, averages are floats.

## Schema validation

```bash
python manage.py prod init_db
python manage.py prod check_db_schema --dry-run
```

`check_db_schema --fix` creates missing tables, adds missing columns, drops extra columns and defaults, fixes nullable / type / unique mismatches, adds missing auto-increment identity, creates missing model-declared indexes (`CONCURRENTLY`), recreates drifted index definitions, and drops retired indexes. Review the dry-run output before applying fixes to production.
