# Tests

Run the full test suite:

```bash
USE_SQLITE_FOR_TESTS=1 python -m pytest tests
```

With `USE_SQLITE_FOR_TESTS=1` Django uses a local SQLite file (`test.sqlite3`, see `tests/conftest.py`); the suite needs no PostgreSQL, Redis or network access (Redis and tokenizers are faked). The full run takes about 20 seconds and is what CI executes.

Upstreams are faked at the `ProxyService` send seam (`_perform_request`) or through the forwarding paths with scripted responses; the ledger is a recording fake (`tests/pd_helpers.py`: `make_pd_attempt`, `RecordingLedger`, `plan_for`), so a test asserts both the client-visible outcome and the exact write sequence on the `requests` row and the server counters.

## Architecture and contracts

| File | Coverage |
|---|---|
| `test_architecture.py` | Dependency rules asserted from the AST (design §3.2): the kernel and paths never import repositories or the facade, `route_algorithm` touches only the forwarding domain, lower layers never import `api` / `admission` / `governance`, `observability/` stays a leaf, `governance/` never imports the kernel, Dispatch reaches back to the facade only for the routing probe, the admin API stays out of the kernel, `views.proxy` is a thin shell, no `router/services/` package |
| `test_contracts_frozen.py` | Forwarding contracts are frozen dataclasses; `PathResult` carries facts only (no retry decision); `AttemptResult` is the Proxy → Dispatch contract; every `Outcome` is classified |
| `test_path_contract_matrix.py` | The same eager and streaming scenarios (2xx, 4xx, 5xx, connect failure, read timeout, context overflow, rate limits) run through pd-mix, PD disaggregation and the external provider with a scripted upstream and a recording `ServerLedger`: the same `PathResult` shape (`plan_eager`), breaker accounting per path policy, at most one terminal row with `after_finish` only after it, balanced reserve / release, the byte-exact `target_pod_ip`, the `vllm_id` writes; PD-only cells cover prefill failure / overflow, no decoder, recompute once and the recompute limit |
| `test_ledger_call_sequence.py` | Ledger call sequences: every terminal scenario on `Attempt` writes exactly one terminal row after reservation and releases workload once; a retryable connect failure writes no terminal row; `after_finish` runs only after the terminal write |

## Admission, identity and permissions

| File | Coverage |
|---|---|
| `test_admission.py` | Permission chain: allowed / denied departments, whitelist rescue by `employee_no` and by `user_charge`, expiry, `allow_when_user_info_missing` with every incomplete-identity shape, the configured denial message, the off-peak boost window boundaries, apikey registration verification |
| `test_admission_view.py` | View-level denials: deprecated model, `max_tokens` over the model / global auto limit (via `max_tokens` and `max_completion_tokens`), unknown model, small unknown-model request even with a routing server; the zone header on blocked and processing rows |
| `test_identity.py` | Identity resolution: apikey-first `employee_no` precedence, empty-key-row fallback, IP fallback for unknown Bearer keys, invalid-key refusal, admission bypass for valid keys, whitelist-bypass key revocation when the entry stops rescuing, CMDB provisioning |
| `test_concurrency_scope.py` | Concurrency scope: VIP identities unlimited, an employee's apikey rows and bound IPs share one bucket, a request with apikey from a bound IP counts once, two employees behind one NAT IP keep independent limits, borrowed scope of a key row without `employee_no` |
| `test_concurrency_bucketing.py` | Entrance-model bucketing predicates: literal `auto` (case-insensitive) counts unresolved and resolved auto requests, concrete models count only their own unresolved rows, resolved prefixes |
| `test_opencode.py` | opencode UA blocking by version and the failure delay applied only to failing opencode clients |
| `test_config.py` | `PREFIX_CACHE_*`, `HTTP_PORT`, `LLM_ROUTER_LOG_PATH` and `EMP_TOKEN_SECRET_KEY` environment overrides applied by `load_config` |
| `test_manage.py` | `manage.py prod` / `test` argument parsing and DB port selection |

## Forwarding kernel

| File | Coverage |
|---|---|
| `test_proxy.py` | Proxy flow end to end: `/v1/models` routing, auto routing (thinking disabled, routing-LLM row, least-loaded routing pool, payload construction, complexity parsing, fallback to complexity 1, multimodal bypass, prefix-cache hits, case-insensitive `auto`, `models.auto` on the normal vs VIP port, session stickiness), small-request routing, tokenizer counting toggle, concurrency of the auto entrance |
| `test_forwarding_shared.py` | Shared layer: URL / deadline clamping, connection-failure classification, `plan_eager` policy matrix, `Exchange` eager + stream opening, `relay_sse` outcomes (complete, client disconnect, read timeout, request exception, total timeout, unhandled, tap abort) and lifecycle callback order, the reader's exception reaching `on_read_timeout` / `on_request_exception`, the response-id announcement, `DisconnectScope.hand_off` |
| `test_forwarded_output_limit.py` | The forwarded body sends the effective budget on both `max_tokens` and `max_completion_tokens` (pd-mix, PD prefill probe, PD decode); the reported context error retries on the larger-window server on both paths |
| `test_context_overflow.py` | Context-overflow retry to a same-model larger-window server; no model switch; real error surfaces when exhausted; output reduction when no larger window exists |
| `test_pd_context_overflow.py` | PD prefill context-overflow retry to a larger-window prefiller (sync and streaming); real error and breaker behavior when no candidate exists |
| `test_timeout_504_policy.py` | Late connection errors after the budget return 504 without a retry; fast ones still retry; the opencode delay applies to 502 but not 504 |
| `test_llm_choosing_timeout.py` | llm-choosing budget: socket timeouts clamped to the remaining budget (single-node + PD), deadline exhaustion skips the upstream and routes as the fallback complexity, choosing timeouts do not accumulate `consecutive_failures` |
| `test_ttft_dispatch_latency.py` | TTFT anchoring: request receipt for streams, prefill completion for non-stream PD, dispatch latency without TTFT for non-stream single-node; TTFT survives mid-stream failures |
| `test_fake_success.py` | Fake-success detection: zero-output-token chat completions count as circuit-breaker failures on mixed and PD paths without changing the client response; reasoning-only and usage-less streams are not flagged |
| `test_non_utf8_fail_reason.py` | Non-UTF-8 request bodies are flagged in the success row's `fail_reason` |
| `test_errors.py` | Error payload shape and the SSE timeout event format |
| `test_proxy_unhandled_exception.py` | View catch-all: 502 + self-describing `fail_reason`, one-line main log, full traceback in the per-request log file, one record per request, stream finishing |
| `test_proxy_no_candidates_log.py` | No-candidates 502 writes the per-request log with the request context redacted |
| `test_embeddings.py` | Path allow-list, embeddings skip auto routing, body forwarded unchanged, least-loaded server, retry on failure |
| `test_cancellable_upstream.py` | `CancellableUpstreamRequest.cancel()` shuts down in-flight HTTP via socket close (blocked connect, stream read) and only interrupts I/O |
| `test_disconnect.py` | `DisconnectWatcher` event/callback semantics and `ClientDisconnectTracker` detection of a closed peer without a readiness failure |

## PD disaggregation

| File | Coverage |
|---|---|
| `test_pd_retry_policy.py` | Per-leg retry policy: connection errors retry, read timeouts and other request exceptions do not, for both the prefill and the decode leg |
| `test_pd_disconnect.py` | Client disconnect during prefill, before decode dispatch, and mid-stream: no decode dispatch after disconnect, both response ids on the row, `agent_disconnected` |
| `test_pd_repository.py` | `ServerLedger` over the repositories: reserve / release with a floor at zero, `list_pd_holders` returns mixed servers and prefillers with a routable decoder, the decode floor as the cluster's mean workload, clusters without a decoder omitted, node-aware decoder pick (lightest node by summed tokens over summed weight, then the least row; attempted rows; `#310` twins; random ties; the `pd_decoder_pick` node view) |
| `test_load.py` | Pure decoder-node helpers: node key from `http(s)://$IP:$PORT/v1` (host, case-folded, IPv6, default port) and `http://*/engine/node-$N/$PORT/v1` (host + node segment), hostless fallback to the raw URL, grouping in first-seen order, per-node token load as Σ tokens / Σ weight with the weight floor |
| `test_pd_phase_latency.py` | `prefill_latency` / `decode_latency` for eager and streaming requests; a decode failure keeps the prefill latency and tokens; single-node rows leave both NULL; `vllm_id` writes |
| `test_pd_prefill_timeout.py` | The prefill probe has no read timeout |
| `test_pd_chooser.py` | Prefiller selection: the decode floor, prefix-hit holders escaping under the floor, idle prefiller preferred over a busy sibling, in-cluster fallback |
| `test_pd_choosing.py` | Routing-LLM calls through a PD cluster use the two-phase path and record the PD target; decoders are skipped; no recursion when the routing model has `auto = TRUE`; routing failures recorded |

## Server selection and prefix cache

| File | Coverage |
|---|---|
| `test_server_chooser.py` | Least-connection and prefix-cache chooser selection: thresholds, normalized load by weight, the overload escape at the server's `weight`, latest-holder affinity, entry merging / expiry / lazy filtering, Chinese text chunking, response hook only on success |
| `test_prefix_split.py` | p/n prefiller split selection matrix: cached / partial / cold classes, busy-holder p-switch, role-aware escape, p-tier pool affinity, standalone clusters, latest-holder affinity and cross-role stickiness |
| `test_prefix_text.py` | Prefix text rendering: messages-only bodies, tools section hashing, tool and argument drift breaking the prefix, empty tool-call content, `mcp_servers` / `tool_choice` ignored, `reasoning_effort` and `response_format` changes, non-text parts, key order, non-JSON bodies |
| `test_probe_prefix_matches.py` | Prefix reads: exact per-server ratios with bounded log probes, expired tail blocks, argmax tie by most recent entry, empty storage, pipeline failure fallback, `get_all_model_prefix_ratios`, single hash per body, body-change invalidation, parsed-data reuse, PD holders memo |
| `test_prefix_cache_eviction.py` | Consecutive cache-miss eviction: the entries of every holder in the winning scope are `HDEL`ed on the matched prefix and no fresh entry is written; no eviction on a single miss, undefined ratios, missing / failed / unfinished records, non-2xx, or Redis failure; `matched_server_ids` wiring on every placement path |
| `test_prefix_cache_write_timing.py` | Prefix-cache writes wait for response close (non-stream and stream); the close hook runs the callback even when the original close raises |
| `test_redis_prefix_cache.py` | Redis prefix-cache write/read flow, match ratios, and entry merging across servers |
| `test_session_sticky.py` | Session-header priority and extraction, `Chrys-Request-Role` handling (only a configured trivial role is stored as `{role}/{id}`), sticky anchors (what counts, no time bound, half-open-only anchors skipped), small-request routing before sticky, one conversation keeping one sticky chain |
| `test_forced_session_routing.py` | Forced-session routing: configured sessions get the routing model for concrete, `auto`, large and streaming requests; not on the VIP port, never for image requests or embeddings; fall-through without a routable routing model; exact and `role/*` prefix matching (a bare `*` never matches); no sticky anchor; precedence over the external divert |
| `test_harness_new_server.py` | `AI-SSSC-HARNESS: RETRY-WITH-NEW-SERVER`: resolving the session's previous `target_pod_ip` (plain, `#s<id>`, PD prefill and decode formats) to candidate ids, whole-cluster avoidance for a PD prefiller, mixed / standalone servers alone, best-effort fallback, composition with the attempted set, the `harness_retry_new_server` event, both choosers honouring it |
| `test_auto_availability_fallback.py` | Availability-aware complexity matching: healthy match, divert to the survivor, half-open probe, probe capacity limit, open circuit in cooldown, probe disabled, range gaps and overlapping ranges falling back to complexity 1, cache hit skipping unhealthy models, sticky anchors on unavailable models, least-loaded survivor, classifier failure fallback, shared candidate memo |
| `test_token_filtering.py` | Estimated-token storage; `servers.context_window` only gates the larger-window retry (prefill tier only for PD) |

## External providers

| File | Coverage |
|---|---|
| `test_external_policy.py` | The pure pieces: `load.designed_workload` (pd-mix weights, PD cluster as `min(Σ prefillers, Σ decoders)`, clusters without a decoder contribute nothing) and `is_over_capacity` (exclusive threshold, no routable server overflows, each in-flight request counted once), the `decide_external` table (`primary` / `backup` / `never`, forced rules, continuation threshold, latest-turn holder tie-breaking), the `PrefixHolder` field grammar, recency and `key_entry`, `record_key_entry` writing the chosen key's own entry — or `(0, None)` — on the selection, `ExternalRouteService.forced` rule matching (zone, employee list, department, case-insensitivity, malformed rules ignored) |
| `test_external_routing.py` | External-provider routing end to end: policy resolution (`primary` diverts for every caller; `backup` overflows new conversations past `overflow_ratio` of the designed workload and keeps continuations with the internal holder or the provider key; `never` never), forced rules (zone, employee list, combined conditions; `never` wins; VIP port stays internal), internal admission checks kept for `backup` and skipped for `primary` / forced, the provider key pool (least-loaded pick with random ties, inactive / blocked / soft-deleted keys skipped, key workload reserved / released around eager and streaming requests and by stale cleanup through `#k<id>` targets), key affinity through the prefix cache (`k<id>` holders written by successes, next turn keeps the key; the row's `prefix_cache` / `last_match` and the `external_route` event describe the chosen key's own entry — recorded for a holder key, `0` / `NULL` for a cold or non-holder key, re-recorded on an RPH key switch), provider 429 handling (RPM wait and retry, RPH bench and switch with reservation hand-over, other 429s surfaced, disconnect during the wait, streaming), schema constraints, body / API-key rewrite, provider-only names, auto-entrance divert, provider circuit breaker and cooldown escalation, `/v1/models` listing |

## Resilience and accounting

| File | Coverage |
|---|---|
| `test_circuit_breaker.py` | Failure counting, threshold, open / half-open transitions, offline servers never routed, cooldown escalation per probe cycle |
| `test_circuit_breaker_timeout.py` | Non-stream read timeouts, stream read timeouts and stream total timeouts record failures and open the circuit; a successful stream resets the counter |
| `test_workload.py` | `servers.workload` increment / decrement (atomic, floored at zero), release after success, exceptions, stream completion, context-overflow hand-off, stale cleanup, and `recalculate_workload` (drift detection, apply, offline servers, PD prefilling / decoding attribution, decoder tokens, orphan reporting) plus the `correct_workload` command |
| `test_workload_audit.py` | Stream workload decrements even when upstream close raises, on client disconnect mid-stream, and on read timeout |
| `test_server_target.py` | Target-string qualification for shared `base_url`s: format / parse, duplication detection, per-row workload decrement, stale-decode token release, per-row reconciliation; the `vllm_id` PD grammar |
| `test_headers.py` | Request-header filtering (hop-by-hop, bodyless `Content-Type`), server `api_key` and `csb-token` injection; the harness header predicate |
| `test_server_api_key.py` | Per-server `api_key` sent on non-stream, stream, each PD phase and health checks; without one the client's `Authorization` is forwarded |

## Observability and data

| File | Coverage |
|---|---|
| `test_request_logger.py` | Per-request log file append, timestamp prefix, relative-path resolution, buffering and flush, verbose full-body logging on / off |
| `test_request_context_logging.py` | `request_context` redaction (messages dropped, tools and options kept), error-detail redaction, stream exceptions logged and named in `fail_reason` (single-node, PD, external), truncation |
| `test_requests_repository.py` | Attempt metadata (`prefix_cache`, `last_match`), model-choosing latency, zone on processing and blocked rows, blocked status phrases, `finish` status and `fail_reason` semantics, `final_prefix_cache`, `vllm_id` writes, `last_session_target` |
| `test_sse.py` | `parse_sse_usage` (last usage block, invalid JSON), the incremental accumulator byte-for-byte against the join-based parser, the first response `id`, finish detection |
| `test_proxy_usage.py` | JSON usage parsing with and without cached tokens; the response `id` read in the same parse |
| `test_token_count.py` | Tokenizer counting: zero with a reason on empty text / unloadable path / encode failure, latency reporting, one tokenizer per path, no slow fallback, `trust_remote_code`, failed paths not retried, missing `transformers` disables counting |
| `test_parser.py` | JSON body rewriting, stream options, default and bumped `max_tokens` (not for VIP), token estimation, non-JSON passthrough, no chat params for embeddings |
| `test_check_db_schema.py` | `check_db_schema` drift detection and `--fix`: extra columns and defaults, missing / extra unique constraints and bare indexes, missing request indexes, index condition drift, retired indexes (reported and dropped `CONCURRENTLY`; undeclared hand-made ones left alone) |

## API

| File | Coverage |
|---|---|
| `test_api_stats.py` | Statistics endpoints: counts, tokens, time series with Beijing bucketing, period counts with filled buckets, boxplot (over-limit drop, top-1% trim), latency percentile map, `zone` and `provider` filters across endpoints, latency and period stats splitting internal and provider rows, a primary external model without servers staying visible, user-agent / user-token stats, non-OK requests, validation errors, granularity thresholds |
| `test_api_timing_middleware.py` | `APITimingMiddleware` logs method, path, status and duration for non-`/v1` paths only |
| `test_token_summary.py` | `/api/token_summary`: single aggregate for short ranges, bucketed data for long ranges, model filter, zero values, hit-rate calculation |
| `test_input_output_token_monthly.py` | `/api/input_token` and `/api/output_token` hourly / daily / monthly bucketing and model filter |
| `test_access_stats_by_department.py` | Department access stats: grouping by `<employee_no, ip>`, employee resolution priority, department / employee / user / IP filters, ordering, empty ranges, response shape, CSV export columns, invalidated key rows still attributing requests |
| `test_model_capability.py` | `/v1/models` per-user, per-port capability payload: port / identity differentiation, `auto` max context over redirect targets, deprecation filtering, concurrency limit and boost window, no request record |
| `test_model_online_list.py` | Dashboard model list: models with online servers, deprecated-but-served models kept, a `primary` external model without servers and a `backup` model while its servers are down included, a policy whose keys are all deactivated excluded |
| `test_apikey_api.py` | API-key registration (CMDB delegation, whitelist bypass, duplicate employee, key owned by another employee, tombstone revival, denied department), lookup (masked preview, Fernet-encrypted round trip, tampered / foreign-key tokens 403, both parameters 400, unconfigured key 500), invalidation and rotation, case-insensitive `employee_no`, credential constraints |
| `test_concurrent_multiplier.py` | `/api/concurrent_multiplier/update` by employee number or IP, missing parameters, not found |
| `test_whitelist_list.py` | `/api/whitelist/list` with and without pagination, ordering, `expire_time`, data format |
| `test_ip_list_with_user_info.py` | `/api/ip/list` pagination, employee and IP filters, department info |
| `test_management_api.py` | Whitelist upsert messages and `expire_time` handling; `refresh_user_info` thread launch |
| `test_server_operations.py` | `/api/add_server`: single and batch success, duplicates in a request, shared `base_url` with different / same keys, existing tuple, keyless duplicates, partial failure, `model_path`, `prefix-prefiller` requires `group_id`, unknown role, `api_key` stored / masked / verified |
| `test_api_download.py` | `/api/download/ai_assistant` success and 404 paths |
| `test_mr_live_review.py` · `test_mr_live_review_list.py` · `test_mr_live_review_stats.py` · `test_mr_live_review_stats_by_date.py` | MR live review create / update / skip / validation; list filters, pagination; branch and confidence aggregations; date-series counts and accept rate |
| `test_codehub_review.py` | CodeHub review create, invalid-field and invalid-date validation |
| `test_refresh_user_info_command.py` | CMDB refresh command: dry-run SQL (planned revokes, `is_valid = EXCLUDED.is_valid`), single-IP behaviour, `--ip` / `--apikey` pass selection, deactivation of rows whose holder has no CMDB record or a denied / unresolvable department, whitelist rescue by `employee_no` and `user_charge`, revival of a deactivated IP row, revoked keys never resurrected, adapter exceptions skip rows, the `allow_when_user_info_missing` warning |

## VIP channel

| File | Coverage |
|---|---|
| `test_vip.py` | Pool promotion / demotion, cooldown marking / cancellation / expiry, candidate filtering by VIP and weight, eligibility thresholds, scale-up (cancel a cooling server, promote the least-loaded normal server, `min_normal_servers` floor), scale-down (projected load, zero load drains all), port detection, `503` for non-VIP IPs on the VIP port, normal-channel exclusion of VIP servers, fallback to the normal pool |
