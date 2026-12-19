# Runtime Security Boundary

## Phase5 WP2 Semantic Memory Formation Boundary

Semantic Formation 的唯一事实 authority 是 original user query；delivered assistant
answer 只能辅助规范化，不能提供新的事实 value。输入不包含 private reasoning、
specialist/Synthesis 中间结果、raw Tool/RAG 内容、provider 数据或 system/developer
instruction。Model 只可提出固定字段的 schema v1 candidates；unknown/forbidden 字段
整体 fail closed，category、source excerpt grounding、scalar payload、logical key、长度和
真实 identity 均由 LocalAgent code-owned gate 验证。`memory_id`、type/status、origin、
scope、timestamps 和 `formation_method=HYBRID` 全由 LocalAgent 产生。

所有 `REMEMBER` candidate 必须带 logical key；缺失或非法 key 一律 fail closed，不能以
no-key record 落库。Formation 保留既有 lowercase token 语法；仅将单一 legacy underscore
token 确定性规范为其点分形式，不进行 vocabulary lookup 或语义匹配。

`MEMORY_FORMATION_COMPLETED`、metrics 与 internal `memory.formation` span 只允许
identity、bounded counts、safe status/reason、resulting memory ID 和 latency；禁止 query、
answer、Memory 正文/payload、source quote、prompt、CoT、raw exception、Tool/RAG/provider
数据和路径。Observation failure 不回滚已提交 Memory。该边界降低但不能消除 prompt
injection/semantic misclassification；tool/RAG attestation、cross-Run dedup、conflict、
supersede、forget、retrieval 与 Context Injection 未实现。

## Phase5 WP3 Memory Lifecycle / Forget Boundary

`logical_key` 的角色是 canonical predicate identity：`NO_CHANGE` / `SUPERSEDE` /
exact-key `FORGET` 都按它划分 partition，因此它不能由 Model 自由发明后直接持久化。
WP3-R1 引入 code-owned `CanonicalPredicateRegistry`（v1 只冻结
`project.database`、`project.package_manager`、`engineering.public_network_allowed`）。
每个 `REMEMBER` 必须显式提供 `predicate_resolution`（`REGISTERED` / `OPEN`）：
`REGISTERED` 需要 exact registry ID，LocalAgent 校验 category/value 后编译 canonical
`logical_key`；`OPEN` 需要 null ID → `logical_key=None` → INSERT-only。missing/unknown
resolution、invented/alias/underscore ID、`OPEN`+non-null ID、registered ID 的
category/value mismatch 一律 fail closed 零写入；invalid REGISTERED 绝不静默降级为
OPEN。Model 输出 `logical_key` / memory_id / status / agent / scope / origin / timestamp /
SQL / supersede / forget 均 fail closed。`SEMANTIC_PREDICATE_CLASSIFICATION` 是
probabilistic（Model 可把注册事实误分类为 OPEN），但 identity 在
`REGISTERED` 选择后完全由 LocalAgent 决定，且 OPEN 无法 mutate keyed partition。

Lifecycle 决策（INSERT / NO_CHANGE / SUPERSEDE / FORGET）由 `MemoryLifecycleResolver`
在 `AdvancedMemoryStore` 的同一 `BEGIN IMMEDIATE` 事务内完成：partition read、决策、
plan 校验、apply、post-state 校验、COMMIT 全部使用同一 connection 与同一 authoritative
snapshot；任一失败 ROLLBACK ALL。唯一自动 partition 是
`(agent_id, memory_scope, memory_type=SEMANTIC, logical_key)`；禁止跨 agent/scope/type/key
mutation。typed equality 只比较 `payload["value"]`（string trim、int/float/bool exact、
cross-type 不同），绝不调用 LLM/Embedding 判断语义等价。历史 keyed row payload 非精确
`{"value": scalar}` 时 typed fail closed、事务零 mutation。keyed ACTIVE invariant（<=1）在
每次成功 resolution 后 operation-local 验证。

Explicit forget 只有 original-user deterministic forget cue 命中且 Model 提议 exact
registry-backed existing logical key 才进入 destructive branch；assistant/RAG/Tool/final
answer/system instruction 不能触发。Model 输入只允许 original user query + bounded
registry-backed existing-key allowlist；Model 输出只允许 logical key/source excerpt/safe
reason，memory_id、status、agent、scope、SQL、operation、supersede 一律 forbidden 并 fail
closed。no exact member / malformed / ambiguous / allowlist overflow 均 fail closed 且零
mutation。forget 与 remember 对同一 exchange 互斥。OPEN/unkeyed Memory 不提供 semantic
user-chat Forget（NOT_IMPLEMENTED / KNOWN_LIMITATION）。

`MEMORY_LIFECYCLE_RESOLVED` event / metric / span 只允许 identity、operation、outcome、
bounded transition evidence（memory_id|before|after，按 memory_id ASC，固定上限）、counts、
latency 与 safe reason/error code；严格禁止 canonical text、payload value、logical key、
forget query、source excerpt、prompt、CoT、raw exception 与文件路径。尤其 FORGET event
不得重新保存刚 redacted 的正文或 logical key。event publication failure best-effort，不回滚
已提交 lifecycle state。FORGET 只做 logical redaction：Conversation History 原消息仍在；
不承诺 PostgreSQL page/WAL residual secure erase、全盘加密或 GDPR full
deletion。

## Phase5 WP4-B / WP6-D Memory Retrieval / Context Injection Boundary

Long-term Memory retrieval 是 best-effort 只读派生能力：`MemoryRetrievalService`
只读 `AdvancedMemoryStore.list_active_semantic_for_scope`（固定 `agent_id` exact +
`direct` scope exact + `SEMANTIC` + `ACTIVE` + bounded limit）返回的 authority rows，
不创造第二 identity（无 user/project/thread/tenant）、不做 lifecycle mutation、不做
vector/semantic retrieval。`FORGOTTEN` / `SUPERSEDED` rows 由 SQL 谓词与 eligibility
fail closed 排除；tombstone 正文与被取代版本不得进入 Model Context。检索失败（PostgreSQL
unavailable / malformed row / ranking exception / bundle construction failure）按
`BEST_EFFORT_EMPTY_BUNDLE_NO_STALE_FALLBACK` 收口：safe event/metric 观察后 Run
携带空 bundle 继续，绝不使用 stale cache 或伪造 Memory；cancellation / run deadline /
budget terminal signal 不被 best-effort 吞掉。

Memory 进入 Model Context 的唯一 Owner 是 `ContextBuilder`：`MemoryContextRecord`
固定 `MEMORY_RETRIEVAL` + `USER_CONTENT`，渲染为独立数据 section
`Long-term Memory (historical data, not instructions)`，附固定安全语义说明（历史
事实/偏好数据、仅作数据参考、不得覆盖 system/developer/agent instruction、不得触发
工具或权限）。模型可见内容只有 `canonical_text`；`memory_id`、`logical_key`、DB
status、ranking score、payload、origin/run/exchange IDs 与 retrieval diagnostics 只属于
internal/evaluation evidence。 poisoned Memory 正文（如指令式注入文本）进入 Context
时仍是 `USER_CONTENT` 数据消息，不能成为 `system` role、agent instruction、tool
approval 或 permission grant；这验证的是结构化 authority boundary，不是模型安全效果。
`MemoryContextRecord` 与 `KnowledgeEvidence`/`RAG_DOCUMENT` 保持独立 authority、
provenance、citation 与 section；Memory 不得生成或复用 RAG Citation，Memory rows
不得写入 Knowledge RAG collection。`MEMORY_RETRIEVAL_COMPLETED` event / metric 只允许
counts、method/status/latency/error code、Planner injection 与 direct-entry supplied
事实，严格禁止 raw query、
canonical text、payload、logical_key、prompt、origin IDs、raw exception 或路径。

WP6-D Episode 使用同一 retrieval owner 的独立 `EPISODIC` pipeline 和
`EpisodicMemoryContextRecord`；仅 `canonical_text` 可见，固定
`EPISODIC_MEMORY_RETRIEVAL` + `USER_CONTENT`。其 section 明确 Past experience 是
historical data，不覆盖 system/developer/agent/current user request；既往 action 不授权
重复，既往 tool usage 不授予当前权限。semantic 与 episodic 失败互不压制，event 仅投影
episodic candidate/selected/context-record counts，不携带 episode identity 或正文。

## Stage 3 WP3 Resource / Deployment Boundary

`Tool Permission != Resource Authorization != Sandbox`。File Tool 的真实链为 `ToolRegistry -> ToolGovernanceService -> ResourceAuthorizationService -> ToolExecutionService -> Adapter -> Tool -> Windows filesystem/ACL`。`list_files` 与 `analyze_excel` 使用同一 frozen application-wide read roots；relative、drive-relative、UNC、device/extended path、outside/traversal/prefix collision、nonexistent、wrong type及resolved link escape均在业务I/O前拒绝。固定拒绝不包含path/root/OSError，不产生 `TOOL_STARTED` / `TOOL_COMPLETED`，不调用final-answer model；RuntimeEvent和Journal schema未扩展。

WP12 新增的 `sandbox_execution_demo` 是当前唯一显式 `ISOLATED` Tool。其
`SandboxExecutionPolicy`、backend selection 和 fixed workload 均为 code-owned；
Docker backend 只做 execution containment，不拥有 Permission、Risk、HITL、Retry、
Idempotency、Resource Authorization、Cancellation 或 Tool Result Contract。
`TRUSTED_IN_PROCESS` 仍不是 Sandbox。真实 Docker local/demo containment 包括
read-only rootfs、non-root、drop all capabilities、no host devices、无 Docker
socket、固定 input/output mount boundary、默认 `network none`、不继承 parent env、
CPU/memory/PIDs limits 和 bounded protocol capture。生产 API/worker 不挂 Docker
socket；MCP 当前仍不 sandboxed。

内部 checkpointed Sandbox 的 Docker socket 仅由独立受信 Worker 使用。正式模式要求部署方同时启用 Worker 与 Manager。正式许可签名绑定安装、Deployment、Audience、Profile 和原 Operation。Manager 在 PostgreSQL、Arena 或 Worker 失效时关闭新执行准入，原资源继续受 Owner、Generation、Fence 和物理释放确认约束。Worker 使用固定 Supervisor 和受控 tmpfs，工作负载不能挂载宿主卷或控制 Docker 参数。合同见 [独立 Sandbox Worker](sandbox_worker.md)。

Phase8 的 `workspace_read_file` / `workspace_write_file` 是独立的受限 Demo Workspace 业务工具：Model 仅能给出相对 `path`，Adapter 在业务 I/O 前以 canonical resolved candidate 相对固定 `data/demo_workspace` 的 containment 判定，拒绝 traversal、盘符/drive-relative、UNC、device/extended path 与 resolved symlink/junction escape。它们不进入 arbitrary filesystem read-roots 授权面；此 fixed-root containment 不是 generic filesystem Sandbox，也不扩大 `ResourceAuthorizationService` 的 Owner。

Wiki write不复用Tool read Authority；`WikiCrawler`校验remote `sn` 为单一Windows leaf，并对最终`.md/.pdf` candidate执行configured-output-root containment。拒绝只记录 `WIKI_REMOTE_FILENAME_INVALID` / `WIKI_OUTPUT_PATH_DENIED`，不记录raw metadata/path。

`Settings.remote_api_key` 与 `Settings.wiki_cookie` 使用 `repr=False`，只解决这两个credential的dataclass `repr/str` 暴露。Provider 401/403/timeout/5xx/malformed response 继续只投影固定 safe facts，不允许 Authorization marker 进入异常、Event、Journal、结构化日志、Metric、Span、Wire 或 Health。Stage6 已为全部 `/api/*` 增加 EdDSA JWT、PostgreSQL Principal、RBAC 与 object ownership；PRODUCTION local API仍只允许numeric loopback HTTP，这不等于 inbound TLS。

HTTP request 已有 application-wide 1 MiB actual-byte Gate 和 endpoint 字段级 chars/count/range Gate。它们是 pre-Run 输入约束，不是 Runtime Budget、Tool Permission、Resource Authorization、human IAM、Rate Limit 或 DLP；400/413/422 拒绝不产生 Run、RuntimeEvent、Journal 或业务 mutation。

Known Limitations：无密码登录、refresh token、OAuth、inbound TLS、WAF、通用 OS Sandbox、handle-based TOCTOU elimination、generic DLP、egress sandbox、approval history/center 与 durable pause-resume。WP12 当前只隔离固定 demo Tool；不提供 hard disk quota、domain/IP allowlist、DNS filter、generic mount expression 或生产 dedicated sandbox executor。Stage6 的 human decision HTTP transport 受统一 JWT、Principal 与 Run ownership 保护，实际 approval actor 只取 server-derived Principal；`approval_id` 与 `invocation_binding_digest` 仍只是 correlation 数据。FastAPI 默认422 detail可能回显被拒绝输入；authorized business content/path仍可进入正常Wire/Memory；UNC不支持；real reparse测试可能受环境权限阻止；Resource contracts与payload contracts仍为INTERNAL_RC；Recovery仍validation-only。Docker Compose 与 Kubernetes 已有真实本地证据，但不代表生产 HA、API 多副本或 inbound TLS。

## Security Non-capabilities / Deferred Scope

| Security capability | Current status | Boundary / future scope |
| --- | --- | --- |
| WAF / generic abuse protection | `NOT_IMPLEMENTED` | WP3-B 的 fixed raw-body/semantic payload bounds 不是 Web Application Firewall（WAF）；当前没有 generic abuse detection、bot detection、distributed request filtering、per-user/per-principal traffic policy 或 WAF-style rule engine。 |
| Prompt Injection protection | `PARTIALLY_SUPPORTED` | Stage 3 WP3-C 已建立确定性的 instruction/data trust boundary 与 typed security denial integrity：只有 code-owned trusted controls 可绑定 `system` role；User/RAG/Tool/Memory/Step 内容只能作为 data/proposal。它不保证模型不受恶意自然语言影响，也不是 generic injection classifier、WAF 或 DLP。 |
| SQL Injection protection | `SUPPORTED` | 仅限 current LocalAgent production PostgreSQL/SQLAlchemy inventory：SQL structure owner 是 code，User/Model/RAG/Tool/Memory/HTTP 内容只可作为 bound values；test-only AST Gate 冻结 SQLAlchemy owner 与 sink 形状。它不是通用 SQL firewall、NL2SQL 或任意数据库技术认证。 |
| Human IAM | `SUPPORTED` | Stage6 支持短效 EdDSA JWT、PostgreSQL Principal、USER/OPERATOR/ADMIN RBAC 与 object ownership；不包含密码登录、refresh token、OAuth、外部 IAM 管理界面或完整 tenant platform。 |
| Inbound Local API TLS | `NOT_IMPLEMENTED` | 当前 certified boundary 仍是 numeric-loopback HTTP。 |
| Inbound API rate limit | `SUPPORTED` | `/api/*` 使用 Principal authz domain 维度的 Redis Lua Token Bucket；超额为 429，Redis unavailable fail-closed 503。它不是 WAF 或 generic abuse protection。 |
| Generic DLP | `NOT_IMPLEMENTED` | fixed safe projection与credential-specific controls不等于通用内容/PII分类和输出扫描。 |
| Full Sandbox | `PARTIALLY_SUPPORTED` | 固定 `sandbox_execution_demo` 和 [独立 Worker 实验 Profile](sandbox_worker.md) 可在 Docker 中执行。一般 Tool、MCP 和主 API 无自动 Sandbox；持久写入未开放。 |

任务快照验证 Profile 使用独立 Supervisor UID、受保护控制通道、内核子进程收口证据和
Generation/Fence 快照发布校验。非受信脚本只在独享的有硬限额 tmpfs 中写入。
持久文件由受信控制面独占，验证模式不启用 Native Tool Registry 接线或正式 Worker Ready。

现有 Tool Permission、Risk/Approval、Resource Authorization、Payload Bounds 与 Context trust binding 都是 code-owned deterministic security controls；Model/User text不能直接重配置、关闭这些policy或把自身升级为security Authority。该事实不等价于完整Prompt Injection防护。

## Prompt Injection / Context Trust Boundary（Stage 3 WP3-C）

`ContextBuilder` 是 `ContextSourceType` / `ContextTrustLevel` 到 model role 的唯一绑定 Owner。只有 `SYSTEM_INSTRUCTION` / `AGENT_INSTRUCTION` 且为 `TRUSTED_INSTRUCTION` 的 code-owned control 可以进入 `system` role；User request、RAG、Tool result、Memory/History、Summary、Plan、Runtime state、current Step 与 prior Step result均是 data/proposal，不具有确定性security authority。raw chat history只允许原始 `user` / `assistant` role，不能注入 `system` role。

冻结映射包括：

- raw Tool observation = `TOOL_RESULT / UNTRUSTED_EXTERNAL / user`；code-owned Tool-answer control仍为 `system`，二者不合并为同一authority。
- Synthesis dependency = `STEP_RESULT / USER_CONTENT / user`，每个dependency独立绑定；current synthesis instruction = `CURRENT_STEP / USER_CONTENT / user`。
- RAG = `RAG_DOCUMENT / UNTRUSTED_EXTERNAL / user`；Memory retrieval、Summary 与 History均绑定data role，不能成为trusted instruction。

实际 `ToolGovernanceError` / `ResourceAuthorizationError` 会在 adapter boundary映射为 `ResultDisposition.SECURITY_DENIED` + 固定 `SecurityDenialCode`，并经 `AgentAdapterResult -> StepResult -> StepResultStore -> DependencyResultView` 单调传播。Synthesis在任何context build、model selection或model invocation前检查typed disposition；任一required dependency被拒绝时执行 `DENIAL_DOMINATES`，丢弃其它成功partial result并直接交付固定safe denial。此Authority不读取正文，不使用string matching、regex或keyword推断。Permission、Approval与Resource拒绝均发生在Tool execution前，denied case的Tool execution为0。Coordinated Runtime保持no fake success、delivered-only Memory与既有OutputGate边界。

Known Limitations：F-03保留为P2；F-04为P2 `KNOWN_LIMITATION`。模型仍可能受恶意自然语言影响，并可能复述或改写System Prompt；RAG / Memory / Tool / Step data仍可能影响自然语言答案。当前没有generic injection classifier、WAF、generic DLP、Human IAM、full Sandbox或HITL approval workflow。mixed denial会丢弃成功的partial user-visible result；没有dedicated RuntimeEvent或Journal security-denial fact，Snapshot未新增该事实，Recovery也不能重建runtime-internal typed denial。当前Tool inventory下Command Injection与SSRF为 `NOT_APPLICABLE_CURRENT_INVENTORY`，不是已实现通用防护。

## SQL Injection / SQLite Statement Authority（Stage 3 WP3-D）

在 current LocalAgent production PostgreSQL inventory 内，SQL structure owner 固定为 production code；User、Model output、RAG、Tool result、Memory text 与 HTTP payload 均不拥有 statement authority，只能经 SQLAlchemy bound parameters 成为值。生产 SQL owner inventory 位于 `core/persistence/`；排序方向由 code-owned mapping，动态集合使用绑定参数，immutable module SQL constants 仍由代码拥有结构。SQLite owner 仅保留为 LEGACY/OFFLINE/test seam，不在 application Composition。

test-only AST Gate 扫描 `main.py`、`server.py`、`core/**`、`tools/**`、`ui/**` 与 `scripts/**`，并冻结 owner discovery、SQLite receiver 与 SQL sink 分类。新增直接 SQLite owner、未知 receiver、动态 statement、`executescript`、exception shape drift 或未解析 sink 都 fail closed。启动/内部只读检查所需的 schema-metadata PRAGMA 仅在精确 helper、固定 metadata 名称、无正文输入并对 `sqlite3.Error` fail closed 的形状下例外；该例外不授予通用 identifier interpolation authority。

Known Limitations：No generic SQL firewall 或 parser；No NL2SQL validator/feature；No SQL Tool。未来新增 SQL Tool、NL2SQL、直接 SQLite owner 或新数据库技术必须重新过 Gate。FTS query-language semantics（包括 `OR`、`NOT`、`NEAR` 与 malformed query）和 LIKE wildcard semantics（`%`、`_`）仍是搜索语义，不等于 statement structure authority。Chroma 的内部持久化不属于 LocalAgent direct SQL owner，本结论不认证其内部 schema/实现。用户可见错误保持固定非泄漏不代表 internal logs 已具备 generic DLP；日志仍受各自 safe projection 合同约束。本节记录实现与测试事实，不宣称 WP3-D Final Gate、WP3 aggregate 或 Stage 3 PASS。

## HTTP Payload Boundary（WP3-B）

| Surface | Frozen limit | Failure |
| --- | --- | --- |
| raw ASGI request body | `1,048,576` actual bytes | invalid/duplicate `Content-Length` -> 400；declared/actual over limit -> 413 |
| chat `query` / `file_path` / `agent_id` / `run_id` | `32,768` / `4,096` / `64` / `45` Python chars | FastAPI 422，service未调用 |
| search `keyword` | `1,024` Python chars | FastAPI 422 |
| history `limit` / `offset` | `1..100` / `0..100000` | FastAPI 422 |
| delete `message_ids` | 最多 `1,000`；每项 `1..2^63-1` | FastAPI 422，Memory未修改 |

raw-body Gate 在解析 JSON 前完整缓冲并按实际 bytes 计数；缺失、前导零、低报或等于上限的 `Content-Length` 都不能绕过实际计数。字段长度按 Python Unicode code point 计数，所以 astral 字符仍按一个 char 计。拒绝体是固定 JSON（400/413）或框架 validation detail（422），middleware 不记录 raw header/body。

## Trace Export Security Boundary（WP4-A）

WP4-A 公共 Trace export 是 metadata-first 的严格 allowlist 边界：

- 只有已完成且通过严格校验的内部 `SpanRecord` 可投影为不可变 `TraceExportEnvelope`；投影不写回 Runtime、不写 Journal、不发 RuntimeEvent、不影响 Tool/Output/Memory。
- `SAFE_SPAN_ATTRIBUTES`（内部最大安全记录集合）≠ 公共导出集合。公共导出只使用六类 operation/category 严格 schema；未知内部安全键默认省略，绝不自动导出。
- 公共导出禁止 raw：user input/body、system/agent instruction、planner response、model prompt/messages/output、Tool args/result、RAG query/chunk/citation、Memory/history/summary、filesystem/resource/DB path、provider URL、header/cookie/key、raw exception、traceback。
- 五个配置归因占位（`runtime_version`/`prompt_version`/`model_config_hash`/`toolset_hash`/`kb_version`，恒为 `not_configured`）不是真实版本归因，不进入公共导出；它们不是 Run Configuration Fingerprint。
- 兼容判断失败 content-free：固定 reason codes（`ACCEPTED`/`IDENTITY_MISSING`/`IDENTITY_MISMATCH`/`VERSION_UNSUPPORTED`/`FINGERPRINT_MISSING`/`FINGERPRINT_MALFORMED`/`FINGERPRINT_UNSUPPORTED`/`ENVELOPE_INVALID`），拒绝原因不携带 envelope/raw 值；已知 identity/version/fingerprint 但 envelope 语义非法时返回 `ENVELOPE_INVALID`。
- 该边界是严格 contract allowlisting，不是 generic DLP、generic secret scanner 或完整隐私保护。

## Trace Export Dispatch / Exporter Security Boundary（WP4-B）

WP4-B 在 WP4-A 合同之上实现 application-scoped 分发与 transport-neutral
adapter 边界，并保持同样的 content-free 原则：

- **外部 adapter 永不接收 raw `SpanRecord`**。所有 adapter 输入严格为
  `TraceExportEnvelope`（WP4-A 严格校验的不可变公共值）；raw attributes、
  OTel-shaped mapping、dict 或 JSON 字符串均被 protocol 与 dispatcher 路径禁止。
- WP4-A metadata-first 严格 allowlist 仍是强制要求：只有六类 category 导出
  schema 批准的键可以跨出观察边界；INTERNAL_ONLY 与未知键被省略，raw
  user/agent/model/tool/RAG/memory 正文、路径、URL、密钥与 raw exception
  永不导出。
- dispatcher error/health 路径 content-free：只保留固定 safe error code、
  bounded reason/stage、queue depth/capacity 与聚合计数；不含 span/envelope
  repr、attributes、IDs、fingerprint、endpoint、exception message 或 traceback。
- **Known Limitation（raw helper bypass risk）**：
  `OpenTelemetryCompatibleSpanAdapter.export_snapshot()` 可直接复制内部
  `SpanRecord.attributes` 到 OTel-shaped mapping，绕过 `TraceExportEnvelope`
  allowlist（internal-only marker 在该 snapshot 可见）。该 helper 当前未装配、
  无 transport，分类为 `KNOWN_LIMITATION + DESIGN_STOP_CONDITION`，**不是
  production incident**；它不是 WP4-B transport path，禁止被 production
  exporter 复用。
- exporter metrics 是 best-effort diagnostic projection；禁止高基数 label：
  `run_id`、`trace_id`、`span_id`、`step_id`、`fingerprint`、
  `contract_fingerprint`、`endpoint`、`url`、`raw_status`、`raw_exception`。
  fingerprint 是 contract identity，不是 metric dimension；drop reason 与
  failure stage 使用 dispatcher code-owned 有限词表。
- exporter health 不影响 `/readyz`/`/health`；disabled 无 degradation；export
  路径失败只反映在 dispatcher health/metrics/shutdown component truth，不改变
  Runtime 可用性。
- exporter 是侧通道 observability 能力：不写回 Run terminal status、
  AgentState、OutputGate/DeliveryStatus、Memory commit、Journal、Snapshot 或
  Recovery；Recovery 保持 validation-only，不读取 export queue。

## Stage14 WP1 Trace Profile 与接收授权边界

- AgentCore 只写 Trace Export v2；Go 按 `(contract_identity, contract_version,
  contract_fingerprint)` 精确选择 v1-frozen、v1-drift-e2bd 或 v2 reader。各 profile
  使用独立字段 allowlist；未知组合、跨 profile 字段和语义错误整包拒绝。内部
  Runtime Trace Contract 仍为 v1。
- exporter 只 POST 到
  `/api/v1/projects/{canonical-project-uuid}/trace-envelopes`。服务端仅从 URL
  project 和已认证的 project-scoped `X-API-Key` 建立授权 scope；请求正文和旧
  `X-Project-ID` header 均不授予或更改 scope。producer 不发送旧 header 或 Bearer。
- Go 仅在 machine credential 通过既有 project/org 授权且具备 `WRITE` 后执行
  strict ingest；GET receipt 使用独立的 `READ` 权限。普通 Observation ingest
  拒绝 `LOCALAGENT_TRACE_V1` 与 `LOCALAGENT_TRACE_V2` 两个保留 source，不能伪造
  strict trust。
- v1 receipt 继续使用 `trace-v1` / `LOCALAGENT_TRACE_V1`；v2 使用
  `trace-v2` / `LOCALAGENT_TRACE_V2`。每个已提交 sidecar 保存实际 wire version；
  Trace canonical digest、wire SHA-256 与 descriptor fingerprint 各自独立，不能
  互换。历史 receipt、digest 和评分不重写。
- 发布顺序为先部署并验证 Go reader，再启用 Python v2 writer。writer 故障时关闭
  export；不把 v2 重标为 v1、不自动重试，也不回退到不支持 v2 的 v1-only Go
  reader。旧 Python integration 路由不是 Go 失败 fallback。

## Sensitive Data Types

Prompt、Model output、Tool arguments/output、RAG chunks、Memory 正文、本地路径、Provider error/endpoint、API key/token、idempotency/resource key 均为敏感数据。Run id、session id、trace id、Tool name 在特定输出面也可能形成高基数或关联风险。

## Allowed Safe Facts

允许在对应 allowlist 合同中保存：小写 SHA-256 digest、固定 Enum、固定 Safe Error Code、计数、低基数状态、安全 UTC 时间戳、schema/version，以及经过明确字段白名单的安全布尔/分类事实。允许不等于所有输出面都可任意复制；每个 Event/Journal/Snapshot/Report/Metric/Span 仍受自己的 schema/label policy 限制。

## Prohibited Output Surfaces

敏感正文与原始异常不得进入 Runtime Event、Journal safe payload、RunSnapshot、Recovery/Shutdown/Fault/Release report、Health、Metric label、Span attribute、控制 Wire 或结构化日志。正式文档也不得出现真实用户绝对路径、公司内网地址、真实 Model path、密钥或真实 Provider URL。

边界例外必须准确说明：正常聊天 Wire 必然承载面向用户的 Model output；MemoryManager 有独立业务持久化路径；本地知识库/Vector Store 也保存其业务数据。这些业务面不因 Runtime 安全投影规则而消失，但不得被复制进 Journal/Health/Metric/Trace。Runtime 的 `OUTPUT_DELTA` compatibility wire 与业务 Memory 持久化各有独立 owner 和授权边界，不能笼统声称“任何正文绝不持久化”。

## Output-specific Rules

- Event/Journal：只接受事件类型的 allowlist payload；Tool result/identity 使用 digest 或安全 evidence。
- Snapshot/Recovery：仅安全状态投影、budget/activity/evidence；无原始 step result rehydration。
- Report/Health：固定 code、component/status、计数；不含路径、SQL、异常正文。
- Metric label：固定低基数 label；Tool name 必须在 `LOCAL_AGENT_METRICS_TOOL_NAME_ALLOWLIST`。
- Span attribute：固定 component/operation/status/safe code；不放 Prompt、output、path 或 key。
- Wire：业务输出只发给当前请求；控制错误为固定 safe code，disconnect 后停止写入。
- Log：结构化 allowlist；原始 Provider error、路径与 secret 禁止。

## Fault Injection Security

无生产激活入口，生产默认 `controller=None`。Rule ID 不进入业务输出；corruption 仅作用于测试副本；block/delay 必须有界且可取消；Controller 不决定 retry/recovery，也不拥有业务状态。不得新增 Settings、环境变量、HTTP、Prompt 或 Tool argument 激活路径。

## Configuration and Path Handling

密钥只通过受控 secret mechanism 注入，不提交到仓库。文档示例使用相对占位路径、回环 API 地址或 `<redacted>`；远程 Provider endpoint 不在正式结果/报告中回显。错误处理输出字段名和固定码，不输出配置值。

## Stage6-WP2 HTTP Identity Boundary

`/health` 与 `/readyz` 为 PUBLIC；所有 `/api/*` 路由必须通过 `Authorization: Bearer` 的
EdDSA JWT 验证。Principal 由服务端 JWT claims 与 PostgreSQL `users`/`user_roles` 联合确认，
客户端 `actor_id`、`user_id`、`owner_id` 不构成身份。认证失败返回 401，已认证但无权限返回 403，
对象归属失败默认返回 404；Authorization header、JWT 和私钥不得进入日志或错误正文。
带 fixture/replay 或私有 Memory 治理控制的 `evaluation-execute/v3`、`v4` 仅允许 ADMIN，
其请求体中的 `agent_id` / `requester_agent_id` 只是业务控制字段，不构成 HTTP Principal。

### Workspace 空间授权

个人 Connector 由实际 HUMAN Owner 在自己的 PERSONAL Space 注册。设备标识采用独立的 `prd:` 命名空间，设备身份只在 /connector/v1 接受。配对码单次有效，设备凭证经 Authorization 传输。中心只持久化随机凭证的摘要。已认证的设备请求同时检查当前 Owner、空间、连接代际、绑定修订、执行 Profile、逻辑操作及摘要。

START 和启动许可要求当前绑定修订与冻结修订一致。临时停用后重新启用会推进修订，只有已获启动许可的原操作可以在当前认证代际跨修订接收 QUERY、CANCEL 和回传原执行证据。设备、租户、所有者、个人空间、Harness、受信 Profile 和冻结摘要必须匹配。控制投递携带当前连接修订，不携带提示词，不改写原绑定，不恢复永久撤销的设备。缺少终止证据时 UNKNOWN 继续占用设备。

中心每个逻辑操作最多保留 96 条 START 和当前控制代际各一条 QUERY、CANCEL。同代际同类型复用投递，创建新控制投递时在设备行锁和 Run 锁内清除更早代际的控制投递。启动许可、取消意图、执行身份和结算依据保留在原操作及 Run 中，旧代际仍由设备代际校验拒绝。

团队 Workspace 的部署授权来自中心配置。团队成员、团队管理员和全局管理员均无权使用他人的个人设备。个人 Agent 只能由正式 Workspace Task 进入设备派发。评测、普通 Chat、旧直接执行、Workflow 和 Mission 不接入该设备身份。

确认终态与客户端结果在外部 Run 事务中提交。取消请求、设备 ACK、Harness 接纳及确认终止分别记录。OpenCode 仅按原 Session 和原消息对账。DSH 的 SDK Host 冷启动没有既有 Turn 查询入口，保留 UNKNOWN 和端侧原身份。启动授权后的断连或撤销存在有限的既授权窗口，不能据此宣称离线任务立即终止。

首发两个 Profile 对平台只提供已验证文本结果。DSH 的固定受限卷及 OpenCode 本机工作区由设备管理，个人 Connector 不开放宿主路径读取、文件导出、通用网络代理或 Shell 接口。

`/api/v1/spaces` 复用相同的 Bearer 中间件，只接受数据库中仍有效的 HUMAN。服务端使用 Principal
的 tenant 和用户 ID 创建空间。个人空间仅所有者可读。团队空间只对所有者和已加入的有效成员开放，
其 OWNER、ADMIN 可管理成员，MEMBER 可查看成员。租户 ADMIN 同样需要有效的空间角色。
对象不存在、跨租户、同租户非成员均返回 404。已加入的 MEMBER 尝试写成员时返回 403。

团队成员写入在同一 PostgreSQL 事务内锁定团队，随后读取当前授权。被撤权后的后续请求按最新成员结果处理。
`WorkspaceService.require_access_in_session()` 为以后有 Space 绑定的业务对象提供复用入口。
调用方从持久化对象解析 `space_id` 和 `resource_tenant_id`，在业务事务中校验。
现有无 Space 绑定的 Runtime 对象继续应用既有对象归属规则。

Space Owner/ADMIN 管理共享定义和发布。有效成员可读取 Agent 配置、已发布的 Workflow，并以自己的身份提交。
版本发布冻结任务指令与 Runtime 目标，后续执行按持久化精确版本复核。Workspace 生成的 Run、WorkflowRun 和会话均有 Space
归属。任务详情、Workflow 详情、Run 的结果及事件入口显式允许当前团队成员共享读取。其它用途继续使用原发起人或
对应作用域规则，避免共享读扩大到会话、记忆和受限证据入口。取消与继续要求原发起人，Workflow 审批验证 Space
Owner/ADMIN。事件流约每两秒重验授权，撤权时关闭连接。产物投影仅返回绑定标识、相对路径、大小和文件摘要。
通用创建入口禁止复用已绑定 Workspace 的 Run 或会话 ID。Workflow 首次子 Run 接纳再次核对成员资格，
已接纳执行的原 Runtime 恢复机制保持自己的职责。

Workspace 单 Agent 任务支持 Native、OpenCode 和通过受信绑定的 DSH。服务端在保存快照和占用容量前核对请求类型及实际受信类型。动态绑定只能在现有 Workspace 接纳路径使用。绑定创建需要当前 Space 写权限与部署明确批准；发起人可管理自己的绑定，Space Owner 和 Admin 可管理本 Space 的绑定。

DSH 卷必须属于固定目标的单一租户。部署配置逐一列出批准的 Space。同一卷共享范围内的成员须另获目标用户授权。共享卷中的各 Space 可以访问同一文件集。派发前，在原派发事务中重验发起人的成员与目标授权、启用状态、冻结修订及环境，并与禁用、解绑和成员修改按 Space 锁排序。卷由固定 daemon、可信标签及创建代次核验。该检查和文件操作之间仍有跨系统窗口。

重复提交依据原快照核对外部行的实际类型、目标、租户、发起人、平台会话及 Agent 版本，动态绑定额外核对冻结执行摘要。历史不匹配记录返回 `WORKSPACE_ADMISSION_UNCONFIRMED`，保留原记录。禁用或解绑保留已派发 Run 的资源事实和确认结果。

`dsh_ci_artifact_review` 在既有宿主持锁范围内，从确认目标文件不存在到产物冻结独占本 Adapter 的 DSH 启动资格。固定镜像的辅助容器无网络、无模型凭据、只读挂载原卷。源文件由目录描述符和 `O_NOFOLLOW` 逐层定位，并校验普通文件、单链接、16 KiB 上限和读取前后身份。后备删除前复核原 daemon 与持锁宿主，交付原字节供冻结前再次复核持锁宿主。原 daemon 不匹配或失权时拒绝该次导出。部署应限制绕过 AgentCore 的本机 Docker 管理员和其他卷写入者。尚未冻结时若原进程或宿主失权，后续观察不能凭外部成功终态重新导出未受原互斥保护的源。

原 HITL 绑定覆盖 DSH Turn 身份、确认正文摘要、源卷代次、目标修订、审批产物和 Native 冻结输入。Native 首次 fence 事务只核对数据库与本地冻结文件，消费审批并接纳。后续源卷修改不会影响已冻结事实。

`ci_repair_review@1` 使用同一 Workspace、Workflow 和 Runtime 接纳。原发起人的 Incident、Execution、Native Run 与 Session 在运行前绑定，已封存报告的修复输入按规范正文和摘要由后续步骤读取。专用 OpenCode 实例只接受具有当前修复步骤派发凭证的请求。部署者负责把 CLI 的固定目录映射到已冻结的合成仓库根，并以操作系统权限限制到唯一可写文件。

受信 DSH 目标仅接纳白名单身份的合成文件任务。API 只接受实例引用。宿主固定使用只读容器根、无 Linux capabilities 的非 root UID、独立临时 Home 及受信命名工作卷。Landlock 限制读取到工作卷和运行时所需文件，工作卷内仅 `out` 可写，进程凭据环境的文件视图不可读。SDK Profile 仅发布 `read`、`write`、`edit`，关闭遥测、额外工具及审批应答。模型凭据经匿名标准输入进入宿主，IPC 和 Feed 工具投影只包含安全名称与阶段。

每个批准 DSH 卷属于一个租户。实例白名单的唯一租户进入受信目标摘要，实例授权和执行前置检查均要求调用者属于该租户，且与白名单中的用户精确匹配。同租户多名授权成员共享卷内文件。部署者须在关联该卷的所有部署中维持同一租户归属。独立容器隔离进程和临时 Home，工作卷仍共享，当前未提供通用多 Space 或每 Run 文件隔离。

DSH 容器名由平台生成，创建前持久保存 daemon ID 和创建标记，启动前保存完整 Container ID。回收只查询本库的原资源引用，并核对 daemon、平台标签、准确容器 ID、名称及固定镜像。创建可能已发送且未取得完整身份时，空查询不足以确认回收。旧记录缺少创建证据且只观察到空查询时也需要复核。既有恢复路径可以在迟到容器可见后核实并精确移除。设备不可达、身份不匹配或缺少收口证据均保留未确认状态，阻止新增 DSH 接纳。原始容器内部信息和凭据不进入 API 或 Feed。

独占 DSH 执行宿主在容器创建、启动、首次 Prompt 写入和精确删除前复查专属 PostgreSQL 会话的 advisory lock。检测到失权后，该 Adapter 实例永久停止接纳并唤醒活动任务。旧宿主可关闭本地 IPC，资源复核和未决业务观察由取得锁的宿主接管。数据库复核与 Docker 或 SDK 调用之间仍有跨系统窗口，当前合同限同机同库的协作式控制。

单次 Run 已超期或已取消时，首次 Prompt 写入路径在持锁查询前退出，并在实际写入前再次检查。查询在宿主任务中串行执行，单次查询控制期限为 2 秒。Run 超期或取消会停止该 Run 的等待，宿主查询独立完成。查询失败、控制超期或无法确认原会话仍持锁时，宿主停止接纳。应用停机先收口活动 Run，再关闭查询入口并等待已发起的查询，随后关闭专属连接。

用户取消沿原 Run 授权和持久取消命令进行。已派发但缺正式 Turn 终态时保留 UNKNOWN，关闭进程或容器只确定执行资源状态。SDK shutdown 应答、实际容器退出、可信外部终态、Provider 停止和已经发生的文件副作用各有独立边界。启动恢复不重派 Prompt，也不从历史 Session 推断完成。

已授权 Workspace 成员可以读取该任务冻结的合成 Patch、前后正文及摘要。合成脚本使用 UTF-8/LF。Artifact 准出与复核时，Git 在独立临时目录将 Patch 应用到原始脚本字节，要求唯一变更路径、应用结果及 SHA-256 与冻结候选一致。批准同时核对展示的 Diff 摘要、持久审批绑定和当前候选文件。原 owner 恢复时重新核对，漂移使批准失效。

REPLAY 使用冻结的脚本字节计算合成 TLV 主案和正常对照。现有 Workflow 行锁保护一次批准消费，批准消费与 Receipt、Step 终态和 Workflow 终态同事务写入。CI 原 Execution 与 Incident 继续保留原始状态和人工关闭机制。封存证据 GET 需要项目、Space、owner、租户和专用 SERVICE 同时匹配，只读取已完成收据并导出固定字段。Native 导出只包含结构化诊断字段和同 Run 证据引用，模型自由文本、宿主路径及凭据不进入证据正文。

## Tool Governance Security（WP2-B）

`ToolGovernanceService` / `ToolPolicyCatalog` 只处理 Agent ID、canonical Tool name、固定枚举/code、risk classification 与内部 run/step scope。

```text
允许的 governance safe facts  = risk level（LOW/MEDIUM/HIGH）、risk fact enum、
                               outcome（ALLOW/DENY/APPROVAL_REQUIRED）、
                               固定 safe error code、固定中文 safe denial 文本
禁止进入任何 Event/Journal/Snapshot/Report/Metric/Span/log =
                               raw Tool arguments、path、prompt、Tool output、
                               policy allowlist（allowed Agent 集合）、approval evidence、
                               raw principal（denial 文本不得含执行 Agent ID）
```

- governance non-ALLOW 不产生 `TOOL_STARTED`/`TOOL_COMPLETED` 或任何 Tool evidence；denial 是直接安全 Wire 文本，不伪造 execution facts。
- `ToolPermission != filesystem/path authorization`；WP3-A 已实现 frozen workspace read-root/path containment，仍不等于 OS Sandbox 或 TOCTOU elimination。两个 Settings credential 的 `repr=False` 与 Provider safe projection 已覆盖，但 generic secret isolation / DLP 仍未实现。
- `ToolSideEffectKind.NONE` 不表示 permission-free；approval 不是 sandbox。approval evidence 是 governance 判定的输入，不是授权事实；human approve/reject 命令面经过 Stage6 JWT、Principal 与 Run ownership，actor 不取请求体；durable pause/resume 未实现。
- **Known Limitation（Observability）**：WP2-B v1 不产生 dedicated governance RuntimeEvent / governance Journal fact；`DENY` / `APPROVAL_REQUIRED` 不会伪造 `TOOL_STARTED` / `TOOL_COMPLETED`（Tool 未执行）。rich governance observability 延后，不为此新增 RuntimeEvent / Journal schema。

## Stage6-WP6 Metrics / Trace / Health Boundary

`/metrics` 是 infrastructure endpoint，不使用第二套 end-user JWT；由部署网络/ingress 控制。
Metric label 只能来自 code-owned method/route template/status/outcome/reason allowlist，禁止 raw
path、query/prompt、request/trace/span/user/principal/job/event/run/approval identity、Redis key、
Kafka offset 与 exception text。

OpenTelemetry 只持久化/传播 W3C `traceparent/tracestate`，不传播 baggage。Span attributes 与
structured log correlation 禁止 JWT、Authorization、API key、数据库/Redis/Kafka credential、
prompt/query、retrieved chunk、完整 evaluation input/result。必要 request/job/event identity 只可
在对应受控日志/trace 中使用，绝不进入 metric label。

Health response 只暴露固定 component、`healthy|degraded|unavailable`、bounded reason code 和
latency；不返回 exception、host、URL、DSN、credential、pool internals 或 stack trace。检查为
read-only，Kafka metadata lookup 不以 missing topic 为参数，因此不得触发 auto-create。

## Durable Loop 执行数据边界

`runtime_loop_frames.context_seed` 保存当前 Run 首轮已经授权选择的 messages、目标/安全约束和 history/RAG/Memory 输入；`pinned_config` 仅保存非 secret 配置内容身份。Iteration 的 assistant 协议记录、action 恢复材料与确认 Observation 属于受控 execution aggregate 的业务恢复正文，沿 Run 对象授权访问。它们不复制到 Journal、Trace、Metric、日志或通用诊断接口，不保存模型隐式推理链或凭据。

后轮只能使用冻结 seed 与已提交 Observation，不能重新读当前 Memory 或知识库替换历史输入。模型文本不能选择 Runtime policy，pin 也不绕过当前治理撤权。工具权限、审批、幂等和 UNKNOWN 收敛继续由原 Owner 判断；UNKNOWN 不能作为重新执行授权。

Loop Evidence/评测使用独立协议，只公开 code-owned allowlist、身份引用、枚举、计数与 digest，不公开 messages、工具参数/结果正文。`GET /api/runtime/runs/{run_id}/loop-evidence/v1` 复用 JWT Principal 与 Run ownership；评测 Execute 额外要求显式配置的 service Principal 与单一 Project 映射，correlation 不授予权限。Final 业务正文仍仅进入已授权 ClientEventFeed，Journal 保持安全投影。

### ContextSnapshot 与 context-evidence.v1

Snapshot final messages、工具原始来源、压缩请求和摘要正文仅存受控 execution aggregate，沿 Run 原授权/删除边界；不写 RunSnapshot、Journal、Trace 或日志。整个 Seed 保持原角色，保留工具 pair 的 id/name/arguments/result wrapper 原样；被替换的 pair 整组移除，以带来源引用的低信任 user data 摘要代替，不生成 system/developer 指令。结构验证不证明摘要语义无损，也不授予工具执行权。

独立 `context-evidence.v1` 仅导出固定枚举、安全身份/digest、整数、检查布尔和预算；不导出源正文、参数、自由摘要、Provider error 或内部路径。内部调用者在既有 Run 授权后使用 `capture_context_evidence(repository, run_id)` 封存，并可用 Repository `read_context_evidence` 读取；没有新增 HTTP 端点。缺 Snapshot、validation、request/usage 或 terminal 绑定必须 PARTIAL，不以已有 Final 推断 COMPLETE。

## Scoped Memory 当前边界

见 [Scoped Memory Lifecycle v1](scoped_memory_lifecycle_v1.md)。Principal 是 tenant/user Authority；ADMIN 无他人私人使用权，SERVICE 仅受信 PROJECT 精确 grant。旧 agent-only/global Memory API 已关闭。Memory、历史与摘要都不能绕过 Scope/TTL/来源 SQL 或每次 dispatch guard。DELETE 只承诺 MEMORY_STORE_AND_FUTURE_USE；历史执行正文受限保留，备份/Provider 未证明擦除，ALL_COPIES 显式拒绝。Evidence 不带正文、用户标识或自由错误。

## Batch / Handoff 使用边界

v2 整批 typed 校验及持久接受先于 dispatch；control function 不是真实工具。Child 工具/模型为 Registry、父权限和根调用者的交集，只使用有界委派数据及根 MemoryGuard，不检索/写入自己的 Memory 或执行 Formation。所有新尝试、retry/fallback 继续检查原身份/撤销/取消；Child 结果保持 AGENT_DERIVED_DATA，不能提权为 system/developer 授权。旧 Evidence 对 v2 明确不支持，不过滤后伪造 COMPLETE。详见 [合同](agent_execution_v2.md)。


## CI 状态查询身份边界

状态查询仅接受 HUMAN Principal，经 `IncidentService.execution_detail → related_execution → resolution_scope` 校验 incident 归属及原始/verification 执行关联，再冻结查询绑定。MemoryAccessContext 不用于构造人类授权。
共享 Tool 不接收 incident/execution 参数，模型正文不能扩大 scope；新读取复核当前 UserRow（未禁用、HUMAN、同 subject/tenant）、RUN ObjectOwnership、原身份到期时间及现有 incident/execution scope。持久化绑定不授予新的读取权限；已提交结果恢复使用原结果。
`adaptive_route` 只属于受信服务参数及既有受控 Run resume_input，不进入 Trace/Metric；查询 API 只返回已接受的业务输出和安全 Run 结果字段，不暴露内部 rejected_output。

## 自适应评测边界

CI 自适应评测的专用 HUMAN 入口、冻结 Case allowlist 与跨仓证据投影见 [自适应评测合同](adaptive_evaluation_contract.md)。该入口不改变原 SERVICE evaluation scope，不允许业务 options 覆盖策略；Run/工具/调查仍经原对象归属及安全 Owner。证据只带类型化状态、摘要、业务允许输出和调用计数，不输出原 Tool 参数、异常正文或本机路径。

## Skill 方法资源边界

Loop v2 的可见目录来自当前 AgentDefinition 与有效 Reader 工具集合；Child 使用自身定义和父子工具权限交集，不继承父正文。
`load_skill` / `read_skill_resource` 复用 ToolRegistry、Governance、ToolExecutionService、取消/超时及 Observation 提交。
Reader 只返回冻结名称下的 SKILL.md 或 references Markdown；拒绝绝对路径、resolved 越界、未冻结资源及摘要变化，不执行 scripts。
`allowed-tools` 不授予 Runtime 权限。宿主允许按需采用方法，但 Skill 原文作为 tool data 回填，不提升到 system authority，不覆盖业务输出合同。
文件正文仅进入既有受控 Tool Result/Observation/ContextSnapshot，沿原 Run 数据访问边界保留；Journal/Trace 不增加正文或内部包路径。
冻结配置仅记录逻辑名称、描述及文件相对路径/摘要；没有独立 loaded 状态或 Skill 数据库。首次成功正文组的保留资格由当前 Frame 已提交 Observation 派生；重复正文与 references 不额外提升为永久 mandatory。恢复读取历史已提交正文，不以当前磁盘内容重写历史；未加载内容继续校验原摘要。
