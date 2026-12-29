# Database Schema

The database schema is intentionally not owned by Django migrations. Router models use `managed = False`; do not run `makemigrations` for normal schema drift. The live database should be validated with `check_db_schema`.

## Required Tables

`check_db_schema` compares the live database against every model in `router/models.py`. The required tables are:

- `ips`
- `departments`
- `user_ips`
- `models`
- `servers`
- `external_routes`
- `external_model_mappings`
- `requests`
- `whitelist`
- `server_operations`
- `mr_live_review`
- `codehub_review`
- `daily_mr_review`
- `live_review_requests`
- `ai_assistant_user_feedback`
- `review_slices`
- `review_summary`

## Production Table Scale

Row counts this router serves in production (as of 2026-08; update when the magnitude changes):

| Table | Rows (order of magnitude) | Notes |
| --- | --- | --- |
| `models` | < 10 | hot-path lookups per request |
| `servers`, `departments`, `whitelist` | < 100 each | `servers` rows are updated per request |
| `external_routes`, `external_model_mappings` | < 100 each | one small lookup per chat request (the requested name's policy, then the provider's keys); circuit updates write the whole `base_url` group |
| `ips`, `user_ips` | ~1,000 | |
| `requests` | ~7,000,000, expected to reach ~100,000,000 | ~12k requests/hour, no retention job; append-heavy with several UPDATEs per row |

Any schema or query change must be designed against these magnitudes, in particular:

- Every hot-path query against `requests` must be index-backed (verify with `EXPLAIN` before shipping). One sequential scan of `requests` costs seconds of CPU, and hot-path queries run per request — even a handful of seq scans per second can saturate the database host.
- Assume `requests` holds ~100M rows when adding columns or indexes; `CREATE INDEX CONCURRENTLY` (what `check_db_schema --fix` emits) is mandatory for live creation.
- Small tables are fully cached, so per-request reads are cheap — but per-request `UPDATE`s on the same `servers` rows still cause row-lock contention and dead-tuple churn.

## Timezone

Datetime columns should use `TIMESTAMPTZ` on PostgreSQL. The router runs with `TIME_ZONE = Asia/Shanghai` and sets the database connection time zone to `Asia/Shanghai`, so request lifecycle times such as `send_time` and `end_time` are saved and read in Beijing time.

## Core Access Tables

`ips.vip` is admin-managed. Set it to `TRUE` for client IPs allowed to use `server.vip_port`; non-VIP IPs that use the VIP port receive HTTP 503.

```sql
ALTER TABLE ips ADD COLUMN vip BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE ips ADD COLUMN concurrent_multiplier DOUBLE PRECISION NOT NULL DEFAULT 1.0;
```

`ips.concurrent_multiplier` is **deprecated** (issue #301): admission no longer reads it. Concurrency is now scoped by `user_ips` instead of inflated per IP:

- A `user_ips` row with `vip = TRUE` means the employee is VIP and has **no concurrency limit**, on any port (VIP-port requests were already exempt; `requests.vip = TRUE` keeps VIP traffic out of everyone's counts).
- Every other employee gets the base limit of the entrance model (`models.concurrent_limit`, or `router.auto_concurrent_limit` for `auto`; ×4 during the off-peak boost window). In-flight requests counted against him are those on any of his `user_ips` rows (apikey- or IP-backed) **or** from his bound IPs — a request with both his apikey and from his IP counts once. Employees sharing one NAT IP therefore keep independent quotas.
- Traffic with no resolvable identity (unknown IP, no apikey) keeps the plain per-IP bucket.

TODO(#301 phase 2): drop the `concurrent_multiplier` column (`check_db_schema --fix`), remove the Django field, `IPRepository.update_concurrent_multiplier`, the `/api/concurrent_multiplier/update` endpoint, and the multiplier column of `/api/ip/list`.

`departments.is_allowed`, `user_ips.department_id`, and `whitelist.is_allowed` form the permission chain:

```text
user_ips -> departments.is_allowed -> whitelist (expire_time, user_name)
```

`departments.manager` is admin-managed and holds the department manager's name. It plays no role in the permission chain:

```sql
ALTER TABLE departments ADD COLUMN manager VARCHAR(100) NOT NULL DEFAULT '';
```

`whitelist` entries are due-time limited: an entry grants access only while `is_allowed = 1` and before `expire_time` (`NULL` = never expires). Admission matches a whitelist entry by `employee_no`, or by `user_name` against `user_ips.user_charge` (the person in charge CMDB recorded for the IP — some IPs resolve a `user_charge` but no department, leaving `department_id` NULL).

Complete identities (a `user_ips` row with `employee_no` and a resolvable department) follow the department chain; an explicitly disallowed department is denied unless whitelisted. Incomplete identities — no `user_ips` row for the IP (including an IP whose row the CMDB refresh deactivated), no `employee_no`, or a department CMDB could not resolve (NULL, unknown id, or the whitelist apikey-bypass `0`) — are rescued only by the whitelist, then by `admission.allow_when_user_info_missing` (`false` in the shipped config). Registered API keys skip the permission check entirely (a valid key authorizes on its own); their gate is registration-time, re-applied by the CMDB refresh: after CMDB writes the key row, an allowed department passes, otherwise only a whitelist entry rescues (`employee_no` against `whitelist.employee_no`, `user_charge` against `whitelist.user_name`), and a key that fails both is stored with `is_valid = false`. The proxy refuses requests presenting such a key with HTTP 403 (`invalid_apikey`) instead of falling back to IP-based admission.

Whitelisted employees may also register an apikey without CMDB (`POST /api/apikey`): the `user_ips` apikey row is inserted directly with `department_id = 0`, and the CMDB sync overwrites the department once CMDB can resolve one. Until then the whitelist entry is the key's only authorization basis, so a `department_id = 0` row is re-checked against the whitelist on every proxy request (issue #337): once no active entry rescues it (removed, `is_allowed = 0`, or past `expire_time`), the row is deactivated and the key refused with HTTP 403 (`invalid_apikey`) — it cannot outlive the whitelist entry it was registered under.

```sql
ALTER TABLE whitelist ADD COLUMN expire_time TIMESTAMPTZ NULL;
```

### API-Key Identity Foundation

`user_ips` supports separate IP-backed and API-key-backed rows. An IP-backed row has `ip_id > 0` and an empty `apikey`; an API-key-backed row has `ip_id = 0` and a nonempty `apikey`. Nonzero IP IDs and nonempty API keys are individually unique, and an employee can have only one active API-key row.

`employee_no` resolution is apikey-first (issue #287): a valid Bearer key makes the API-key-backed row the identity and its `employee_no` wins over the IP-backed row's. A key row stored without an `employee_no` (e.g. inserted directly rather than via `/api/apikey`) borrows the IP-backed row's `employee_no`, so admission and whitelist matching still resolve one. A Bearer key matching no `user_ips` row falls back to the IP-backed identity — unchanged behavior, but now with a warning logged, since a client presenting an unknown credential is almost always a misconfiguration.

API-key rows are never hard-deleted. Invalidation (and a denied registration) store `is_valid = false` and keep the row as a tombstone, so `requests.user_ip_id` keeps resolving the employee for stats — the partial unique index `uniq_user_ips_active_emp_key` already permits one active plus any number of invalidated rows per employee, so no schema change is involved. Registration checks the key string against every stored row: one owned by the same `employee_no` is revived in place (same id), one owned by a different employee is rejected with HTTP 409, and a fresh string inserts a new row.

IP-backed rows can be deactivated the same way by the CMDB refresh (`manage.py refresh_user_info`): when CMDB reports no holder for the IP, or a holder whose department may not use the router with no whitelist rescue, the row gets `is_valid = false` (data refreshed first, row id kept). Identity resolution ignores such a row (`get_by_ip_id` filters `is_valid = true`), so the IP is treated like one CMDB never knew — a stale valid row would otherwise lend the previous holder's department and VIP flag to whoever sits at the IP now. The next refresh that reports an authorized holder revives the row (`is_valid = true`); whitelisted employees are never deactivated this way, because an invalidated IP resolves to an identity with no `employee_no`/`user_charge` for the request-time whitelist match.

`user_ips.vip` now drives identity-based VIP routing: a request carrying a VIP `user_ips` row (apikey- or IP-backed) is routed through the VIP server pool on the normal port. `ips.vip` still gates VIP-port admission. VIP load accounting uses `requests.vip` (set for VIP-channel and VIP-identity requests); the old `requests.user_ip_id = 2` sentinel is retired. `requests.user_ip_id` now holds the real backing `user_ips.id`, or `0` when no identity resolves.

Before applying the schema change, these preflight queries must return no rows:

```sql
SELECT id, ip_id FROM user_ips WHERE ip_id IS NULL OR ip_id <= 0;
SELECT ip_id, COUNT(*) FROM user_ips WHERE ip_id > 0 GROUP BY ip_id HAVING COUNT(*) > 1;
```

Apply the table changes while writes are stopped. If the existing unconditional IP constraint has a nonstandard name, find it in `pg_constraint` and drop that name instead of `user_ips_ip_id_key`.

```sql
BEGIN;

LOCK TABLE user_ips IN ACCESS EXCLUSIVE MODE;

ALTER TABLE user_ips ADD COLUMN apikey VARCHAR(255) NOT NULL DEFAULT '';
ALTER TABLE user_ips ADD COLUMN vip BOOLEAN NOT NULL DEFAULT FALSE;

UPDATE user_ips AS user_row
SET vip = ip_row.vip
FROM ips AS ip_row
WHERE user_row.ip_id = ip_row.id
  AND user_row.ip_id > 0;

ALTER TABLE user_ips DROP CONSTRAINT IF EXISTS user_ips_ip_id_key;
ALTER TABLE user_ips ALTER COLUMN ip_id SET DEFAULT 0;
ALTER TABLE user_ips ALTER COLUMN ip_id SET NOT NULL;
ALTER TABLE user_ips ADD CONSTRAINT user_ips_credential_xor CHECK (
    (ip_id > 0 AND apikey = '') OR (ip_id = 0 AND apikey <> '')
);

ALTER TABLE requests ADD COLUMN vip BOOLEAN NOT NULL DEFAULT FALSE;

COMMIT;

CREATE UNIQUE INDEX CONCURRENTLY uniq_user_ips_nonzero_ip
    ON user_ips (ip_id) WHERE ip_id > 0;
CREATE UNIQUE INDEX CONCURRENTLY uniq_user_ips_nonempty_apikey
    ON user_ips (apikey) WHERE apikey <> '';
CREATE UNIQUE INDEX CONCURRENTLY uniq_user_ips_active_emp_key
    ON user_ips (employee_no)
    WHERE apikey <> '' AND is_valid = TRUE AND deleted_at IS NULL;
CREATE INDEX CONCURRENTLY idx_user_ips_employee_no ON user_ips (employee_no);
CREATE INDEX CONCURRENTLY idx_req_vip_proc_model
    ON requests (model_id) WHERE task_status IN ('processing', 'prefilling', 'decoding') AND vip = TRUE;
```

Do not convert historical `requests.user_ip_id` values or derive `requests.vip` in this phase. Rollback is safe only before API-key rows are registered; afterward, dropping `apikey` would destroy registered credentials.

> Note: after the request-identity rollout, `requests.vip` is the active VIP-accounting column. If you need historical VIP traffic reflected, run a one-time `UPDATE requests SET vip = TRUE WHERE user_ip_id = 2;` backfill before retiring the sentinel.

## `models` Table

Important model columns:

```sql
ALTER TABLE models ADD COLUMN concurrent_limit INTEGER NULL DEFAULT 3;
ALTER TABLE models ADD COLUMN max_tokens INTEGER NOT NULL DEFAULT 20480;
ALTER TABLE models ADD COLUMN vip INTEGER NULL;
ALTER TABLE models ADD COLUMN deprecation VARCHAR(500) NULL;
ALTER TABLE models ADD COLUMN is_routing_model BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE models ADD COLUMN auto BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE models ADD COLUMN complexity_min INTEGER NULL;
ALTER TABLE models ADD COLUMN complexity_max INTEGER NULL;
ALTER TABLE models ADD COLUMN multimodal BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE models ADD COLUMN model_path VARCHAR(500) NULL;
```

`vip` is admin-managed. Set it to a positive integer to enable VIP routing for that model. The value is the per-active-VIP-server workload threshold above which the router promotes another normal server into the VIP pool. `NULL` or `0` disables VIP routing for the model.

`deprecation` is admin-managed. If it is not `NULL`, the router returns HTTP 400 with this value as the error message. This block applies to the normal port only; VIP-port requests for a concrete model are still served from that model's own servers. Deprecation does not affect auto-routing target eligibility: a deprecated model with `complexity_min`/`complexity_max` set can still serve `auto` requests.

`is_routing_model` marks models that can receive internal complexity-classification requests, normal-port small-request routing (which applies to auto requests only), and normal-port requests from the sessions listed in `router.forced_routing_sessions` whatever model they name (issue #357).

`auto` controls auto-routing entry, not target eligibility. Exact `model: auto` requests enter auto routing case-insensitively. On the normal port, requests for a concrete model with `auto = TRUE` also enter auto routing. On the VIP port, concrete model requests keep the requested model.

`complexity_min` and `complexity_max` are text auto-routing target bounds. Both must be non-NULL, between 1 and 10, and `complexity_min <= complexity_max`. A returned complexity score must match exactly one target model. When it does not (overlapping ranges, a range gap), or when the routing LLM yields no score at all, the request is routed as complexity 1 — so the range covering 1 is what every fallback relies on — and the reason is recorded in `requests.router_result`.

`multimodal` marks the model as eligible for auto-routed requests that contain `image_url` chat parts.

`model_path` is admin-managed and locates the underlying model artifact for tokenizer counting: a local directory or a Hugging Face repo id passed to `AutoTokenizer.from_pretrained`. It is used only when `tokenizer.enabled` is on; counting runs after a model is selected. `NULL` (or the toggle off) leaves `estimate_tokens` at the fast heuristic value. It is set via `/api/add_server`.

## `servers` Table

Current server columns:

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

CREATE INDEX servers_online_model_idx
    ON servers (is_online, model_id)
    WHERE deleted_at IS NULL;

CREATE UNIQUE INDEX CONCURRENTLY uniq_servers_model_base_url_api_key
    ON servers (model_id, base_url, api_key)
    WHERE deleted_at IS NULL;
```

`base_url` should include the upstream API prefix expected by the router, normally `/v1`. The proxy appends the incoming path such as `chat/completions`. Several rows may share one `base_url` when the endpoint behind it dispatches each `api_key` to a different backend (issue #310): a row's identity is the `(model_id, base_url, api_key)` tuple, and each such row is an independent routing target with its own workload, circuit state, health probe, and prefix-cache affinity. Postgres treats NULLs as distinct, so the unique index does not block duplicate key-less rows — that case is enforced by `/api/add_server`.

`cache_time` controls how long successful prefix-cache entries for this server stay valid in Redis.

`csb_token`, when present, is injected into upstream requests as the `csb-token` header.

`api_key` (issue #279) holds the credential for servers managed by an external system that only accept one specific key. When present, every upstream send to that server — normal, stream, retries, PD prefill and decode, health probes, and add-server verification — strips the client's `Authorization`/`x-api-key`/`api-key` headers and sends `Authorization: Bearer <api_key>` instead (see `build_upstream_headers` in `router/utils/headers.py`). `NULL` keeps today's behavior: the client's own `Authorization` is forwarded. It is set via the optional `api_key` field of `/api/add_server` (masked in the response); like other admin-maintained columns it can also be set directly on existing rows. It also differentiates rows that share a `base_url` (issue #310 — one endpoint dispatching each key to a different backend). The column is added by `check_db_schema --fix` (it surfaces `ALTER TABLE servers ADD COLUMN api_key VARCHAR(500) NULL`).

`circuit_state`, `consecutive_failures`, `last_state_change_at`, and `cooldown_seconds` are router-managed circuit-breaker fields. Closed servers are routable. Open servers become half-open after cooldown. Half-open servers are routable for probe traffic.

`workload` is router-managed. It is incremented before an upstream send and decremented when the request finishes or stale processing cleanup runs. Auto-routing classifier servers are selected by this value.

`vip` and `vip_cooldown` are router-managed. The router promotes and demotes servers automatically based on VIP request load.

`context_window` is an optional per-server context-window ceiling that must be maintained manually (set it to the server's real limit, e.g. vLLM's `--max-model-len`). It is not used to pre-filter candidate servers. When an upstream rejects a request with an overflow error whose message contains this value, the router retries on a larger-window server of the same model — for single-node servers on the main proxy path, and for PD clusters on the prefill phase (the prefill probe is the first upstream call, so overflow always surfaces there). The router never switches to a different model on overflow. `NULL` means unlimited (and disables the overflow retry for that server). Keep decoder windows `NULL` or strictly larger than their prefiller's: the larger-window candidate query drops any server — including a cluster's decoders — whose `context_window` is not larger than the failed prefiller's.

`weight` is the server's capacity multiplier and suggested workload (default 1). Server selection compares normalized load `workload / weight`, so a server with weight 2 is chosen over a weight-1 server as long as its own workload is below twice the other's. Decoders normalize the same way: they are chosen by least `active_tokens / weight` within their cluster, so a weight-2 decoder absorbs about twice the tokens of a weight-1 one (issue #331). It is also the per-server overload threshold for prefix-cache affinity: the chooser escapes the affinity-matched server — cached, partial, or busy holder — (falling back to least-loaded selection among all candidates) only when its in-flight workload has reached its `weight` **and** exceeds twice the lightest candidate's workload, so affinity is kept unless a materially lighter server exists (mixed servers and prefillers; decoders keep their own `active_tokens` path). Within a cluster this comparison uses the prefillers' own prefill-side workloads — the decode-side floor below is shared by every same-cluster prefiller and would flatten it, disabling the escape (issue #339); the floored view still triggers the escape and ranks the global fallback across scopes. Set it to the server's suggested concurrent request count (e.g. 4 for a 910C pool, 2 for a 910B4 pool). VIP channel candidates are restricted to weight-1 servers.

`role` is the server's PD-disaggregation style:

- `mixed` — single-node server, handles both prefill and decode. Never a cluster member: **keep `group_id` NULL for mixed servers** (the router ignores a mixed server's `group_id`, but a set value is a configuration error).
- `prefiller` (n-prefiller) — PD prefiller taking **new** requests (<90% prefix match). Also serves prefix-cached requests when it has no new prefill in flight.
- `prefix-prefiller` (p-prefiller) — PD prefiller for **prefix-cached** requests (>90% prefix match, KV pulled from the cluster pool via RDMA when every holder is busy with a new prefill or overloaded). Requires `group_id`. Holders are n- and p-prefillers alike and are tried in affinity order (issue #358): the server that processed the conversation's latest turn — longest matched prefix, then most recent entry — keeps it whatever the load, so a p-prefiller that has served a turn keeps the conversation over an idle n-prefiller holder until it is #247-overloaded; the busy-holder switch below stays the only way a conversation moves onto the p-tier, and a 50–90% partial match held by a p-prefiller still goes to an in-cluster n-prefiller. When the busy-holder switch or the cached-class escape picks a p-prefiller, it chooses the same-cluster one sharing the longest `base_url` prefix with the **origin** — the server that wrote the matched cache entry (`last_match`'s request ran on it) — because a kv pool can be finer than the cluster (e.g. per-host pools: `http://aaa:10x0/v1` share one pool, `http://bbb:10x0/v1` another); equal-prefix ties break on least load, and with no origin the tier keeps plain least-loaded. Give p-prefillers a larger `weight` than n-prefillers: it raises their #247 overload threshold (how much a sticky conversation's load they absorb) and keeps them preferred under normalized load wherever load still decides (p-tier ties, small-request lane).
- `decoder` — PD decoder, chosen after prefill by least weight-normalized `active_tokens` within its cluster. Never directly routable.

A cluster = prefiller-role servers sharing a non-empty `group_id` (plus its decoders). **Whether the cluster's prefillers share one kv-cache pool is decided by composition: a group is a shared pool iff it has at least one `prefix-prefiller`** (the p/n split is the deployment signal that prefillers transfer KV among themselves; membership ignores online/circuit state so a pool's scope cannot flip while a p-prefiller restarts). An all-`prefiller` group has **no intra-cluster KV transfer**: each of its prefillers is a standalone affinity scope — cached and partial requests stick to the server that actually holds the prefix (escaping only through that server's own #247 overload gate), instead of being placed on a same-cluster sibling under the (false) RDMA-pull assumption, which silently degenerated to a full re-prefill. Prefillers and decoders require `group_id`; blank-`group_id` prefillers keep server-based (non-cluster) routing. `role` was widened from `varchar(12)` to `varchar(32)` for `prefix-prefiller` (16 chars) — deploy the router first, then apply the ALTER (surfaced by `check_db_schema`), then assign `prefix-prefiller` roles:

```sql
ALTER TABLE servers ALTER COLUMN role TYPE varchar(32);
```

`active_tokens` is a decoder-only load estimate (router-managed): reserved when a decoder is chosen after prefill and released when its decode phase ends. A cluster's decode-side pressure — the average of its decoders' weight-normalized workloads — floors each prefiller's effective load during selection: the prefiller competes as `max(workload / weight, avg(decoder workload / decoder weight))`, the bottleneck of its prefill and decode sides with each normalized by its own capacity exactly once, so a decode-saturated cluster is not mistaken for an idle prefiller no matter how large the prefiller's own `weight` (issue #331: decoders are chosen by `active_tokens`, not workload, so the average, not the least-busy decoder, reflects who serves the next request). The floor applies to cross-scope ranking only (cold/new placement and the escape's global fallback): within a cluster it is a constant offset shared by every prefiller, so the #247 overload escape and the within-cluster least-loaded ranking compare prefillers' own prefill-side workloads instead (issue #339).

## External Routing Tables (issues #287 / #373)

Models served by third-party OpenAI-compatible providers are configured in two tables, deliberately separate from `servers` (providers never join server selection, health probing or VIP logic). `external_routes` holds the providers' **API keys** (one row per key; `employee_no` stays on it as a record of who a key was issued to — no routing effect), `external_model_mappings` the **per-model policy**. `requests` is unchanged: external requests reuse its columns with the conventions at the end of this section.

A *provider* is the set of `external_routes` rows sharing one `base_url` and one `model_mapping_policy`; the rows are that provider's keys (one credential per row). The provider fields (`name`, `base_url`, `model_mapping_policy`) and the circuit-breaker fields are denormalized per row and always written for the whole `base_url` group, so every key of a provider sees the same circuit state — a new key row should be inserted with the group's current breaker values. `check_db_schema --fix` creates both tables and their partial unique indexes (expect multiple passes on first run: tables first, then identity/constraints/indexes).

```sql
CREATE TABLE external_routes (
    id BIGSERIAL PRIMARY KEY,
    name VARCHAR(100) NOT NULL,                 -- provider label; appears in router_result, keep short
    base_url VARCHAR(500) NOT NULL,             -- provider endpoint; ends with /v1, same convention as servers
    api_key VARCHAR(500) NOT NULL,              -- the key: the credential sent upstream (never empty)
    employee_no VARCHAR(50) NOT NULL DEFAULT '', -- record only: who the key was issued to (the #287 layout); no routing effect, not unique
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
CREATE UNIQUE INDEX CONCURRENTLY uniq_external_routes_key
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
CREATE UNIQUE INDEX CONCURRENTLY uniq_external_model_mappings_active   -- name kept from #287; definition narrowed to the model name
    ON external_model_mappings (internal_model_name) WHERE deleted_at IS NULL;
-- CHECK (mode IN ('primary', 'backup', 'never'))  (external_model_mappings_mode_valid)
```

`mode` is how the router uses the provider for the model:

| Mode | Meaning |
|---|---|
| `primary` | The provider is the only service (there is no internal deployment): every normal-port chat request for the name goes there. |
| `backup` | Internal servers serve. A **new conversation** — best cached prefix ratio below `external.continuation_prefix_hit` (default 0.5) — goes to the provider once the model's in-flight workload exceeds `external.overflow_ratio` (default 70 %) of its **designed workload** (pd-mix server: its `weight`; PD cluster: `min(Σ prefiller weights, Σ decoder weights)`; servers that are down — offline or circuit-open — are not routable and count for nothing; no routable server at all means every request overflows). A **continuation** stays where its prefix cache lives: with the internal server that holds it, or with the provider key that holds it. The internal admission checks (`max_tokens`, concurrency) apply before the decision. |
| `never` | The mapping is kept but never used (internal only; provider-only names then get the unknown-model 400). |

A **forced rule** (`external.forced_rules`, e.g. `[{zone: GREEN}]` for all GREEN-zone traffic) sends a request to its model's provider whatever the workload says — new conversation or continuation alike — on the normal port only; a `never` policy still wins. A forced request, like a `primary` one, skips the internal capacity checks at admission.

Model-name resolution is exact-match only — the GLM-5.2 vs glm-5.2 casing difference is an explicit policy row, not fuzzy logic. `internal_model_name` must equal `models.model_name` exactly whenever the model is also served internally; provider-only models (e.g. `deepseek-v4-pro`) have no `models` row and their `internal_model_name` is simply the exposed alias (there is no FK, so admin tooling should validate the exact-match rule on insert). A model has at most one policy (`uniq_external_model_mappings_active`).

Routing rules for a diverting decision (VIP-port requests never go external; identity VIP does not matter on the normal port):

- Concrete model name → forwarded to the provider: body `model` rewritten to `external_model_name`, client `Authorization`/`x-api-key`/`api-key` stripped, `Authorization: Bearer <api_key>` sent. Deprecation / max_tokens / concurrency checks are skipped for `primary` and forced requests (they govern internal capacity). The divert depends on the model (and, for forced rules, on the request's zone / identity), never on who configured a key.
- Key choice: the key that holds the conversation's prefix when the decision follows a holder (`k<id>` entry in the prefix cache, written by the previous turn's success for `external.prefix_cache_ttl_seconds`), else a random one among the provider's *usable* keys — `is_active`, `blocked_until` NULL or past, provider circuit routable — with the fewest in-flight requests (`workload`), so ties spread over the keys instead of always loading the lowest id. The key's `workload` is reserved at dispatch and released at completion (eager) or at the end of the stream, through the same ledger gate as `servers.workload`.
- Provider rate limits (429): an error containing *RPM limit exceeded* → wait `external.rpm_retry_delay_seconds` and retry the **same** key, at most `external.rpm_max_retries` times, then surface the 429; an error containing *RPH limit exceeded* → set the key's `blocked_until` to now + `external.rph_key_cooldown_seconds` and continue with the least-loaded other usable key (the reservation is handed over and the request row re-recorded with the new key's target); no key left → surface the 429. Any other 429, and any other 4xx, surfaces immediately. Rate limits never count toward the provider breaker.
- Concrete name whose model has `auto = TRUE` → the policy wins; without one, the request enters auto routing as usual.
- `model: auto` → auto routing runs first; the *resolved* model's policy then applies.
- No usable key (circuit open, every key inactive or blocked) → `ExternalRouteService.resolve` returns None and the request falls back to the internal pipeline (provider-only names then get the standard 400).

The provider circuit mirrors `servers` (`load_balancer.circuit_breaker.*` thresholds): transport errors and HTTP >= 500 count as failures; 4xx passes through without tripping (a bad key must not open the circuit for the provider's other keys). Open → half-open probe after `cooldown_seconds` (no probe limit — the key pool says nothing about the provider's health; a failed probe doubles the cooldown), success closes. On a failure the whole `base_url` group is updated in one statement.

Recording conventions: `router_result = "external:{name}:{internal_model_name}"` — the `external:` prefix must stay first because `AdmissionService` buckets in-flight rows by the prefix before the first colon (any other format would count external requests toward an internal model's or the auto concurrency bucket); it is persisted at dispatch, never NULL in flight. `target_pod_ip` stores `"<base_url>#k<external_routes.id>"` — the key that served the request, so `cleanup_stale_processing` releases the key's `workload` from in-flight rows the same way it releases servers' (rows written before issue #373 carry the bare `base_url` and name no key: nothing is released for them). `model_id` is the internal model's id when one exists, else 0 — provider-only names never get a `models` row created. `GET /v1/models` lists every `primary` name as its provider's (owned_by `external:<name>`, null capability limits) for every caller on the normal port, shadowing the internal entry; `backup` and `never` policies keep the gateway entry.

Upgrading from the per-employee layout of issue #287 (`external_routes.employee_no`, `external_model_mappings.is_enabled`) needs no hand-written DDL — `check_db_schema` converges the whole change (rehearsed on PostgreSQL 17 against a schema created by the old build). Because the old build reads the old columns while the new build reads `workload` / `blocked_until` / `mode`, the service must not be serving with the old build once the fix has run, nor with the new build before it:

1. With the new build checked out and gunicorn stopped: `python manage.py prod check_db_schema --dry-run`, which should list exactly this drift — missing `workload`, `blocked_until`, `mode`; extra `is_enabled`; the extra `api_key` default; the two missing CHECK constraints; the missing `uniq_external_routes_key`; the per-employee `uniq_external_routes_active` as an *extra unique index* (no model declares it any more); and *index definition drift* on `uniq_external_model_mappings_active` (same name as before, column list narrowed to `internal_model_name`).
2. `python manage.py prod check_db_schema --fix` applies it: `employee_no` itself stays (record only), the old per-employee routes index is dropped, the mapping unique is recreated under its kept name, and every existing policy row gets `mode = 'never'` (the column default). Rows with an empty `api_key` would violate the new CHECK constraint — deactivate or delete them first; the old build already kept such rows internal.
3. Start the new build, then set each policy's `mode` as configuration: `primary` for names that have no internal deployment (until then they answer the unknown-model 400), `backup` where the provider should take new conversations off a busy internal pool, `never` to keep a mapping unused.

Statistics: the `external:` prefix also lets the stats API tell provider rows from internal ones. Every endpoint takes `provider` (issue #371): `provider=internal` keeps the rows served by the `servers` table (`internal_only_q()` in `router/repositories/requests.py`, NULL-safe: a NULL or non-`external:` `router_result` counts as internally served), a provider label keeps that provider's rows, and no parameter keeps everything. The latency and period-count queries (`request_time_stats`, `model_request_time_stats`, `model_latency_boxplot`, `model_latency_stats`, `model_request_count_by_period`) excluded provider rows unconditionally under issue #308; since issue #373 they follow the same parameter — a `primary` model has nothing but provider rows. `GET /api/model_online_list` lists the models the router can serve: online servers, or an external policy whose provider has an active key.

## `requests` Table

Current request-tracking columns include:

```sql
ALTER TABLE requests ALTER COLUMN target_pod_ip TYPE VARCHAR(500);
ALTER TABLE requests ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE requests ADD COLUMN prefix_cache DOUBLE PRECISION NOT NULL DEFAULT 0;
ALTER TABLE requests ADD COLUMN final_prefix_cache INTEGER NOT NULL DEFAULT 0;
ALTER TABLE requests ADD COLUMN last_match BIGINT NULL;
ALTER TABLE requests ADD COLUMN router_result VARCHAR(300) NULL;
ALTER TABLE requests ADD COLUMN estimate_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE requests ADD COLUMN model_choosing_latency BIGINT NULL;
ALTER TABLE requests ADD COLUMN ttft BIGINT NULL;
ALTER TABLE requests ADD COLUMN prefill_latency BIGINT NULL;
ALTER TABLE requests ADD COLUMN decode_latency BIGINT NULL;
ALTER TABLE requests ADD COLUMN vip BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE requests ADD COLUMN session VARCHAR(255) NULL;
ALTER TABLE requests ADD COLUMN zone VARCHAR(10) NOT NULL DEFAULT 'YELLOW';
ALTER TABLE requests ADD COLUMN vllm_id VARCHAR(200) NULL;
```

`task_status` is one of the request lifecycle states used by the router, including `processing`, `success`, `failed`, `agent_disconnected`, and `incomplete`.

`attempt_count`, `target_pod_ip`, `prefix_cache`, and `last_match` are updated before each upstream attempt. For single-node (non-PD) requests `target_pod_ip` equals the server's `base_url`; when several active rows share that `base_url` (issue #310) it carries a `#s<server.id>` suffix so stale cleanup and workload reconciliation attribute the row to the exact server — readers without a suffix fall back to base_url attribution for legacy rows.

`prefix_cache` and `last_match` always describe the same Redis prefix-cache entry (issue #346): `prefix_cache` is that entry's match ratio for the request's rendered prompt text and `last_match` the request id that wrote it. On pd-disaggregation clusters the recorded entry is the winning cluster scope's best-matching entry as long as the placement stays inside that cluster (its KV is what the placement reuses, via local DRAM or an RDMA pull); when the #247 escape leaves the winning cluster, or on standalone servers, it is the selected server's own best entry. `prefix_cache` also classifies the row for `count_new_prefills_by_targets`, so an escaped placement records its own low ratio and counts as a new prefill on the escaping server.

`final_prefix_cache` stores cached-token usage parsed from successful upstream responses when available. On pd-disaggregation requests it is written the moment prefill completes — together with `input_token_cnt` and `prefill_latency` (see below) — from the prefiller's usage, and `finish()` only overwrites `input_token_cnt` / `output_token_cnt` / `final_prefix_cache` when the terminal write carries a non-zero count (write-when-known, like `ttft`), so a decode failure never resets the prefill counts to 0.

`router_result` stores auto-routing and small-request-routing decisions, prefixed by the originally requested model name. Examples: `auto:complexity:7`, `AUTO:cache_hit`, `source-model:small_request_routing`, `auto:routing_failed:missing_routing_server:no available routing server`.

`estimate_tokens` stores a token estimate of the original request body. At parse time it holds the fast heuristic estimate (`fast_estimate_tokens`, a char/byte heuristic that needs no model). When `tokenizer.enabled` is on and the resolved model has a `model_path`, it is overwritten with a real tokenizer count after model selection; otherwise it stays at the heuristic value. It is used for small-request routing (auto requests only, gated by this estimate) and VIP scale-down; it is not used to pre-filter candidate servers (server context-window handling is reactionary).

`model_choosing_latency` stores elapsed milliseconds from request receipt (`send_time`) to the first send of the request to an LLM server (the prefill probe for pd-disaggregation requests). It is recorded once per request, on the first dispatch, for every request that reaches a server — not only auto-routed ones; requests that fail before dispatch (e.g. no candidates, blocked) leave it NULL. `ttft - model_choosing_latency` is therefore the LLM-side time to first token as observed by the router.

`ttft` stores time-to-first-token in milliseconds, measured from request receipt (`send_time`). For streaming requests it ends at the first non-empty chunk received from the upstream server — for pd-disaggregation streaming requests this includes the prefill phase. For non-streaming pd-disaggregation requests it ends when the prefill probe completes (the probe generates exactly one token, so that completion is the first-token moment; see `_normal_decode` in `proxy_pd_forward.py` and `_stream_success` in `proxy.py`). Single-node non-streaming requests leave it NULL. The value is persisted at the first-token moment itself, together with the failure-agnostic phase metrics (issue #330): a request that later fails — mid-stream timeout, client disconnect, upstream error, decode failure — keeps its `ttft` as long as the first-token moment happened, and only requests that fail before any token was generated leave it NULL. `finish()` never overwrites a non-NULL `ttft`, so the eagerly persisted value is authoritative.

`prefill_latency` and `decode_latency` split pd-disaggregation upstream processing time into its two phases, in milliseconds; single-node requests leave both NULL. `prefill_latency` is the wall time of the prefill probe (probe dispatch to probe response) and is persisted the moment prefill completes — together with `input_token_cnt`/`final_prefix_cache`, whose values are equally final at that point — so it survives a later decode failure. It stays NULL when prefill itself never completed. `decode_latency` is the wall time of the decode phase, from the first decoder dispatch to the terminal end of the phase (success, upstream error, timeout, or client disconnect), including KV-transfer wait, decoder re-selection, and all recompute rounds; it is persisted when the phase ends, whatever the outcome. Both record the last PD attempt — a retry overwrites them with the new attempt's phases. For profiling, `ttft - model_choosing_latency - prefill_latency` on a streaming PD row is the KV-transfer + decoder-queue + recompute overhead before the first delivered token.

`session` stores the client session id extracted from the request headers (`x-session-id` and friends; see `router/utils/session.py`), capped at 255 chars, `NULL` when absent. The one exception: a request of a trivial chrys role — a role covered by a `role/*` entry of `router.forced_routing_sessions`, by default `approval_judge`, `context_recall`, `pet` and `session_title` — is stored as `{role}/{id}`, where `id` is the value of the session header (issue #376). Every other request keeps the id as sent, whatever `Chrys-Request-Role` it carries. Auto-routing uses the column for session-sticky model selection: the most recent committed `router_result` for the session wins with no time bound (issue #313), so a session keeps its model — including a deprecated one that still serves — until that model has no serving servers. This relies on `requests` rows persisting: there is no retention job today, and any future purge would silently cap stickiness at its cutoff. The `idx_requests_session_send` index on `(session, send_time)` backs that lookup and is declared in `RequestRecord._meta.indexes`; `check_db_schema` creates it when missing. Server selection reads the same column for the AI-SSSC harness (issue #381): a request carrying `AI-SSSC-HARNESS: RETRY-WITH-NEW-SERVER` is kept off the server — or PD cluster — named by the `target_pod_ip` of the session's newest dispatched row (`RequestRepository.last_session_target`, every `target_pod_ip` format resolved); with no other candidate the normal pick stands, and the `harness_retry_new_server` request-log event records `avoided_server_ids` and whether it was honoured.

`zone` (issue #382) stores the request's GREEN/YELLOW zone classification. A request carrying the client header `AI-SSSC-ZONE: GREEN` (header name matched case-insensitively, value matched exactly after trimming surrounding whitespace) records `GREEN`; no header, an empty value, or any other value records `YELLOW`. The column is `NOT NULL DEFAULT 'YELLOW'`, so existing rows and non-request writers (such as internal routing-probe rows) read as `YELLOW`. Blocked requests recorded through `RequestRepository.create_blocked` store the same classification. It is recorded metadata only and does not affect routing or admission.

`vllm_id` (issue #383) stores the `id` of the upstream response — the random hash id vllm-ascend puts on every response, used to trace the request in the vllm-ascend logs. It follows the `target_pod_ip` grammar so one column covers every path: a single-node or external request stores the bare id (`chatcmpl-…`); a pd-disaggregation request stores `P: <prefill id>` once its prefill probe answered and `P: <prefill id> -- D: <decode id>` once the decoder answered (the prefill probe is a real completion with its own `id`). Each part is written the moment it is known, like `ttft`: the prefill id goes into the same write as `input_token_cnt` / `prefill_latency` at prefill completion, the decode id of a streaming decode with the first `data:` frame of the decode round (a recompute round replaces it, so the row names the round whose output the client received), and the id of an eager response with the terminal write. A later failure never clears a value already written, so a decode that times out or a client that disconnects mid-stream still leaves `P: <prefill id>` — or the full pair — on the row. The column stays `NULL` for admission denials, for requests that failed before any upstream response existed (connect failure, read timeout), and for error bodies, which carry no `id`. Capped at 200 chars (the PD pair is ~92 chars with vllm's 41-char ids); `router/utils/target.py` builds the PD form (`pd_vllm_id`).

Internal routing-model calls used to classify auto-routed targets are also recorded in `requests`. These rows use `ip_id = 0`, `user_agent = "llm-choosing"`, `is_stream = FALSE`, and the routing model's `model_id`. Statistics APIs exclude `ip_id = 0` rows.

The required request-table indexes are declared in `RequestRecord._meta.indexes`. Processing partial indexes are important on large `requests` tables because the hot path counts only active `processing` rows.

Every declared index costs write work: a request row is inserted as `processing` and updated several times before it finishes, and each non-HOT update inserts a new entry into every index the row belongs to. Keep indexes thin and partial where the query allows it — the in-flight partial indexes hold only the few hundred active rows and are nearly free; the full-width ones (`idx_requests_session_send`, `idx_req_succ_model_send`, `idx_requests_success_send`) are the expensive ones — and check `EXPLAIN` plus `pg_stat_user_indexes.idx_scan` before adding or keeping one (issue #396).

`idx_requests_failed_end` (`end_time` where `task_status = 'failed'`, issue #396) backs the periodic failure aggregation: failed rows grouped by model, target pod and user inside an `end_time` window, with residual `status` / `fail_reason` exclusions. It is intentionally a bare `(end_time)` key — the grouping columns come from the heap, so no wide `varchar` column is duplicated into the index. Without it the query is a parallel sequential scan of the whole table.

> **Condition drift warning:** `check_db_schema` detects index *definition* drift — an index that exists under the declared name but with a different column list or partial-index `WHERE` condition — and `--fix` recreates it (`DROP INDEX CONCURRENTLY` + `CREATE INDEX CONCURRENTLY`). It does this by building the expected index on a temporary empty copy of the table and comparing the `pg_get_expr`-canonicalized definitions of both sides.
>
> This matters because Postgres silently stops using a partial index when the query predicate stops implying the index predicate (a query filtering `task_status IN ('processing','prefilling','decoding')` cannot use a partial index whose predicate is `task_status = 'processing'`). This exact drift disabled all four processing partial indexes from 2026-07-25 (PD-disaggregation statuses added to queries but not to the live indexes) until 2026-08-21, forcing every hot-path query into full sequential scans of the multi-million-row table.

**Retired indexes.** `check_db_schema` creates the declared indexes and drops the ones the models *retired*: a retired index is removed from `RequestRecord._meta.indexes` and its name registered in `RETIRED_INDEXES` (`router/models.py`). The command then reports it (`Retired index in requests: <name> …`) and `--fix` drops it with `DROP INDEX CONCURRENTLY IF EXISTS`, so the retirement reaches every environment through the tool instead of by hand. An undeclared index that is *not* registered is left alone — it may be an administrator's hand-made tuning (`servers_online_model_idx` is one) — which is why a retirement is registered rather than performed ad hoc. Register a name only after `EXPLAIN` shows no query needs it and `pg_stat_user_indexes.idx_scan` (read together with `pg_stat_database.stats_reset`) confirms nothing on the live database used it:

| Index | Retired | Why |
| --- | --- | --- |
| `idx_requests_model_send_ip` (`model_id, send_time, ip_id` where `ip_id IS NOT NULL`) | issue #396 | Its only candidate query, `count_distinct_ips_by_bucket`, has filtered `task_status = 'success'` since the index was introduced and is served by `idx_req_succ_model_send`; `EXPLAIN` chose the latter with or without it. A near-full-width index (second largest on the table) maintained on every insert for no reads. |

## Admin And Review Tables

`server_operations` records `/api/add_server` operations:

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

`add_server` requests that carry an `api_key` store it in plaintext in `request_data` (an internal audit table) and masked in `response_data`/the API response.

`mr_live_review` stores MR review ingestion and reporting data. `discussion_id` must be unique.

`codehub_review` stores CodeHub review issues. The `is_modified_completed` field (default `FALSE`) tracks whether the modification for the issue has been completed.

```sql
ALTER TABLE codehub_review ADD COLUMN is_modified_completed BOOLEAN DEFAULT FALSE;
ALTER TABLE codehub_review ADD COLUMN need_analysis BOOLEAN NULL;
ALTER TABLE codehub_review ADD COLUMN conclusion TEXT NULL;
```

`need_analysis` (nullable `BOOLEAN`) indicates whether the issue requires further analysis. `conclusion` (nullable `TEXT`) stores the analysis conclusion or resolution notes for the issue.

## `daily_mr_review` Table

`daily_mr_review` stores daily MR review issues. `issue_hash` must be unique and prevents duplicate issue creation.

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

`issue_hash` is the unique identifier computed from the issue content and location. `mr_hash` links the issue to the merge request. `confidence_score` indicates the review confidence level.

## `live_review_requests` Table

`live_review_requests` stores live review request metadata including project name, merge request details, start/end times, duration, model IDs used for expert and reflect phases, and review statistics.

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

`expert_model_id` and `reflect_model_id` reference the models table and track which models were used in the two-phase review process. `duration_seconds` is automatically calculated from `start_time` and `end_time`. `review_file_num`, `diff_part_num`, and `review_num` track review coverage statistics.

## `ai_assistant_user_feedback` Table

`ai_assistant_user_feedback` stores user feedback for AI Assistant tool features. The table tracks issue lifecycle from reporting through resolution.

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

`domain` must be one of: `知识管理`, `辅助设计`, `代码分析`, `问题定位`, `Agent`, or `公共`.

`status` must be one of: `open` (新建), `close` (已关闭), or `cancel` (已取消).

`priority` is optional and must be one of: `高`, `中`, or `低`.

`progress_tracking` is a free-text field for tracking resolution progress and intermediate updates.

The field definitions for these reporting tables are in `router/models.py`; `check_db_schema --dry-run` is the safest way to confirm that a live database matches the current model definitions.

## `review_slices` Table

`review_slices` stores review slice records for MR live review processing. Each slice represents a unit of review work with expert and reflector model details.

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
```

| Column | Type | Description |
|--------|------|-------------|
| `project_id` | VARCHAR(100) | Project identifier (string) |
| `mr_iid` | VARCHAR(100) | Merge request IID (string) |
| `start_time` | TIMESTAMPTZ | Review slice start timestamp |
| `review_id` | VARCHAR(100) | Review identifier (string) |
| `expert_model_name` | VARCHAR(200) | Expert model name used for review |
| `reflector_model_name` | VARCHAR(200) | Reflector model name used for review |
| `expert_duration` | DOUBLE PRECISION | Expert model processing duration in seconds |
| `reflector_duration` | DOUBLE PRECISION | Reflector model processing duration in seconds |
| `expert_comments` | INTEGER | Number of comments generated by expert model |
| `reflector_passed` | INTEGER | Number of reviews passed by reflector |
| `expert_retries` | INTEGER | Number of retry attempts by expert model |
| `reflector_retries` | INTEGER | Number of retry attempts by reflector model |
| `result` | VARCHAR(500) | Review result status or outcome |

`project_id`, `mr_iid`, `review_id`, `expert_model_name`, `reflector_model_name`, and `result` are string fields storing identifiers and model names.

`expert_duration` and `reflector_duration` track processing time in seconds (floating-point values).

`expert_comments`, `reflector_passed`, and `expert_retries` are integer counters for review metrics.

## `review_summary` Table

`review_summary` stores aggregated review summary statistics for MR live review processing. Each record represents a summary of multiple review slices with aggregated metrics for expert and reflector models.

```sql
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

| Column | Type | Description |
|--------|------|-------------|
| `project_id` | VARCHAR(100) | Project identifier (string) |
| `mr_iid` | VARCHAR(100) | Merge request IID (string) |
| `start_time` | TIMESTAMPTZ | Review start timestamp |
| `review_id` | VARCHAR(100) | Review identifier (string) |
| `expert_model_name` | VARCHAR(200) | Expert model name used for review |
| `reflector_model_name` | VARCHAR(200) | Reflector model name used for review |
| `file_modified_count` | INTEGER | Number of modified files reviewed |
| `total_duration` | DOUBLE PRECISION | Total review duration in seconds |
| `slice_count` | INTEGER | Number of review slices in this summary |
| `expert_avg_duration` | DOUBLE PRECISION | Average expert model processing duration per slice |
| `expert_trigger_count` | INTEGER | Number of times expert model was triggered |
| `expert_total_comments` | INTEGER | Total comments generated by expert model |
| `expert_avg_comments` | DOUBLE PRECISION | Average comments per expert trigger |
| `expert_total_retries` | INTEGER | Total retry attempts by expert model |
| `reflector_avg_duration` | DOUBLE PRECISION | Average reflector model processing duration per slice |
| `reflector_trigger_count` | INTEGER | Number of times reflector model was triggered |
| `reflector_total_comments` | INTEGER | Total comments generated by reflector model |
| `reflector_avg_comments` | DOUBLE PRECISION | Average comments per reflector trigger |
| `reflector_total_retries` | INTEGER | Total retry attempts by reflector model |
| `reflector_total_passed` | INTEGER | Total reviews passed by reflector |
| `timeout` | BOOLEAN | Whether the review timed out (default FALSE) |

**String fields**: `project_id`, `mr_iid`, `review_id`, `expert_model_name`, `reflector_model_name`

**Duration fields (floating-point)**: `total_duration`, `expert_avg_duration`, `reflector_avg_duration`

**Counter fields (integer)**: `file_modified_count`, `slice_count`, `expert_trigger_count`, `expert_total_comments`, `expert_total_retries`, `reflector_trigger_count`, `reflector_total_comments`, `reflector_total_retries`, `reflector_total_passed`

**Average fields (floating-point)**: `expert_avg_comments`, `reflector_avg_comments`

This table aggregates data from `review_slices` to provide a high-level summary of review performance metrics.

## Schema Validation

Use the management commands to validate schema state:

```bash
python manage.py test init_db
python manage.py test check_db_schema --dry-run
```

`check_db_schema --fix` can create missing tables, add missing columns, drop extra columns/defaults, fix nullable/type/unique mismatches, add missing auto-increment identity, create missing model-declared indexes, and drop indexes registered as retired (`RETIRED_INDEXES`). Review the dry-run output before applying fixes to production.
