# llm-router

A Django + Gunicorn based reverse-proxy / API gateway that sits in front of one or more OpenAI-compatible LLM inference servers (e.g. vLLM / SGLang clusters exposed via `/v1/...`). It performs admission control, auto model selection, prefix-cache-aware load balancing across upstream pods, retry / circuit-breaker / cancellable-upstream handling for both streaming (SSE) and non-streaming responses, and records every request's full lifecycle into PostgreSQL for monitoring and analytics. PostgreSQL is the source of truth for the router tables; Django models are unmanaged and the live schema is validated with dedicated commands.

## Documentation

- [Design](docs/design.md) — what the router does, module structure, contracts, request flow, data, logging and tests ([简体中文](docs/design.zh-CN.md))
- [Database Schema](docs/database_schema.md)
- [Configuration](docs/configuration.md)
- [Auto Routing](docs/auto_routing.md)
- [Setup](docs/setup.md)
- [API Endpoints](docs/api_endpoints.md)
- [Management Commands](docs/management_commands.md)
- [Tests](docs/tests.md)

## All Functions

- **Reverse Proxy / Gateway**
  - `/v1/<path>` catch-all proxy for OpenAI-compatible APIs (all HTTP methods, CSRF-exempt)
  - Streaming (SSE) and non-streaming forwarding with independent connect / read / total timeouts
  - Request body parsing: extracts `model` / `stream` / `max_tokens`, injects `stream_options.include_usage=true`, defaults missing `max_tokens`, and sends the effective budget on both `max_tokens` and `max_completion_tokens` so an upstream that only validates the latter rejects instead of clamping the output
  - Hop-by-hop / `Host` / `Content-Length` / `Content-Encoding` header stripping; per-server `csb-token` injection
  - Client-disconnect tracking via `gunicorn.socket` + `MSG_PEEK`; a background watcher cancels the in-flight upstream request in every phase — single-node, PD prefill, PD decode, streaming (even while blocked on a silent upstream), and external providers — and records HTTP 499 / `agent_disconnected` (issue #323)
  - Cancellable upstream HTTP client (custom urllib3 `PoolManager`/`Connection` that force-closes sockets on cancel)
  - `413 Request Entity Too Large` handling for oversize bodies
  - Special routing: `GET /v1/models` is dispatched to a random online server

- **Load Balancing & Server Selection**
  - Pluggable `ServerChooser` protocol with `ServerSelectionContext`
  - `PrefixCachePrebleServerChooser` (default): Redis-backed character-prefix cache, primary/secondary match thresholds, latest-holder selection among matches (the server holding the longest prefix — the conversation's latest turn — wins; ties go to the most recent entry and only then to least load, n- or p-prefiller alike, because switching holders forces an RDMA KV pull; issue #358), overload escape when an affinity-matched server (cached, partial, or busy-holder) reaches its `weight` and doubles the pool minimum (prefill-side own workloads within a cluster — the decode floor feeds only cross-scope ranking, issue #339), per-server `cache_time` eviction; cluster-scoped placement (busy-holder p-switch, cluster-first escape, in-cluster partials) applies only to shared-pool groups — those with at least one `prefix-prefiller` — while all-`prefiller` groups get per-server affinity (no intra-cluster KV transfer to assume); the busy-holder/escape p-switch target is the same-cluster p-prefiller sharing the longest `base_url` prefix with the origin server (the one that wrote the matched cache entry — kv pools can be finer than the cluster, e.g. per-host pools like `http://aaa:10x0/v1`), equal-prefix ties breaking on least load; small-request lane — partial/cold requests whose parse-time token estimate is below `PrefixCachePrebleServerChooser.SMALL_REQUEST_TOKEN_LIMIT` (16k) are treated as cached-class and placed on the least-loaded healthy `prefix-prefiller`, so short prompts do not queue behind long new prefills on n-prefillers (cached-class requests keep holder-first placement; no healthy p-prefiller falls back to the regular partial/cold placement); consecutive cache-miss eviction (issue #362) — when a request and the one that wrote its matched entry (`last_match`) both predicted a hit above 0.9 but actually hit below 0.8 (`final_prefix_cache / input_token_cnt`), the entries of every holder in the winning scope are removed from Redis on the matched prefix (`HDEL` per server, never `DEL`: all cluster members with an entry, since they share one KV pool, or the selected server alone for a standalone scope; other servers' entries untouched) and no fresh entry is written, so the conversation's next turn is routed as brand-new
  - `LeastConnectionServerChooser`: picks server with fewest in-flight `processing` requests
  - Candidate servers are filtered by online state, circuit-breaker state, soft delete, VIP pool, and model id (never by estimated request size)
  - Retry to another server **only** on a connection failure (request never reached the upstream) or a context overflow (HTTP 400 naming the server's `context_window`, retried on a same-model server with a strictly larger window — single-node path and PD prefill phase); read timeouts, other HTTP errors, and PD logic failures do not retry, to preserve POST idempotency. Bounded by `max_attempts_per_request`
  - Per-attempt logging of `server_attempt` and `multi_server_route` events
  - `servers.workload` counter incremented before send and decremented after (or by stale cleanup)

- **VIP Channel**
  - Second listening port (`server.vip_port`, default 8008 prod / 9001 test) routes traffic to a dedicated VIP server pool for VIP-eligible models (`models.vip > 0` is the workload threshold)
  - Client eligibility is controlled by `ips.vip`; non-VIP IPs on the VIP port receive HTTP 503 with `Port <vip_port> is closed, please use port <http_port>`
  - Router-managed `servers.vip` and `servers.vip_cooldown` track pool membership; non-VIP traffic never lands on VIP servers
  - Scale-up: on each VIP request, if `(current_load + 1) / active_vip_servers > threshold`, cancels a cooling cooldown if any, otherwise promotes the least-loaded normal server (subject to `vip.min_normal_servers` floor, default 2)
  - Scale-down: on each VIP request finish, if projected average drops below threshold, cools the least-loaded VIP server; if VIP load reaches zero, cools all active VIP servers; cooldowns demote after `vip.cooldown_seconds` (default 300)
  - VIP load counted via `requests.vip` (set for VIP-channel and VIP-identity requests) so leftover normal traffic on freshly-promoted servers does not skew scaling decisions
  - `release_vip_cooldowns` management command demotes expired cooldowns when the VIP channel is fully idle

- **Circuit Breaker & Health Probing**
  - Three states on `servers.circuit_state`: `closed` / `open` / `half_open`
  - Failure counter with `failure_threshold`; exponential cooldown capped at `max_cooldown_seconds`
  - Cooldown-expired servers auto-transition to `half_open` on next listing
  - Active `ServerHealthService` probes `GET <base_url>/<health_path>`; passive failures from `mark_unhealthy_status_codes` also trip the breaker

- **Admission Control & Permissions**
  - IP auto-creation on first request; background CMDB lookup for new IPs
  - Permission chain: `user_ips` → `departments.is_allowed` → `whitelist.is_allowed`, with a configurable fallback when user info is missing; whitelist-bypass apikeys (`department_id = 0`) are re-checked against the whitelist on every request and revoked once no entry rescues them (issue #337)
  - `check_max_tokens`: rejects when request exceeds model's `max_tokens` (or `unknown_model_max_tokens`); auto-routed requests (`model: auto` or `models.auto = TRUE`) are capped by `proxy.auto_max_tokens`
  - `check_concurrency`: per-(IP, model) limit using `ceil(model.concurrent_limit × ip.concurrent_multiplier)`; exact `auto` requests use `router.auto_concurrent_limit`; limits are multiplied by 4 overnight (22:00–09:00 Beijing time), from 19:00 on Wednesdays, Fridays and Saturdays, and all day Sunday
  - Auto routing: `model: auto` is case-insensitive; concrete models with `models.auto = TRUE` also enter auto routing on the normal port. Text targets are models with valid complexity bounds; multimodal targets are models with `multimodal = TRUE` (both ignore `deprecation`). Complexity matching is availability-aware: targets need a closed-circuit routable server, an unavailable matched model receives a circuit-pacing half-open probe or traffic diverts to the healthy survivor (`availability_probe` / `availability_fallback` router results, both session-sticky anchors). Whenever this yields no usable target — the routing LLM gives no score, or the score has no unique target (overlapping ranges, a range gap) — the request is routed as complexity 1 (`complexity:1:fallback:<reason>`, also a sticky anchor); there is no fallback model to configure. See [Auto Routing](docs/auto_routing.md) for the full selection sequence.

- **Opencode Client Compatibility**
  - Parses `opencode/<X.Y.Z>` from `User-Agent`
  - Hard-blocks clients ≤ `opencode.block_max_version` (default 1.2.26)
  - Delays failed opencode responses by `proxy.opencode_failure_delay_seconds` (default 180) to slow buggy retry storms

- **Request Lifecycle Tracking**
  - `processing` row inserted at proxy start; admission denials inserted directly as `failed`
  - Per-attempt update of `attempt_count`, `target_pod_ip`, `prefix_cache` (match ratio of the recorded entry), `last_match` (the request that wrote that entry; issue #346)
  - Final state: `end_time`, `latency`, `status`, `task_status` (`success` / `failed` / `agent_disconnected` / `incomplete`), token counts, cached-token counts when the upstream reports them
  - Zone classification: `zone` records `GREEN` when the request carries `AI-SSSC-ZONE: GREEN` (exact uppercase value), otherwise `YELLOW` (issue #382); it does not affect routing
  - Upstream response id: `vllm_id` stores the `id` vllm-ascend issues on every response, for tracing the request on the vllm-ascend side (issue #383) — the bare id for single-node and external requests, `P: <prefill id>` after the prefill probe and `P: <prefill id> -- D: <decode id>` once the decoder answered for pd-disaggregation requests, each part written the moment it is known
  - Auto-routing metadata: `router_result` and `estimate_tokens`; timing: `model_choosing_latency` (request receipt to first upstream send), `ttft` (request receipt to first token; streaming and pd-disaggregation requests), and pd-disaggregation phase timings `prefill_latency` / `decode_latency`. Internal routing LLM calls are recorded as separate `ip_id = 0` rows
  - Per-request log file under `log_path/YYYY/MM/DD/HH/MM/<id>.log`; every event line is prefixed with `[YYYY-MM-DD HH:MM:SS.mmm]` (the configured `TIME_ZONE`, same clock as the folder buckets). `start_prod.sh` uses `/data/router_log` with verbose request logging off, while `start_test.sh` uses `.logs/requests` and records the full request body as pretty JSON
  - Stale `processing` cleanup flips rows to `incomplete` and decrements workload counters

- **Statistics & Monitoring API**
  - `request_stats`, `total_request_count`, `input_token`, `output_token`, `model_request_stats`, `all_model_request_stats`
  - `request_time_stats`, `model_request_time_stats` (bucketed average latency)
  - `model_request_count_by_period`, `model_ip_count_by_period` (bucketed counts)
  - `model_latency_boxplot`: min/Q1/median/Q3/max + over-limit ratio, drops > 890s, trims top 1%
  - `model_latency_stats`: whole-range percentile map per model (`100%`…`0%`), no bucketing, no 890s drop, no trim
  - `user_agent_stats`: successful request counts per raw `user_agent` for a required `start_time`/`end_time` range, optionally filtered by employee number
  - `user_agent_usage_stats`: per-`user_agent` token sums, distinct user count and request count for a required time range
  - `user_token_stats`: per-user token sums for a required time range, with optional fuzzy `user_agent` filter
  - `non_ok_requests`: all request columns for rows whose `status` is not `"200 OK"` in a required time range, plus ip/model/employee/name
  - All statistics endpoints accept an optional `zone` filter (case-insensitive exact match, e.g. `zone=green` for `GREEN`/`YELLOW`)
  - Statistics endpoints that keep provider rows also accept an optional `provider` filter (issue #371): `provider=internal` for requests served by the `servers` table, or an `external_routes.name` label such as `provider=Turing`, matched case-insensitively as the `external:<provider>:` prefix of `router_result`
  - Every stats endpoint takes `provider` (issue #371): `internal` keeps the `servers`-served rows, a provider label keeps that provider's rows, no parameter keeps everything; the latency and period-count stats follow the same rule since issue #373 (a primary model has no internal rows); `GET /api/model_online_list` lists models with online servers or an external policy with an active key
  - `models`, `model_online_list`, `model_info` model catalog endpoints; automatic hour/day/month granularity selection in Asia/Shanghai
  - MR live review and CodeHub review ingestion/list/statistics endpoints

- **Management & Admin APIs**
  - `POST /api/whitelist/update` — upsert whitelist entry by `employee_no`
  - `POST /api/apikey` — register or rotate an employee API key (storage only; proxy identity support is deferred)
  - `GET /api/apikey` — look up an employee's active key by `employee_no` (masked preview only) or by `encrypted_employee_no` (Fernet token in, Fernet-encrypted key out via shared `encryption.emp_token_secret_key`, issue #335)
  - `POST /api/refresh_user_info` — kick off CMDB user refresh thread (requires `cmdb.enabled`)
  - `POST /api/add_server` — register a new upstream server after verifying its `/models`; rows are unique per `(model_name, base_url, api_key)` — several rows may share a `base_url` when the endpoint dispatches each `api_key` to a different backend (issue #310)
  - `POST /api/mr_live_review` and `POST /api/codehub_review` — ingest review records for reporting
  - `GET /api/download/ai_assistant` — download `AI_Assistant.exe`

- **External Provider Routing** (issue #373; the per-employee divert of #287 is retired)
  - Each model's `external_model_mappings` policy says how its provider is used: `primary` — the provider is the only service; `backup` — internal servers serve, and new conversations (prefix hit rate < 50 %) overflow to the provider once the model's in-flight workload exceeds 70 % of its designed workload (pd-mix `weight`; PD cluster `min(Σ prefillers, Σ decoders)`; down servers count for nothing) while continuations stay with the holder of their prefix; `never` — never used. `external.forced_rules` (e.g. all GREEN-zone traffic) sends requests to the provider regardless. The request is recorded, the body `model` is rewritten to the policy's `external_model_name` (exact match), and one of the provider's API keys — the `external_routes` rows sharing the policy's `policy_id` — replaces the client credential: the key holding the conversation's prefix when there is one, else the least-loaded active, non-blocked key
  - Provider 429s: "RPM limit exceeded" → wait and retry the same key (bounded); "RPH limit exceeded" → bench the key and switch to another; anything else is returned as is. Provider circuit breaker grouped by `base_url` (transport errors and 5xx trip; 4xx passes through): an open circuit or no usable key falls routing back to internal servers instantly
  - `model: auto` and `auto = TRUE` models route internally first and the resolved model's policy then applies; names without a policy keep the internal pipeline or the standard unknown-model 400; VIP-port requests always stay internal; `GET /v1/models` lists `primary` names (`owned_by: external:<provider>`) for every caller

- **Management Commands**
  - `init_db` — validate DB connectivity and required tables
  - `check_db_schema` — diff live schema against Django models; `--fix` emits/executes corrective DDL
  - `check_server_health` — probe servers, update circuit-breaker state, optionally recover offline servers
  - `cleanup_stale_processing` — drain abandoned `processing` rows and decrement workload counters
  - `release_vip_cooldowns` — demote VIP servers whose `vip_cooldown` has expired

- **Configuration**
  - `config.yaml` (overridable via `LLM_ROUTER_CONFIG`) deep-merged onto built-in defaults
  - Optional `router` config for the classifier prompt path, exact-auto concurrency, availability probes, and forced routing sessions
  - Env-var overrides for DB, Redis, `HTTP_PORT`, `VIP_PORT`, prefix-cache thresholds, Django secret/debug, test SQLite mode
  - `start_prod.sh` (ports 8001+8008, Redis 6379, 8×64) and `start_test.sh` (ports 9000+9001, Redis 6380, 1×8) gunicorn launchers
  - WSGI entrypoint validates DB connectivity on boot; `ClientDisconnectMiddleware` registered globally

- **Tests**
  - 34 pytest files covering proxy, parser, headers, SSE, errors, external provider routing, auto routing, context overflow, token/context-window filtering, Redis prefix cache, server choosers, circuit breaker, cancellable upstream, disconnect tracking, request logger, requests repository, workload accounting, schema check, management API, downloads, statistics API, MR/CodeHub APIs, opencode policy, manage.py wrapper, config env overrides, and VIP channel

## Notes

- Do not run `makemigrations` for schema changes unless the database ownership model changes.
- Do not commit real database passwords, upstream API keys, or corporate CMDB credentials.
