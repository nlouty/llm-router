# Configuration

Configuration is a YAML file deep-merged onto built-in defaults in `router/config.py`. The router loads `config.yaml` from the repository root by default; point it elsewhere with `LLM_ROUTER_CONFIG`. Environment variables override individual values after the merge.

```bash
export LLM_ROUTER_CONFIG=/path/to/config.yaml
```

Keys that are absent from your file take the default listed below. Lists are replaced wholesale (not merged), so a configured `router.forced_routing_sessions` is the whole list.

## Reference

### Top level

| Key | Default | Meaning |
|---|---|---|
| `log_path` | `./logs/requests` | Root of the per-request event logs (`YYYY/MM/DD/HH/MM/<request_id>.log`). `start_prod.sh` sets `/data/router_log`, `start_test.sh` sets `.logs/requests`. |

### `server`

| Key | Default | Meaning |
|---|---|---|
| `bind` | `0.0.0.0:8001` | Normal HTTP listener. Only the port is read; the host comes from the gunicorn `--bind`. |
| `vip_port` | `8008` | The second gunicorn bind, the VIP channel. A request arriving on this port is a VIP-channel request; non-VIP IPs receive HTTP 503. |
| `data_upload_max_memory_size_mb` | `50` | Django's request-body limit (`DATA_UPLOAD_MAX_MEMORY_SIZE`); larger bodies get `413`. |

### `vip`

| Key | Default | Meaning |
|---|---|---|
| `cooldown_seconds` | `300` | How long a server stays in the VIP pool's cooldown before `release_vip_cooldowns` (or a later request) demotes it to the normal pool. |
| `min_normal_servers` | `2` | Floor of normal servers kept when VIP scale-up promotes a server into the VIP pool. |

### `proxy`

| Key | Default | Meaning |
|---|---|---|
| `default_max_tokens` | `58528` | Generation budget injected into JSON bodies that omit `max_tokens`. |
| `unknown_model_max_tokens` | `20480` | `max_tokens` ceiling checked when a request names no model. |
| `auto_max_tokens` | `65536` | `max_tokens` ceiling for auto-routed requests (exact `model: auto` or a model with `auto = TRUE`), where the serving model is not known at admission. |
| `context_overflow_output_fallbacks` | `[38528, 18528]` | Descending output-budget ladder used when a context overflow cannot be fixed by a larger-window server. A rung is used only when it is lower than the request's current budget. |
| `stream_connect_timeout_seconds` | `30` | Connect timeout for streaming requests. |
| `stream_read_timeout_seconds` | `3660` | Socket read timeout for streaming requests (idle time between chunks). |
| `stream_total_timeout_seconds` | `3660` | Absolute budget of a streaming request from receipt to the last chunk; the row ends as `504` when it is exceeded. |
| `normal_connect_timeout_seconds` | `5` | Connect timeout for non-streaming requests. |
| `normal_read_timeout_seconds` | `3660` | Read timeout and absolute budget for non-streaming requests. |
| `llm_choosing_timeout_seconds` | `10` | Absolute budget of the internal routing-LLM call. Socket timeouts are clamped to the remaining budget; on expiry the request is routed as the fallback complexity. |
| `client_disconnect_check_interval_seconds` | `0.5` | Poll interval of the client-disconnect watcher. |
| `stale_processing_minutes` | `66` | Age at which `cleanup_stale_processing` drains an in-flight row as `incomplete`. Must be at least 5 minutes longer than `stream_total_timeout_seconds`; the router refuses to boot otherwise. |
| `opencode_failure_delay_seconds` | `180` | Delay added to failed responses for opencode clients (status ≥ 400), skipped after a 504. |

### `load_balancer`

| Key | Default | Meaning |
|---|---|---|
| `max_attempts_per_request` | `3` | Attempt budget per request (retries on connection failure and context overflow). |
| `chooser_class` | `router.route_algorithm.prefix_cache_preble.PrefixCachePrebleServerChooser` | Dotted path of the `ServerChooser` implementation; must expose `choose(candidates, context, attempted_server_ids)`. `router.route_algorithm.least_connection.LeastConnectionServerChooser` is the alternative. |
| `health_check_timeout_seconds` | `2` | Timeout of the active health probe (`check_server_health`). |
| `circuit_breaker.failure_threshold` | `3` | Consecutive failures that open a circuit. |
| `circuit_breaker.base_cooldown_seconds` | `30` | Cooldown before an open circuit becomes half-open; doubles on each failed probe cycle. |
| `circuit_breaker.max_cooldown_seconds` | `3000` | Cap of the exponential cooldown. |
| `circuit_breaker.half_open_probe_limit` | `1` | Concurrent probe requests a half-open server accepts. |

`retry_status_codes`, `mark_unhealthy_status_codes` and `circuit_breaker.success_threshold` are accepted but not read by the router: retries happen only on connection failures and context overflows, every ≥ 500 response (and a fake success) counts toward the breaker, and a single success closes the circuit.

### `prefix_cache`

| Key | Default | Meaning |
|---|---|---|
| `primary_match_threshold` | `0.9` | Best per-server match ratio above which a request is *cached-class* and stays with the holder of its latest turn. |
| `secondary_match_threshold` | `0.5` | Ratio above which a partially matching server is preferred over the least-loaded candidate. |
| `max_prefix_chars` | `2000000` | Cap on the prefix text stored and checked per request. |
| `prefix_block_chars` | `512` | Block size (Unicode characters) of the Redis prefix hashes. Reads probe the block lattice with a parallel binary search; writes issue one `HSET` + `EXPIRE` pair per block, so `2 · max_prefix_chars / prefix_block_chars` commands are written per successful request. |
| `redis.host` / `redis.port` / `redis.db` / `redis.password` | `localhost` / `6379` / `0` / `null` | Redis connection for the prefix cache. |

Prefix blocks are measured in Python Unicode characters, not tokenizer tokens, which keeps matching language-neutral for Chinese and other no-whitespace prompts. The final partial block is stored too, so short prompts and exact full-prefix matches are cacheable.

### `pd`

| Key | Default | Meaning |
|---|---|---|
| `recompute_max` | `3` | Maximum decode recomputations after a failed KV transfer. |
| `prefill_connect_timeout_seconds` | `5` | Connect timeout of the prefill probe; the probe has no read timeout because a queued prefill is not a failure. |

### `external`

| Key | Default | Meaning |
|---|---|---|
| `overflow_ratio` | `0.7` | `backup` trigger: a new conversation (best cached prefix ratio below `continuation_prefix_hit`) goes to the provider once the model's in-flight workload exceeds this fraction of its designed workload (pd-mix `weight`; PD cluster `min(Σ prefiller weights, Σ decoder weights)`; servers that are down count for nothing; no routable server at all means every request overflows). |
| `continuation_prefix_hit` | `0.5` | Prefix hit ratio at or above which a request is a continuation and stays with the holder of its prefix (internal server or provider key). |
| `rpm_retry_delay_seconds` | `3` | Wait before retrying the same key after a 429 naming the RPM budget. |
| `rpm_max_retries` | `2` | Maximum same-key retries after an RPM 429 before the 429 is surfaced. |
| `rph_key_cooldown_seconds` | `300` | How long a key is benched (`external_routes.blocked_until`) after a 429 naming the RPH budget. |
| `prefix_cache_ttl_seconds` | `3600` | Lifetime of a provider key's prefix-cache holder entry, which keeps a conversation on the same key. |
| `forced_rules` | `[]` | Rules whose requests go to their model's provider whatever the workload says (a `never` policy still wins; VIP-port requests never go external). A rule is a mapping of conditions that must all hold: `zone` (`GREEN` / `YELLOW`), `employee_no`, `department_id` (scalar or list). Example: `[{zone: GREEN}]`. |

### `opencode`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Turns the opencode client policy on. |
| `block_max_version` | `"1.2.26"` | Clients whose `User-Agent` carries `opencode/<X.Y.Z>` with `X.Y.Z` ≤ this version are refused with HTTP 403. |

### `admission`

| Key | Default | Meaning |
|---|---|---|
| `allow_when_user_info_missing` | `false` | Requests with incomplete identity (no `user_ips` row for the IP, a row without `employee_no`, or a department CMDB could not resolve) pass when `true`; when `false` they are denied with HTTP 403 unless a whitelist entry rescues them. Keep `false` when `refresh_user_info` deactivates rows, otherwise a deactivated IP would be admitted anonymously instead of denied. |
| `user_info_missing_message` | `Access denied, you do not have permission` | Error message of that 403; a department-permission denial keeps the default message. |

### `router`

| Key | Default | Meaning |
|---|---|---|
| `system_prompt_path` | `router/assets/router_system_prompt.md` | Complexity-classifier prompt sent to the routing model; a built-in compact JSON prompt is used when the file cannot be read. |
| `auto_concurrent_limit` | `8` | Base concurrency limit for requests whose input model is exactly `auto`. |
| `availability_probe_enabled` | `true` | Lets auto routing send an occasional request to a half-open server of an otherwise-unavailable complexity target, so its circuit can close again through real traffic. |
| `forced_routing_sessions` | `[dsh-pet, approval_judge/*, context_recall/*, pet/*, session_title/*]` | Session ids whose normal-port chat requests are always served by a routing model, whatever model they name. Exact match against `requests.session`; an entry ending in `*` matches every session with that prefix. |

### `encryption`

| Key | Default | Meaning |
|---|---|---|
| `emp_token_secret_key` | `""` | Shared Fernet key of the encrypted apikey lookup (`GET /api/apikey?encrypted_employee_no=...`). Generate with `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key())'`; prefer the `EMP_TOKEN_SECRET_KEY` environment variable in production. |

### `tokenizer`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | When `true`, after a model is selected the router counts the request with that model's tokenizer (`models.model_path`, fast tokenizers only, cached per worker) and overwrites `estimate_tokens`. Small-request routing always uses the fast heuristic because no model is resolved yet. |

### `cmdb`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Turns on the CMDB adapter. The first request from an unseen IP runs the user lookup synchronously so that request is verified against the department chain; `POST /api/refresh_user_info` and `manage.py refresh_user_info` require it. |
| `dummy` | `true` | Descriptive marker of the shipped adapter, which only ensures `ips` rows exist and never fetches user data; the router does not read this key. |
| `refresh_interval_between_ips_seconds` | `1` | Pause between lookups of the full `refresh_user_info` crawl. |

### `database`

| Key | Default | Meaning |
|---|---|---|
| `host` / `port` | `localhost` / `5432` | PostgreSQL server. `manage.py prod` defaults the port to `5431`, `manage.py test` to `5432`; `start_prod.sh` uses `5431`, `start_test.sh` `5432`. |
| `user` / `password` | `postgres` / `postgres` | Credentials. |
| `name` | `postgres` | Database name. |
| `sslmode` | `disable` | PostgreSQL `sslmode`. |

## Environment variables

Environment variables are applied after the YAML merge.

| Variable | Overrides |
|---|---|
| `LLM_ROUTER_CONFIG` | Path of the YAML file (default `config.yaml` in the repository root). |
| `LLM_ROUTER_LOG_PATH` | `log_path` |
| `LLM_ROUTER_VERBOSE_REQUEST_LOG` | `1` records a `user_request` event with the full request body as pretty JSON in the per-request log. `start_test.sh` sets it to `1`, `start_prod.sh` to `0`. |
| `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`, `DB_SSLMODE` | `database.*` |
| `HTTP_PORT` | Port of `server.bind` |
| `VIP_PORT` | `server.vip_port` |
| `REDIS_HOST`, `REDIS_PORT`, `REDIS_DB`, `REDIS_PASSWORD` | `prefix_cache.redis.*` |
| `PREFIX_CACHE_PRIMARY_MATCH_THRESHOLD`, `PREFIX_CACHE_SECONDARY_MATCH_THRESHOLD` | The two thresholds (read as floats). |
| `PREFIX_CACHE_MAX_PREFIX_CHARS`, `PREFIX_CACHE_BLOCK_CHARS` (or `PREFIX_CACHE_PREFIX_BLOCK_CHARS`) | `max_prefix_chars`, `prefix_block_chars` |
| `EMP_TOKEN_SECRET_KEY` | `encryption.emp_token_secret_key` |
| `DJANGO_SECRET_KEY`, `DJANGO_DEBUG` | Django secret key; `DJANGO_DEBUG=1` enables debug mode. |
| `USE_SQLITE_FOR_TESTS` | `1` switches Django to a local SQLite file (`test.sqlite3`) for the test suite. |
| `GUNICORN_WORKERS`, `GUNICORN_THREADS`, `GUNICORN_TIMEOUT`, `GUNICORN_GRACEFUL_TIMEOUT`, `GUNICORN_MAX_REQUESTS`, `GUNICORN_MAX_REQUEST_JITTER` | Gunicorn settings of the start scripts. |
| `REDIS_SYSTEMD_SERVICE`, `REDIS_RUNTIME_DIR`, `REDIS_PID_FILE`, `REDIS_LOG_FILE`, `REDIS_DB_FILE` | How the start scripts bring up a local Redis. |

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
  health_check_timeout_seconds: 2
  chooser_class: router.route_algorithm.prefix_cache_preble.PrefixCachePrebleServerChooser
  circuit_breaker:
    failure_threshold: 3
    base_cooldown_seconds: 30
    max_cooldown_seconds: 3000
    half_open_probe_limit: 1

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

pd:
  recompute_max: 3
  prefill_connect_timeout_seconds: 5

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

router:
  system_prompt_path: router/assets/router_system_prompt.md
  auto_concurrent_limit: 8
  availability_probe_enabled: true
  forced_routing_sessions: [dsh-pet, approval_judge/*, context_recall/*, pet/*, session_title/*]

encryption:
  emp_token_secret_key: ""

tokenizer:
  enabled: false

cmdb:
  enabled: false
  dummy: true
  refresh_interval_between_ips_seconds: 1

database:
  host: localhost
  port: 5432
  user: postgres
  password: postgres
  name: postgres
  sslmode: disable
```

## Behaviour worth knowing

- **Timeouts.** Every upstream send receives an explicit per-leg timeout clamped to the request's remaining absolute budget. A connection failure inside the budget retries another server; once the budget is exhausted the request ends as `504` without a further retry. Routing-LLM calls have their own short budget so a hung classifier cannot stall the client request.
- **Retries.** A request is retried on another server only when it never reached the upstream (connection failure) or when the upstream reported a context overflow. Read timeouts and HTTP error statuses are passed through as they are, which keeps non-idempotent `POST`s from being duplicated.
- **Concurrency limits.** The per-model limit (`models.concurrent_limit`, or `router.auto_concurrent_limit` for `auto`) is enforced per employee and entrance model, and multiplied by 4 during the off-peak boost window: 22:00–09:00 Beijing time every day, from 19:00 on Wednesdays, Fridays and Saturdays, and all day Sunday.
- **Prefix cache thresholds.** Above `primary_match_threshold` the request is cached-class and stays with the server that served its latest turn, even if that server is not the least loaded; it leaves only when the holder has reached its `weight` and a materially lighter candidate exists. `secondary_match_threshold` prefers partially matching servers before falling back to least-loaded placement.
- **External overflow.** `backup` compares the model's in-flight workload with its designed workload (`load.designed_workload`): pd-mix servers sum their `weight`, a PD cluster contributes `min(Σ prefillers, Σ decoders)`, and servers that are offline or circuit-open contribute nothing. Continuations stay with their holder — the internal server or the provider key recorded in the prefix cache for `prefix_cache_ttl_seconds`.
- **Auto routing has no fallback model.** When the classifier yields no score, or the score has no unique target, the request is routed as complexity 1 and records `complexity:1:fallback:<reason>`; see [Auto Routing](auto_routing.md).
- **Forced sessions.** `router.forced_routing_sessions` is matched against the stored session id. The chrys agent (iCode) sends the purpose of each call in `Chrys-Request-Role`; a request whose `{role}/{id}` matches a `role/*` entry is stored under that session id and served by the routing model. Other roles keep the session id as sent. A configured list replaces the default, so repeat the `role/*` entries to keep that behaviour.
- **Admission with incomplete identity.** A `user_ips` row without `employee_no`, an IP unknown to CMDB (or deactivated by the refresh), or a department CMDB could not resolve — including the `0` used by the whitelist apikey bypass — follows `admission.allow_when_user_info_missing`. Whitelist entries are matched by `employee_no`, or by `user_name` against the row's `user_charge`, and only while `is_allowed` and before `expire_time`.
- **Encrypted apikey lookup.** `GET /api/apikey?encrypted_employee_no=...` decrypts the caller's Fernet token locally and answers with the apikey Fernet-encrypted under the same key, so neither the employee number nor the key crosses the network in plaintext. Tokens are decrypted without `ttl` (clock drift cannot reject a request); the HMAC still rejects tampered ciphertext or a token signed with another key (HTTP 403). An empty key leaves the mode unusable (HTTP 500).
- **CMDB lookups.** With `cmdb.enabled`, the first request from an unseen IP performs the lookup synchronously so the department chain applies to that first request; a failed lookup degrades to the incomplete-identity path instead of raising. The shipped adapter is a dummy; an internal adapter implements `fetch_user_data`, `fetch_user_data_by_employee_no` and `fetch_and_save_apikey`.
- **Tokenizer counting.** The fast heuristic (`fast_estimate_tokens`) runs at parse time and feeds `estimate_tokens` and small-request routing. With `tokenizer.enabled`, the selected model's tokenizer (`AutoTokenizer.from_pretrained(model_path, use_fast=True, trust_remote_code=True)`) recounts the request after selection; a path whose fast tokenizer fails to load counts 0 and logs the error in the request log.
