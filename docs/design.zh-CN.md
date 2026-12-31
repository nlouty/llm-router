# llm-router — 设计

**语言：** [English](design.md) | 简体中文

本文描述 llm-router 的设计：它做什么、代码如何组织、模块之间的契约、一个请求如何流经系统、状态如何持久化、如何观测、如何测试。本文描述的是系统本身；各领域的功能级行为由 [README](../README.md#documentation) 链接的专题页面覆盖。

---

## 1. 它做什么

llm-router 是一个反向代理 / API 网关，位于 OpenAI 兼容的 LLM 推理服务器（vLLM / SGLang）与外部供应商之前。对每个 `/v1/*` 请求，它：

1. **准入** —— 路径允许列表、身份（Bearer api key 或客户端 IP）、部门/白名单权限、VIP 端口门禁、客户端版本拦截、请求体解析、容量限制（`max_tokens`、并发），并记录请求。
2. **选择目标** —— 解析模型（通过路由 LLM 的 auto 路由、强制会话、多模态检测、小请求路由、外部供应商策略），然后由前缀缓存感知的 chooser 挑选服务器。
3. **转发** —— 经由三条对称路径之一：单节点（pd-mix）、PD 分离（prefill → decode）、外部供应商；带重试、熔断、上下文溢出处理、绝对时限、客户端断连取消。
4. **记账** —— 每个请求对应一行 `requests` 记录，包含完整生命周期（状态、token、时延、前缀缓存命中率、路由决策），外加一份按请求落盘的 JSON 事件日志。

它同时提供管理/统计 API（`/api/*`）和一组管理命令；本文只在与内核相关处提及它们。

```
                 ┌──────────────────────────── llm-router（Django + gunicorn，双端口）─────────────────────────────┐
 client ──/v1/*──►│ views.proxy → admission.admit → ProxyService.forward_admitted → Dispatch.run → Proxy.attempt → Path │──► 上游（vLLM / SGLang）
                 │                                                                   │                          │          │
                 │                                          PostgreSQL ◄── RequestLedger / ServerLedger      │          └── 外部供应商
                 │                                          Redis ◄───── 前缀缓存 chooser                     │
                 │                                          files ◄────── 按请求事件日志                     │
                 └──────────────────────────────────────────────────────────────────────────────────────────────┘
```

gunicorn 绑定两个端口：**普通端口**（默认 8001）与 **VIP 端口**（默认 8008）。VIP 端口只服务 `ips.vip` 为真的客户端，并把它们路由到一个独立、弹性伸缩的服务器池。

---

## 2. 系统上下文

| 组件 | 角色 |
|---|---|
| Django 4.2 + gunicorn（gthread） | HTTP 服务器、请求/响应对象、通过 ORM 访问 PostgreSQL |
| PostgreSQL | 唯一事实来源：`requests`、`servers`、`models`、`user_ips`、`ips`、`departments`、`whitelist`、`external_routes`、`external_model_mappings` 及报表表。Django 模型为 `managed=False`；线上表结构由 `check_db_schema` 校验 |
| Redis | 前缀缓存：按模型存放"请求文本前缀哈希 → 持有该前缀的服务器"（chooser 的输入） |
| 上游服务器 | OpenAI 兼容的 `/v1/chat/completions`、`/v1/models`、`/v1/embeddings`；PD 集群暴露 `prefiller` / `prefix-prefiller` / `decoder` 角色 |
| 请求日志文件 | `log_path/YYYY/MM/DD/HH/MM/<request_id>.log`，每行一个 JSON 事件 |
| Python logging | 主日志（gunicorn）：ERROR 级别的一行摘要；按请求的诊断只进请求文件；`/api/*` 调用由 `APITimingMiddleware` 计时 |

---

## 3. 模块结构

### 3.1 布局

```
router/
├── urls.py · views.py · middleware.py · apps.py · config.py · models.py
│
├── admission/                       dispatch 之前的整个阶段 + 身份
│   ├── __init__.py                  admit() · AdmissionGate · AdmissionService · 辅助函数再导出
│   ├── gate.py                      AdmissionGate.admit()：有序的阶段（拒绝 → HttpResponse，通过 → AdmittedRequest）
│   ├── checks.py                    AdmissionService：权限链、max_tokens、并发、api key 注册策略
│   ├── identity.py                  IdentityService · RequestIdentity（api key → ip → 匿名）
│   ├── parser.py                    RequestParser：变更型准入（stream_options.include_usage、默认 max_tokens、快速 token 估算）
│   ├── opencode.py                  OpencodeVersionService（版本拦截 / 失败延迟判定）
│   ├── catalog.py                   GET /v1/models 能力载荷
│   ├── external_routes.py           ExternalRouteService：策略 → （供应商密钥, 原因）；强制规则；hook-1 确定性判定
│   └── cmdb.py                      CMDBService：身份供给源（ips / user_ips 行）
│
├── forwarding/                      转发内核
│   ├── contracts.py                 所有层共享的冻结数据类（见 §5）
│   ├── domain/                      纯规则，无 I/O
│   │   ├── outcomes.py              Outcome 分类 · RetryPlan 规划 · 失败策略标志 · 上下文溢出检测
│   │   ├── body.py                  请求体编解码（token 上限字段规则、模型改写、PD 请求体、非 UTF-8 请求体标记）
│   │   └── usage.py                 usage 提取（JSON / SSE）、假成功规则、cached_tokens 改写
│   ├── transport/                   I/O 适配器
│   │   ├── http.py                  URL 构造 · Timeouts · 时限夹取 · 唯一的上游发送
│   │   ├── relay.py                 DisconnectScope（断连检测 + 可取消客户端）· relay_sse（唯一的 SSE 中继）
│   │   ├── cancellable.py           可在取消时关闭 socket 的 requests/urllib3 连接池
│   │   ├── exchange.py              Exchange：对一台上游的一次往返（eager / open_stream）
│   │   └── finish.py                响应组装、SSE 错误帧、response.close() 钩子
│   ├── ledger.py                    RequestLedger（请求列）· ServerLedger 端口及仓储实现 · 熔断器
│   ├── contexts.py                  AdmittedRequest · DispatchPolicy · RetryState · Target · RequestContext
│   ├── dispatch.py                  Dispatch：目标解析、重试环、时限、耗尽处理、RoutingProbe
│   ├── rewrite.py                   auto 路由入口、请求体同步、tokenizer 计数、external hook-2
│   ├── proxy.py                     Proxy：通用开头 → 按 Target.kind 分支 → 通用收尾
│   ├── attempt.py                   Attempt（单次尝试的簿记与收尾）· AttemptStreamCallbacks
│   ├── facade.py                    ProxyService：内核的公开 facade（组合根 + 入口 + 测试接缝）
│   └── paths/
│       ├── pd_mix.py                单节点路径
│       ├── pd_disaggregation.py     prefill → 选 decoder → decode，含 KV 传输 recompute 循环
│       └── external.py              外部供应商路径
│
├── route_algorithm/                 服务器/模型选择算法（被 Dispatch 与 Rewrite 消费）
│   ├── base.py                      ServerChooser Protocol · ServerSelectionContext
│   ├── least_connection.py · prefix_cache_preble.py · auto.py
│   ├── external_policy.py           decide_external：逐模型的外部策略表（primary / backup / never，强制规则）
│   └── probe.py                     RoutingProbe Protocol · ProbeResponse
│
├── governance/                      服务器池运行时状态：health.py（健康探测）· vip.py（VIP 池伸缩）· breaker.py（熔断策略）
├── observability/                   request_id contextvar · 按请求日志文件 · 日志 handler · events.py（事件日志辅助）· redact.py（日志脱敏）
├── load.py                          effective_weight（容量归一化）· designed_workload（模型在外部溢出决策中的容量）· decoder 节点助手（从 base_url 推导节点键、按节点汇总 token 负载）
├── repositories/                    纯持久化（servers、requests、external、models、user_ips、ips、whitelist、departments、…）
├── utils/                           纯辅助（headers、目标串编解码、token 估算、session id、加密）
├── api/ · management/               管理与统计 API、管理命令
└── reporting/time_buckets.py        统计用的时间分桶
```

### 3.2 依赖规则

依赖只向下；任何模块不 import 上层。

| 层 | 可以 import | 不能 import |
|---|---|---|
| `views.py` | `admission`、`forwarding.facade` | ORM、内核内部 |
| `admission/` | `repositories`、`observability`、`utils`、`config`、`models`、`forwarding.contracts`、`forwarding.ledger`（建记录）、`forwarding.contexts`（`AdmittedRequest`、`Target`）、`route_algorithm.auto`（强制会话判定） | `api`、转发内核（`dispatch` / `proxy` / `attempt` / `paths` / `facade`） |
| `forwarding/domain/` | `forwarding.contracts`、同层模块 | `router` 内其他任何模块、Django |
| `forwarding/transport/` | `contracts`、`domain`、`config`、`utils` | `repositories`、`ledger`、内核模块、`admission` |
| `forwarding/ledger.py` | `contracts`、`domain`、`repositories`、`governance.breaker`、`models` | `transport`、内核模块 |
| 内核（`contexts`、`dispatch`、`proxy`、`attempt`、`rewrite`、`paths`） | 以上全部 | `repositories`（只能经 `ledger`）、`api` |
| `route_algorithm/`（对 forwarding） | `forwarding.contracts`、`forwarding.domain` | `transport`、`ledger`、内核 |
| `repositories/`、`observability/`、`utils/`、`load.py` | — | `api`、`admission`、`governance`、forwarding |
| `governance/` | `config`、`models`、`repositories`、`observability`、`route_algorithm`、`utils` | `api`、`admission`、forwarding（`contracts` 除外） |
| `api/` | `admission.checks` / `admission.cmdb`、`repositories`、`models`、`governance`、`reporting`、`utils`、`observability`、`config`（`api/urls.py` 另可引用 `views`） | forwarding、`route_algorithm` |

这些规则由 `tests/test_architecture.py` 断言。

---

## 4. 请求生命周期

```
views.proxy(request, path)
  └─ admission.admit(request, path) ─────────────► HttpResponse（任何拒绝） | AdmittedRequest
       └─ ProxyService().forward_admitted(admitted)
            └─ 打开按请求日志，构造 RequestContext
            └─ Dispatch.run(ctx)
                 ├─ _prepare：选路上下文 → auto 路由 → external hook-2 → 候选
                 └─ _route：重试环
                      └─ Proxy.attempt(ctx, target)
                           ├─ Attempt.begin(ctx, target)
                           ├─ Path.send / Path.open_stream
                           │    └─ Exchange.eager / open_stream → relay_sse
                           └─ Attempt.settle / complete_stream / abort → AttemptResult
```

### 4.1 准入（`admission/gate.py`）

`admit()` 按顺序执行以下步骤；第一个失败的步骤返回 `HttpResponse`，并以拒绝状态记录一行 `failed` 请求。

| # | 步骤 | 拒绝 |
|---|---|---|
| 1 | 路径允许列表：`chat/completions`、`models`、`embeddings` | 501 |
| 2 | 读取请求体（`DATA_UPLOAD_MAX_MEMORY_SIZE`） | 413 / 499 |
| 3 | 客户端 IP 的 `ips` 行（首次出现：CMDB 供给，阻塞） | — |
| 4 | 身份：Bearer api key → `user_ips` 行；否则 IP 行；否则匿名 | 403（已知但已吊销的 key） |
| 5 | 白名单绕过型 key（`department_id = 0`）每次请求复核；无白名单条目解救时吊销 | 403 |
| 6 | 非 api key 请求：VIP 端口门禁，然后权限链（部门 → 白名单 → `allow_when_user_info_missing`） | 503 / 403 |
| 7 | opencode 客户端版本拦截 | 403 |
| 8 | `GET /v1/models` 由 `catalog.py` 本地应答 | — |
| 9 | 解析请求体（`parser.py`）：注入 `stream_options.include_usage`、补默认生成长度、快速 token 估算 | — |
| 10 | 解析请求模型；`auto` 判定；强制会话判定 | — |
| 11 | **external hook-1**：具体请求名*确定*走外部——策略 `primary` 或命中强制规则——打上标记（`external_reason`），跳过内部容量检查与弃用检查 | — |
| 12 | 未知模型 / 已弃用模型 / `max_tokens` / 并发（仅普通端口） | 400 / 400 / 400 / 429 |
| 13 | 创建 `requests` 行（`processing`）→ `AdmittedRequest` | — |

### 4.2 目标解析（`Dispatch._prepare`）

- **chat/completions**：hook-1 覆盖直接结束解析。否则 `Rewrite.resolve()` 在适用时运行 auto 路由链（§4.8），然后 **external hook-2**（*解析后*模型的外部策略——`primary`、强制规则，或 `backup` 模型的溢出/持有者——→ `Target.external` 覆盖），再选候选：VIP 池（请求在 VIP 端口、或带 VIP 身份且模型 VIP 可用时）或该模型的 PD 感知可路由服务器（`list_pd_holders`）。`served_as_vip` 决定持久化到行上。
- **embeddings**：最少连接选择，不走 auto 路由，请求体原样转发。
- **其他路径**（如非 GET 的 `/v1/models`）：只选候选。

### 4.3 重试环（`Dispatch._route`）

```
while attempts < max_attempts:
    客户端已断开                                → 499（agent_disconnected）
    探针 deadline 已过                          → 504
    target = override 或 chooser.choose(candidates, selection, tried)
    target 为 None                              → break
    result = Proxy.attempt(ctx, target)
    result.response                             → 返回（含流式移交）
    result.retry 为 None                        → break
    NEXT_SERVER                                 → continue（tried 集合已排除）
    CONTEXT_OVERFLOW                            → 更大窗口候选，否则输出阶梯（若允许），否则 break
    绝对预算已过                                → 504
耗尽 → 透传最后一次真实上游错误，或合成 502 / 504
```

绝对预算：流式为 `stream_total_timeout_seconds`，否则 `normal_read_timeout_seconds`；路由探针带自己的短 deadline（`llm_choosing_timeout_seconds`），每次 socket 超时都夹取到剩余预算。

### 4.4 尝试生命周期（`attempt.py`）

`Attempt` 是拥有单次尝试簿记的对象；"通用开头"与"通用收尾"就是它的方法。

- **`begin(ctx, target)`**：尝试计数 +1、标记目标已试、记录本次尝试（目标串、前缀缓存命中率、last match）、首次记录模型选择时延、持久化外部目标的 `router_result`、预留目标的 workload（服务器或供应商密钥）、设置阶段（`prefilling` / `processing`）。
- **`settle(PathResult)`**（eager，或状态行之前就失败的流）：用 `plan_eager` 把事实翻译成决策——成功则写终态并透传响应；连接失败则释放 workload 并把 `NEXT_SERVER` 交回 Dispatch；上游拒绝则透传（或作为 `CONTEXT_OVERFLOW` 交回——本次尝试本身已经结束，所以在 Dispatch 换更大窗口重试或走下一档降量阶梯之前先释放其预留；PD 路径已自行释放 prefiller，`_release` 幂等）；超时类交由 Dispatch 写终态 504/502。
- **`complete_stream(StreamHandoff)`**：把迭代器包进 `StreamingHttpResponse`，把 chooser 的 `on_response` 钩子挂到 `response.close()`，并把断连 scope 的所有权移交给生成器。此时什么都不写终态。
- **`abort(exc)`** / **`client_closed()`**：路由器内部异常 → 502，traceback 进请求日志；客户端已断 → 499。

每个出口都恰好释放一次预留的 workload，并执行 VIP 缩容。

### 4.5 流式中继（`transport/relay.py`）

`relay_sse(upstream, *, request_start, total_timeout, client_disconnected, scope_disconnected, callbacks, tap)` 是三条路径共用的唯一 SSE 骨架：

- 每个 chunk：deadline 检查 → 客户端断连轮询 → 首 chunk 通知（TTFT）→ `tap.on_chunk`（改写或吞掉）→ yield；
- 终止帧：总超时 → 504 事件，传输错误 → 502 事件，未处理异常 → 502 事件；客户端已断则什么都不发；
- 回调分两阶段以保持可观测的顺序：`on_*`（熔断记账、请求上下文日志）在终止帧 yield 之前执行，`finish_*`（终态行）在之后执行；
- `finally`：释放 workload/decoder → 关闭上游 → VIP 缩容、关闭断连 scope、flush 请求日志。

`ChunkTap` 可以改写帧（PD 把 `cached_tokens` 改写为 prefiller 的值），或置 `aborted` 中止中继（PD 的 `recomputed`）；此时中继返回 `RelayOutcome.TAPPED`，不写任何终态，路径继续自己的循环。

### 4.6 PD 分离（`paths/pd_disaggregation.py`）

```
prefill（eager，max_tokens=1，kv_transfer_params.do_remote_decode）
  ├─ ≥400 / 传输错误 / 客户端已断    → PathResult（Dispatch 决定重试：只换更大窗口，不走输出阶梯）
  └─ 成功：持久化 prompt/cached tokens、prefill 时延、TTFT（非流式）；释放 prefiller
decode 循环（eager 或 stream）
  ├─ decoder = ServerLedger.pick_decoder(cluster, tried)   # 节点感知：先按 Σ active_tokens / Σ weight 取最轻的节点，再在其中取最轻的行
  ├─ 预留 decoder workload + active_tokens(prompt_tokens)；记录 "P: <prefiller> -- D: <decoder>[ -- KV_TRANS_FAIL]"
  ├─ decode 请求体 = 原始请求体 + kv_transfer_params
  ├─ stop_reason == "recomputed" → 释放 decoder、把已生成文本拼回请求体、recompute_count++（≤ pd.recompute_max）→ 循环
  ├─ ≥400 且点名窗口 → 溢出，在更大窗口 prefiller 上重试；其他 ≥400 → 终态，记在 decoder 上
  └─ 成功 → decoder 成功（或假成功失败）、prefiller 成功、以 prefiller 的 cached_tokens 写终态；客户端响应体已改写
```

prefill 探针使用 `(prefill_connect_timeout_seconds, None)`——没有读超时，因为排队中的 prefill 不是失败。流式预算覆盖所有 recompute 轮次（每条流一个 `request_start`）。eager 与 stream 两个解码驱动共享全部簿记——`_open_decode_round`（选 → 日志 → 预留 → 阶段 → decode 目标串 → `record_attempt`）、`_log_recompute` / `_recompute_limit_exceeded` 与 `_decode_details`——只在 I/O（一次 POST vs. SSE 中继）与终态投递（`PathResult` vs. SSE 帧 + 账本 finish）上不同。

### 4.7 外部供应商（`paths/external.py`）

- 在 hook-2（`Rewrite.external_override`）按*解析后*模型的 `external_model_mappings` 策略选中：`primary` 始终外部；强制规则（`external.forced_rules`）无视负载直接外部；`backup` 对新会话（最佳缓存前缀命中率低于 `external.continuation_prefix_hit`）在模型在途负载超过设计负载的 `external.overflow_ratio` 时外部（`load.designed_workload`：pd-mix 取 `weight`，PD 集群取 `min(Σ prefiller, Σ decoder)`，宕机服务器不计），对延续会话跟随其前缀持有者；`never` 永不外部。决策表是纯函数（`route_algorithm/external_policy.py`）。VIP 端口永不外部；强制会话压过 hook-1。hook-1 只为确定走外部的请求打标记，让准入跳过内部检查。
- 密钥选择：决策跟随的前缀持有者是密钥时用该密钥，否则从供应商处于活跃、未封锁、熔断可路由的密钥中按最少负载（并列随机）选 `external_routes` 行。
- 单次尝试（`RetryPolicy.NEVER`），无 PD。请求体的 `model` 改写为供应商名；密钥的 `api_key` 替换客户端凭证。密钥的 `workload` 与服务器一样经账本预留/释放；目标串记下密钥（`<base_url>#k<id>`）。
- 供应商限流在尝试内消化：429 指明 *RPM* 预算 → 等待 `external.rpm_retry_delay_seconds`（最多 `rpm_max_retries` 次，客户端断连 → 499）后用同一密钥重试；429 指明 *RPH* 预算 → 封锁该密钥（`blocked_until`），尝试改用另一把密钥——预留经账本移交，请求行以新密钥的目标串重新记录。其他 429 直接透出。限流从不计入熔断。
- 密钥亲和：外部请求成功后把其密钥记为该前缀的持有者（`on_external_response`，与服务器 id 并列的 `k<id>` 字段，保留 `external.prefix_cache_ttl_seconds`）；下一轮由 `prefix_holder` 读回。请求行的 `prefix_cache` / `last_match` 描述所选密钥自己的条目（hook-2 处 `record_key_entry`，密钥切换时重新记录；无亲和选出的密钥记 `(0, None)`）。内部服务器选择从不读这些字段。
- 供应商熔断：5xx 与传输错误计入，4xx 不计。`router_result = external:<provider>:<internal>` 在发送前持久化（准入分桶与统计依赖该前缀）；`external_route` 事件带上决策 `reason` 与记录的 `prefix_cache` / `last_match` 对。传输失败记录 `external provider unreachable: …`。
- `primary` 与强制请求不做容量检查（`max_tokens`、并发）：供应商执行自己的限制。`backup` 请求先过内部检查再决定是否溢出。

### 4.8 Auto 路由（`route_algorithm/auto.py`，经 `Rewrite`）

chat 请求的解析链依次为：多模态检测 → 强制会话（配置的会话总是拿到路由模型）→ 小请求路由 → auto 选择（健康目标 → 会话粘性模型 → 前缀缓存命中 → 由路由 LLM 得出复杂度，得不出分数或分数无唯一目标时回退为复杂度 1；当所有匹配模型都不可用时做可用性探测/回退）。路由 LLM 经 `RoutingProbe` 端口调用：`Dispatch.ask()` 以 `DispatchPolicy.ROUTING_PROBE` 重入管线（`skip_rewrite=True` 使递归不可能），遵循 `ip_id = 0` / `user_agent = "llm-choosing"` 约定，受 `llm_choosing_timeout_seconds` 约束。每个决策写为 `router_result = "<入口模型>:<决策>"`；准入按第一个 `:` 之前的前缀给 in-flight 请求分桶。

### 4.9 上下文溢出

响应 400 且响应体点名服务器的 `context_window` 即为溢出。Dispatch 在同模型的更大窗口服务器上重试（绝不换模型）；没有更大窗口时沿 `context_overflow_output_fallbacks` 降生成长度并重置尝试预算。PD prefill 溢出只做更大窗口重试（探针 `max_tokens = 1`，阶梯无用）。PD decode 返回点名窗口的 400 同样是溢出：prefill 探针无法发现「prompt 放得下但没有输出预算空间」的请求，这类请求只会在 decode 阶段暴露，并在更大窗口 prefiller 上重试。

### 4.10 客户端断连与时限

`ClientDisconnectMiddleware` 给每个请求挂一个 `ClientDisconnectTracker`（gunicorn socket，`MSG_PEEK`）。`DisconnectScope` 把它与 `CancellableUpstreamRequest` 配对：监视线程轮询 tracker，断连时关闭在途上游 socket。scope 随上下文创建，eager 请求由 attempt 拥有、流式请求由生成器拥有（`hand_off()`），恰好关闭一次。断连把行写为 `499 Client Closed Request` / `agent_disconnected`，永不计为上游失败。

---

## 5. API 设计——契约

所有契约类型位于 `forwarding/contracts.py`，均为冻结数据类。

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

### 5.1 准入 → 调度

```python
@dataclass(frozen=True)
class AdmittedRequest:
    django_request, path, identity, ip, ip_id, user_ip_id, parsed, model, user_agent,
    is_vip_channel, is_identity_vip, is_auto, employee_no, record, target_override=None
```

### 5.2 RequestContext（`contexts.py`）

从 Dispatch 到路径的唯一状态载体。它拥有请求体（`ctx.body`，`ctx.rewrite_body()` 同步 `parsed.body`、`parsed.data` 与选路上下文）、重试状态、断连 scope、每条腿的超时（`mixed_eager_timeout`、`prefill_timeout`、`decode_eager_timeout`、`external_eager_timeout`、`stream_timeout`）、时限（`effective_deadline()`、`deadline_reached()`）以及发送接缝（`send_for(target)`）。

### 5.3 Target

```python
Target.for_server(server)                 # 按角色得到 mixed 或 prefiller
Target.prefiller(server)                  # key "P: <server target>"
Target.decoder(decoder, prefiller_key, recompute)   # key "<prefiller key> -- D: <decoder target>[ -- KV_TRANS_FAIL]"
Target.external(key, policy, model_id, holder)  # key = external_routes 行（供应商密钥），holder = 选它时所依据的 PrefixHolder，workload=True, retry=NEVER, breaker=ProviderBreaker, router_result="external:…", key "<base_url>#k<id>"
```

能力位让通用代码无需 `if kind == …` 分支：`workload`、`retry`（`CONNECT_ONLY` / `NEVER`）、`breaker`、`success_policy`（prefiller 用 `DEFERRED_TO_ATTEMPT`）、`context_window`、`router_result`。`key` 是持久化到 `requests.target_pod_ip` 的精确字符串（见 §6.3）。

### 5.4 路径协议

```python
class Path(Protocol):
    policy: int                                   # 由 Attempt.settle 应用的 FailurePolicy 标志
    def send(self, attempt: Attempt, body: bytes) -> PathResult
    def open_stream(self, attempt: Attempt, body: bytes) -> PathResult | StreamHandoff
```

路径只报告事实。`open_stream` 有意设计为两段式：流式请求遇到上游 `≥ 400` 以 `PathResult` 返回，像 eager 拒绝一样处理（重试 / 透传）；`< 400` 的状态行变成 `StreamHandoff`，其迭代器拥有收尾。

### 5.5 决策表（`domain/outcomes.plan_eager`，由 `Attempt.settle` 应用）

| 事实 | 策略 | 结果 |
|---|---|---|
| `SUCCEEDED` | — | 写成功终态，透传响应；假成功（2xx chat 但上报输出 token 为 0）计为熔断失败 |
| `CONNECT_FAILED` | `RETRY_ON_CONNECT` 且目标可重试 | 释放，`RetryPlan(NEXT_SERVER)` |
| `READ_TIMEOUT` / `UPSTREAM_ABORTED` | — | 熔断失败，释放，不写终态（Dispatch 写 504 / 502） |
| `UPSTREAM_REJECTED` | `OVERFLOW_TO_DISPATCH` 且 400 点名窗口 | `RetryPlan(CONTEXT_OVERFLOW, window, allow_output_reduction)` |
| `UPSTREAM_REJECTED` | 其他 | ≥ 500 计熔断失败（`BREAKER_ON_4XX` 时 4xx 也计），以上游状态写终态，透传响应体 |
| `CLIENT_CLOSED` | — | 499 |

### 5.6 Exchange 与中继

```python
Exchange(django_request, path, headers, target, send, client)
    .eager(body, *, timeout, query=None) -> EagerResult          # outcome, status, reason, content, headers, exc
    .open_stream(body, *, timeout, query=None) -> OpenedStream | EagerResult
relay_sse(upstream, *, request_start, total_timeout, client_disconnected, scope_disconnected, callbacks, tap=None) -> Iterator[bytes]
```

### 5.7 账本（`ledger.py`）

```python
class ServerLedger(Protocol):                 # 服务器侧状态；由仓储实现
    reserve(target) · release(target) · reserve_decoder(decoder, prompt_tokens) · release_decoder(...)
    pick_decoder(group_id, attempted_ids) · record_success(node) · record_failure(node, *, exempt=False)
    RepositoryServerLedger(...)              # 基于 ServerRepository 与熔断器
    RequestServerLedger(inner, probe=...)    # ctx.server_ledger：请求自己的视图——路由探针的失败不计入熔断
class Breaker(Protocol):                      success() · failure(exempt=False)
    ServerBreaker(server) · ProviderBreaker(route)
class RequestLedger:                          # 对 requests 行的每一次写入
    create_processing(...) · set_route(...) · set_router_result(...) · set_vip(...) · set_estimate_tokens(...)
    record_attempt(...) · record_choosing_latency_once() · set_phase(...) · record_ttft(...) · record_prefill(...)
    record_decode_latency(...) · set_final_prefix_cache(...) · finish(...) · finish_success(...)
    finish_no_candidates(...) · finish_upstream_error(...) · finish_retry_failure(...) · finish_client_closed()
    finish_stream_success(...) · finish_stream_total_timeout(...) · finish_stream_client_disconnected(...)   # 终态写入的唯一入口
```

### 5.8 RoutingProbe

```python
class RoutingProbe(Protocol):
    def ask(self, ctx, routing_model, payload: dict, *, timeout: float | None = None) -> ProbeResponse
```

### 5.9 ProxyService——公开 facade（`forwarding/facade.py`）

```python
ProxyService().forward(django_request, path, parsed, ip_id, model, user_agent, ...)   # 建记录，然后 forward_admitted
ProxyService().forward_admitted(admitted, policy=None) -> HttpResponse               # 打开日志，构造上下文，运行 Dispatch
ProxyService().forward_internal(body, model) -> HttpResponse                          # 路由 LLM 入口（在进程内重入管线）
ProxyService().ask(ctx, routing_model, payload, timeout=None) -> ProbeResponse      # RoutingProbe 实现
```

它还拥有内核读取的配置属性（`timeouts`、`opencode_failure_delay`、`llm_choosing_timeout`；`max_attempts_per_request` 与 `context_overflow_output_fallbacks` 存放在 Dispatch 上、`tokenizer_enabled` 存放在 Rewrite 上，facade 以属性转发出它们），以及单节点路径使用的 `_perform_request` 发送接缝（它接收该腿显式的 `timeout`——上下文已将其夹到路由探针的 deadline）。候选池 / VIP 池选择、无候选处理与 VIP 缩容（`after_finish`）归 Dispatch；按模型选择后的 tokenizer 计数归 Rewrite。auto 路由器只注入两个依赖——`probe`（facade 的 `ask`）与 `holders_for_model`（Dispatch 的按请求候选 memo）——不持有任何 proxy 对象。

---

## 6. 数据设计

### 6.1 `requests` 行——每请求一行

| 列组 | 列 | 写入者 |
|---|---|---|
| 入口 | `user_ip_id, ip_id, vip, send_time, model_id, is_stream, user_agent, estimate_tokens, session, zone` | 准入（创建） |
| 路由决策 | `model_id`（解析后）、`router_result` | Rewrite / `Attempt.begin`（external） |
| 尝试进度 | `attempt_count, target_pod_ip, prefix_cache, last_match, model_choosing_latency, task_status` | `Attempt.begin`、路径 |
| 阶段 | `ttft, prefill_latency, decode_latency, input_token_cnt, final_prefix_cache`、`vllm_id`（PD：`P: <prefill id>`） | 路径（知道时写） |
| 终态 | `end_time, latency, status, fail_reason, output_token_cnt`、`vllm_id`（裸 id，或 `P: <prefill id> -- D: <decode id>`） | `Attempt.settle` / 流式回调 / Dispatch（耗尽） |

`task_status`：`processing` / `prefilling` / `decoding` → `success` / `failed` / `agent_disconnected` / `incomplete`（由 `cleanup_stale_processing` 设置）。在途超过 `stale_processing_minutes` 的行被排干并释放其 workload；不变量 `stale_processing_minutes·60 ≥ stream_total_timeout_seconds + 300` 在启动时校验。

### 6.2 `servers` 行

`workload`（在途尝试数，由账本在每次发送前后预留/释放）、`active_tokens`（decoder 侧：以 prefiller 的精确 `prompt_tokens` 预留）、熔断列（`circuit_state`、`consecutive_failures`、`cooldown_seconds`、`last_state_change_at`）、VIP 池列（`vip`、`vip_cooldown`）、`role`（`mixed` / `prefiller` / `prefix-prefiller` / `decoder`）、`group_id`（集群）、`context_window`、`weight`、每服务器凭证（`api_key`、`csb_token`）。`recalculate_workload`（命令 `correct_workload`）根据在途行对账这些计数。

一台 decode 服务器通常每个端口跑一个引擎实例，每个端口各是一行，所以 `active_tokens` 是按端口记账的。因此 decoder 选择是节点感知的：同一台物理服务器的行——`http(s)://$IP:$PORT/v1` 取同一 host，`http://*/engine/node-$N/$PORT/v1` 取同一 host 加 `/engine/node-$N` 段（`load.decoder_node_key`）——按 Σ`active_tokens` / Σ`weight`（`load.node_token_load`）排名，保留最轻的节点，再在其中取最轻的行。节点键由行即时推导，没有任何列存储它。

### 6.3 目标串协议（`requests.target_pod_ip`）

请求与服务器靠字符串关联，没有外键。全部由 `Target` 工厂生成、由 `utils/target.py` 解析回来：

| 格式 | 含义 |
|---|---|
| `<base_url>` | 该服务器上的一次单节点尝试 |
| `<base_url>#s<id>` | 同上，当多行活跃记录共享同一 `base_url` 时 |
| `P: <prefiller target>` | 处于 prefill 阶段的 PD 请求 |
| `P: <prefiller target> -- D: <decoder target>[ -- KV_TRANS_FAIL]` | 处于 decode 阶段的 PD 请求（后缀：KV 传输失败后重新派发） |
| `<base_url>#k<external_routes.id>` | 用该供应商密钥发送的外部请求 |

`requests.vllm_id`——上游响应的 `id`，用于在 vllm-ascend 侧追踪请求——沿用上面两种 PD 格式，只是把目标换成 id：单节点与 external 请求存裸 `<id>`，prefill 探针应答后存 `P: <prefill id>`，decoder 应答后存 `P: <prefill id> -- D: <decode id>`（`pd_vllm_id`）。

### 6.4 `router_result` 语法

内部路由为 `<入口模型>:<决策>`（`auto:complexity:5`、`m:auto:session-sticky`、`user-model:forced_session_routing`）；供应商为 `external:<provider>:<internal model>`。第一个 `:` 之前的前缀是*入口*模型，也是准入并发分桶的依据。

### 6.5 `external_routes` / `external_model_mappings`

`external_routes` 行是供应商的 API 密钥：供应商即共享同一 `base_url` / `model_mapping_policy` 的行，熔断列按整个组更新，所有密钥看到同一个熔断状态；每把密钥带有自己的 `workload`（在途请求数，最少负载的依据）、`blocked_until`（RPH 429 后封锁）以及仅作记录的 `employee_no`。`external_model_mappings` 是逐模型的策略——供应商（`policy_id`）、供应商侧模型名与 `mode`（`primary` / `backup` / `never`）。

---

## 7. 日志与可观测性

### 7.1 通道

| 通道 | 内容 | 位置 |
|---|---|---|
| 请求事件日志 | 每行一个 JSON 对象，`[YYYY-MM-DD HH:MM:SS.mmm]` 前缀（项目时区），按请求缓冲 0.25 秒、请求结束时 flush | `log_path/YYYY/MM/DD/HH/MM/<request_id>.log` |
| Python logging | ERROR 及以上的一行摘要（`proxy unhandled … request_id=…`）；`/api/*` 调用的 INFO 计时（`APITimingMiddleware`） | 主日志；请求作用域的日志器另外把 INFO 及以下写入请求文件 |
| 数据库 | `requests` 行（§6.1） | PostgreSQL |

### 7.2 请求身份

`observability/context.py` 持有一个 contextvar：`request_id`（把日志记录与事件路由到正确文件）。facade 在请求前后设置/清除它；`Dispatch.ask()` 在探针结束后恢复外层 id。路由探针的 deadline 随 `DispatchPolicy.deadline` 携带（`ctx.effective_deadline()`），其熔断豁免则是请求自己的 `ServerLedger` 视图（`RequestServerLedger`，`policy.kind is ROUTING_PROBE`）的属性。

### 7.3 Handler

`apps.ready()` 调用 `install_request_log_handlers()`，把请求文件 handler（按"上下文中有 request id"过滤）和 ERROR 控制台 handler 挂到发出请求作用域诊断的日志器上（`admission.gate`、`forwarding.paths.pd_disaggregation`、`route_algorithm.prefix_cache_preble`、`forwarding.facade`）。import 模块从不修改日志层级。`apps.ready()` 同时校验 `stale_processing_minutes` 不变量，违反时拒绝启动。

### 7.4 事件词表

| 阶段 | 事件 |
|---|---|
| 生命周期 | `request_received` · `route_start` · `server_chosen` · `no_server_available` · `no_candidates` · `multi_server_route` · `timeout_budget_exceeded` · `context_overflow_output_reduction` · `server_attempt` · `fake_success` · `failure_response` · `request_context` · `stream_request_exception` · `stream_read_timeout` · `upstream_error` · `chooser_response_hook_error` · `harness_retry_new_server` |
| 前缀缓存 | `prefix_cache_match` · `prefix_server_chosen` |
| PD | `pd_holders_list` · `pd_prefill_start` · `pd_prefill_success` · `pd_prefill_error` · `pd_prefill_cancelled` · `pd_decoder_pick` · `pd_decoder_chosen` · `pd_decode_response` · `pd_decode_error` · `pd_decode_success` · `pd_recompute` · `pd_recompute_limit_exceeded` · `pd_no_decoder` |
| 外部 | `external_route`（含决策 `reason` 与记录的 `prefix_cache` / `last_match` 对）· `external_rate_limited` · `external_key_switch` · `external_upstream_error` · `external_read_timeout` · `external_upstream_exception` · `prefix_holder_error` |
| 其他 | `tokenizer_count` · `user_request`（仅 verbose 模式，`LLM_ROUTER_VERBOSE_REQUEST_LOG=1`） |

`request_context` 与 `user_request` 经脱敏：丢弃 `Authorization` / `csb-token` 头，移除请求体的 `messages`，保留 tools 与其他选项。

---

## 8. 内核读取的配置

| 键（config.yaml） | 用途 |
|---|---|
| `proxy.{stream,normal}_{connect,read}_timeout_seconds`、`stream_total_timeout_seconds` | 每条腿的 socket 超时与绝对预算 |
| `proxy.llm_choosing_timeout_seconds` | 路由探针 deadline |
| `proxy.client_disconnect_check_interval_seconds` | 断连监视线程间隔 |
| `proxy.context_overflow_output_fallbacks` | 溢出时的输出阶梯 |
| `proxy.opencode_failure_delay_seconds` | 对失败的 opencode 客户端的背压延迟（504 后跳过） |
| `proxy.stale_processing_minutes` | 在途行排干阈值 |
| `proxy.default_max_tokens`、`auto_max_tokens`、`unknown_model_max_tokens` | 解析默认值与准入上限 |
| `load_balancer.max_attempts_per_request`、`chooser_class` | 重试预算与 chooser 实现 |
| `load_balancer.circuit_breaker.*` | 熔断阈值与冷却 |
| `prefix_cache.*` | 前缀缓存 chooser 阈值与 Redis |
| `pd.recompute_max`、`pd.prefill_connect_timeout_seconds` | PD recompute 预算与 prefill 连接超时 |
| `external.overflow_ratio`、`external.continuation_prefix_hit`、`external.forced_rules` | 外部策略：`backup` 溢出阈值、延续阈值、强制规则 |
| `external.rpm_*`、`external.rph_key_cooldown_seconds`、`external.prefix_cache_ttl_seconds` | 供应商 429 处理与密钥亲和条目寿命 |
| `vip.*`、`server.vip_port` | VIP 池行为 |
| `router.forced_routing_sessions`、`router.auto_concurrent_limit`、`router.availability_probe_enabled`、`router.system_prompt_path` | auto 路由策略 |
| `admission.*`、`opencode.*` | 准入策略 |

完整的参考（默认值与环境变量覆盖）见 [配置](configuration.md)。

---

## 9. 测试设计

测试在 SQLite 上运行（`USE_SQLITE_FOR_TESTS=1`），速度快（全量约 20 秒）。逐文件的说明见 [测试](tests.md)。

| 层 | 文件 | 固定的行为 |
|---|---|---|
| 架构 | `test_architecture.py` | §3.2 的每一条依赖规则；`views.proxy` 只做 admit + forward |
| 契约 | `test_contracts_frozen.py` | 契约数据类冻结；`PathResult` 只携带事实、不带重试决策 |
| 传输 / 领域 | `test_forwarding_shared.py` | 中继结局与回调顺序、`Exchange` 分类、`plan_eager`、URL/deadline 辅助、tap 中止 |
| 路径契约 | `test_path_contract_matrix.py`、`test_pd_retry_policy.py`、`test_pd_disconnect.py`、`test_pd_repository.py`、`test_fake_success.py`、`test_context_overflow.py`、`test_pd_context_overflow.py` | 同样的场景跑过每条路径：每条腿的重试策略、recompute 记账、decoder 释放、前缀上下文、4xx 响应体日志 |
| facade 接缝 | `test_proxy.py`、`test_proxy_unhandled_exception.py`、`test_timeout_504_policy.py`、`test_ttft_dispatch_latency.py`、`test_llm_choosing_timeout.py` | 经 `ProxyService.forward` 端到端，用 `_perform_request` / `_route_with_retry` fake：每请求一行终态、504 策略、TTFT 锚点、探针预算 |
| 路由 | `test_server_chooser.py`、`test_prefix_split.py`、`test_pd_chooser.py`、`test_session_sticky.py`、`test_forced_session_routing.py`、`test_auto_availability_fallback.py` | chooser 与 auto 路由决策 |
| 外部 | `test_external_routing.py`、`test_external_policy.py` | 策略解析（`primary`/`backup`/`never`）、纯决策表、设计负载/溢出算术、强制规则、密钥池、密钥亲和、供应商 429 处理、schema 约束、hook-1/hook-2、供应商熔断、VIP 门禁 |
| 数据 | `test_server_target.py`、`test_workload*.py`、`test_circuit_breaker*.py`、`test_requests_repository.py` | 目标串协议、workload/active_tokens 记账、熔断迁移 |
| 可观测性 | `test_request_logger.py`、`test_request_context_logging.py` | 文件布局、缓冲、脱敏、流式异常事件与 `fail_reason` |

新增一条转发路径：实现 `Path` 协议，在 `ProxyService` 的路径表注册，并加入路径契约矩阵（同样的场景、同样的 `PathResult` 形状与账本调用序列）。
