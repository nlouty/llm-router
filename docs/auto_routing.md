# Auto Routing

Auto routing lets the router choose a concrete target model at request time. It is implemented in `router/route_algorithm/auto.py` and runs before normal server selection.

Three behaviours share the entrance:

- **True auto model selection** — requests whose input model is `auto`, or normal-port requests for a concrete model whose `models.auto = TRUE`, are rewritten to another model chosen by a routing LLM.
- **Small-request routing** — auto requests whose fast token estimate is below `3000` and that contain no image parts are sent to a routing model directly. The estimate is a cheap char/byte heuristic (`fast_estimate_tokens`) that needs no model, so it is available before one is selected.
- **Forced-session routing** — normal-port chat requests whose session id is listed in `router.forced_routing_sessions` are sent to a routing model whatever model they name, including a concrete model, which no other step rewrites.

## Database setup

Model rows:

| Field | Meaning |
|---|---|
| `is_routing_model` | Marks a model whose servers classify auto requests and receive small requests and forced sessions. |
| `auto` | Marks a concrete model name as an auto-routing entrance on the normal port. It does not control target eligibility. |
| `complexity_min`, `complexity_max` | Inclusive 1–10 target range for text auto routing. Both must be set for the model to be a text target. |
| `multimodal` | Marks the model as the target for image-bearing auto requests. |

Server rows:

| Field | Meaning |
|---|---|
| `model_id` | The model served by this upstream. |
| `context_window` | Optional per-server context-window ceiling. Not used to pre-filter servers. When an upstream rejects a request with an overflow error that contains this value, the router retries on a larger-window server of the same model — never a different model. `NULL` means unlimited. |
| `vip` | Routing-classifier calls, small-request routing and forced sessions use non-VIP servers. VIP-channel concrete model requests do not enter auto selection. |

Minimal text setup:

```sql
INSERT INTO models (model_name, is_routing_model)
VALUES ('router-model', TRUE);

INSERT INTO models (model_name, complexity_min, complexity_max)
VALUES
  ('fast-model', 1, 3),
  ('balanced-model', 4, 7),
  ('reasoning-model', 8, 10);

INSERT INTO servers (model_id, base_url, is_online)
VALUES
  ((SELECT id FROM models WHERE model_name = 'router-model'), 'http://router.example/v1', TRUE),
  ((SELECT id FROM models WHERE model_name = 'fast-model'), 'http://fast.example/v1', TRUE),
  ((SELECT id FROM models WHERE model_name = 'balanced-model'), 'http://balanced.example/v1', TRUE),
  ((SELECT id FROM models WHERE model_name = 'reasoning-model'), 'http://reasoning.example/v1', TRUE);
```

Optional multimodal target:

```sql
INSERT INTO models (model_name, multimodal)
VALUES ('vision-model', TRUE);
```

## Configuration

```yaml
router:
  system_prompt_path: router/assets/router_system_prompt.md
  auto_concurrent_limit: 8
  availability_probe_enabled: true
  forced_routing_sessions: [dsh-pet, approval_judge/*, context_recall/*, pet/*, session_title/*]
```

- `system_prompt_path` points to the classifier prompt; a built-in compact JSON classifier prompt is used when it cannot be read.
- `auto_concurrent_limit` is the admission concurrency limit for requests whose input model is exactly `auto`.
- `availability_probe_enabled` (default `true`) controls the in-band recovery probe for unavailable complexity targets (step 9).
- `forced_routing_sessions` lists the session ids whose normal-port chat requests are always served by a routing model (step 3). Exact match against `requests.session`; an entry ending in `*` matches every session with that prefix. A configured list replaces the default wholesale, so repeat the `role/*` entries to keep serving those roles with the routing model.
- There is no fallback model to configure: whenever the classifier yields no usable target (no score, overlapping ranges, a range gap) the request is routed as complexity 1 (step 9).

## Entry conditions

The router parses the request body first; `model: "auto"` is case-insensitive.

Auto selection starts when either condition is true:

- The parsed model name is `auto`.
- The request uses the normal port and the concrete requested model has `models.auto = TRUE`.

Auto selection does not start for concrete model requests on the VIP port. Unknown concrete model names are rejected before auto routing, even if a routing model exists.

Independently of auto selection, a normal-port chat request whose session id matches an entry of `router.forced_routing_sessions` is rewritten to the routing model whatever model it names (step 3). The view-level gates that run before routing — unknown model names, `models.deprecation`, `max_tokens`, concurrency — still apply to the requested model; the external provider divert is skipped for these sessions so the rewrite can happen.

## Selection sequence

For each accepted proxy request the router creates a `requests` row in `processing` state, then starts model-choice timing when the request is an auto request (eligible for true auto selection or small-request routing).

1. **Record the original model name.** It prefixes the final `requests.router_result`, for example `auto:complexity:5` or `source-model:small_request_routing`.

2. **Detect multimodal auto requests.** For auto requests — `model: auto` or a model flagged `auto = TRUE` — on the normal port, the router checks the JSON `messages` list. If any message content is a list containing a part with `type: "image_url"` and a truthy `image_url`, the router selects the first model with `multimodal = TRUE`, ordered by `id`. `models.deprecation` is ignored for this target, as for text targets. The result bypasses forced-session routing, small-request routing and the text classifier; if no multimodal model exists the request continues through the remaining steps.

3. **Force configured sessions onto the routing model.** A normal-port chat request whose session id is listed in `router.forced_routing_sessions` is rewritten to the routing model whatever it names: `model: auto`, or a concrete model whether or not it is flagged `auto`. Unlike small-request routing this step is neither auto- nor size-gated. An entry ending in `*` matches every session that starts with the text before it: the chrys agent (iCode) sends the purpose of every model call in `Chrys-Request-Role`, and when `{role}/{id}` — the role, a slash, and the value of the session header — is such a session the router stores the request under it, so the default `approval_judge/*`, `context_recall/*`, `pet/*` and `session_title/*` entries send those trivial purposes to the routing model whatever conversation they belong to. Every other role (`main_agent`, `sub_agent`, `compaction`, `side_question`, ...) keeps the session id as sent and its model selection, so a conversation keeps one session. An image-bearing request is never forced onto the text-only routing model. The routing model is the first `is_routing_model = TRUE` model (ascending `id`) with a routable non-VIP pool; when there is none the request falls through unchanged. The rewrite disables thinking, updates the processing row's `model_id`, and records `router_result = <origin>:forced_session_routing`, which is not a session-sticky anchor. A mapping for the routing model itself applies afterwards like for any other resolved model.

4. **Try small-request routing.** For auto requests on the normal port that were not claimed by multimodal detection, whose fast token estimate is between `1` and `3000`. The router scans `models.is_routing_model = TRUE` rows by ascending `id` and asks for non-VIP servers for each routing model. Candidate servers must be online, routable by circuit-breaker state, not soft-deleted, and have `context_window IS NULL OR context_window >= estimate_tokens`. If a routing-model server exists, the request is rewritten to that routing model, `chat_template_kwargs.enable_thinking` is set to `false`, the processing row's `model_id` is updated, and `router_result` becomes `small_request_routing`; true auto selection is skipped. Otherwise the router continues.

5. **Build the text target set.** Text targets are models with `complexity_min` and `complexity_max` both set, within 1–10 and `complexity_min <= complexity_max`. `models.deprecation` is ignored: a model with complexity bounds is an auto-routing target even when deprecated by name. `models.auto` is not required either. If there are no text targets, `router_result` records `routing_failed:missing_target_model:...`; with no text target there is nothing an auto request can be routed to.

6. **Check session-sticky selection, then prefix-cache model hits.** A request that carries a session id first resolves session-sticky selection: the newest committed choice for that session wins (up to 10 rows are scanned; `small_request_routing`, `multimodal_bypass` and `forced_session_routing` rows are not anchors). There is no time bound: the session keeps its model, deprecated or not, as long as that model still has a **healthy** serving pool (at least one closed-circuit routable server); a hit records `session-sticky`. An anchor model with only half-open servers does not pin the session: older anchors are tried and the request falls through to the steps below.

   When the active chooser supports `get_all_model_prefix_ratios`, the router checks Redis prefix-cache ratios for every **healthy** text target model (offline or circuit-broken targets are excluded, so a cached prefix cannot pin a request to a dead model). This pre-check is skipped for requests with exactly one user message, and for requests that carry a session id whose session-sticky lookup missed: the Redis cache is keyed by prompt prefix, not session, so a different task sharing the same agent prefix must be routed by complexity estimation instead of inheriting the previous task's model. A model is selected immediately only when exactly one text target has a prefix ratio greater than `0.7` (`cache_hit`); zero or several hits fall through to the routing LLM.

7. **Query the routing LLM.** The routing model is the model with `is_routing_model = TRUE` whose PD-aware candidate pool is the least loaded (`list_pd_holders` returns only `role = 'mixed'` servers and prefiller servers whose cluster still has a routable decoder; within each model the load is its minimum `servers.workload / weight`, random tie breaking across models). The choosing request is not sent to an upstream directly: it re-enters the router's own pipeline in-process (`ProxyService.forward_internal`), so it follows the exact same logic as a client request — the active chooser picks the server, and a chosen prefiller is served through the two-phase PD path. Auto selection is skipped for the internal call, so a routing model with `auto = TRUE` cannot recurse. The whole choosing request is capped at `proxy.llm_choosing_timeout_seconds` (default 10 s); on expiry the choosing record ends as a 504 and the original request is routed as the fallback complexity. Choosing-request failures are not counted toward the circuit breaker (a routing server busy prefilling large client requests answers slowly without being unhealthy); a successful choosing request still records a success and closes an open circuit.

   The routing request is a non-streaming `/chat/completions` call with `model` set to the selected routing model, the configured system prompt, only the user-role messages of the original request (at most the last 20, each truncated to 1500 characters — messages up to that length are forwarded in full, longer ones keep the first 500 and last 500 characters with a `... collapsed <n> chars ...` marker), `response_format` requiring the JSON schema `{"complexity": <integer 1-10>}` and `chat_template_kwargs.enable_thinking = false`. It is logged as its own `requests` row with `ip_id = 0`, `user_agent = "llm-choosing"` and `is_stream = FALSE`; `target_pod_ip` follows the normal convention (the mixed server's base URL, or `P: <prefiller> -- D: <decoder>` when served by a PD cluster).

8. **Parse complexity.** The router accepts compact JSON, fenced JSON, a bare integer, or the first standalone integer from `1` to `10`. Invalid, missing, out-of-range or boolean values are treated as routing failures.

9. **Match complexity to a target model, filtered by availability.** A target is **healthy** when it has at least one routable server with a closed circuit (online, not soft-deleted, non-VIP, PD-routable). A pool that is non-empty but has no closed circuit is the **probe tier** — half-open servers with spare probe capacity, which may still be down and are never trusted for selection. When no target is healthy anywhere, the full target set is kept. The classified complexity is matched against the inclusive ranges:

   - Exactly one healthy match: select that model and record `complexity:<score>`. Overlapping ranges are therefore settled by health: a dead overlap participant does not force the fallback.
   - Multiple healthy matches (overlapping ranges, so the score has no unique target): route as the fallback complexity, recording `complexity:1:fallback:routing_failed:multiple_models_for_complexity:...`.
   - No healthy match, but some unfiltered target covers the complexity (its pool is dead or probe-only):
     1. **Probe** (`router.availability_probe_enabled`, default on): the first (lowest-id) unavailable matched model whose pool still has probe capacity receives the request, recorded as `complexity:<score>:availability_probe`. This is the in-band recovery path: the circuit-breaker machinery paces it (cooldown expiry reopens the probe window, `half_open_probe_limit` caps concurrent probes, failure re-opens the circuit with doubled cooldown), so one request per window risks a client-visible error while a model is down.
     2. **Divert**: otherwise the healthy survivor serves the request — the single healthy target, or the least-loaded pool when several remain — recorded as `complexity:<score>:availability_fallback:targets unavailable (<names>)`.
   - No target covers the complexity at all (a range gap): route as the fallback complexity, recording `complexity:1:fallback:routing_failed:no_model_for_complexity:...`.
   - **Fallback complexity** — applied whenever there is no usable score or target: the routing LLM is missing or unavailable, answers non-200, raises, returns invalid output, or has no user query to classify; or the scored complexity hit one of the two ambiguous cases above. The request is routed as **complexity 1** (`AutoRouteAlgorithm.FALLBACK_COMPLEXITY`) instead of to a fallback model — there is none:
     - a unique healthy match (the normal case) is selected, recorded as `complexity:1:fallback:<reason>` with the `routing_failed` / `routing_error` / `no_user_query` / ambiguity reason as the detail;
     - ranges overlapping complexity 1 as well are settled by lowest id, with the same result;
     - covered only by unavailable targets: the probe and divert rules above apply for complexity 1 (`complexity:1:availability_probe`, `complexity:1:availability_fallback:...`);
     - covered by no target at all (the configured scale does not start at 1): the simplest configured tier — lowest `complexity_min`, then lowest id — is selected.

10. **Rewrite the original request.** When a concrete model is selected, the router updates the processing row's `model_id`, `parsed.model_name`, the request JSON `model`, and `ServerSelectionContext.model_id`, `model_name` and `body`.

11. **Choose an upstream server for the selected model.** Normal server selection then runs with the configured chooser; the default `PrefixCachePrebleServerChooser` records `prefix_cache` and `last_match` and caches successful responses. Independently of the chooser, a request carrying `AI-SSSC-HARNESS: RETRY-WITH-NEW-SERVER` is kept off the server — or PD cluster — its session's previous request ran on: the `requests.target_pod_ip` of the newest dispatched row with the same `session` (`RequestRepository.last_session_target`), resolved in every format the attempt writes (a plain or `#s<id>`-qualified `base_url`, `P: <prefiller>`, `P: <prefiller> -- D: <decoder>`). A matched prefiller with a `group_id` takes its whole cluster out of the candidate set; a mixed or standalone server is skipped alone. The exclusion is best effort — when nothing else is available the normal pick stands — and the `harness_retry_new_server` request-log event records `avoided_server_ids` and whether it was honoured. Only the exact header value triggers it.

## Context-overflow handling

The router does not pre-filter servers by an estimated request size. A request is sent to the selected server and, if that server rejects it for exceeding its context window (HTTP 400 whose error body contains the server's own `servers.context_window` value), the router retries on a server of the **same model** whose `servers.context_window` is strictly larger (`NULL` is unlimited). The chooser skips servers already attempted for this request.

This applies to single-node (`role='mixed'`) servers and PD clusters: in a PD cluster the chosen server is a prefiller, and the prefill probe (`max_tokens=1`) is the first upstream call, so an oversized prompt surfaces as the prefiller's 400 overflow error during prefill. The context window never gates the decode tier: retry candidates come from `list_pd_holders`, which returns only `mixed` and prefiller-role servers, and operators guarantee `prefillers.context_window + max_completion_tokens < decoders.context_window`. The larger-window candidate query also drops decoders with a smaller `context_window` from the cluster check, so a decoder whose window is set must exceed the failed prefiller's window (or stay `NULL`).

For the overflow detection to engage, `servers.context_window` must be maintained manually and match the server's real limit (e.g. vLLM's `--max-model-len`); a `NULL` (or stale) value disables the retry. When no larger-window server exists, the router steps the output budget down `proxy.context_overflow_output_fallbacks` and retries; the model is never switched.

## Request records

The original client request row records:

- `model_id`: updated to the selected concrete model when one is chosen.
- `router_result`: original model prefix plus the route decision, capped at 300 characters. It is persisted during processing (together with `model_id`) as soon as a model is resolved, not only at request finish. `AdmissionService.check_concurrency` reads the prefix (everything before the first `:`) to bucket in-flight requests by their entrance model, so the origin prefix must not be removed or reordered. Availability decisions and the fallback-complexity decisions keep this shape (`auto:complexity:7:availability_fallback:...`, `auto:complexity:7:availability_probe`, `auto:complexity:1:fallback:routing_failed:...`); all count as session-sticky anchors, so a session diverted to a survivor model keeps it until that model stops serving — diverted traffic does not revisit the recovered model on its own, and circuit recovery relies on the step-9 probes, non-auto traffic, and the health probing command. A forced-session rewrite (`<name>:forced_session_routing`, step 3) keeps the requested model as prefix and is never a sticky anchor.
- `estimate_tokens`: fast heuristic estimate before model selection, replaced by a real tokenizer count after model selection when `tokenizer.enabled` is on.
- `model_choosing_latency`: elapsed milliseconds from request receipt to the first upstream send, recorded for every dispatched request (not only auto ones); auto-selection and small-request-routing time is included in that window.
- `prefix_cache` and `last_match`: server-selection prefix-cache data for the final upstream attempt.

Routing LLM calls are separate internal request rows. Statistics APIs exclude rows with `ip_id = 0`.

## Concurrency accounting

`AdmissionService.check_concurrency` limits in-flight requests per employee, bucketed by **entrance model** rather than by the model that ultimately serves the request:

- A literal `auto` request counts under the `auto` bucket (limit `router.auto_concurrent_limit`), both while unresolved (`model_id = 0`) and after resolution (prefix `auto`).
- A request for a concrete model by name counts under that model's bucket (limit `models.concurrent_limit`), whether or not the model is also `auto = TRUE`. While unresolved the record has a `NULL` `router_result` and its own `model_id`; after resolution it carries a `<name>:` prefix.
- Because the bucket follows the entrance, an `auto -> B` request never counts against `B`'s concurrency, and a `source-model -> B` request never counts against the resolved target. Each entrance model enforces its own limit independently. The same holds for a forced-session rewrite (`<name>:forced_session_routing`): the request counts under the model it named, not under the routing model that serves it.

VIP-channel requests are excluded from these counts (their records carry `vip = TRUE` and are filtered out), since VIP capacity is managed by VIP scaling. Occasional over-limit under concurrent arrivals is tolerated; the check intentionally uses no locking.

## Example

```sql
INSERT INTO models (model_name, is_routing_model)
VALUES ('router-model', true);

INSERT INTO models (model_name, complexity_min, complexity_max)
VALUES
  ('fast-model', 1, 3),
  ('balanced-model', 4, 7),
  ('reasoning-model', 8, 10);

INSERT INTO models (model_name, multimodal)
VALUES ('vision-model', true);
```

```bash
curl -i http://localhost:8001/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Plan a safe rollout for this migration"}]}'
```

The router classifies the user request, rewrites the body to the selected model, then forwards it to an online non-VIP server for that model.
