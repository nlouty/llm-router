# Configuration

Default configuration is loaded from `config.yaml` and deep-merged onto built-in defaults in `router/config.py`. Optional keys that are not present in the repository sample can still be supplied in your own config file.

## Example `config.yaml`

```yaml
log_path: ./logs/requests

server:
  bind: 0.0.0.0:8001
  vip_port: 8008
  data_upload_max_memory_size_mb: 50

vip:
  cooldown_seconds: 300
  min_normal_servers: 2

proxy:
  default_max_tokens: 58528
  unknown_model_max_tokens: 20480
  auto_max_tokens: 65536
  context_overflow_output_fallbacks: [38528, 18528]
  stream_connect_timeout_seconds: 30
  stream_read_timeout_seconds: 3660
  stream_total_timeout_seconds: 3660
  normal_connect_timeout_seconds: 5
  normal_read_timeout_seconds: 3660
  llm_choosing_timeout_seconds: 10
  client_disconnect_check_interval_seconds: 0.5
  stale_processing_minutes: 66
  opencode_failure_delay_seconds: 180

load_balancer:
  max_attempts_per_request: 3
  retry_status_codes: [502, 503, 504]
  mark_unhealthy_status_codes: [502, 503, 504]
  health_check_timeout_seconds: 2
  chooser_class: router.route_algorithm.prefix_cache_preble.PrefixCachePrebleServerChooser
  circuit_breaker:
    failure_threshold: 3
    base_cooldown_seconds: 30
    max_cooldown_seconds: 3000
    success_threshold: 1

prefix_cache:
  primary_match_threshold: 0.9
  secondary_match_threshold: 0.5
  max_prefix_chars: 2000000
  prefix_block_chars: 512
  redis:
    host: localhost
    port: 6379
    db: 0
    password: null

external:
  overflow_ratio: 0.7
  continuation_prefix_hit: 0.5
  rpm_retry_delay_seconds: 3
  rpm_max_retries: 2
  rph_key_cooldown_seconds: 300
  prefix_cache_ttl_seconds: 3600
  forced_rules: []          # e.g. [{zone: GREEN}]

opencode:
  enabled: true
  block_max_version: "1.2.26"

admission:
  allow_when_user_info_missing: false
  user_info_missing_message: "Access denied, you do not have permission"

encryption:
  emp_token_secret_key: ""

tokenizer:
  enabled: false

cmdb:
  enabled: false
  dummy: true
  refresh_interval_between_ips_seconds: 1

router:
  system_prompt_path: router/assets/router_system_prompt.md
  auto_concurrent_limit: 8
  availability_probe_enabled: true
  forced_routing_sessions: [dsh-pet, approval_judge/*, context_recall/*, pet/*, session_title/*]

database:
  host: localhost
  port: 5432
  user: postgres
  password: postgres
  name: postgres
  sslmode: disable
```

Request logs are written below `log_path` as `YYYY/MM/DD/HH/MM/<request_id>.log`. Each event line is prefixed with its timestamp `[YYYY-MM-DD HH:MM:SS.mmm]` in the configured `TIME_ZONE` (issue #262). `start_prod.sh` defaults `log_path` to `/data/router_log` and disables verbose request logging. `start_test.sh` defaults `log_path` to `.logs/requests` and enables a `user_request` event containing the full request body as pretty JSON.

Point the router to another config file with:

```bash
export LLM_ROUTER_CONFIG=/path/to/config.yaml
```

## Environment Variables

Database, listener, and log values can be overridden with environment variables:

- `LLM_ROUTER_LOG_PATH` overrides `log_path`.

```bash
export DB_HOST=localhost
export DB_PORT=5432
export DB_USER=postgres
export DB_PASSWORD=postgres
export DB_NAME=postgres
export DB_SSLMODE=disable
export HTTP_PORT=8001
export VIP_PORT=8008
export LLM_ROUTER_LOG_PATH=/data/router_log
export EMP_TOKEN_SECRET_KEY=''
```

Other useful environment variables:

```bash
export DJANGO_SECRET_KEY='change-me'
export DJANGO_DEBUG=0
export PREFIX_CACHE_PRIMARY_MATCH_THRESHOLD=0.9
export PREFIX_CACHE_SECONDARY_MATCH_THRESHOLD=0.5
export PREFIX_CACHE_MAX_PREFIX_CHARS=2000000
export PREFIX_CACHE_BLOCK_CHARS=8
export REDIS_HOST=127.0.0.1
export REDIS_PORT=6379
export REDIS_DB=0
export REDIS_PASSWORD=
export USE_SQLITE_FOR_TESTS=1
```

`start_prod.sh` defaults to Redis port `6379`; `start_test.sh` defaults to Redis port `6380`. Both scripts start local Redis automatically only for local Redis hosts. Install Redis first, for example with `sudo dnf install redis`.

Prefix cache blocks are measured in Python Unicode characters, not LLM tokenizer tokens. This keeps matching language-neutral for Chinese and other no-whitespace prompts. The final partial block is also stored so short prompts and exact full-prefix matches are cacheable.

## Important Sections

`server.bind` controls the normal HTTP listener. `server.vip_port` is used to detect VIP-channel traffic; non-VIP IPs that hit the VIP port receive HTTP 503. `server.data_upload_max_memory_size_mb` feeds Django's upload/body size limit.

`vip.cooldown_seconds` controls how long a VIP server stays in cooldown before it can be demoted to the normal pool. `vip.min_normal_servers` keeps at least that many normal servers available when VIP scale-up promotes servers.

`proxy.default_max_tokens` is injected into JSON bodies that omit `max_tokens`. The effective budget is sent on both `max_tokens` and `max_completion_tokens`: an upstream that only validates the context limit against `max_completion_tokens` otherwise clamps the output to its remaining context instead of returning the overflow 400. `proxy.unknown_model_max_tokens` is used only when admission checks a request without a model name. `proxy.auto_max_tokens` is the `max_tokens` limit for auto-routed requests — exact `model: auto` or any model with `auto = TRUE` — because the serving target is not known until routing resolves it. `proxy.context_overflow_output_fallbacks` is the descending ladder of output-token budgets the router steps through when a context overflow cannot be fixed by a larger-window server (issue #306); a rung is only used when it is lower than the request's current budget, and once the last rung still overflows the real upstream error is returned. Stream and normal requests have separate connect/read timeout settings; streaming also has `stream_total_timeout_seconds`. `proxy.stale_processing_minutes` must exceed `stream_total_timeout_seconds` by at least 5 minutes (issue #305): the router enforces this invariant at startup, so in-flight requests are never reaped as stale while still inside the timeout budget. `proxy.llm_choosing_timeout_seconds` is the absolute budget for the internal llm-choosing request: every attempt's socket timeouts are clamped to the remaining budget, so a hung routing server is disconnected at the deadline and the choosing call fails fast with a 504 (the client request is then routed as the fallback complexity, 1). Choosing-request failures are not recorded by the circuit breaker — only real client traffic and the `check_server_health` command count toward `consecutive_failures` — while choosing-request successes still reset the counter and close an open circuit.

`load_balancer.chooser_class` must point to a class implementing `choose(candidates, context, attempted_server_ids)`. The default prefix-cache chooser stores successful request prefixes in Redis and falls back to least-connection selection when no useful cache match exists. Retries are attempted **only** on connection failures (the request body never reached the upstream, so retrying another server is safe for non-idempotent POST). Read timeouts and any HTTP response status — including the values listed in `retry_status_codes` — are **not** retried; the only deliberate exception is context-overflow, which first retries on a larger-context server/model and then, when no larger-window server exists, steps the output-token budget down `proxy.context_overflow_output_fallbacks` (issue #306) — each step-down resets the attempt budget so the same servers can be retried with the smaller body. `mark_unhealthy_status_codes` controls passive circuit-breaker failures.

`prefix_cache.primary_match_threshold` marks a request as cached-class when the best per-server match is above the threshold; among the servers holding that prefix the one that processed the conversation's latest turn is chosen — never the least-loaded one, since switching holders forces an RDMA KV pull (issue #358). `secondary_match_threshold` chooses among partially matching servers before falling back to all candidates. `max_prefix_chars` caps the prefix text stored and checked per request. `prefix_block_chars` controls the character block size used to build Redis prefix hashes. Reads probe the block lattice with a parallel binary search (about `log2(max_prefix_chars / prefix_block_chars)` HGETALLs per available server, one pipeline per round), while writes still issue an `HSET` + `EXPIRE` pair per block, so block size and prefix cap directly set the per-request write volume: `2 * max_prefix_chars / prefix_block_chars` commands per successful request.

`external.*` (issue #373) governs how a model's external policy (`external_model_mappings.mode`, see [Database Schema](database_schema.md)) is applied. `overflow_ratio` is the `backup` trigger: a *new conversation* — best cached prefix ratio below `continuation_prefix_hit` — goes to the provider once the model's in-flight workload exceeds this fraction of its designed workload (pd-mix servers: `weight`; a PD cluster: `min(sum of prefiller weights, sum of decoder weights)`; servers that are down count for nothing; no routable server at all means every request overflows). Continuations stay where their prefix cache lives: with the internal server that holds it, or with the provider key that holds it — a successful external request records its key as the holder of its prefix in the prefix cache for `prefix_cache_ttl_seconds`, under a `k<id>` field next to the server ids, so the conversation's next turn keeps the key even when the pool has gone quiet (the provider routes by prefix cache per key). Provider 429s are handled inside the attempt: an error containing "RPM limit exceeded" is waited out for `rpm_retry_delay_seconds` and retried on the same key, at most `rpm_max_retries` times, after which the 429 is surfaced (a client that disconnects meanwhile ends the request as 499); an error containing "RPH limit exceeded" benches the key for `rph_key_cooldown_seconds` (`external_routes.blocked_until`) and the request continues with the least-loaded other key; any other 429 goes straight to the client and never counts toward the provider breaker. `forced_rules` lists rules — dicts of conditions that must all hold, keys `zone` (GREEN / YELLOW), `employee_no`, `department_id` (scalar or list, text case-insensitive) — whose requests go to the provider whatever the workload says, on the normal port only; a `never` policy still wins.

Auto routing has no fallback model key: when the classifier yields no score, or the score has no unique target (overlapping ranges, a range gap), the request is routed as complexity 1 and records `complexity:1:fallback:<reason>` — see [Auto Routing](auto_routing.md). `router.system_prompt_path` points to the complexity-classifier prompt. `router.auto_concurrent_limit` is the base concurrency limit for exact `model: auto` requests. `router.availability_probe_enabled` (default `true`) lets auto routing send an occasional request to a half-open server of an otherwise-unavailable complexity target, so its circuit can close again through real traffic; see [Auto Routing](auto_routing.md). `router.forced_routing_sessions` (default `[dsh-pet, approval_judge/*, context_recall/*, pet/*, session_title/*]`) lists session ids whose normal-port chat requests are always served by a routing model (`models.is_routing_model = TRUE`), even when they name a concrete model (issue #357); a session id is matched exactly against the value stored in `requests.session`, and a configured list replaces the default wholesale. An entry ending in `*` matches every session that starts with the text before it (issue #376): the chrys agent (iCode) sends the purpose of each model call in `Chrys-Request-Role`, and a request of a role covered by such an entry is stored under the session `{role}/{id}`, so `pet/*` sends every pet request to the routing model whatever its conversation. The four default role entries are the trivial purposes (`approval_judge`, `context_recall`, `pet`, `session_title`); every other role keeps the session id as sent and its model selection. An override of the list has to repeat those entries to keep that behaviour. The former literal `chrys-judge` and `chrys-pet` entries are no longer defaulted — current iCode sends its real session id with the role header, so they matched nothing; a client that still sends one of those literal ids has to list it again.

`admission.allow_when_user_info_missing` governs requests whose user information is incomplete: no `user_ips` row for the requesting IP (unknown to CMDB, or deactivated by the CMDB refresh), a row without `employee_no`, or a department CMDB could not resolve (`department_id` NULL or unresolvable, including the `0` used by the whitelist apikey bypass). When `true` such requests pass; when `false` (the shipped value) they are denied with HTTP 403 unless a whitelist entry rescues them — matched by `employee_no`, or by `user_name` against the row's `user_charge`, and only while the entry is allowed and before its `expire_time`. `admission.user_info_missing_message` customizes the error message carried by that 403 (default `Access denied, you do not have permission`); a department-permission denial keeps the default message. Identities with complete information always follow the department permission chain regardless of this toggle. Keep the toggle at `false` when the CMDB refresh deactivates IP-backed rows (see [Management Commands](management_commands.md#refresh_user_info)): with `true`, deactivating the row of an IP whose holder moved to a denied department would admit the IP anonymously instead of denying it, which is the opposite of the intended effect.

`encryption.emp_token_secret_key` is the shared Fernet key for the encrypted apikey lookup (issue #335): `GET /api/apikey?encrypted_employee_no=...` decrypts the caller's Fernet token of the employee number and returns the active apikey Fernet-encrypted under the same key, so neither the employee number nor the key ever crosses the network in plaintext. Tokens are decrypted without `ttl` — the embedded timestamp is never validated, so clock drift between the token issuer and the router cannot reject a request — while the built-in HMAC still rejects any tampered ciphertext or token signed with a different key (HTTP 403). An empty value (default) leaves the encrypted mode unusable: the endpoint responds HTTP 500 until a valid key is configured. Generate one with `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key())'`; in production prefer the `EMP_TOKEN_SECRET_KEY` environment variable over storing the key in `config.yaml`.

`cmdb.enabled` turns on the CMDB adapter integration. When enabled, the **first request from an unseen IP runs the CMDB user lookup synchronously** before identity resolution: the freshly inserted `user_ips` row is immediately available, so that first request is already verified against the department chain (a denied department is refused even while `allow_when_user_info_missing` is `true`). The lookup latency is paid only by that first request; if the CMDB call fails the request degrades to the incomplete-identity path governed by the admission toggle instead of erroring. `cmdb.dummy` marks the public dummy adapter, and `cmdb.refresh_interval_between_ips_seconds` paces the full `refresh_user_info` crawl (which still runs in a background thread via `POST /api/refresh_user_info`). The `manage.py refresh_user_info` command additionally deactivates rows whose holder is no longer authorized — see [Management Commands](management_commands.md#refresh_user_info).

`tokenizer.enabled` toggles real tokenizer counting. It is **off by default**: the router always computes a fast heuristic estimate (`fast_estimate_tokens`, a char/byte heuristic in `router/utils/token_count.py` that needs no model) at parse time, which feeds `requests.estimate_tokens` and small-request routing. When enabled, after a model is selected the router counts the request again with that model's tokenizer (loaded from `models.model_path` via `AutoTokenizer.from_pretrained(use_fast=True, trust_remote_code=True)` — fast tokenizers only, no slow fallback, cached per worker; a path whose fast tokenizer fails to load counts 0 and logs the error in the per-request reason) and overwrites `estimate_tokens` with the real count, logging a `tokenizer_count` event (tokens, latency_ms) to the per-request log. Small-request routing always uses the fast heuristic, because no model is resolved yet.
