# llm-router — Design

**Language:** English | [简体中文](design.zh-CN.md)

This document describes the design of llm-router: what it does, how the code is organised, the contracts between modules, how a request flows through the system, how state is persisted, how it is observed, and how it is tested. It describes the system as it is; the feature-level behaviour of each area is covered by the dedicated pages linked from the [README](../README.md#documentation).

---

## 1. What it does

llm-router is a reverse proxy and API gateway that sits in front of OpenAI-compatible LLM inference servers (vLLM / SGLang) and external providers. For every `/v1/*` request it:

1. **Admits** it — path allow-list, identity (Bearer api key or client IP), department/whitelist permission, VIP-port gate, client-version block, body parsing, capacity limits (`max_tokens`, concurrency), and records the request.
2. **Selects a target** — resolves the model (auto routing via a routing LLM, forced sessions, multimodal detection, small-request routing, external provider policy), then picks a server with a prefix-cache-aware chooser.
3. **Forwards** it through one of three symmetric paths — single node (pd-mix), PD disaggregation (prefill → decode), or an external provider — with retries, circuit breaking, context-overflow handling, absolute deadlines, and client-disconnect cancellation.
4. **Accounts for it** — every request gets one `requests` row with its full lifecycle (status, tokens, latencies, prefix-cache ratio, routing decision), plus a per-request JSON event log.

It also serves a management/statistics API (`/api/*`) and a set of management commands; those are described only where they touch the kernel.

```
                 ┌──────────────────────────── llm-router (Django + gunicorn, two ports) ───────────────────────────┐
 client ──/v1/*──►│ views.proxy → admission.admit → ProxyService.forward_admitted → Dispatch.run → Proxy.attempt → Path │──► upstream (vLLM / SGLang)
                 │                                                                   │                          │          │
                 │                                          PostgreSQL ◄── RequestLedger / ServerLedger      │          └── external provider
                 │                                          Redis ◄───── prefix-cache chooser                 │
                 │                                          files ◄────── per-request event log               │
                 └──────────────────────────────────────────────────────────────────────────────────────────────┘
```

Two gunicorn bind ports: the **normal port** (default 8001) and the **VIP port** (default 8008). The VIP port only serves clients whose `ips.vip` is set and routes them to a dedicated, elastically scaled server pool.

---

## 2. System context

| Component | Role |
|---|---|
| Django 4.2 + gunicorn (gthread) | HTTP server, request/response objects, ORM access to PostgreSQL |
| PostgreSQL | Source of truth: `requests`, `servers`, `models`, `user_ips`, `ips`, `departments`, `whitelist`, `external_routes`, `external_model_mappings`, reporting tables. Django models are `managed=False`; the live schema is validated by `check_db_schema` |
| Redis | Prefix cache: per-model hashes of request-text prefixes → which server holds them (chooser input) |
| Upstream servers | OpenAI-compatible `/v1/chat/completions`, `/v1/models`, `/v1/embeddings`; PD clusters expose `prefiller` / `prefix-prefiller` / `decoder` roles |
| Request log files | `log_path/YYYY/MM/DD/HH/MM/<request_id>.log`, one JSON event per line |
| Python logging | Main log (gunicorn): one-line summaries at ERROR; per-request diagnostics go to the request file only; `/api/*` calls are timed by `APITimingMiddleware` |

---

## 3. Module structure

### 3.1 Layout

```
router/
├── urls.py · views.py · middleware.py · apps.py · config.py · models.py
│
├── admission/                       the whole pre-dispatch stage + identity
│   ├── __init__.py                  admit() · AdmissionGate · AdmissionService · helper re-exports
│   ├── gate.py                      AdmissionGate.admit(): the ordered stage (deny → HttpResponse, admit → AdmittedRequest)
│   ├── checks.py                    AdmissionService: permission chain, max_tokens, concurrency, api-key registration policy
│   ├── identity.py                  IdentityService · RequestIdentity (api key → ip → anonymous)
│   ├── parser.py                    RequestParser: mutating admission (stream_options.include_usage, default max_tokens, fast token estimate)
│   ├── opencode.py                  OpencodeVersionService (version block / failure delay predicate)
│   ├── catalog.py                   GET /v1/models capability payload
│   ├── external_routes.py           ExternalRouteService: policy → (provider key, reason); forced rules; hook-1 certainty
│   └── cmdb.py                      CMDBService: identity provisioning source (ips / user_ips rows)
│
├── forwarding/                      the forwarding kernel
│   ├── contracts.py                 frozen dataclasses shared by every layer (see §5)
│   ├── domain/                      pure rules, no I/O
│   │   ├── outcomes.py              Outcome classification · RetryPlan planning · failure-policy flags · context-overflow detection
│   │   ├── body.py                  request-body codec (token-limit field rule, model rewrite, PD bodies, non-UTF-8 body note)
│   │   └── usage.py                 usage extraction (JSON / SSE), fake-success rule, cached_tokens rewriting
│   ├── transport/                   I/O adapters
│   │   ├── http.py                  URL building · Timeouts · deadline clamping · the single upstream send
│   │   ├── relay.py                 DisconnectScope (client-disconnect detection + cancellable client) · relay_sse (the one SSE relay)
│   │   ├── cancellable.py           requests/urllib3 pool whose sockets can be shut down on cancel
│   │   ├── exchange.py              Exchange: one round trip to one upstream (eager / open_stream)
│   │   └── finish.py                response assembly, SSE error frames, response.close() hook
│   ├── ledger.py                    RequestLedger (request columns) · ServerLedger port + repository implementation · breakers
│   ├── contexts.py                  AdmittedRequest · DispatchPolicy · RetryState · Target · RequestContext
│   ├── dispatch.py                  Dispatch: target resolution, the retry loop, deadlines, exhausted handling, RoutingProbe
│   ├── rewrite.py                   auto-routing entrance, body synchronisation, tokenizer count, external hook-2
│   ├── proxy.py                     Proxy: general beginning → branch by Target.kind → general ending
│   ├── attempt.py                   Attempt (per-attempt bookkeeping + completion) · AttemptStreamCallbacks
│   ├── facade.py                    ProxyService: the kernel's public facade (composition root + entry points + test seams)
│   └── paths/
│       ├── pd_mix.py                single-node path
│       ├── pd_disaggregation.py     prefill → decoder → decode, with the KV-transfer recompute loop
│       └── external.py              external provider path
│
├── route_algorithm/                 server/model selection algorithms (consumed by Dispatch and Rewrite)
│   ├── base.py                      ServerChooser Protocol · ServerSelectionContext
│   ├── least_connection.py · prefix_cache_preble.py · auto.py
│   ├── external_policy.py           decide_external: the per-model external policy table (primary / backup / never, forced rules)
│   └── probe.py                     RoutingProbe Protocol · ProbeResponse
│
├── governance/                      server-pool runtime state: health.py (health probe) · vip.py (VIP pool) · breaker.py (circuit-breaker policy)
├── observability/                   request-id contextvars · per-request log files · logging handlers · events.py (event-log helpers) · redact.py (log redaction)
├── load.py                          effective_weight (capacity normalisation) · designed_workload (a model's capacity for the external overflow decision) · decoder node helpers (node key from base_url, per-node token load)
├── repositories/                    persistence only (servers, requests, external, models, user_ips, ips, whitelist, departments, …)
├── utils/                           pure helpers (headers, target-string codec, token estimate, session id, encryption)
├── api/ · management/               management & statistics API, management commands
└── reporting/time_buckets.py        time-bucket helpers for statistics
```

### 3.2 Dependency rules

Dependencies point downwards; a module never imports from a layer above it.

| Layer | May import | Never imports |
|---|---|---|
| `views.py` | `admission`, `forwarding.facade` | ORM, kernel internals |
| `admission/` | `repositories`, `observability`, `utils`, `config`, `models`, `forwarding.contracts`, `forwarding.ledger` (record creation), `forwarding.contexts` (`AdmittedRequest`, `Target`), `route_algorithm.auto` (forced-session predicate) | `api`, forwarding kernel (`dispatch` / `proxy` / `attempt` / `paths` / `facade`) |
| `forwarding/domain/` | `forwarding.contracts`, its own modules | anything else in `router`, Django |
| `forwarding/transport/` | `contracts`, `domain`, `config`, `utils` | `repositories`, `ledger`, kernel modules, `admission` |
| `forwarding/ledger.py` | `contracts`, `domain`, `repositories`, `governance.breaker`, `models` | `transport`, kernel modules |
| kernel (`contexts`, `dispatch`, `proxy`, `attempt`, `rewrite`, `paths`) | everything above | `repositories` (only through `ledger`), `api` |
| `route_algorithm/` (for forwarding) | `forwarding.contracts`, `forwarding.domain` | `transport`, `ledger`, kernel |
| `repositories/`, `observability/`, `utils/`, `load.py` | — | `api`, `admission`, `governance`, forwarding |
| `governance/` | `config`, `models`, `repositories`, `observability`, `route_algorithm`, `utils` | `api`, `admission`, forwarding (except `contracts`) |
| `api/` | `admission.checks` / `admission.cmdb`, `repositories`, `models`, `governance`, `reporting`, `utils`, `observability`, `config` (`api/urls.py` may also reference `views`) | forwarding, `route_algorithm` |

These rules are asserted by `tests/test_architecture.py`.

---

## 4. Request lifecycle

```
views.proxy(request, path)
  └─ admission.admit(request, path) ─────────────► HttpResponse (any denial)  |  AdmittedRequest
       └─ ProxyService().forward_admitted(admitted)
            └─ opens the per-request log, builds RequestContext
            └─ Dispatch.run(ctx)
                 ├─ _prepare: selection context → auto routing → external hook-2 → candidates
                 └─ _route: the retry loop
                      └─ Proxy.attempt(ctx, target)
                           ├─ Attempt.begin(ctx, target)
                           ├─ Path.send / Path.open_stream
                           │    └─ Exchange.eager / open_stream → relay_sse
                           └─ Attempt.settle / complete_stream / abort → AttemptResult
```

### 4.1 Admission (`admission/gate.py`)

`admit()` runs these steps in order; the first failing step returns an `HttpResponse` and records a `failed` request row with the denial status.

| # | Step | Denial |
|---|---|---|
| 1 | Path allow-list: `chat/completions`, `models`, `embeddings` | 501 |
| 2 | Read body (`DATA_UPLOAD_MAX_MEMORY_SIZE`) | 413 / 499 |
| 3 | `ips` row for the client IP (first sight: CMDB provisioning, blocking) | — |
| 4 | Identity: Bearer api key → `user_ips` row; else IP-backed row; else anonymous | 403 (known but revoked key) |
| 5 | Whitelist-bypass keys (`department_id = 0`) are re-checked every request; revoked when no whitelist entry rescues them | 403 |
| 6 | Non-api-key requests: VIP-port gate, then the permission chain (department → whitelist → `allow_when_user_info_missing`) | 503 / 403 |
| 7 | Opencode client version block | 403 |
| 8 | `GET /v1/models` answered locally from `catalog.py` | — |
| 9 | Parse body (`parser.py`): inject `stream_options.include_usage`, default the generation limit, fast token estimate | — |
| 10 | Resolve requested model; `auto` detection; forced-session detection | — |
| 11 | **External hook-1**: a concrete requested name that is *certain* to go external — policy `primary`, or a forced rule — is marked (`external_reason`); the internal capacity checks and deprecation are skipped for it | — |
| 12 | Unknown model / deprecated model / `max_tokens` / concurrency (normal port only) | 400 / 400 / 400 / 429 |
| 13 | Create the `requests` row (`processing`) → `AdmittedRequest` | — |

### 4.2 Target resolution (`Dispatch._prepare`)

- **chat/completions**: a hook-1 override ends resolution immediately. Otherwise `Rewrite.resolve()` runs the auto-routing chain (§4.8) when applicable, then **external hook-2** (the *resolved* model's external policy — `primary`, a forced rule, or a `backup` model's overflow / holder — → `Target.external` override), then candidates are selected: the VIP pool (when the request is on the VIP port or carries a VIP identity and the model is VIP-eligible) or the PD-aware routable servers for the model (`list_pd_holders`). A `served_as_vip` decision is persisted on the row.
- **embeddings**: least-connection selection, no auto routing, body forwarded unchanged.
- **other paths** (e.g. non-GET `/v1/models`): candidates only.

### 4.3 The retry loop (`Dispatch._route`)

```
while attempts < max_attempts:
    client gone                                  → 499 (agent_disconnected)
    probe deadline passed                        → 504
    target = override or chooser.choose(candidates, selection, tried)
    target is None                               → break
    result = Proxy.attempt(ctx, target)
    result.response                              → return it (streaming hand-off included)
    result.retry is None                         → break
    NEXT_SERVER                                  → continue (tried set excludes it)
    CONTEXT_OVERFLOW                             → larger-window candidates, else output ladder (if allowed), else break
    absolute budget passed                       → 504
exhausted → pass through the last real upstream error, or synthesise 502 / 504
```

The absolute budget is `stream_total_timeout_seconds` for streams and `normal_read_timeout_seconds` otherwise; a routing probe carries its own short deadline (`llm_choosing_timeout_seconds`) and every socket timeout is clamped to the remaining budget.

### 4.4 Attempt lifecycle (`attempt.py`)

`Attempt` is the object that owns one attempt's bookkeeping; the "general beginning" and "general ending" are its methods.

- **`begin(ctx, target)`**: increments the attempt counter, marks the target tried, records the attempt (target string, prefix-cache ratio, last match), records the model-choosing latency once, persists an external target's `router_result`, reserves the target's workload (server or provider key), sets the phase (`prefilling` / `processing`).
- **`settle(PathResult)`** (eager, or a stream that failed before its status line): translates facts into a decision with `plan_eager` — success finishes the row and passes the response through; a connection failure releases workload and hands `NEXT_SERVER` back to Dispatch; an upstream rejection is passed through (or handed back as `CONTEXT_OVERFLOW` — the attempt itself is over, so its reservation is released before Dispatch retries on a larger window or the next ladder rung; the PD path has already released its prefiller and `_release` is idempotent); timeouts abort to Dispatch, which writes the terminal 504/502.
- **`complete_stream(StreamHandoff)`**: wraps the iterator in a `StreamingHttpResponse`, attaches the chooser's `on_response` hook to `response.close()`, and hands disconnect-scope ownership to the generator. Nothing is finished yet.
- **`abort(exc)`** / **`client_closed()`**: router-internal exception → 502 with the traceback in the request log; client gone → 499.

Every exit releases the reserved workload exactly once and runs VIP scale-down.

### 4.5 Streaming relay (`transport/relay.py`)

`relay_sse(upstream, *, request_start, total_timeout, client_disconnected, scope_disconnected, callbacks, tap)` is the single SSE skeleton used by all three paths:

- per chunk: deadline check → client-disconnect poll → first-chunk notification (TTFT) → `tap.on_chunk` (rewrite or swallow) → yield;
- terminal frames: total timeout → 504 event, transport error → 502 event, unhandled exception → 502 event; a client that is gone receives nothing;
- callbacks are split in two phases so ordering stays observable: `on_*` (breaker accounting, request-context log) runs before the terminal frame is yielded, `finish_*` (terminal row) after it;
- `finally`: release workload/decoder → close upstream → VIP scale-down, close the disconnect scope, flush the request log.

A `ChunkTap` can rewrite frames (PD rewrites `cached_tokens` to the prefiller's value) or abort the relay by setting `aborted` (PD `recomputed`), in which case the relay returns `RelayOutcome.TAPPED` without finishing anything and the path continues its own loop.

### 4.6 PD disaggregation (`paths/pd_disaggregation.py`)

```
prefill (eager, max_tokens=1, kv_transfer_params.do_remote_decode)
  ├─ ≥400 / transport error / client gone        → PathResult (Dispatch decides retry: larger-window only, never the output ladder)
  └─ success: persist prompt/cached tokens, prefill latency, TTFT (non-stream); release prefiller
decode loop (eager or stream)
  ├─ decoder = ServerLedger.pick_decoder(cluster, tried)   # node-aware: lightest node(s) by Σ active_tokens / Σ weight, then the least row among them
  ├─ reserve decoder workload + active_tokens(prompt_tokens); record "P: <prefiller> -- D: <decoder>[ -- KV_TRANS_FAIL]"
  ├─ decode body = original body + kv_transfer_params
  ├─ stop_reason == "recomputed" → release decoder, extend body with generated text, recompute_count++ (≤ pd.recompute_max) → loop
  ├─ ≥400 naming the window → overflow retry on a larger-window prefiller; other ≥400 → terminal, counts on the decoder
  └─ success → decoder success (or fake-success failure), prefiller success, finish with prefiller's cached_tokens; client body rewritten
```

The prefill probe uses `(prefill_connect_timeout_seconds, None)` — no read timeout, because a queued prefill is not a failure. The stream budget spans all recompute rounds (one `request_start` per stream). The eager and stream decode drivers share their bookkeeping — `_open_decode_round` (pick → log → reserve → phase → decode target → `record_attempt`), `_log_recompute` / `_recompute_limit_exceeded` and `_decode_details` — and differ only in I/O (one POST vs. the SSE relay) and terminal delivery (a `PathResult` vs. SSE frames + a ledger finish).

### 4.7 External provider (`paths/external.py`)

- Chosen at hook-2 (`Rewrite.external_override`) from the *resolved* model's `external_model_mappings` policy: `primary` always diverts; a forced rule (`external.forced_rules`) diverts whatever the workload says; `backup` diverts a new conversation (best cached prefix ratio below `external.continuation_prefix_hit`) when the model's in-flight workload exceeds `external.overflow_ratio` of its designed workload (`load.designed_workload`: pd-mix `weight`, PD cluster `min(Σ prefillers, Σ decoders)`, down servers count for nothing) and keeps a continuation with the holder of its prefix; `never` never diverts. The decision table is pure (`route_algorithm/external_policy.py`). Never on the VIP port; forced sessions win over hook-1. Hook-1 only marks a request that is certain to go external so admission may skip the internal checks.
- Key choice: the holder's key when the decision follows a prefix holder that is a key, else the `external_routes` row picked least-loaded (random among ties, among the provider's active, non-blocked keys, provider circuit routable).
- One attempt (`RetryPolicy.NEVER`), no PD. The body's `model` is rewritten to the provider name; the key's `api_key` replaces the client credential. The key's `workload` is reserved and released through the ledger like a server's; the target string names the key (`<base_url>#k<id>`).
- Provider rate limits are absorbed inside the attempt: a 429 naming the *RPM* budget is waited out (`external.rpm_retry_delay_seconds`, at most `rpm_max_retries` times, client disconnect → 499) and retried on the same key; a 429 naming the *RPH* budget benches the key (`blocked_until`) and the attempt continues with another key — reservation handed over through the ledger, request row re-recorded with the new key's target. Other 429s surface. Rate limits never count toward the breaker.
- Key affinity: a successful external request records its key as the holder of its prefix in the prefix cache (`on_external_response`, `k<id>` field next to the server ids, kept for `external.prefix_cache_ttl_seconds`); `prefix_holder` reads it back at the next turn. The chosen key's own entry is what the row's `prefix_cache` / `last_match` describe (`record_key_entry` at hook-2, re-recorded on a key switch; `(0, None)` for a key picked without affinity). Internal server selection never reads these fields.
- Provider breaker: 5xx and transport errors count; 4xx does not. `router_result = external:<provider>:<internal>` is persisted before the send (admission buckets and statistics rely on the prefix); the `external_route` event carries the decision `reason` and the recorded `prefix_cache` / `last_match` pair. Transport failures record `external provider unreachable: …`.
- Capacity checks (`max_tokens`, concurrency) are not applied to `primary` and forced requests: the provider enforces its own limits. `backup` requests take the internal checks before the overflow decision.

### 4.8 Auto routing (`route_algorithm/auto.py` via `Rewrite`)

For chat requests the resolution chain is, in order: multimodal detection → forced session (configured sessions always get the routing model) → small-request routing → auto selection (healthy targets → session-sticky model → prefix-cache hit → complexity from the routing LLM, or the fallback complexity 1 when it yields no score or the score has no unique target, with availability probe/fallback when every matching model is down). The routing LLM is called through the `RoutingProbe` port: `Dispatch.ask()` re-enters the pipeline with `DispatchPolicy.ROUTING_PROBE` (`skip_rewrite=True` makes recursion impossible), under the `ip_id = 0` / `user_agent = "llm-choosing"` conventions, bounded by `llm_choosing_timeout_seconds`. Every decision is written as `router_result = "<origin model>:<decision>"`; admission buckets in-flight requests by the prefix before the first `:`.

### 4.9 Context overflow

A 400 whose body names the server's `context_window` is an overflow. Dispatch retries on a same-model server with a strictly larger window (never a different model); if none is left it steps the generation limit down `context_overflow_output_fallbacks` and restarts the attempt budget. PD prefill overflows only use the larger-window retry (the probe has `max_tokens = 1`, so the ladder cannot help). A PD decode 400 naming the window is also an overflow: the prefill probe cannot detect a prompt that fits but leaves no room for the output budget, so that case surfaces on the decode leg and retries on a larger-window prefiller.

### 4.10 Client disconnect and deadlines

`ClientDisconnectMiddleware` attaches a `ClientDisconnectTracker` (gunicorn socket, `MSG_PEEK`) to every request. `DisconnectScope` pairs it with a `CancellableUpstreamRequest`: a watcher thread polls the tracker and, on disconnect, shuts down the in-flight upstream socket. The scope is created with the context, owned by the attempt for eager requests and by the streaming generator for streams (`hand_off()`), and closed exactly once. A disconnect finishes the row as `499 Client Closed Request` / `agent_disconnected` and never counts as an upstream failure.

---

## 5. API design — the contracts

All contract types live in `forwarding/contracts.py` and are frozen dataclasses.

```python
class Outcome(Enum):        SUCCEEDED · UPSTREAM_REJECTED · CONNECT_FAILED · READ_TIMEOUT · UPSTREAM_ABORTED
                            TOTAL_TIMEOUT · CLIENT_CLOSED · PROXY_ERROR
class RetryHint(Enum):      NEXT_SERVER · CONTEXT_OVERFLOW
@dataclass(frozen=True) class RetryPlan:      hint, failed_context_window=None, allow_output_reduction=True
@dataclass(frozen=True) class Usage:          prompt_tokens, completion_tokens, cached_tokens, reported, stop_reason
@dataclass(frozen=True) class AttemptDetails: usage, ttft_ms, prefill_latency_ms, decode_latency_ms, recompute_count, decoder_key, failed_leg
@dataclass(frozen=True) class PathResult:     outcome, status_code, reason, content, headers, fail_reason, details,
                                              target_key=None, breaker_accounted=False, allow_overflow_retry=True, allow_output_reduction=True
@dataclass(frozen=True) class StreamHandoff:  status_code, reason, headers, iterator
@dataclass(frozen=True) class UpstreamError:  status_code, reason, content, headers
@dataclass(frozen=True) class AttemptResult:  outcome, response=None, streaming=False, upstream_error=None, retry=None, fail_reason=None
```

### 5.1 Admission → Dispatch

```python
@dataclass(frozen=True)
class AdmittedRequest:
    django_request, path, identity, ip, ip_id, user_ip_id, parsed, model, user_agent,
    is_vip_channel, is_identity_vip, is_auto, employee_no, record, target_override=None
```

### 5.2 RequestContext (`contexts.py`)

The one state carrier from Dispatch to the paths. It owns the body (`ctx.body`, `ctx.rewrite_body()` keeps `parsed.body`, `parsed.data` and the selection context in sync), the retry state, the disconnect scope, the per-leg timeouts (`mixed_eager_timeout`, `prefill_timeout`, `decode_eager_timeout`, `external_eager_timeout`, `stream_timeout`), the deadline (`effective_deadline()`, `deadline_reached()`), and the send seam (`send_for(target)`).

### 5.3 Target

```python
Target.for_server(server)                 # mixed or prefiller by role
Target.prefiller(server)                  # key "P: <server target>"
Target.decoder(decoder, prefiller_key, recompute)   # key "<prefiller key> -- D: <decoder target>[ -- KV_TRANS_FAIL]"
Target.external(key, policy, model_id, holder)  # key = external_routes row (a provider API key), holder = the PrefixHolder it was chosen with, workload=True, retry=NEVER, breaker=ProviderBreaker, router_result="external:…", key "<base_url>#k<id>"
```

Capability flags drive the generic code without `if kind == …` branches: `workload`, `retry` (`CONNECT_ONLY` / `NEVER`), `breaker`, `success_policy` (`IMMEDIATE` / `DEFERRED_TO_ATTEMPT` for prefillers), `context_window`, `router_result`. `key` is the exact string persisted in `requests.target_pod_ip` (see §6.3).

### 5.4 Path protocol

```python
class Path(Protocol):
    policy: int                                   # FailurePolicy flags applied by Attempt.settle
    def send(self, attempt: Attempt, body: bytes) -> PathResult
    def open_stream(self, attempt: Attempt, body: bytes) -> PathResult | StreamHandoff
```

A path reports facts only. `open_stream` is two-phase on purpose: an upstream `≥ 400` on a streaming request is returned as a `PathResult` so it is handled like an eager rejection (retry / pass-through), while a `< 400` status line becomes a `StreamHandoff` whose iterator owns completion.

### 5.5 Decision table (`domain/outcomes.plan_eager`, applied by `Attempt.settle`)

| Facts | Policy | Result |
|---|---|---|
| `SUCCEEDED` | — | finish success, pass response through; fake-success (2xx chat with zero reported output tokens) counts as a breaker failure |
| `CONNECT_FAILED` | `RETRY_ON_CONNECT` and target retryable | release, `RetryPlan(NEXT_SERVER)` |
| `READ_TIMEOUT` / `UPSTREAM_ABORTED` | — | breaker failure, release, no finish (Dispatch writes 504 / 502) |
| `UPSTREAM_REJECTED` | `OVERFLOW_TO_DISPATCH` and the 400 names the window | `RetryPlan(CONTEXT_OVERFLOW, window, allow_output_reduction)` |
| `UPSTREAM_REJECTED` | otherwise | breaker failure when ≥ 500 (`BREAKER_ON_4XX` adds 4xx), finish with the upstream status, pass body through |
| `CLIENT_CLOSED` | — | 499 |

### 5.6 Exchange and relay

```python
Exchange(django_request, path, headers, target, send, client)
    .eager(body, *, timeout, query=None) -> EagerResult          # outcome, status, reason, content, headers, exc
    .open_stream(body, *, timeout, query=None) -> OpenedStream | EagerResult
relay_sse(upstream, *, request_start, total_timeout, client_disconnected, scope_disconnected, callbacks, tap=None) -> Iterator[bytes]
```

### 5.7 Ledgers (`ledger.py`)

```python
class ServerLedger(Protocol):                 # server-side state; implemented over repositories
    reserve(target) · release(target) · reserve_decoder(decoder, prompt_tokens) · release_decoder(...)
    pick_decoder(group_id, attempted_ids) · record_success(node) · record_failure(node, *, exempt=False)
    RepositoryServerLedger(...)              # over ServerRepository / the breakers
    RequestServerLedger(inner, probe=...)    # ctx.server_ledger: the request's view — a routing probe's failures are exempt
class Breaker(Protocol):                      success() · failure(exempt=False)
    ServerBreaker(server) · ProviderBreaker(route)
class RequestLedger:                          # every write to the requests row
    create_processing(...) · set_route(...) · set_router_result(...) · set_vip(...) · set_estimate_tokens(...)
    record_attempt(...) · record_choosing_latency_once() · set_phase(...) · record_ttft(...) · record_prefill(...)
    record_decode_latency(...) · set_final_prefix_cache(...) · finish(...) · finish_success(...)
    finish_no_candidates(...) · finish_upstream_error(...) · finish_retry_failure(...) · finish_client_closed()
    finish_stream_success(...) · finish_stream_total_timeout(...) · finish_stream_client_disconnected(...)   # the single terminal-write gate
```

### 5.8 RoutingProbe

```python
class RoutingProbe(Protocol):
    def ask(self, ctx, routing_model, payload: dict, *, timeout: float | None = None) -> ProbeResponse
```

### 5.9 ProxyService — the public facade (`forwarding/facade.py`)

```python
ProxyService().forward(django_request, path, parsed, ip_id, model, user_agent, ...)   # creates the record, then forward_admitted
ProxyService().forward_admitted(admitted, policy=None) -> HttpResponse               # opens the log, builds the context, runs Dispatch
ProxyService().forward_internal(body, model) -> HttpResponse                          # the routing-LLM entry (re-enters the pipeline in-process)
ProxyService().ask(ctx, routing_model, payload, timeout=None) -> ProbeResponse      # RoutingProbe implementation
```

It also owns the configuration attributes the kernel reads (`timeouts`, `opencode_failure_delay`, `llm_choosing_timeout`; `max_attempts_per_request` and `context_overflow_output_fallbacks` live on Dispatch and `tokenizer_enabled` on Rewrite, exposed by the facade as properties), and the `_perform_request` send seam used by the single-node path (it receives the leg's explicit `timeout`, already clamped to a routing probe's deadline by the context). Candidate-pool / VIP-pool selection, the no-candidates response and VIP scale-down (`after_finish`) belong to Dispatch; the post-selection tokenizer count belongs to Rewrite. The auto router is wired with two injected dependencies only — `probe` (the facade's `ask`) and `holders_for_model` (Dispatch's per-request candidate memo) — and holds no proxy object.

---

## 6. Data design

### 6.1 `requests` row — one per request

| Column group | Columns | Written by |
|---|---|---|
| entry | `user_ip_id, ip_id, vip, send_time, model_id, is_stream, user_agent, estimate_tokens, session, zone` | admission (create) |
| routing decision | `model_id` (resolved), `router_result` | Rewrite / `Attempt.begin` (external) |
| attempt progress | `attempt_count, target_pod_ip, prefix_cache, last_match, model_choosing_latency, task_status` | `Attempt.begin`, paths |
| phase | `ttft, prefill_latency, decode_latency, input_token_cnt, final_prefix_cache`, `vllm_id` (PD: `P: <prefill id>`) | paths (when known) |
| terminal | `end_time, latency, status, fail_reason, output_token_cnt`, `vllm_id` (plain id, or `P: <prefill id> -- D: <decode id>`) | `Attempt.settle` / stream callbacks / Dispatch (exhausted) |

`task_status`: `processing` / `prefilling` / `decoding` → `success` / `failed` / `agent_disconnected` / `incomplete` (set by `cleanup_stale_processing`). Rows that stay in-flight longer than `stale_processing_minutes` are drained and their workload released; the invariant `stale_processing_minutes·60 ≥ stream_total_timeout_seconds + 300` is checked at boot.

### 6.2 `servers` row

`workload` (in-flight attempts, reserved/released by the ledger around every send), `active_tokens` (decoder-side: reserved with the prefiller's exact `prompt_tokens`), breaker columns (`circuit_state`, `consecutive_failures`, `cooldown_seconds`, `last_state_change_at`), VIP pool columns (`vip`, `vip_cooldown`), `role` (`mixed` / `prefiller` / `prefix-prefiller` / `decoder`), `group_id` (cluster), `context_window`, `weight`, per-server credentials (`api_key`, `csb_token`). `recalculate_workload` (command `correct_workload`) reconciles the counters against in-flight rows.

A decode server usually runs one engine per port and every port is its own row, so `active_tokens` is accounted per port. Decoder selection is therefore node-aware: the rows of one physical server — same `base_url` host for `http(s)://$IP:$PORT/v1`, same host and `/engine/node-$N` segment for `http://*/engine/node-$N/$PORT/v1` (`load.decoder_node_key`) — are ranked by Σ`active_tokens` / Σ`weight` (`load.node_token_load`), the lightest node(s) are kept, and the least row among them wins. The key is derived from the row on the fly; no column stores it.

### 6.3 Target string protocol (`requests.target_pod_ip`)

Requests are linked to servers by string, not by foreign key. Formats, all produced by `Target` factories and parsed back by `utils/target.py`:

| Format | Meaning |
|---|---|
| `<base_url>` | single-node attempt on that server |
| `<base_url>#s<id>` | same, when several active rows share a `base_url` |
| `P: <prefiller target>` | PD request in its prefill phase |
| `P: <prefiller target> -- D: <decoder target>[ -- KV_TRANS_FAIL]` | PD request in its decode phase (suffix: re-dispatched after a KV-transfer failure) |
| `<base_url>#k<external_routes.id>` | external request, sent with that provider key |

`requests.vllm_id` — the upstream response `id`s, for tracing on the vllm-ascend side — reuses the two PD forms for the ids instead of the targets: a bare `<id>` for single-node and external requests, `P: <prefill id>` once the prefill probe answered, `P: <prefill id> -- D: <decode id>` once the decoder answered (`pd_vllm_id`).

### 6.4 `router_result` grammar

`<origin model>:<decision>` for internal routing (`auto:complexity:5`, `m:auto:session-sticky`, `user-model:forced_session_routing`); `external:<provider>:<internal model>` for providers. The prefix before the first `:` is the *entrance* model and is what admission's concurrency bucketing keys on.

### 6.5 `external_routes` / `external_model_mappings`

`external_routes` rows are a provider's API keys: a provider is the rows sharing one `base_url` / `model_mapping_policy`, its breaker columns are updated for the whole group so every key sees one circuit, and each key carries its own `workload` (in-flight requests, the least-loaded signal), `blocked_until` (benched after an RPH 429) and a record-only `employee_no`. `external_model_mappings` is the per-model policy — provider (`policy_id`), the provider's model name, and the `mode` (`primary` / `backup` / `never`).

---

## 7. Logging and observability

### 7.1 Channels

| Channel | What | Where |
|---|---|---|
| Request event log | one JSON object per line, `[YYYY-MM-DD HH:MM:SS.mmm]` prefix (project time zone), buffered per request for 0.25 s and flushed at request end | `log_path/YYYY/MM/DD/HH/MM/<request_id>.log` |
| Python logging | ERROR+ one-line summaries (`proxy unhandled … request_id=…`); INFO timings for `/api/*` calls (`APITimingMiddleware`) | main log; request-scoped loggers additionally write INFO-and-below to the request file only |
| Database | the `requests` row (§6.1) | PostgreSQL |

### 7.2 Request identity

`observability/context.py` holds one contextvar: `request_id` (routes log records and events to the right file). The facade sets/clears it around a request; `Dispatch.ask()` restores the outer id after a probe. The routing probe's deadline travels on `DispatchPolicy.deadline` (`ctx.effective_deadline()`), and its breaker exemption is a property of the request's `ServerLedger` view (`RequestServerLedger`, `policy.kind is ROUTING_PROBE`).

### 7.3 Handlers

`apps.ready()` calls `install_request_log_handlers()`, which attaches the request-file handler (filtered on "a request id is in context") and an ERROR console handler to the loggers that emit request-scoped diagnostics (`admission.gate`, `forwarding.paths.pd_disaggregation`, `route_algorithm.prefix_cache_preble`, `forwarding.facade`). Importing a module never mutates the logging hierarchy. `apps.ready()` also validates the `stale_processing_minutes` invariant and refuses to boot on a violation.

### 7.4 Event vocabulary

| Stage | Events |
|---|---|
| lifecycle | `request_received` · `route_start` · `server_chosen` · `no_server_available` · `no_candidates` · `multi_server_route` · `timeout_budget_exceeded` · `context_overflow_output_reduction` · `server_attempt` · `fake_success` · `failure_response` · `request_context` · `stream_request_exception` · `stream_read_timeout` · `upstream_error` · `chooser_response_hook_error` · `harness_retry_new_server` |
| prefix cache | `prefix_cache_match` · `prefix_server_chosen` |
| PD | `pd_holders_list` · `pd_prefill_start` · `pd_prefill_success` · `pd_prefill_error` · `pd_prefill_cancelled` · `pd_decoder_pick` · `pd_decoder_chosen` · `pd_decode_response` · `pd_decode_error` · `pd_decode_success` · `pd_recompute` · `pd_recompute_limit_exceeded` · `pd_no_decoder` |
| external | `external_route` (with the decision `reason` and the recorded `prefix_cache` / `last_match` pair) · `external_rate_limited` · `external_key_switch` · `external_upstream_error` · `external_read_timeout` · `external_upstream_exception` · `prefix_holder_error` |
| other | `tokenizer_count` · `user_request` (verbose mode only, `LLM_ROUTER_VERBOSE_REQUEST_LOG=1`) |

`request_context` and `user_request` are redacted: `Authorization` / `csb-token` headers are dropped and the body's `messages` are removed while tools and options are kept.

---

## 8. Configuration the kernel reads

| Key (config.yaml) | Used for |
|---|---|
| `proxy.{stream,normal}_{connect,read}_timeout_seconds`, `stream_total_timeout_seconds` | per-leg socket timeouts and the absolute budget |
| `proxy.llm_choosing_timeout_seconds` | routing-probe deadline |
| `proxy.client_disconnect_check_interval_seconds` | disconnect watcher interval |
| `proxy.context_overflow_output_fallbacks` | output ladder for overflow |
| `proxy.opencode_failure_delay_seconds` | backpressure delay for failing opencode clients (skipped after a 504) |
| `proxy.stale_processing_minutes` | in-flight row drain threshold |
| `proxy.default_max_tokens`, `auto_max_tokens`, `unknown_model_max_tokens` | parser defaults and admission caps |
| `load_balancer.max_attempts_per_request`, `chooser_class` | retry budget and the chooser implementation |
| `load_balancer.circuit_breaker.*` | breaker thresholds and cooldowns |
| `prefix_cache.*` | prefix-cache chooser thresholds and Redis |
| `pd.recompute_max`, `pd.prefill_connect_timeout_seconds` | PD recompute budget and prefill connect timeout |
| `external.overflow_ratio`, `external.continuation_prefix_hit`, `external.forced_rules` | external policy: `backup` overflow threshold, continuation threshold, forced rules |
| `external.rpm_*`, `external.rph_key_cooldown_seconds`, `external.prefix_cache_ttl_seconds` | provider 429 handling and the key-affinity entry lifetime |
| `vip.*`, `server.vip_port` | VIP pool behaviour |
| `router.forced_routing_sessions`, `router.auto_concurrent_limit`, `router.availability_probe_enabled`, `router.system_prompt_path` | auto-routing policy |
| `admission.*`, `opencode.*` | admission policy |

The full reference, with defaults and environment overrides, is in [Configuration](configuration.md).

---

## 9. Test design

Tests run on SQLite (`USE_SQLITE_FOR_TESTS=1`) and are fast (full suite ≈ 20 s). The file-by-file map is in [Tests](tests.md).

| Layer | Files | What they pin |
|---|---|---|
| Architecture | `test_architecture.py` | every dependency rule in §3.2; `views.proxy` is admit + forward only |
| Contracts | `test_contracts_frozen.py` | contract dataclasses are frozen; `PathResult` carries facts, never a retry decision |
| Transport / domain | `test_forwarding_shared.py` | relay outcomes and callback ordering, `Exchange` classification, `plan_eager`, URL/deadline helpers, tap abort |
| Path contracts | `test_path_contract_matrix.py`, `test_pd_retry_policy.py`, `test_pd_disconnect.py`, `test_pd_repository.py`, `test_fake_success.py`, `test_context_overflow.py`, `test_pd_context_overflow.py` | the same scenarios through every path: per-leg retry policy, recompute accounting, decoder release, prefix context, 4xx body logging |
| Facade seams | `test_proxy.py`, `test_proxy_unhandled_exception.py`, `test_timeout_504_policy.py`, `test_ttft_dispatch_latency.py`, `test_llm_choosing_timeout.py` | end-to-end through `ProxyService.forward` with `_perform_request` / `_route_with_retry` fakes: one terminal row per request, 504 policy, TTFT anchoring, probe budget |
| Routing | `test_server_chooser.py`, `test_prefix_split.py`, `test_pd_chooser.py`, `test_session_sticky.py`, `test_forced_session_routing.py`, `test_auto_availability_fallback.py` | chooser and auto-routing decisions |
| External | `test_external_routing.py`, `test_external_policy.py` | policy resolution (`primary`/`backup`/`never`), the pure decision table, designed workload / overflow arithmetic, forced rules, key pool, key affinity, provider 429 handling, schema constraints, hook-1/hook-2, provider breaker, VIP gating |
| Data | `test_server_target.py`, `test_workload*.py`, `test_circuit_breaker*.py`, `test_requests_repository.py` | target string protocol, workload/active_tokens accounting, breaker transitions |
| Observability | `test_request_logger.py`, `test_request_context_logging.py` | file layout, buffering, redaction, the stream-exception events and `fail_reason` |

To add a forwarding path: implement the `Path` protocol, register it in `ProxyService`'s path map, and add it to the path-contract matrix (same scenarios, same `PathResult` shape and ledger call sequence as the existing paths).
