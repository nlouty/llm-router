# Tests

Run the full test suite:

```bash
python -m pytest tests
```

Tests use SQLite when `USE_SQLITE_FOR_TESTS=1` (see `tests/conftest.py`).

## Test Files

| File | Coverage |
|------|----------|
| `test_admission_view.py` | Deprecated model, max-token, unknown-model, and unknown-small-request admission failures |
| `test_api_download.py` | `/api/download/ai_assistant` success and 404 paths |
| `test_api_stats.py` | Stats endpoints, hour/day/month bucketing, boxplot edge cases, external-provider row exclusion (latency + period counts) vs retention elsewhere |
| `test_apikey_api.py` | API-key registration, lookup (plain + Fernet-encrypted `encrypted_employee_no`, issue #335), invalidation, whitelist/CMDB interactions, tombstone revival, credential constraints |
| `test_architecture.py` | Dependency rules asserted from the AST (design §3.2): kernel / paths never import repositories or the facade, `route_algorithm` touches only the forwarding domain, lower layers never import `services` / `api` / `admission` / `governance`, `observability/` stays a leaf, `governance/` never imports the kernel, Dispatch reaches back to the facade only for the probe re-entry (the embeddings workload chooser is injected at construction), the admin API stays out of the forwarding kernel, `views.proxy` is a thin shell, and the retired `router/services/` package stays gone |
| `test_cancellable_upstream.py` | `CancellableUpstreamRequest.cancel()` shuts down in-flight HTTP via socket close |
| `test_check_db_schema.py` | `check_db_schema` drift detection and `--fix` on PostgreSQL: extra columns, single-column uniques, missing request indexes, index condition drift, and definition drift of a partial `UniqueConstraint` that kept its name but changed its column list (the issue #373 per-model policy unique) |
| `test_circuit_breaker.py` | Failure counting, threshold, open/half_open transitions, cooldown escalation per probe cycle (not per failure, issue #300) |
| `test_codehub_review.py` | CodeHub review create, invalid-field, and invalid-date validation |
| `test_config.py` | `PREFIX_CACHE_*` and `EMP_TOKEN_SECRET_KEY` env overrides applied by `load_config` |
| `test_contracts_frozen.py` | Forwarding contracts are frozen dataclasses; `PathResult` carries facts only (no retry decision); `AttemptResult` is the Proxy → Dispatch contract; every `Outcome` is classified |
| `test_context_overflow.py` | Context-overflow retry to a same-model larger-window server; no model switch; real error surfaces when exhausted |
| `test_forwarded_output_limit.py` | The forwarded body sends the effective budget on both `max_tokens` and `max_completion_tokens` (pd-mix, PD prefill probe, PD decode), and the reported 400000-vs-1000000 context error retries on the larger-window server on both paths |
| `test_disconnect.py` | `DisconnectWatcher` event/callback semantics |
| `test_errors.py` | Error payload shape and SSE timeout event format |
| `test_fake_success.py` | Fake-success detection (issue #353): zero-output-token chat completions count as circuit-breaker failures on mixed and PD paths without changing the client response; detection keys on the reported usage frame everywhere, so reasoning-content-only streams and usage-less streams are not flagged |
| `test_external_routing.py` | External-provider routing (issue #373): per-model policy resolution (`primary` diverts for every caller; `backup` / `never` stay internal), the provider key pool (least-loaded pick with random ties, inactive and blocked keys skipped, key workload reserved/released around eager and streaming requests and released by stale cleanup through `#k<id>` targets, legacy bare-base_url rows untouched), schema constraints (one key per base_url + api_key, non-empty key, one policy per model, valid mode), body/API-key rewrite, provider-only names, auto-entrance divert, VIP gating, provider circuit breaker and cooldown escalation, streaming, concurrency invisibility, and the `/v1/models` listing |
| `test_forwarding_shared.py` | Shared layer: URL / deadline clamping, connection-failure classification, `plan_eager` policy matrix, `Exchange` eager + stream opening, `relay_sse` outcomes (complete, client disconnect, read timeout, request exception, total timeout, unhandled, tap abort) and lifecycle callback order, the response-id announcement (issue #383: once per relay, with the first `data:` frame's `id`, before that frame is forwarded and before a tap may abort on it), `DisconnectScope.hand_off` |
| `test_forced_session_routing.py` | Forced-session routing (issues #357 and #376): configured sessions get the routing model for concrete, `auto`, large and streaming requests; not on the VIP port, never for image requests or embeddings, fall-through without a routable routing model, exact and `role/*` prefix matching on the configurable session list (a bare `*` never matches), no sticky anchor, and precedence over the external divert (issue #373); the trivial chrys roles (`approval_judge`, `pet`, `context_recall`, `session_title`) are stored as `{role}/{id}` and forced whatever session header carries the id, while the other roles keep the session id as sent and their model |
| `test_harness_new_server.py` | `AI-SSSC-HARNESS: RETRY-WITH-NEW-SERVER` (issue #381): resolving the session's previous `target_pod_ip` (plain, `#s<id>`, PD prefill and decode formats) to candidate ids, whole-cluster avoidance for a PD prefiller, mixed/standalone servers alone, the best-effort fallback to the normal pick when nothing else is available, composition with the attempted set, the `harness_retry_new_server` event, both choosers honouring it and `Dispatch.selection_context` carrying the flag |
| `test_headers.py` | Request-header filtering (hop-by-hop + bodyless `Content-Type`); the `AI-SSSC-HARNESS: RETRY-WITH-NEW-SERVER` predicate (issue #381) |
| `test_identity.py` | Identity resolution: apikey-first employee_no precedence and empty-key-row fallback, IP fallback for unknown Bearer keys, invalid-key refusal, admission bypass, whitelist-bypass key revocation when the whitelist entry stops rescuing (issue #337), CMDB provisioning |
| `test_ledger_call_sequence.py` | Ledger call sequences (D4 / D13): every terminal scenario on `Attempt` writes exactly one terminal row after reservation and releases workload once; a retryable connect failure writes no terminal row; `after_finish` runs only after the terminal write |
| `test_llm_choosing_timeout.py` | llm-choosing budget: attempt socket timeouts clamped to the remaining budget (single-node + PD), deadline exhaustion skips the upstream and the request is routed as the fallback complexity (1), choosing-request timeouts do not accumulate `consecutive_failures` |
| `test_manage.py` | `manage.py prod`/`test` argument parsing and DB port selection |
| `test_management_api.py` | Whitelist upsert messages and `refresh_user_info` thread launch |
| `test_model_online_list.py` | Online model catalog excludes deprecated models |
| `test_model_capability.py` | `/v1/models` per-user, per-port capability payload: port/identity differentiation, deprecation filtering, concurrency multiplier + boost window, no request record |
| `test_mr_live_review.py` | MR live review create, update, skip, and validation |
| `test_mr_live_review_list.py` | MR review list filters, pagination, and validation |
| `test_mr_live_review_stats.py` | MR review branch and confidence aggregations |
| `test_mr_live_review_stats_by_date.py` | MR review date-series counts and accept-rate stats |
| `test_opencode.py` | Opencode UA blocking and 400-delay version comparisons |
| `test_parser.py` | JSON body rewriting, stream options, default max tokens, non-JSON passthrough |
| `test_path_contract_matrix.py` | Path contract matrix (design §6.2 / issue #297 B1): the same eager scenarios — 2xx, 4xx, 5xx, connect failure, read timeout, context overflow — run through pd-mix, PD disaggregation and the external provider with a scripted upstream and a recording `ServerLedger`; asserts the same `PathResult` shape (`plan_eager`), breaker accounting per path policy (PD counts a plain 4xx, external never retries, a context-overflow 400 is a routing fact on mixed and both PD legs — it retries on a larger window and hits no breaker, #374 — while a provider overflow surfaces), at most one terminal row with `after_finish` only after it, balanced reserve / release (decoder legs included), the byte-exact `target_pod_ip` string, and the `vllm_id` writes (issue #383: the prefill leg's id on the prefill-phase write, the bare id / full PD pair on the terminal write only when the client got the response); PD-only cells cover prefill failure / overflow, no decoder, recompute once and recompute limit |
| `test_pd_context_overflow.py` | PD prefill context-overflow retry to a larger-window prefiller (sync and streaming); real error and breaker behavior when no candidate exists |
| `test_prefix_cache_eviction.py` | Consecutive cache-miss eviction (issue #362): when a request and the one that wrote its matched entry both predicted > 0.9 but hit < 0.8, the entries of every holder in the winning scope are `HDEL`ed on the matched prefix and no fresh entry is written — all cluster members with an entry, so a busy n-prefiller's older entry cannot re-anchor a holder → p-switch loop (#363 review), while other servers' entries and blocks past the match stay; no eviction on a single miss, undefined ratios, missing/failed/unfinished records, non-2xx, or Redis failure; `matched_server_ids` wiring on standalone, cold, unclassifiable and busy-holder-switch paths |
| `test_prefix_split.py` | p/n prefiller split selection matrix (issue #276): cached/partial/cold classes, busy-holder p-switch, role-aware #247 escape, p-tier pool affinity, standalone clusters; latest-holder affinity and cross-role stickiness (issue #358) — the server that processed the conversation's latest turn keeps it over a lighter holder, n- or p-prefiller alike |
| `test_proxy.py` | Proxy flow, auto routing, routing LLM calls, router results, retries, and `/v1/models` routing |
| `test_proxy_unhandled_exception.py` | View catch-all: 502 + self-describing `fail_reason`, one-line main log, full traceback in per-request log file |
| `test_proxy_usage.py` | JSON usage parsing, including cached token counts; the response `id` of a JSON body (issue #383: non-empty string only, error bodies carry none) read in the same parse as the usage |
| `test_redis_prefix_cache.py` | Redis prefix-cache write/read flow and match ratios |
| `test_refresh_user_info_command.py` | CMDB refresh command: dry-run SQL (including planned revokes and `is_valid = EXCLUDED.is_valid`), single-IP behavior, `--ip`/`--apikey` pass selection, deactivation of rows whose holder has no CMDB record or a denied/unresolvable department, whitelist rescue by `employee_no` and by `user_charge`, revival of a deactivated IP row, revoked keys never resurrected, adapter exceptions skip rows without touching them, `allow_when_user_info_missing` coupling warning |
| `test_request_logger.py` | Per-request log file append, timestamp prefix, and relative-path resolution |
| `test_requests_repository.py` | Request attempt metadata, model choosing latency, cleanup, repository counts, and the `vllm_id` writes (issue #383: the terminal write carries it only when known and truncates to the column width, the mid-stream write, and the prefill id riding on `record_prefill`'s single write) |
| `test_server_chooser.py` | Least-connection and prefix-cache-Preble chooser selection logic: thresholds, #247 overload escape, entry merging/expiry, latest-holder affinity on the standalone path (issue #358) |
| `test_server_operations.py` | `/api/add_server` success, duplicate, partial failure, and operation logging |
| `test_server_target.py` | Target-string qualification for shared base_urls (issue #310): format/parse, duplication detection, per-row workload decrement, stale-decode token release, per-row workload reconciliation; the `vllm_id` PD grammar (issue #383, `pd_vllm_id`) |
| `test_sse.py` | `parse_sse_usage` extracts the last `usage` block from SSE; the incremental accumulator is byte-for-byte equivalent to the join-based parser at every split and names the stream's response `id` (issue #383) from the first frame that carries one |
| `test_session_sticky.py` | Session-header priority and extraction, including the `Chrys-Request-Role` handling of issue #376 (only a role covered by a `role/*` entry of `router.forced_routing_sessions` is stored as `{role}/{id}`, every other role keeps the id as sent); sticky anchors (what counts, no time bound, half-open-only anchors skipped), small-request routing before sticky, and a conversation keeping one sticky chain across its non-trivial roles |
| `test_token_filtering.py` | Estimated-token storage and `servers.context_window` filtering |
| `test_vip.py` | VIP port eligibility, pool promotion/demotion, cooldowns, and workload accounting |
| `test_workload.py` | `servers.workload` increment/decrement, stale cleanup decrements, and release on the context-overflow retry hand-off (larger-window server, and the output-budget ladder when every server overflows) |
