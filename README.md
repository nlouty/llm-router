# llm-router

llm-router is a reverse proxy and API gateway for OpenAI-compatible LLM inference servers (vLLM, SGLang, or any service exposing `/v1/chat/completions`, `/v1/models`, `/v1/embeddings`). Clients talk to the router on an OpenAI-compatible `/v1` API; the router admits the request, chooses a model and an upstream server, forwards the call (streaming or not), records the full lifecycle, and exposes the result through statistics and management APIs.

It is a Django 4.2 application served by gunicorn (`gthread` workers) on two ports, with PostgreSQL as the source of truth, Redis for the prefix cache, and one log file per request.

```
client ──/v1/*──► llm-router ──► upstream servers (single-node or PD prefill/decode clusters)
                       │  └─────► external OpenAI-compatible providers
                       ├── PostgreSQL: servers, models, identities, every request
                       ├── Redis: prefix cache (which server holds a conversation's KV)
                       └── files: per-request event logs
```

## Features

### Gateway

- `/v1/<path>` catch-all proxy for OpenAI-compatible APIs (all HTTP methods, CSRF-exempt); the path and query string are appended to the selected server's `base_url`.
- Streaming (SSE) and non-streaming forwarding with independent connect / read timeouts and an absolute per-request budget (`stream_total_timeout_seconds`).
- Request-body normalization: extracts `model` / `stream` / `max_tokens`, injects `stream_options.include_usage=true` for streams, defaults a missing generation budget, and sends the effective budget on both `max_tokens` and `max_completion_tokens`.
- `GET /v1/models` is answered by the gateway with a per-caller capability payload (model name, `max_context`, `max_output_tokens`, `concurrent_limit`); other methods are proxied.
- Hop-by-hop / `Host` / `Content-Length` / `Content-Encoding` headers are stripped; a server's `csb_token` and `api_key` are injected when configured.
- Oversized bodies get `413 Request Entity Too Large`.

### Server selection and load balancing

- Pluggable `ServerChooser`; the default `PrefixCachePrebleServerChooser` keeps a Redis index of request-text prefixes → the server that served them, so a conversation keeps hitting the same server's KV cache.
  - Match classes: cached (ratio above `primary_match_threshold`), partial (above `secondary_match_threshold`), cold.
  - The server that served the conversation's latest turn wins among cached holders; a holder is only left when it reaches its `weight` and a materially lighter server exists.
  - PD-aware: n-prefillers take new prefills, p-prefillers take cached prefills, decoders are picked node-aware within the cluster — the rows of one physical server (same `base_url` host, or the same `/engine/node-$N` segment) are ranked by their summed weight-normalized `active_tokens`, and the least row among the lightest node(s) wins, so the per-node token totals stay balanced and not only the per-port ones; a cluster's decode pressure floors its prefillers' effective load.
  - Small requests (fast estimate below 16k tokens) are placed on the least-loaded healthy p-prefiller instead of queueing behind long new prefills.
  - Consecutive cache misses evict the stale prefix entries so the next turn is placed afresh.
  - Prefix blocks are measured in Unicode characters, which keeps matching language-neutral.
- `LeastConnectionServerChooser` picks the server with the fewest in-flight requests (used for `embeddings`).
- Candidates are filtered by model, online state, circuit-breaker state, soft delete, and VIP pool — never by estimated request size.
- `AI-SSSC-HARNESS: RETRY-WITH-NEW-SERVER` keeps a retry off the server (or PD cluster) the session's previous request used.
- `servers.workload` is reserved before every send and released exactly once when the request ends; `correct_workload` reconciles the counters against in-flight rows.

### PD disaggregation

- Prefill (`max_tokens=1`, `kv_transfer_params.do_remote_decode`) → decoder selection → decode, for both streaming and non-streaming requests, with a bounded recompute loop when the KV transfer fails.
- Per-phase timing (`prefill_latency`, `decode_latency`), TTFT anchored at the first token, and the prefiller's cached-token count written to the request row.

### External providers

- Per-model policy in `external_model_mappings`: `primary` (provider is the only service), `backup` (new conversations overflow to the provider when the internal deployment is over its designed workload, continuations stay with their holder), `never`.
- `external.forced_rules` sends matching requests (e.g. a zone) to the provider regardless of workload.
- Provider key pool in `external_routes`: least-loaded active key, key affinity through the prefix cache, RPM 429 wait-and-retry, RPH 429 bench-and-switch, provider circuit breaker.
- The body `model` is rewritten to the provider's model name and the client credential is replaced by the provider key.

### Auto routing

- `model: auto` (case-insensitive) and concrete models flagged `models.auto = TRUE` are rewritten at request time to a target model chosen by a routing LLM complexity score (1–10) matched against `complexity_min`/`complexity_max` ranges.
- Multimodal detection sends image-bearing requests to the `multimodal` model; small requests go to a routing model directly; configured sessions (`router.forced_routing_sessions`) always get the routing model.
- Session-sticky model choice, prefix-cache model hits, availability probes for recovering targets, and a complexity-1 fallback when no unique target exists.
- No fallback model to configure; see [Auto Routing](docs/auto_routing.md).

### Resilience

- Retry on another server only when the request never reached the upstream (connection failure) or on a context overflow; bounded by `max_attempts_per_request`.
- Context overflow: retry on a same-model server with a strictly larger `context_window`, otherwise step the output budget down `context_overflow_output_fallbacks`; never switch models.
- Circuit breaker per server (`closed` / `open` / `half_open`) with exponential cooldown, passive failures from `mark_unhealthy_status_codes`, active health probes, and a fake-success check (2xx with zero output tokens counts as a failure).
- Absolute deadlines: a late connection error after the budget is exhausted becomes `504` instead of another retry.
- Client-disconnect tracking: a watcher thread cancels the in-flight upstream request in every phase (single-node, PD prefill, PD decode, streaming, external) and records `499` / `agent_disconnected`.

### Admission control and identity

- Identity from `Authorization: Bearer <apikey>` (a `user_ips` key row) or from the client IP; CMDB provisions IP and key rows.
- Permission chain: department (`departments.is_allowed`) → whitelist (`whitelist`, with expiry) → `admission.allow_when_user_info_missing`; API keys are validated at registration and by the CMDB refresh.
- `max_tokens` check per model (`models.max_tokens`, `auto_max_tokens` for auto requests); concurrency limit per employee and entrance model, ×4 in the off-peak boost window; VIP identities are unlimited.
- opencode client policy: block versions up to `opencode.block_max_version`, delay failed responses to slow retry storms.
- Deprecated models (`models.deprecation`) are refused with the configured message on the normal port.

### VIP channel

- A second listening port (`server.vip_port`) for clients with `ips.vip`; non-VIP IPs get `503`.
- A dedicated, elastically scaled server pool for VIP-eligible models (`models.vip`): scale-up promotes the least-loaded normal server when the per-server threshold is exceeded, scale-down cools servers when load drops, cooldowns demote after `vip.cooldown_seconds`.
- `user_ips.vip` marks a VIP identity that uses the VIP pool on the normal port without a concurrency limit.

### Observability

- One `requests` row per request with status, tokens, latencies, prefix-cache ratio, routing decision, target, session, zone and upstream response id; `processing` rows older than `stale_processing_minutes` are drained as `incomplete`.
- Per-request event log at `log_path/YYYY/MM/DD/HH/MM/<request_id>.log`, one JSON event per line, with credentials and message bodies redacted; an optional verbose mode records the full request body.
- Internal routing-LLM calls are recorded as separate rows (`ip_id = 0`).

### Statistics and management API

- Request, token, latency (bucketed, boxplot, percentiles), user-agent, user-token, department access and non-OK request statistics, all with time range, optional `zone` and `provider` filters.
- Model catalog, whitelist and API-key management, server registration, CMDB refresh, AI Assistant download.
- MR live review, CodeHub review and AI Assistant feedback ingestion and reporting.

### Management commands

- `init_db`, `check_db_schema`, `check_server_health`, `cleanup_stale_processing`, `correct_workload`, `release_vip_cooldowns`, `refresh_user_info`.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp config.yaml config.local.yaml          # edit database / Redis / ports
export LLM_ROUTER_CONFIG=$PWD/config.local.yaml
python manage.py test init_db              # database connectivity and tables
python manage.py test check_db_schema --dry-run
./start_test.sh                            # gunicorn on 9000 (HTTP) and 9001 (VIP)
curl http://localhost:9000/healthy
```

The database schema is not owned by Django migrations: models are `managed = False`, `check_db_schema` diffs the live database against them and `--fix` applies the DDL. See [Setup](docs/setup.md) and [Database Schema](docs/database_schema.md).

## Documentation

- [Design](docs/design.md) — system context, module structure, request lifecycle, contracts, data model, logging, test design ([简体中文](docs/design.zh-CN.md))
- [Setup](docs/setup.md)
- [Configuration](docs/configuration.md)
- [Auto Routing](docs/auto_routing.md)
- [Database Schema](docs/database_schema.md)
- [API Endpoints](docs/api_endpoints.md)
- [Management Commands](docs/management_commands.md)
- [Tests](docs/tests.md)

## Notes

- Do not run `makemigrations` for schema changes; change `router/models.py` and let `check_db_schema` converge the database.
- Do not commit real database passwords, upstream API keys, or corporate CMDB credentials.
