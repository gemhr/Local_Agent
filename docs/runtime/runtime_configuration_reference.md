# Runtime Configuration Reference

## Stage 3 WP3 Security Configuration

| env | consumer | type | profile default | valid values | required | scope | restart | classification | failure behavior | example |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `LOCAL_AGENT_TOOL_ALLOWED_READ_ROOTS` | ResourceAuthorizationService | semicolon-separated Windows paths -> `tuple[str,...]` | LOCAL=canonical project root；TEST=empty；PRODUCTION=无 | existing drive-qualified absolute local directories；拒绝relative/drive-relative/UNC/device/extended/file/nonexistent；canonical去重 | PRODUCTION | APPLICATION_SCOPE | yes | sensitive path/security policy | unmatched quote、NUL、empty middle segment、invalid/unavailable root或PRODUCTION missing/empty -> `SETTINGS_SECURITY_POLICY_ERROR`；LOCAL/TEST explicit empty=deny all | `<absolute-local-root-1>;<absolute-local-root-2>` |

PRODUCTION 的 `LOCAL_AGENT_API_HOST` 必须是 numeric loopback（IPv4 `127.0.0.0/8` 或 `::1`）；derived IPv6 URL使用brackets。`LOCAL_AGENT_API_BASE_URL` 必须为 `http`、numeric loopback、无userinfo/query/fragment，path仅empty或`/`。LOCAL/TEST不强制loopback，但仍不提供 inbound TLS；所有 profile 的 `/api/*` 都经过 Stage6 EdDSA JWT、PostgreSQL Principal 与 Redis limiter 边界。

## Configuration Source

唯一项目级来源是 `core.settings.Settings.load()`。仓库根目录提供 `.env.example` 作为配置名称/模板文档，**Application 不自动加载该文件**（不存在 dotenv loader）；operator 可将其内容复制为 PowerShell 环境变量模板。环境变量在 `server.py` import/进程启动时读取，运行中的请求不动态重载，因此下表均为 `restart_required=yes`。

Runtime mode 配置已经删除：生产只存在 `COORDINATED` 路径，不再提供旧 Runtime 切换或跨 Runtime fallback。

配置解析统一严格：显式 bool 只接受大小写无关的 `1/0/true/false`；显式 int/float 严格词法解析并要求有限值；显式 enum/profile/backend 未知或空值直接失败。数值字段在 Settings Semantic Validation 中按真实 consumer contract 校验 range（timeout/capacity/窗口/计数类 ≥1，cost 类 ≥0，GPU layers ≥-1（`-1`=全部层 offload、`0`=CPU、正整数=指定 offload 层数），port 1..65535）。非法显式值不再静默变 False、clamp 或回落到默认，全部 fail closed；只有缺失 env 才应用默认值。`SettingsValidationError` 是唯一 Settings 级异常类型（`ValueError` 子类），只保存安全码、env 名与 reason code。

配置 precedence（只由 `Settings.load()` 执行一次）：

```text
code safe default < environment profile default < model resource preset < explicit environment variable < derived value
```

Environment Profile 只管理少量字段的默认值；Model Profile 只管理 fast/balanced/deep 的资源字段；两套字段集合不重叠。显式 env 始终最高优先，但不能绕过 Production 安全不变量（如 Production remote 必须 HTTPS 且 TLS verification=True）。

下表的路径示例均为仓库相对占位值，远端地址和密钥故意不提供真实示例。

| name | owner | type | default | allowed_values | required | scope | restart_required | security_classification | failure_behavior | example_safe_value |
|---|---|---|---|---|---|---|---|---|---|---|
| `LOCAL_AGENT_ENVIRONMENT_PROFILE` | EnvironmentProfile | enum | `LOCAL` | `LOCAL`,`TEST`,`PRODUCTION` | no | APPLICATION_SCOPE | yes | public-safe enum | unknown/blank 显式值 fail closed | `LOCAL` |
| `LOCAL_AGENT_ENVIRONMENT_ID` | Settings metadata | string | profile-derived：LOCAL=`local`、TEST=`test`、PRODUCTION=无（必填） | 安全低基数 identifier `^[a-z0-9][a-z0-9._-]{0,63}$` | PRODUCTION | APPLICATION_SCOPE | yes | security identifier | 非法/缺失 identifier fail closed | `prod-region-1` |
| `LOCAL_AGENT_API_HOST` | Settings/server | string | `127.0.0.1` | valid bind host | no | APPLICATION_SCOPE | yes | internal config | bind/start failure | `127.0.0.1` |
| `LOCAL_AGENT_API_PORT` | Settings/server | int | `8000` | integer port 1..65535 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed；OS bind 失败 | `8000` |
| `LOCAL_AGENT_API_BASE_URL` | Settings/client config | string | derived host/port | valid client base URL | no | APPLICATION_SCOPE | yes | internal endpoint | client connection failure | `http://127.0.0.1:8000` |
| `LOCAL_AGENT_MODEL_PROFILE` | Settings presets | enum | `balanced` | `fast`,`balanced`,`deep` | no | APPLICATION_SCOPE | yes | public-safe enum | unknown/blank 显式值 fail closed | `balanced` |
| `LOCAL_AGENT_LLM_BACKEND` | lifespan model assembly | enum | `remote` | `local`,`remote`,`hybrid` | yes | APPLICATION_SCOPE | yes | internal config | invalid/empty backend fails load；SERVER role 缺 endpoint 时 startup fail | `local` |
| `LOCAL_AGENT_MODEL_PATH` | LocalLLMEngine | path | project-relative GGUF | readable GGUF path | local/hybrid | APPLICATION_SCOPE | yes | sensitive path | model load fails startup | `data/models/model.gguf` |
| `LOCAL_AGENT_MODEL_THREADS` | LocalLLMEngine | int | profile-derived | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed；engine load failure | `8` |
| `LOCAL_AGENT_MODEL_CONTEXT` | LocalLLMEngine/profile | int | profile-derived | positive practical window | no | APPLICATION_SCOPE | yes | internal config | selection/inference failure | `4096` |
| `LOCAL_AGENT_MODEL_GPU_LAYERS` | LocalLLMEngine | int | `0` | integer ≥-1（`-1`=全部层 offload、`0`=CPU、正数=指定 offload 层数） | no | APPLICATION_SCOPE | yes | internal config | 小于 `-1` 的显式值 fail closed；model load failure | `0` |
| `LOCAL_AGENT_MODEL_MAX_TOKENS` | 单次请求默认输出上限 | int | remote-only fast=`2048`、balanced=`4096`、deep=`8192`；未知远端使用缺省窗口时 deep 改用 `4096`；local/hybrid 保持 `640/1024/1536` | positive integer | no | APPLICATION_SCOPE | yes | internal config | incompatible context/output capacity | `4096` |
| `LOCAL_AGENT_LOCAL_MODEL_MAX_OUTPUT_TOKENS` | 本地模型物理输出上限 | int | 沿用请求默认输出上限 | positive integer | no | APPLICATION_SCOPE | yes | internal config | 请求上限超出时排除候选 | `4096` |
| `LOCAL_AGENT_REMOTE_MODEL_MAX_OUTPUT_TOKENS` | 远端模型物理输出上限 | int | 沿用请求默认输出上限 | positive integer | no | APPLICATION_SCOPE | yes | internal config | 请求上限超出时排除候选 | `8192` |
| `LOCAL_AGENT_REMOTE_MODEL_NAME` | RemoteLLMEngine | string | `deepseek-flash` | provider model identifier | remote/hybrid | APPLICATION_SCOPE | yes | sensitive provider config | provider request failure | `deepseek-flash` |
| `LOCAL_AGENT_REMOTE_PROVIDER_KIND` | RemoteLLMEngine | string | `deepseek` | implemented provider kinds | no | APPLICATION_SCOPE | yes | internal config | incompatible payload behavior；其他 OpenAI-compatible Provider 必须显式覆盖 | `deepseek` |
| `LOCAL_AGENT_REMOTE_API_BASE_URL` | RemoteLLMEngine | string | empty | valid configured endpoint | remote/hybrid（SERVER role） | APPLICATION_SCOPE | yes | secret/internal endpoint | SERVER role 缺 endpoint fail closed；PRODUCTION 必须 HTTPS | `<configured-outside-docs>` |
| `LOCAL_AGENT_REMOTE_API_KEY` | RemoteLLMEngine | string | empty | provider credential | provider-dependent | APPLICATION_SCOPE | yes | secret | authentication/provider failure | `<secret-store-reference>` |
| `LOCAL_AGENT_REMOTE_TIMEOUT_SECONDS` | HTTP transport | int seconds | `120` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值在 Settings 期 fail closed（不进入 requests） | `120` |
| `LOCAL_AGENT_REMOTE_VERIFY_TLS` | HTTP transport | strict bool | profile-derived：LOCAL=`0`、TEST=`1`、PRODUCTION=`1` | `1`,`0`,`true`,`false` | no | APPLICATION_SCOPE | yes | security critical | 非法显式值 fail closed；PRODUCTION 显式关闭为 security policy failure | `1` |
| `LOCAL_AGENT_REMOTE_TRUST_ENV` | HTTP transport | strict bool | profile-derived：LOCAL=`1`、TEST=`0`、PRODUCTION=`0` | `1`,`0`,`true`,`false` | no | APPLICATION_SCOPE | yes | security critical | 非法显式值 fail closed；决定 Server → Remote LLM `httpx.AsyncClient` 是否继承系统 proxy | `0` |
| `LOCAL_AGENT_CLIENT_TRUST_ENV` | HTTP transport | strict bool | `1`（所有 Profile 一致） | `1`,`0`,`true`,`false` | no | APPLICATION_SCOPE | yes | security critical | 非法显式值 fail closed；兼容历史配置，Web 不消费；与 `LOCAL_AGENT_REMOTE_TRUST_ENV` 完全独立 | `1` |
| `LOCAL_AGENT_REMOTE_ENABLE_THINKING` | HTTP payload | strict bool | `0` | `1`,`0`,`true`,`false` | no | APPLICATION_SCOPE | yes | internal config | 非法显式值 fail closed | `0` |
| `LOCAL_AGENT_REMOTE_CONTEXT_WINDOW` | model profile | int | 官方 DeepSeek Flash/Pro 为 `1000000`，兼容代理和其他模型为保守的 `8192` | positive practical window；按部署的模型能力配置 | no | APPLICATION_SCOPE | yes | internal config | routing/capacity mismatch | `1000000` |
| `LOCAL_AGENT_LOCAL_FIXED_CALL_COST_UNITS` | ModelCostProfile | int | `1` | integer ≥0 | no | APPLICATION_SCOPE | yes | public-safe count | 越界显式值 fail closed | `1` |
| `LOCAL_AGENT_LOCAL_INPUT_COST_UNITS_PER_1K_TOKENS` | ModelCostProfile | int | `1` | integer ≥0 | no | APPLICATION_SCOPE | yes | public-safe count | 越界显式值 fail closed | `1` |
| `LOCAL_AGENT_LOCAL_OUTPUT_COST_UNITS_PER_1K_TOKENS` | ModelCostProfile | int | `1` | integer ≥0 | no | APPLICATION_SCOPE | yes | public-safe count | 越界显式值 fail closed | `1` |
| `LOCAL_AGENT_LOCAL_ESTIMATED_LATENCY_MS` | ModelCostProfile | int | `1000` | integer ≥1 | no | APPLICATION_SCOPE | yes | public-safe count | 越界显式值 fail closed | `1000` |
| `LOCAL_AGENT_REMOTE_FIXED_CALL_COST_UNITS` | ModelCostProfile | int | `10` | integer ≥0 | no | APPLICATION_SCOPE | yes | public-safe count | 越界显式值 fail closed | `10` |
| `LOCAL_AGENT_REMOTE_INPUT_COST_UNITS_PER_1K_TOKENS` | ModelCostProfile | int | `2` | integer ≥0 | no | APPLICATION_SCOPE | yes | public-safe count | 越界显式值 fail closed | `2` |
| `LOCAL_AGENT_REMOTE_OUTPUT_COST_UNITS_PER_1K_TOKENS` | ModelCostProfile | int | `4` | integer ≥0 | no | APPLICATION_SCOPE | yes | public-safe count | 越界显式值 fail closed | `4` |
| `LOCAL_AGENT_REMOTE_ESTIMATED_LATENCY_MS` | ModelCostProfile | int | `3000` | integer ≥1 | no | APPLICATION_SCOPE | yes | public-safe count | 越界显式值 fail closed | `3000` |
| `LOCAL_AGENT_MODEL_BREAKER_FAILURE_THRESHOLD` | circuit registry | int | `3` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `3` |
| `LOCAL_AGENT_MODEL_BREAKER_RECOVERY_TIMEOUT_SECONDS` | circuit registry | int | `30` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `30` |
| `LOCAL_AGENT_MODEL_BREAKER_HALF_OPEN_MAX_CALLS` | circuit registry | int | `1` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `1` |
| `LOCAL_AGENT_MODEL_BREAKER_COUNT_RATE_LIMITED` | circuit registry | strict bool | `1` | `1`,`0`,`true`,`false` | no | APPLICATION_SCOPE | yes | internal config | 非法显式值 fail closed | `1` |
| `LOCAL_AGENT_CHROMA_DIR` | VectorDBManager | path | project chroma dir | readable/writable directory | no | APPLICATION_SCOPE | yes | sensitive path/data | KB degrades with safe code；PRODUCTION 默认 required | `data/vector_store` |
| `LOCAL_AGENT_EMBEDDING_MODEL_PATH` | VectorDBManager | path | `data/models/Qwen3-Embedding-0.6B` | readable local model directory；相对路径按 project root 解析 | no | APPLICATION_SCOPE | yes | sensitive path | 缺失时离线 fail fast；KB 按 required policy 失败或降级 | `data/models/embedding` |
| `LOCAL_AGENT_EMBEDDING_QUERY_PROMPT_NAME` | embedding adapter | string | empty | backend-supported name | no | APPLICATION_SCOPE | yes | internal config | adapter behavior/failure | `query` |
| `LOCAL_AGENT_EMBEDDING_BATCH_SIZE` | embedding adapter | int | `8` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `8` |
| `LOCAL_AGENT_SNAPSHOT_ENABLED` | PostgresSnapshotStore assembly | strict bool | `false` | `1`,`0`,`true`,`false` | no | APPLICATION_SCOPE | yes | public-safe flag | typo fails Settings load | `false` |
| `LOCAL_AGENT_DATABASE_URL` | PostgreSQL persistence（canonical） | DSN (`postgresql+asyncpg`) | 无（SERVER 必填） | 仅接受 `postgresql+asyncpg://` | SERVER/SCRIPT | APPLICATION_SCOPE | yes | **secret**：绝不进入 repr/log/trace/错误正文 | 空值或非 asyncpg driver 在 Settings 阶段 fail closed；不可达 / schema 未就绪阻止 startup READY | `<secret-store-reference>` |
| `LOCAL_AGENT_RECOVERY_SCAN_CADENCE_SECONDS` | RecoveryCoordinator | float seconds | `5.0` | finite > 0 | no | APPLICATION_SCOPE | yes | internal config | 非正数 fail closed | `5.0` |
| `LOCAL_AGENT_RECOVERY_SCAN_BATCH_SIZE` | RecoveryCoordinator | int | `20` | 1..1000 | no | APPLICATION_SCOPE | yes | internal config | 越界 fail closed | `20` |
| `LOCAL_AGENT_RECOVERY_MAX_ATTEMPTS` | RecoveryCoordinator | int | `5` | 1..100 | no | APPLICATION_SCOPE | yes | internal config | 达上限后 durable manual-required，不再 blind loop | `5` |
| `LOCAL_AGENT_RECOVERY_INITIAL_BACKOFF_SECONDS` | RecoveryCoordinator | int seconds | `5` | integer >= 1 | no | APPLICATION_SCOPE | yes | internal config | 非法值 fail closed | `5` |
| `LOCAL_AGENT_RECOVERY_MAX_BACKOFF_SECONDS` | RecoveryCoordinator | int seconds | `60` | integer >= 5 且 >= initial | no | APPLICATION_SCOPE | yes | internal config | 小于 initial 时 fail closed | `60` |
| `LOCAL_AGENT_RECOVERY_SHUTDOWN_GRACE_SECONDS` | RecoveryCoordinator | float seconds | `5.0` | finite >= 0 | no | APPLICATION_SCOPE | yes | internal config | 非法值 fail closed；超时后取消本机 recovery task | `5.0` |
| `LOCAL_AGENT_DB_POOL_SIZE` | Database（pool） | int | `5` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `5` |
| `LOCAL_AGENT_DB_MAX_OVERFLOW` | Database（pool） | int | `5` | integer ≥0 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `5` |
| `LOCAL_AGENT_DB_POOL_TIMEOUT_SECONDS` | Database（pool acquire） | finite float | `5.0` | >0 | no | APPLICATION_SCOPE | yes | internal config | pool 耗尽映射为 typed `DATABASE_POOL_EXHAUSTED`（HTTP 503），不无限等待 | `5.0` |
| `LOCAL_AGENT_DB_POOL_RECYCLE_SECONDS` | Database（pool） | int | `1800` | integer ≥0 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `1800` |
| `LOCAL_AGENT_DB_CONNECT_TIMEOUT_SECONDS` | Database（connect） | finite float | `5.0` | >0 | no | APPLICATION_SCOPE | yes | internal config | 不可达映射为 typed `DATABASE_UNAVAILABLE` | `5.0` |
| `LOCAL_AGENT_DB_STATEMENT_TIMEOUT_MS` | Database（per-connection） | int | `15000` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 超时映射为 typed `DATABASE_STATEMENT_TIMEOUT` 并回滚事务 | `15000` |
| `LOCAL_AGENT_DB_LOCK_TIMEOUT_MS` | Database（per-connection） | int | `5000` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 超时映射为 typed `DATABASE_LOCK_TIMEOUT` | `5000` |
| `LOCAL_AGENT_DB_IDLE_IN_TRANSACTION_TIMEOUT_MS` | Database（per-connection） | int | `10000` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 空闲事务被终止并映射为 typed timeout | `10000` |
| `LOCAL_AGENT_OBSERVABILITY_QUEUE_CAPACITY` | dispatcher | int | `256` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed；overflow drops/rejects diagnostically | `256` |
| `LOCAL_AGENT_OBSERVABILITY_ENABLED` | ObservabilityService | strict bool | `1` | `1`,`0`,`true`,`false` | no | PROCESS_SCOPE | yes | public-safe flag | false 时 Metrics/Tracing 都不观察，业务语义不变 | `1` |
| `LOCAL_AGENT_METRICS_ENABLED` | ObservabilityService | strict bool | `1` | `1`,`0`,`true`,`false` | no | PROCESS_SCOPE | yes | public-safe flag | false 或总开关关闭时 metrics endpoint 返回 404 | `1` |
| `LOCAL_AGENT_METRICS_PATH` | FastAPI route | static absolute path | `/metrics` | 以 `/` 开头；不允许 root、query、fragment、path parameter、`/api/*` 或 health/docs route 冲突 | no | APPLICATION_SCOPE | yes | infrastructure endpoint path | 非法值 fail closed；不经过 `/api/*` JWT/limiter | `/metrics` |
| `LOCAL_AGENT_TRACING_ENABLED` | ObservabilityService | strict bool | `0` | `1`,`0`,`true`,`false` | no | PROCESS_SCOPE | yes | public-safe flag | false 时不创建 SDK provider；true 且无 exporter 时仍生成进程内 span，但不外发 | `0` |
| `LOCAL_AGENT_OTEL_SERVICE_NAME` | OTel Resource | string | `localagent-api` | non-empty，≤128 chars | no | PROCESS_SCOPE | yes | low-cardinality resource | 非法值 fail closed；独立进程后续使用各自 service name | `localagent-api` |
| `LOCAL_AGENT_OTEL_EXPORTER_OTLP_ENDPOINT` | OTLP/HTTP exporter | URL string | empty | operator-provided OTLP base 或 `/v1/traces` endpoint | no | PROCESS_SCOPE | yes | sensitive operator config（`repr=False`） | empty=不构造 exporter；导出失败不改变业务结果 | `http://otel-collector:4318` |
| `LOCAL_AGENT_OTEL_TRACE_SAMPLE_RATIO` | OTel sampler | finite float | `0.1` | 0..1 | no | PROCESS_SCOPE | yes | public-safe ratio | invalid value fails load；使用 ParentBased + TraceIdRatioBased | `0.1` |
| `LOCAL_AGENT_HEALTH_CHECK_TIMEOUT_SECONDS` | ComponentReadinessService | finite float | `1.0` | >0 | no | PROCESS_SCOPE | yes | internal config | PG/Redis/Kafka 单项 check 的 bounded timeout；invalid value fails load | `1.0` |
| `RUNTIME_DISCONNECT_GRACE_SECONDS` | HTTP disconnect cleanup | finite float | `0.75` | ≥0 | no | APPLICATION_SCOPE | yes | internal config | invalid value fails load | `0.75` |
| `RUNTIME_SHUTDOWN_GRACE_SECONDS` | GracefulShutdownCoordinator | finite float | `5.0` | ≥0 | no | APPLICATION_SCOPE | yes | internal config | invalid value fails load | `5.0` |
| `RUNTIME_COMPONENT_CLOSE_TIMEOUT_SECONDS` | shutdown/component close | finite float | `5.0` | ≥0 | no | APPLICATION_SCOPE | yes | internal config | invalid value fails load | `5.0` |
| `LOCAL_AGENT_METRICS_TOOL_NAME_ALLOWLIST` | MetricLabelPolicy | CSV string | empty | approved low-cardinality tool names | no | APPLICATION_SCOPE | yes | security allowlist | names outside allowlist not labeled | `calculator` |
| `LOCAL_AGENT_HISTORY_WINDOW_SIZE` | MemoryManager/router | int | profile-derived | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `12` |
| `LOCAL_AGENT_SUMMARY_TRIGGER_MESSAGES` | MemoryManager/router | int | profile-derived | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `20` |
| `LOCAL_AGENT_SUMMARY_KEEP_RECENT` | MemoryManager/router | int | profile-derived | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `12` |
| `LOCAL_AGENT_SUMMARY_MAX_CHARS` | MemoryManager/router | int | profile-derived | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `1600` |
| `LOCAL_AGENT_RAG_TOP_K` | retrieval | int | profile-derived | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `3` |
| `LOCAL_AGENT_TOOL_DISCOVERY_TOP_K` | ToolDiscovery | int | `10` | integer `1..100` | no | APPLICATION_SCOPE | yes | internal config | 候选数上限；非法或越界显式值 fail closed | `10` |
| `LOCAL_AGENT_RAG_MIN_SCORE` | retrieval | float | `0.55` | 0..1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `0.55` |
| `LOCAL_AGENT_RAG_DOC_MAX_CHARS` | retrieval | int | profile-derived | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `1000` |
| `LOCAL_AGENT_RAG_CONTEXT_MAX_CHARS` | retrieval | int | profile-derived | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `2400` |
| `LOCAL_AGENT_ORCHESTRATION_ENABLED` | AgentRouter | strict bool | `1` | `1`,`0`,`true`,`false` | no | APPLICATION_SCOPE | yes | public-safe flag | 非法显式值 fail closed | `1` |
| `LOCAL_AGENT_ORCHESTRATION_MAX_AGENTS` | AgentRouter | int | `3` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `3` |
| `LOCAL_AGENT_SYNC_ENABLED` | sync feature | strict bool | `0` | `1`,`0`,`true`,`false` | no | APPLICATION_SCOPE | yes | internal config | 非法显式值 fail closed | `0` |
| `LOCAL_AGENT_WIKI_COOKIE` | sync client | string | empty | credential | feature-dependent | APPLICATION_SCOPE | yes | secret | authentication/sync failure | `<secret-store-reference>` |
| `LOCAL_AGENT_LOCAL_KB_DIR` | KB scripts/router | path | project KB dir | readable directory | no | APPLICATION_SCOPE | yes | sensitive path/data | ingestion/retrieval failure | `data/knowledge_base` |
| `LOCAL_AGENT_KB_COLLECTION` | VectorDBManager | string | `huawei_wiki_collection` | safe collection name | no | APPLICATION_SCOPE | yes | internal identifier | backend behavior/failure | `knowledge_collection` |
| `LOCAL_AGENT_KB_CHUNK_SIZE` | production KB build | int | `1400` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | production 构建 chunk policy 唯一 authority；production CLI 禁止覆盖；越界显式值 fail closed | `1400` |
| `LOCAL_AGENT_KB_CHUNK_OVERLAP` | production KB build | int | `180` | integer ≥0 且 < chunk size | no | APPLICATION_SCOPE | yes | internal config | `>= chunk_size` 显式值 fail closed（`overlap_not_below_size`） | `180` |
| `LOCAL_AGENT_RETRIEVAL_STRATEGY` | lifespan composition | enum | `BASELINE` | `BASELINE`,`HYBRID_RRF` | no | APPLICATION_SCOPE | yes | public-safe enum | 默认 `BASELINE`；`HYBRID_RRF` 已生产可达但非默认，要求完整 v2 generation 与已验证 BM25 artifact。依赖不可用且 KB optional 时可 READY-degraded，但该策略的请求仍以 `HYBRID_STRATEGY_UNAVAILABLE` fail closed，绝不回退 baseline。Hybrid `rag_top_k > 8` 配置 fail closed | `BASELINE` |
| `LOCAL_AGENT_KB_REQUIRED` | startup policy | strict bool | profile-derived：LOCAL=`0`、TEST=`0`、PRODUCTION=`1` | `1`,`0`,`true`,`false` | no | APPLICATION_SCOPE | yes | public-safe flag | PRODUCTION 默认 KB 失败阻止 startup；显式 `false` 才允许 degraded | `1` |
| `LOCAL_AGENT_BLOCKING_MAX_WORKERS` | BoundedBlockingExecutor | int | `4` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed；三个 lifespan executor 统一使用 | `4` |
| `LOCAL_AGENT_MAX_ACTIVE_RUNS` | RunExecutionSupervisor | int | `12` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | in-flight Run admission capacity；与 blocking executor capacity 独立；越界显式值 fail closed | `12` |
| `LOCAL_AGENT_BLOCKING_MAX_PENDING_TASKS` | BoundedBlockingExecutor | int | `8` | integer ≥0 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `8` |
| `LOCAL_AGENT_EVENT_CHANNEL_CAPACITY` | RuntimeEventChannel（经 Factory） | int | `32` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `32` |
| `LOCAL_AGENT_PLANNING_TIMEOUT_SECONDS` | RunCoordinator planning | finite float | `15.0` | finite >0 | no | APPLICATION_SCOPE | yes | internal config | 非正数/NaN/Inf 显式值 fail closed | `15.0` |
| `LOCAL_AGENT_STEP_RESULT_PER_RESULT_CHARS` | StepResultStore | int | `20000` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `20000` |
| `LOCAL_AGENT_STEP_RESULT_RUN_TOTAL_CHARS` | StepResultStore | int | `60000` | integer ≥1 且 ≥ per-result | no | APPLICATION_SCOPE | yes | internal config | 越界或小于 per-result 显式值 fail closed | `60000` |
| `LOCAL_AGENT_STEP_RESULT_MAX_ENTRIES` | StepResultStore | int | `16` | integer ≥1 | no | APPLICATION_SCOPE | yes | internal config | 越界显式值 fail closed | `16` |
| `LOCAL_AGENT_AGENTEVALOPS_TRACE_EXPORT_ENABLED` | AgentEvalOpsTraceExporter | strict bool | `0` | `1`,`0`,`true`,`false` | no | APPLICATION_SCOPE | yes | public-safe flag | enabled 时缺 base_url/api_key/project_id、无效 timeout、deadline 不满足 close invariant 均 startup-fatal | `0` |
| `LOCAL_AGENT_AGENTEVALOPS_BASE_URL` | AgentEvalOpsTraceExporter | http(s) origin URL | empty | http/https origin（无 path/query/fragment/userinfo） | when enabled | APPLICATION_SCOPE | yes | internal endpoint | enabled 时缺失/非法 startup-fatal；PRODUCTION 强制 https | `http://127.0.0.1:8001` |
| `LOCAL_AGENT_AGENTEVALOPS_API_KEY` | AgentEvalOpsTraceExporter | string | empty | credential | when enabled | APPLICATION_SCOPE | yes | secret（`repr=False`） | enabled 时缺失 startup-fatal；不进日志/异常/health | `<secret-store-reference>` |
| `LOCAL_AGENT_AGENTEVALOPS_PROJECT_ID` | AgentEvalOpsTraceExporter | canonical UUID | empty | lowercase hyphenated UUID | when enabled | APPLICATION_SCOPE | yes | internal identifier | enabled 时缺失或非 canonical UUID startup-fatal；作为 `/api/v1/projects/{project_id}/trace-envelopes` 路径的一部分 | `00000000-0000-4000-8000-000000000001` |
| `LOCAL_AGENT_AGENTEVALOPS_CONNECT_TIMEOUT_SECONDS` | AgentEvalOpsTraceExporter | finite float | `0.5` | finite >0 且可转换为整数 ms | when enabled | APPLICATION_SCOPE | yes | internal config | 非正/非有限/小数毫秒/超过 total deadline 显式值 fail closed | `0.5` |
| `LOCAL_AGENT_AGENTEVALOPS_TRACE_EXPORT_TOTAL_DEADLINE_SECONDS` | AgentEvalOpsTraceExporter | finite float | `3.0` | finite >0 且可转换为整数 ms | when enabled | APPLICATION_SCOPE | yes | internal config | 非正/非有限/小数毫秒 fail closed；total + 0.5s cleanup margin 必须 `< RUNTIME_COMPONENT_CLOSE_TIMEOUT_SECONDS` | `3.0` |

| `LOCAL_AGENT_MCP_CONFIG_PATH` | mcp.config / lifespan MCP assembly | path（JSON 文件） | empty | operator 本地 JSON 文件，schema `localagent-mcp-config.v1`（server identity/command/arguments/environment/enabled + 可选 per-tool `tools` local mapping，fail-closed 校验） | no | APPLICATION_SCOPE | yes | sensitive local operator config（environment 值通常含 secret，文件不得提交） | 留空=默认关闭，不构造 MCP 集成组件、不启动子进程；文件缺失/非法/schema 不匹配/字段校验失败为 `MCP_CONFIG_INVALID` startup fatal | `<local-operator-path>` |
| `LOCAL_AGENT_ADAPTIVE_EVALUATION_CONFIGURATION_PATH` | adaptive_evaluation / lifespan | UTF-8 JSON path | empty | `adaptive-evaluation-config.v1`，冻结 HUMAN principal/project/tenant/Case；见 [合同](adaptive_evaluation_contract.md) | no | APPLICATION_SCOPE | yes | 本机操作配置，不含 token | 留空关闭；文件缺失、非法或字段不符时 startup fatal；关闭入口返回 503 | `<local-operator-path>` |
| `LOCAL_AGENT_MCP_CONNECT_TIMEOUT_SECONDS` | mcp.client（stdio spawn + initialize） | finite float | `5.0` | finite >0 | no | APPLICATION_SCOPE | yes | internal config | 非正/非有限/非法显式值 fail closed；超时按 MCP transport 失败处理（单 server 降级，不重试/重连） | `5.0` |
| `LOCAL_AGENT_MCP_REQUEST_TIMEOUT_SECONDS` | mcp.client（`tools/list` / `tools/call` 单请求上界） | finite float | `10.0` | finite >0 | no | APPLICATION_SCOPE | yes | internal config | 非正/非有限/非法显式值 fail closed；底层 bounded IO 机制，Runtime effective deadline（`ToolExecutionService`）为真正 authority，adapter 取两者较小值 | `10.0` |

启用 v2 exporter 前，AgentEvalOps Go consumer 必须先部署并验证三种严格 Trace profile。
Project ID 是 URL 中的授权对象；producer 仅发送 project-scoped `X-API-Key`，不发送
`X-Project-ID`。升级失败时先将 `LOCAL_AGENT_AGENTEVALOPS_TRACE_EXPORT_ENABLED` 设为
`false` 并按应用既有生命周期重启/关闭 exporter；不要把 v2 envelope 降级重标为 v1。

## Environment Profile

`LOCAL_AGENT_ENVIRONMENT_PROFILE` 是部署环境 Profile，与 `LOCAL_AGENT_MODEL_PROFILE`（模型资源预设）完全独立。只管理下列字段默认值：

| setting | LOCAL | TEST | PRODUCTION |
|---|---:|---:|---:|
| `LOCAL_AGENT_REMOTE_VERIFY_TLS` | `0` | `1` | `1`（不可显式关闭） |
| `LOCAL_AGENT_REMOTE_TRUST_ENV` | `1` | `0` | `0`（可显式 `true`） |
| `LOCAL_AGENT_CLIENT_TRUST_ENV` | `1` | `1` | `1`（可显式 `0`/`false`） |
| `LOCAL_AGENT_KB_REQUIRED` | `0` | `0` | `1` |
| `LOCAL_AGENT_ENVIRONMENT_ID` | `local` | `test` | 无默认，必须显式提供 |

Production 安全不变量（SERVER role）：backend 为 remote/hybrid 时 endpoint 必须 HTTPS 且 `remote_verify_tls=True`，否则 `SETTINGS_SECURITY_POLICY_ERROR` 并在任何资源构造前阻止启动。显式 env 不能绕过该不变量。解析严格性与 Profile 无关：相同显式文本在三个 Profile 中要么得到相同 typed value，要么得到相同解析失败。

## Runtime Selection

`COORDINATED` 是默认 Native Runtime。聊天 endpoint 通过 `CoordinatedRuntimeFactory` 创建原生 Run Scope。

服务端可通过 `LOCAL_AGENT_OPENCODE_INSTANCES` 登记 OpenCode CLI 1.18.26 实例。省略该变量或设置为 `[]` 时禁用 OpenCode。以下是 JSON 配置示例。

```json
[
  {
    "instance_id": "local",
    "deployment": "LOCAL",
    "base_url": "http://127.0.0.1:4096",
    "workspace": "D:/agentcore-demo/workspace",
    "password_env": "LOCAL_OPENCODE_HTTP_PASSWORD",
    "allowed_principals": [
      {
        "tenant_id": "demo-tenant",
        "user_id": "11111111-2222-4333-8444-555555555555"
      }
    ],
    "provider_id": "provider",
    "model_id": "model",
    "agent": "build"
  }
]
```

- `instance_id` 唯一，使用 1–64 个小写字母、数字、点、下划线或连字符，首位为字母或数字。
- `base_url` 为 HTTP(S) Origin。`LOCAL` 使用 `127.0.0.1` 或 `::1`。`MANAGED` 可使用远程 HTTPS，明文 HTTP 仅允许环回地址。
- `workspace` 指向 CLI Server 侧批准的绝对目录。`username` 默认 `opencode`。`password_env` 引用启动进程的 HTTP Basic Auth 密码。CLI Server 的 Provider 凭据由该实例的启动环境单独注入。
- `provider_id` 和 `model_id` 成对配置，`agent` 可省略。格式错误、重复实例或缺少 HTTP 密码会使 Settings 加载失败，错误只公开配置键和固定原因码。
- `allowed_principals` 是实例级白名单。每项使用身份系统的 `tenant_id` 和 UUID `user_id`，并与认证后的 Principal 精确匹配。省略或给出空数组时拒绝所有调用者。无效清单会使 Settings 加载失败，返回固定原因 `INVALID_ALLOWED_PRINCIPALS`。
- `use_instance_tool_permissions` 是可选 JSON 布尔值，默认为 `false`，此时 AgentCore 禁用该实例的 Prompt 工具。设为 `true` 时，工具可用性及访问范围由 OpenCode 实例的 `permission` 配置决定。部署方应先配置默认拒绝和明确的工具、路径白名单，再授权调用者。Workspace 只指定执行目录，文件访问仍受 OpenCode 权限配置和进程权限约束。
- 工作台普通 OpenCode 任务、可编辑文本 Workflow 和现有直接聊天/执行 API 需要调用者在 `allowed_principals` 内，且该实例须禁用 Prompt 工具。工作台 CI 产物 Workflow 只接受其受信模板绑定的 LOCAL 实例，仍需调用者授权及 `use_instance_tool_permissions=true`。实例目录使用 `CONFIGURED` 描述已注册状态。
- 已认证、具有 Run `PROCESS` 权限且在实例白名单中的调用者，可在 `POST /api/runtime/execute` 或 `POST /api/v1/chat` 为 `core_router` 指定 `runtime_instance_id`。省略实例 ID 使用 Native。后台入口的外部执行支持可选 `timeout_seconds`，省略时为 120 秒。超时在已派发时触发原 Session 的 abort。无法确认中止时，观察状态为 `UNKNOWN`。
- 持久身份绑定包含实例 ID、部署类型、Origin 和 Workspace 的摘要。需要改变目标时应登记新的实例 ID，已有 Run 的结果查询仅访问与其绑定匹配的配置。HTTP 服务访问密码可独立轮换。
- 升级现有 PostgreSQL 数据库时，先运行 `uv run --no-sync python -m alembic upgrade head`。`0045_external_runtime_runs` 增加外部执行持久化，`0046_workflow_execution` 增加 Workflow 版本和运行记录，`0047_workflow_target_binding` 固定外部子 Run 的执行配置摘要，`0048_workflow_artifact_handoff` 增加产物引用与实际下游输入。
- 内置固定两步定义 `runtime_handoff` 绑定实例 `workflow-opencode`。使用现有 `LOCAL_AGENT_OPENCODE_INSTANCES` 注册该 ID 并授权发起人后方可创建运行。Workflow 版本摘要会固定实例目标、CLI Agent、模型和工具权限模式。
- `ci_artifact_handoff` 复用受信的 `workflow-opencode` 实例，要求 `deployment=LOCAL`、`use_instance_tool_permissions=true` 和服务进程可读写的本机合成 Workspace。OpenCode 侧只授予任务所需的文件权限。Workflow 进程负责创建每次执行的专属子目录并验证其中的固定文件，CLI 与本机操作系统权限共同约束 Workspace 的写入者。该定义的产物文件上限为 16 KiB。
- `ci_artifact_review@1` 复用上述实例和本机 Workspace，并在步骤后等待人工决定。升级到 Alembic `0049_workflow_approval` 后使用现有 HUMAN 鉴权和 Workflow API，无额外服务或后台 Worker。
- `ci_repair_review@1` 绑定专用实例 `ci-repair`，需先升级到 `0052_ci_repair_workflow`。该 LOCAL 实例需要显式 `allowed_principals`、`use_instance_tool_permissions=true` 及 `repair_repository`。后者是 AgentCore 可读的独立本地 Git 仓库绝对路径，`workspace` 是 OpenCode 端与它对应的固定目录。容器部署可将同一仓库挂载到远端固定路径，例如 `/workspace`。两个路径都参与实例目标固定。
- 修复仓库应使用 `core/ci_simulation/fixtures/tlv_input/` 下的三份原始 JSON 文件初始化，按原字节提交单个初始 Git 版本，禁用换行转换，保持索引干净、无远端。每个仓库根仅接纳一个修复任务。部署时将根目录和 `.git` 设为只读，单独授予 `cases/tlv-report.json` 的写权限，OpenCode 权限只允许读取接口与目标脚本及编辑目标脚本。运行时目录和持久产物在服务端独立复核。
- 运行 OpenCode 的环境须安装 Git。适配器在修复 Prompt 派发前向 OpenCode 核对 `/path` 的 `directory` 和 `worktree`，两者均应匹配冻结的 `workspace`。部署时默认拒绝工具，在所选 Agent 的权限中仅放行上述文件。可读写权限以该 Agent 的有效规则及操作系统权限为准。

### 团队 Workspace 与个人 Connector

- 团队 Workspace 的新外部执行只接受部署配置显式设置 `company_cloud: true` 的 OpenCode。该字段只能跟随 `deployment: "MANAGED"` 和非环回 HTTPS 服务端配置使用。既有 `LOCAL`、未标记 `MANAGED` 和团队 DSH 保留读取及已派发执行的原对账入口。新的任务、版本发布及未派发的外部 Workflow 步骤重新校验目标。
- 个人设备与旧 `LOCAL_AGENT_OPENCODE_INSTANCES` 相互独立。中心部署要求 Alembic head `0062_personal_runtime_dispatch`、Redis 及可信 HTTPS 入口。本地 Connector 只从固定 origin 主动出站，可用 `--ca-file` 指定证书链。
- `LOCAL_AGENT_PERSONAL_DSH_IMAGE` 接受单个部署批准的 Linux amd64 镜像 ID，格式为 `sha256:<64 lowercase hex>`。配置缺失时个人设备不能用 DSH Profile 连接。格式错误在启动时拒绝。该配置不修改 `LOCAL_AGENT_DSH_INSTANCE` 的中心部署语义。
- 心跳目标间隔 15 秒，离线阈值 45 秒，单次长轮询最长 18 秒。设备需声明经支持的 Profile。OpenCode 固定版本 1.18.26，Provider 与 Model 由设备本地部署配置。DSH SDK 与 runtime 版本固定为 0.2.2rc2，并校验受信镜像、专属卷和 daemon 身份。
- 单应用实例最多 32 个等待中的设备轮询，每台设备最多一个。设备保留一个未结算操作，全局保留最多 512 个。每个人空间最多 16 台未撤销设备。入口 Redis 限流独立于普通 Web 限流，连接槽为回执、心跳等短请求保留容量。

### DeepSeek Harness 受信实例

`LOCAL_AGENT_DSH_INSTANCE` 省略时禁用 DSH。配置为单个 JSON 对象，字段如下。

| 字段 | 要求 |
| --- | --- |
| `instance_id` | 实例 ID，遵循上文格式，不能与 Native 保留名或 OpenCode 实例冲突。 |
| `image_id` | 同一受信本地 Docker daemon 上构建并批准的 `sha256:<64 位小写十六进制>` 镜像 ID。 |
| `workspace_volume` | 以 `localagent-dsh-` 开头的既有 Docker 命名卷。要求默认 `local` 驱动且无绑定或远程卷选项。卷内仅放合成任务文件，并预建 UID 10001 可写的 `out` 目录。 |
| `credential_env` | `DEEPSEEK_API_KEY` 或指向 DeepSeek 官方服务的 `LOCAL_AGENT_REMOTE_API_KEY`。 |
| `allowed_principals` | 非空实例白名单。所有成员须属于同一租户，按认证后的 `tenant_id` 和 UUID `user_id` 精确匹配。混合租户返回 `SETTINGS_VALIDATION_ERROR`，原因为 `MULTIPLE_WORKSPACE_TENANTS`。 |

服务端从白名单确定批准卷的唯一租户，并将其纳入受信目标摘要。同租户的多名授权成员可以共享该卷。部署者须确保不同部署对同一卷使用相同的租户归属。独立容器共享同一实例的工作卷，当前未提供通用多 Space 或每 Run 文件隔离。

从官方 PyPI 获取并核对 `deepseek-harness-sdk==0.2.2rc2` 和 `deepseek-harness-runtime-bin==0.2.2rc2` 的 Linux amd64 wheel。将两份 wheel 放入独立的构建目录，构建受信镜像。

```powershell
docker build --platform linux/amd64 --build-context "wheels=<verified-wheel-directory>" -t localagent-dsh:0.2.2rc2 core/agent_platform/dsh_host
docker image inspect localagent-dsh:0.2.2rc2 --format '{{.Id}}'
uv run --no-sync python -m alembic upgrade head
```

执行宿主要求 Linux amd64、Landlock ABI 3 或更高版本。本机 Windows 使用 Docker Desktop Linux engine。服务端在 Linux 使用本地 Docker socket。Windows 原生 DSH 和 Windows 文件共享 bind mount 缺少本配置所需的已验证读写边界。AgentCore 自身的 `dsh` extra 用于独立 SDK 验证，默认安装不包含 SDK。

已授权调用者可为 `core_router` 在 `POST /api/runtime/execute` 或 `POST /api/v1/chat` 选择该固定实例。DSH 固定 `deepseek-official/deepseek-flash`、完整 `sdk` Profile 的文件工具 overlay、独立 Home 及单请求 `max_tokens=2048`。启动上限 30 秒，整次执行 Deadline 默认及最大为 120 秒，并复用 `LOCAL_AGENT_MAX_ACTIVE_RUNS`。平台累计 Usage 为 unavailable。Workspace 单 Agent 任务也可使用已获授权并已启用的 DSH 绑定。串行 Workflow 中只开放 `dsh_ci_artifact_review` 的 DSH 生产步骤。Native 专属业务及评测入口继续沿各自合同。

启用 DSH 需要数据库迁移 `0054_dsh_container_resources` 和包含受控 shutdown 接线的固定 SDK Host 镜像。一个 PostgreSQL 数据库只允许一个启用 DSH 的 AgentCore 执行宿主；宿主启动取得数据库 advisory lock 后，才核查本库保存的容器引用。已有配置的 JSON 结构和批准工作卷不变。部署迁移到另一 Docker daemon 时，旧资源不会被视为已清理。

执行期限覆盖启动、握手、Session 绑定、Run 锁等待、派发、回执落库、事件读取、`session/wait` 和正常 Host 退出。首次 IPC 写入前同步核对当前时间和已知取消信号。未写入即可确认的截止失败保留原 Run，并按 `DEADLINE_EXCEEDED` 结束。可能已写入且缺少可信终态时保留 `UNKNOWN`。清理使用独立预算。

已授权结果读取在 DSH 分支返回业务观察状态及独立的资源观察、安全取消原因和 SDK shutdown 确认状态。创建开始后若缺少核实的容器 ID，空查询仍保留未确认状态，拒绝新增 DSH 执行。恢复原 daemon 连通性后，可通过原 Run 取消入口（未提交终态的 Run）或本部署应用重启复核资源。若仍缺乏创建收口证据，由部署运维在原 daemon 核实原创建请求和精确资源身份，保留记录直至获得可靠证据。已确认结果仍可授权读取。

DSH 受信 Profile 支持文本、受限文件读写、已提交消息和工具活动、平台取消及容器停止、平台确认结果回读与确定性结构化校验。事件流以消息为单位。用途、租户和用户授权保持独立。Agent 必需能力超出已声明集合、或需要 Native 累计预算/Attempt/评测合同的任务，在真正派发前拒绝。历史 Session 继续执行、即时工具审批桥、独立 Provider 取消确认及完整 Usage 计量当前未开放。

## Role Boundary

server/client/script 各自进程启动时 `Settings.load()` 一次，不实现 reload，也不引入配置中心或配置文件。role validation 只校验本进程消费的必填字段：

- SERVER_ONLY：Runtime/model/memory/journal/snapshot/observability/server networking、remote endpoint/TLS 必填。
- CLIENT_ONLY：`api_base_url`、`sync_enabled`、`wiki_cookie`、client sync 目录。
- SHARED：Environment Profile schema、`environment_id`、`service_version`、KB collection identifier。

Server 不因缺少 client cookie 失败；Client 不因缺少 remote model endpoint 失败。两进程 shared metadata 在无 handshake 时明确保持 UNKNOWN/未验证。

## Model Configuration

Model routing/retry/fallback 属于 Runtime policy；HTTP transport、本地模型加载和共享 Client 并发属于 adapter/application resource。Remote 引擎使用 application-scope `httpx.AsyncClient`，Provider retry 仍由 RetryExecutor 统一拥有。`LOCAL_AGENT_REMOTE_TRUST_ENV` 显式传给 `httpx.AsyncClient(trust_env=...)`：为 True 时继承进程系统 proxy（operator 显式选择，不记录 proxy URL/credential）；Test/Production 默认 False 不继承宿主 proxy。

### Client HTTP Proxy Governance

浏览器网络传输由浏览器配置管理。历史 `LOCAL_AGENT_CLIENT_TRUST_ENV` 不参与 Web 请求，Go BFF 固定直连受控上游。

默认 Coordinated factory 的 Parallel policy 为 `max_concurrency=2`（当前 typed multi-step 真实全局并发上限；`ParallelExecutor` 构造默认值 `1` 在生产调用链中被 policy 覆盖，属于 WP2 命名清理范围）。Blocking executor 容量由 `LOCAL_AGENT_BLOCKING_MAX_WORKERS`/`LOCAL_AGENT_BLOCKING_MAX_PENDING_TASKS` 配置，三个 lifespan executor 统一使用同一 application 默认值。

## Journal / Snapshot

Journal 在生产 lifespan 中固定装配 `PostgresRunEventJournal`，由 Alembic canonical schema 和 typed digest 校验拥有 append-only 事实；读取损坏、未知版本或约束冲突均 fail closed。Snapshot 默认关闭，显式 opt-in 后装配 `PostgresSnapshotStore`，schema/digest 严格校验；不自动重存、不自动恢复。Memory、Journal、Snapshot、Checkpoint 均使用同一 application-scope PostgreSQL `Database` engine/pool/session factory；生产路径不再读取或构造 SQLite Memory。

## Observability / Trace

Observability 使用有界进程内队列、两个 PostgreSQL consumer checkpoint store 和 best-effort projector；Health 为 `HEALTHY/DEGRADED`，记录 dropped/logger/metrics/worker/duplicate/record/flush failures 与 last safe code。Trace 当前是进程内 `InMemorySpanRecorder`，记录 active/completed/dropped 与 start/end/flush failures。两者故障不改变业务权威结果。禁止 Prompt、run id、路径、原始 Tool 名等高基数或敏感 label；Tool label 仅由 allowlist 开放。当前不等于已接 Prometheus/Grafana。

## Shutdown

Run drain 使用 `RUNTIME_SHUTDOWN_GRACE_SECONDS`，单组件关闭/worker drain 使用 `RUNTIME_COMPONENT_CLOSE_TIMEOUT_SECONDS`。存在 active/detached/unknown worker 时 Model close deferred，报告必须查看 `fully_closed` 与 `orchestration_completed`。Shutdown 同一 coordinator 成功完成后重入返回缓存报告；取消中的重入语义由专项测试覆盖，未知同步 close 状态不自动 double close。

## Deprecated Configuration


## Fault Injection

生产配置入口：无。默认 `controller=None`。测试只能显式构造 test Scope/Controller；不存在 Settings、环境变量、HTTP、Prompt 或 Tool 参数激活方式。
## WP3 production-target evaluation-only controls

正常运行不设置以下变量。只有正式 WP3 evaluation process 才可同时设置
`LOCAL_AGENT_EVALUATION_MODE=1`、`LOCAL_AGENT_EVALUATION_GENERATION_PIN_PATH`、
`LOCAL_AGENT_EVALUATION_REWRITE_FIXTURE_PATH` 和
`LOCAL_AGENT_EVALUATION_IDENTITY_SHA256`。进程启动时会只读校验同一 active
generation pin，并回放 immutable rewrite fixture；generation、provenance、fixture
或 identity 不一致时 fail closed。该能力不增加 request-level strategy/rewrite override，
不构建或复制 Dense index，也不改变 `BASELINE` production default。

## MCP Integration（Phase9-WP1 / WP2）

`LOCAL_AGENT_MCP_CONFIG_PATH` 指向的 JSON 文件是唯一 MCP server 配置来源；
server identity、command、arguments、environment 全部为 operator 显式配置，
模型输出、Tool 参数与请求输入不得提供 MCP command 或触发 MCP server 启动。
未配置时 Phase9 完全不参与 startup（无子进程、无组件、无 MCP Tool 注册）。
配置存在时，`mcp.discovery` 在 ToolRegistry / PolicyCatalog freeze 之前执行
`STARTUP_SNAPSHOT_ONLY` discovery；单个 enabled server 的 spawn/协议/discovery
失败按显式降级策略记为 `DISCOVERY_FAILED`（safe code：`MCP_SERVER_UNAVAILABLE`、
`MCP_TRANSPORT_TIMEOUT`、`MCP_TRANSPORT_CLOSED`、`MCP_PROTOCOL_ERROR`、
`MCP_PROTOCOL_VERSION_UNSUPPORTED`、`MCP_CAPABILITY_MISSING`、
`MCP_DISCOVERY_INVALID`），不阻止 startup、不产生第二 runtime、不放宽本地
policy；配置文件本身非法为 startup fatal。AVAILABLE server 的 client/session
属 APPLICATION_SCOPE，由 `server.py::lifespan()` 的 initialization stack /
`ApplicationRuntimeServices.extra_closeables` 拥有并在 shutdown 关闭；
Run 终止不关闭它。

### WP2：per-tool local mapping（canonical name + policy 输入）

配置 schema `localagent-mcp-config.v1` 在 server 级新增可选 `tools` 字段：
`remote tool name -> { local_name, side_effect_kind, idempotency, risk_facts?,
approval_required_threshold?, default_timeout_seconds?, max_output_bytes?,
max_concurrency? }`。语义（全部 fail closed，`MCP_CONFIG_INVALID` startup
fatal）：

- `local_name` 是该 tool 在 LocalAgent 的 canonical tool name（
  `^[a-z][a-z0-9_]{0,63}$`），是 ToolRegistry / PolicyCatalog /
  ToolInvocation / model-facing identity；`server_id` + remote name 只保留
  在 adapter provenance。同一 server 内 `local_name` 重复即配置非法。
- `side_effect_kind` 只允许 `NONE` / `LOCAL_STATE_MUTATION`；
  `idempotency` 只允许 `READ_ONLY` / `IDEMPOTENT` / `IDEMPOTENT_WITH_KEY` /
  `NON_IDEMPOTENT`；`risk_facts` 只允许现有 `ToolRiskFact` 取值。
- MCP annotations / inputSchema / description 全部是 untrusted provider
  metadata，绝不参与 policy/risk/approval 推导；本地 policy 与
  `ToolAdapter.spec_for` 是唯一 Runtime safety fact 来源。
- discovery 到的每个 remote tool 都必须有 operator 映射：任一 tool 缺失
  映射（`MCP_TOOL_POLICY_MISSING`）、映射非法（`MCP_TOOL_POLICY_INVALID`）、
  组合无法被 Governance full-combination allowlist 分类
  （`MCP_TOOL_RISK_UNCLASSIFIED`）、与内置或其它 server 的 local name 冲突
  （`MCP_TOOL_NAME_COLLISION`）或 inputSchema 不可用
  （`MCP_TOOL_INPUT_SCHEMA_INVALID` / `MCP_TOOL_INPUT_SCHEMA_UNSUPPORTED`）
  时，该 configured server 的 registration 整体 fail closed（零注册），
  不部分采纳；不产生 `ToolRegistry 已注册 / PolicyCatalog 无覆盖` 中间态，
  也不阻止 application startup。
- 没有 `tools` 字段的 server 只参与 discovery，不注册任何 MCP Tool。
- 注册成功的 MCP Tool 经既有 `ToolRegistration.native_function_definition()`
  暴露给模型；execution 走既有 `ToolExecutionService -> adapter.invoke_once
  -> session_for(server_id) -> tools/call` 路径，Runtime
  timeout/cancellation authority 不变；结果归一化仅支持 text content +
  `isError`，其它内容形态 safe failure（`MCP_TOOL_RESULT_UNSUPPORTED`）。

## WP12 Sandbox / Isolated Tool Execution

`ToolExecutionSpec.sandbox_policy` 是 code-owned immutable
`SandboxExecutionPolicy`，不是用户、模型、MCP annotation、provider metadata 或
Tool result 的输入。`TRUSTED_IN_PROCESS` 由
`TrustedInProcessExecutionBackend` 保持现有行为，network policy 记录为
`NOT_APPLICABLE`；它不是 Sandbox，也不提供网络隔离。
`ISOLATED` 当前只支持固定用途 `sandbox_execution_demo`，由
`DockerIsolatedExecutionBackend` 使用固定 digest image 与固定 worker 执行。

Docker local/demo backend 强制使用 `--read-only` rootfs、non-root、
`--cap-drop ALL`、`no-new-privileges`、`--init`、CPU/memory/PIDs limits，默认
`--network none`，且不继承 Agent process environment。只挂载 backend 创建的
read-only input staging root（含 backend 注入的固定 worker）和 dedicated writable output root；不挂载
repo root、host device 或 Docker socket。Docker 不可用时 isolated execution typed
fail closed，不回退到 in-process。现有 `ToolExecutionService` 继续拥有 retry、
idempotency、effective deadline、cancellation 与 `ToolExecutionResult`。

`LOCAL_AGENT_SANDBOX_MANAGER_CONFIG_FILE` 默认为空。指定受信部署 JSON 后，
AgentCore 按 `mode="validation"` 装配验证 Manager，或以 `mode="checkpointed"` 和固定 `image` 显式装配正式 Manager。正式 Worker 也必须显式启动，并通过 mTLS/HMAC、PostgreSQL、预分配 Arena 和启动对账的联合准入。依赖不满足时关闭新执行准入，持久直写保持关闭。部署同时设置 `LOCAL_AGENT_SNAPSHOT_ENABLED=1` 后注册 Native Workspace 脚本工具，由任务入口显式启用。可信 Manager JSON 的 `tool_approval_required` 默认为 `true`，复用 Runtime 持久工具审批。只有估算计数能力的远程模型需遵循现有 `LOCAL_AGENT_ORDINARY_ESTIMATED_REQUEST_ADMISSION` 配置。配置、权限和快照版本合同见 [独立 Sandbox Worker](sandbox_worker.md)。

当前不提供 hard disk quota、domain/IP network allowlist、DNS filter、generic
mount expression 或任意 shell/code runner。Docker local/demo 的真实容器隔离不等于
生产 API 进程获得 Docker socket。独立 Sandbox Worker 支持内部 checkpointed 准入，以及正式 Native Workspace 脚本和受权 Artifact。启动、许可和结果合同见
[独立 Sandbox Worker](sandbox_worker.md)。MCP 当前仍不 sandboxed。
## Stage6-WP2 Authentication

服务端配置 `LOCAL_AGENT_JWT_PUBLIC_KEY`、`LOCAL_AGENT_JWT_ISSUER`、`LOCAL_AGENT_JWT_AUDIENCE`
和可选的 `LOCAL_AGENT_JWT_CLOCK_SKEW_SECONDS`。算法固定为 `EdDSA`，API 验证路径只加载公钥。
`LOCAL_AGENT_JWT_PRIVATE_KEY` 仅供 `scripts/manage_identity.py` 在 LOCAL/TEST 中签发受控测试令牌，
不得配置到生产 API 进程。

## Stage6-WP5 Kafka Reliable Messaging

Kafka 由独立 Outbox Publisher 与 Evaluation Worker 进程使用；API 的普通查询不
同步依赖 Kafka。`LOCAL_AGENT_KAFKA_ENABLED` 默认开启，正式 topic 为
`evaluation.jobs.v1` 与 `evaluation.jobs.v1.dlq`，consumer group 为
`localagent-evaluation-worker-v1`。Publisher 使用 `confluent-kafka` 的幂等 producer
（`acks=all`），仅在 broker delivery ACK 后将 Outbox 标记为 `PUBLISHED`；Worker
设置 `enable.auto.commit=false` 与 `enable.auto.offset.store=false`，在 PostgreSQL
业务事务提交后同步提交 offset。Consumer dedup authority 为
`consumer_processed_events(consumer_name,event_id)`，不是内存缓存或 Redis。

可配置变量：`LOCAL_AGENT_KAFKA_BOOTSTRAP_SERVERS`、`LOCAL_AGENT_KAFKA_CLIENT_ID`、
`LOCAL_AGENT_KAFKA_JOB_TOPIC`、`LOCAL_AGENT_KAFKA_JOB_DLQ_TOPIC`、
`LOCAL_AGENT_KAFKA_CONSUMER_GROUP`、`LOCAL_AGENT_KAFKA_PRODUCE_TIMEOUT_SECONDS`、
`LOCAL_AGENT_KAFKA_POLL_TIMEOUT_SECONDS`、`LOCAL_AGENT_KAFKA_MAX_POLL_INTERVAL_MS`、
`LOCAL_AGENT_KAFKA_SESSION_TIMEOUT_MS`、`LOCAL_AGENT_KAFKA_SECURITY_PROTOCOL`、
`LOCAL_AGENT_KAFKA_SASL_USERNAME` 与 `LOCAL_AGENT_KAFKA_SASL_PASSWORD`。密码仅存在
于 `Settings` 的 `repr=False` 字段，不能写入日志或 DLQ。生产启动前 Publisher/Worker
会显式读取 topic metadata 验证 topic 已存在，不依赖 broker auto-create。
`LOCAL_AGENT_KAFKA_MAX_POLL_INTERVAL_MS` 必须严格大于 3660000 ms，以覆盖
Evaluation 最大 3600 s、finalization 余量和 rebalance 余量；worker claim lease
严格长于 Evaluation 与 finalization 余量，且严格短于 max poll interval。
`SASL_PLAINTEXT`/`SASL_SSL` 必须同时配置 username/password，其他协议不得
携带会被忽略的 SASL credential；违反上述不变量时 startup fail closed。

Worker 另以 `asyncio.timeout(max_evaluation_seconds)` 约束单次 evaluator 等待；超时不写
dedup、不提交 offset，保留 PostgreSQL lease 到期后的恢复路径。同步 Kafka poll、flush、
offset commit 均在工作线程执行；取消时先等待底层有界调用退出，再关闭 client 或释放
producer 锁。Consumer 的 `socket.timeout.ms=10000`，并禁用 topic auto-create。
未提交消息处理失败时 worker 关闭 consumer 后抛错退出，供 supervisor 重启；不会继续
poll 更高 offset。DLQ 仅保留 UUID identity、安全定位字段和有界协议版本
（`evaluation-job-queued.v<1..6 位数字>` 或非负 32 位整数），不复制任意 schema 字符串。

## Stage13 Guardian（显式启用）

`uv run --no-sync python -m core.stage13.guardian_worker` 是独立业务 worker composition。
`STAGE13_GUARDIAN_ENABLED` 默认 `false`；未显式设为 `true` 时拒绝启动。
数据库仍使用 `Settings` 的 `LOCAL_AGENT_DATABASE_URL`，启动前由 operator 执行 Alembic
`upgrade head`；worker 不执行 DDL。默认 `server.py` 不创建 Guardian 或 nightly workload。

必须配置 `STAGE13_PROVIDER_CONFIG_PATH`（WP01 `WorkloadConfig` UTF-8 JSON）、
`STAGE13_GUARDIAN_PLAN_PATH`（JSON 数组，每项包含 `environment_id`、`channel_group`、
三个 `expected_cases`）、`STAGE13_PROVIDER_BASE_URL` 和安全环境变量
`STAGE13_PROVIDER_AGENT_TOKEN`。版本计划从 Provider 配置读取；同日更改返回
`PLAN_CONFLICT`，不会覆盖已冻结计划。计划文件不得包含 hidden GT 或 secret。

worker 固定 bounded concurrency≤20，claim batch≤100；fleet submit≤10 starts/s、
read≤20 starts/s 由 PostgreSQL 业务 admission 约束。业务日期固定 Asia/Shanghai，
durable instant 为 UTC，lease 使用真实 DB 时间。退出停止 claim 并 drain 当前 batch；
未完成 due 与过期 lease 供重启接手。逻辑时钟仅由 controlled harness 显式初始化，
不能将逻辑模拟视为 wall-clock SLO 或生产容量验证。

## Stage13 Failure Aggregation（显式启用）

`uv run --no-sync python -m core.stage13.incident_worker` 消费同一 WP02 数据库中的
terminal summary/poll 证据，并经既有 governed tools 读取失败详情。
`STAGE13_AGGREGATION_ENABLED` 默认 `false`；启用时复用上述 Provider config、base URL、
agent token 和 `LOCAL_AGENT_DATABASE_URL`，启动前先 `alembic upgrade head`。
不需要 Guardian plan 文件，不启动模型或旧 Stage8 triage。

默认取证并发 8，最多 4 页/版本，失败最多 3 个取证 attempts 后明确 missing。
代表失败/环境各最多 8、EvidenceRefs 最多 32、准备输入最多 128KiB；artifact 仅保留 ref。
初始准入窗口为 600 秒；每 incident/subject 最多一次、间隔至少 1800 秒的 material
re-analysis，nightly 原子 hard budget 为 60（失败/未知不退款）。WP03 仅使用明确版本化的
controlled placeholder subject，Job 停在 `READY`；WP04 必须显式绑定真实 subject。

## Durable Agent Loop v1 配置

默认执行策略仍为 `fixed-plan.v1`。受信 Agent definition 的 `business_options.execution_policy` 可显式选择 `durable-agent-loop.v1`，`business_options.loop_policy` 保存有限上限：`max_iterations=16`（1–64）、`max_model_calls=32`（1–32）、`max_tool_calls=16`（1–16）、`max_retries=2`（0–2）、`max_elapsed_seconds=300`（1–300）。用户 RunBudget 更小值优先；Run 初始化后 policy/config/seed 不可变，绝对 deadline 在恢复时不重置。准入要求单 Step、durable 模型/工具与支持原子 append 的 ClientEventFeed。

Loop 独立评测端点的部署映射配置：

| 环境变量 | 默认值 | 失败行为 |
| --- | --- | --- |
| `LOCAL_AGENT_LOOP_EVALUATION_PROJECT_ID` | 空 | 与 service Principal 同时为空则 target 关闭；单独配置时 startup `requires_paired_service_principal` |
| `LOCAL_AGENT_LOOP_EVALUATION_SERVICE_PRINCIPAL_ID` | 空 | 与 Project 成对配置；请求 Principal 不匹配时拒绝，不能用 correlation 替代授权 |

两项必须为 UUID；格式非法时 startup `invalid_uuid`。它们只保存非 secret 的可信部署身份，不借用全局 Trace Project 推断 Run 归属。启用流量前由部署者执行 Alembic 至 `0031_durable_agent_loop` 或更新 head；本次源码实施不迁移真实业务数据库。

Loop 模型必须提供已冻结的 `cost_profile` 和明确完成状态；同步 Generator Adapter 通过既有 `agenerate` 收集 Finish/Refusal，缺少该能力时拒绝 Loop。输出 schema 沿用现有受支持的 JSON Schema 子集；结构化输出 Agent 必须在 `properties.kind.enum` 显式包含 `REFUSAL`，否则准入失败。拒绝内容同样验证该 schema，不能绕过业务输出合同。

### Context Policy（默认关闭）

由服务端受信 AgentDefinition 的 `business_options.context_policy` 显式配置；本能力未新增环境变量。最小配置为 `{"version": 1}`。缺省值：`recent_pairs=2`、`trigger_percent=80`、`target_percent=60`、`summary_output_cap=1024`、`max_operations=2`、`max_attempts=2`、`mandatory_iterations=[]`。保留组数及操作/Attempt 上限固定，阈值满足 `1 <= target < trigger <= 100`，摘要输出 cap 不大于1024。所有参数纳入冻结配置；源未增长不因同一软阈值反复总结。

可信 ModelProfile 需显式声明 `request_counting_mode`（EXACT / BOUNDED_ESTIMATE / HEURISTIC）、`request_counting_version`、`request_framing_bound`、`request_message_framing_bound`、`output_accounting_contract` 及已有成本元数据。BOUNDED_ESTIMATE 当前实现识别 `utf8-byte-upper-bound.v1`，以完整 JSON UTF-8 字节与声明的 Provider framing 上界计算；仅适用于已确认该上界的 Adapter。EXACT 必须由 Adapter 实现匹配模型/协议的 `count_request_tokens(messages, options, reserve)`；`bounded-visible-output.v1` 声明无未计量隐藏输出。非 Generator Adapter 还必须实现可消费完整 options 的 `invoke_request`。禁止为不匹配的真实 Provider 冒填上述声明。

默认 Profile 仍为 HEURISTIC，新 Policy 会以 `CONTEXT_BUDGET_UNCERTAIN` 拒绝调用；旧路径不受影响。完整请求包括 tools/tool_choice/response_format/JSON schema，不重复统计已存在于 Seed 的 schema；reserve 不得超过 Profile 输出上限。安全余量至少10%且不小于 Selection 的既有比例；fallback 前重新验证。软阈值没有可压缩组或没有新模型额度时，可靠且可容纳的 RAW 可继续；硬超限为 `LOOP_CONTEXT_EXHAUSTED`。每 Run 至多2个压缩 operation，每 operation 的首次、传输 Retry 和 crash Retry 合计至多2个真实 Attempt；无递归压缩或摘要 repair。

压缩摘要的完整 JSON schema 位于 code-owned prompt，使用严格解析器验证 plain JSON；不会向未声明 Provider structured output 的 Engine 强制发送 `response_format`。该 schema 已计入 messages，不再作为独立 options 重复计算。

## Scoped Memory 准入与 TTL

Memory 不新增环境开关：persist=True 需要独立 typed MemoryAccessContext；persist=False 显式 STATELESS。HTTP session_id 缺省为各用户自己的 default，不共享 tenant/user。SESSION 默认24h、USER 默认30天、INFERENCE 30分钟；来源 TTL 也约束派生使用。PROJECT 必须由受信 Composition 调用 configure_project 持久配置 grant/TTL，默认关闭共享。scoped 路径禁用滚动 summary，上述历史 summary 参数不授权使用全局摘要。旧全局 Memory UI/API 不再支持。详见 [合同](scoped_memory_lifecycle_v1.md)。

## Durable Agent Execution v2

受信 business_options.execution_policy=`durable-agent-loop.v2`；LoopPolicyV2 固定 Batch≤4/并发≤2/写≤1、Child 深度1/累计≤2/活动≤1。缺省 total_tokens/cost_units 各65536；可配置更严有限额度。ContextPolicyV2 默认开启，需完整请求可靠计量；旧 v1 的 Context 配置不自动升级。delegation_allowlist 来自受信 AgentDefinition，缺省为空，Child 目标必须显式启用 v2。Migration head 0034_agent_batches_delegations，部署者迁移；本实现不自动迁移业务库。详见 [合同](agent_execution_v2.md)。
# 隔离 CI E2E 的请求计量豁免

### 普通任务共享预算

受信组装可为新的普通 durable v2 Run 启用 `CoordinatedRuntimeFactory(shared_run_budget=True)`。
该开关缺省关闭，配置和外部请求字段不赋予用户开启权限。评测 Receipt 和关联运行继续使用原有预算。
启用后的 `loop_policy.budget_strategy=shared-root.v1` 随 Root/Frame 持久化，旧 Run 按原冻结策略继续运行。
没有显式限额时，Root 的累计 Token 和内部成本上限缺省不设。可信调用方仍可使用 `RunBudget` 设置累计上限。
单次上下文窗口和输出上限，以及时限、次数、并发、权限与审批继续独立检查。

每次请求按实际输出上限和候选输入需求预约。共享 Child envelope 保留调用次数额度，Token 与内部成本按请求从 Root 可用额度预约。
持久 operation 是 durable 结算权威。实际超额可保留，后续预约仍须满足剩余额度。UNKNOWN 继续使用标记来源的保守占用。
`BudgetSnapshot.remaining_limit` 用 None 表示未设上限，`overrun` 返回已发生的超额。内部 `cost_units` 不是实际货币金额。

启用共享预算且设置累计输入、输出、总 Token 或内部成本上限的 CI 调查可提前触发原 FINAL_ONLY，并冻结本次较短的输出预留。
最终报告仍通过原请求、业务 Schema 和 OutputGate。不承诺真实 Provider 用量始终低于预算。

同一受信开关可为新的普通固定计划 DAG 启用必要汇总保护。Run 须显式设置累计 Token 或内部成本上限，
且冻结的 Plan 须有最终 Synthesis Step。Root 冻结 `synthesis-headroom.v1`，根据已知汇总提示和可用 Profile
保护一次短汇总的基本资源。前置步骤的进程预约和持久预约都服从此限制，汇总使用完整依赖结果重新准入。
保护量不计入用量或活动预约。实际超额可以压缩最终余额，汇总仍按原合同失败或交付。
恢复保留已提交步骤结果。已有模型记录但缺少完整步骤结果的在途步骤保守阻断，以免重复模型请求或交付。

普通 durable v2 Run 默认使用严格可信准入。服务端可用
`LOCAL_AGENT_ORDINARY_ESTIMATED_REQUEST_ADMISSION=1` 为普通新 Run 显式选择
`ordinary-estimated-request-admission.v1`，并按需与 `LOCAL_AGENT_SHARED_RUN_BUDGET=1` 组合。两项缺省为 `0`。
HTTP 请求体不接受这两项配置，评测关联或 Receipt 排除普通策略。恢复读取原冻结策略。
策略版本记录在 Root 和 Frame 的 `pinned_config.request_counting_policy`。恢复读取原冻结值，历史缺省继续使用严格检查。
普通 Snapshot 和 Attempt 保存可复核的完整请求评估，`reliable` 与 `admissible` 继续标为 false。
估算包含消息、有效 Tool options、实际输出预留及安全缓冲，仍受上下文、调用次数、时限、取消及工具权限约束。
全局启用前需要完成持久账与进程账的实际超额结算一致性验证。

fixed-plan 按候选评估完整输入和实际请求输出上限。远端估算包括工具 Schema、JSON 模式和协议选项，
窄窗口候选在 Provider 前排除。旧 durable v2 按冻结 Profile 身份恢复，变更能力前应保留旧装配或排空活动 Run。
fixed-plan 未完成步骤按当前 Profile 重新准入。DeepSeek 工具轮使用非思考模式，显式组合 thinking 与工具或工具历史会在发请求前拒绝。

未知远端未显式声明窗口时使用 `8192`。remote-only 的隐式 deep 输出使用 balanced 的 `4096`，
为输入和安全余量留空间。显式窗口与显式请求上限优先，超出安全窗口会在发送前以容量错误拒绝。
依赖原缺省 1M 的代理在确认实际能力后，可显式设置 `LOCAL_AGENT_REMOTE_CONTEXT_WINDOW=1000000`。
保留旧 Run 的冻结身份还需要匹配原模型 ID、请求与物理输出能力及其他配置字段。

正常 Runtime 的可靠计量 Guard 保持不变。部署管理的 Quality JSON 可在 `ci_synthetic.request_counting_exception` 配置可选的 `{policy, authorization}`；缺省关闭，不能由 HTTP 或 ExecutionRequest 开启。

`policy` 使用 `e2e-request-counting-policy.v1` / `E2E_TEST_UNVERIFIED_REQUEST_COUNTING`，精确绑定 E2E_TEST、Tenant/Project/SERVICE、CI V2/CANDIDATE、完整 FrozenCI、Candidate/Prompt 摘要、remote_advanced/deepseek/deepseek-flash 和原有 8/8/8/0/180 秒 Loop 限额、4096 输出与 120 秒 Provider timeout。`authorization` 精确绑定 Kernel 创建后的 evaluation_run_id/attempt_id/request_id/run_id（run_id=attempt_id）与 execution_manifest_digest。完整字段和严格类型以 `core/runtime/request_counting_admission.py::Policy/Authorization` 为准。

配置由 `server.py::lifespan` 启动时冻结。运行中替换文件不能扩大授权；恢复仍需当前受信配置、原 Receipt、SERVICE MemoryAccessContext 和 correlation 一致。静态工件编译允许只提供 policy；live 服务必须有完整 authorization。运行配置摘要仅 pin 静态 policy，避免 Manifest 与动态 ID 自引用。

仅原子 CI Prepare 的首次合成 FAIL 赢家签发 Receipt 授权；Factory、Root/Frame、Snapshot、模型二次准入与 Repository 均核对同一绑定。ROOT 的 DECISION/COMPACTION 可豁免请求前计量可靠性，仍执行数值窗口筛选、摘要、工具/来源、预算账本、取消/Deadline 和 Fencing。CHILD、FORMATION、HUMAN 与普通 Quality 请求不能据此获得授权。

此模式必须部署在独立数据库、签名身份、loopback 进程和受限配置目录，不能只靠 E2E_TEST 字符串宣称隔离。HEURISTIC 原评估、admissible=false/reliable=false 和 validation.budget=false 原样持久化，另附授权引用。随业务证据交付 `REQUEST_COUNTING_RELIABILITY=UNVERIFIED`、`RELIABLE_TOKEN_ADMISSION=NOT_VERIFIED`；不能据业务成功宣称严格 Token 上界或生产计量验收通过。Quality/Sidecar 的 Go Wire 不变。

### 冻结 CI 成对协议 v2

新协议只使用 `ci-synthetic-evaluation-execute.v2` 与独立 `/api/runtime/evaluation-execute/ci-synthetic/v2`、`/api/runtime/runs/{run_id}/ci-synthetic-evidence/v2` 路由。Quality JSON 的 `ci_synthetic` 精确包含 `contract_version`、`tenant_id`、`frozen_ci`、`request_counting_exception`，不接受旧 `attempts` 字段。`frozen_ci` 的严格字段以 `core/incidents/evaluation_input.py::FrozenPair/CaseInput` 为准；只允许 primary CI 业务初态，不接收 EO GT、评分条件或执行代码。

`e2e-request-counting-policy.v2` 保持原模型及预算限额，静态绑定 Project/Tenant/SERVICE、Operator、执行来源和 plan_id/version；不包含未来 Attempt、逐次 Case 或 mode。`PairAuthorization` 动态精确绑定完整 FrozenPair、plan_digest、当前 BASELINE/CANDIDATE、Prompt/Candidate/Manifest/Definition/Runtime 摘要及原五项 Run/Request 关联。每进程只装载当前一条授权；两侧隔离进程串行执行，同 plan_id/version + case_id/version + mode 不可更换 Attempt 或 digest 刷新额度。完整 plan_digest 不进入预冻结 Target/Runtime pin，避免摘要自引用。

新 Sidecar 为 `ci-synthetic-evidence.v2`，附 `ci-runtime-source-binding.v1` 及其 catalog 摘要；原 Quality/Observations/Execution/Prompt Proof 版本不变。来源由原 CI Owner 在首次封存时读取，后续 GET 返回原字节。原工具输出仍限16 KiB、最多8次调用，Source Binding 上限768 KiB、单条原结果字节上限128 KiB；超限失败关闭。旧协议、v1 policy、CANDIDATE-only 限制及旧 Wire 原样保留，新版本不授予数据库、模型或真实评测资源权限。


## CI 调查停止策略（受信业务配置）

`AgentDefinition.business_options.adaptive_stop="ci-investigation-stop.v1"` 仅由 CI 调查 Definition 声明，不从客户端 options 授权。只对该 Agent 的根 v2 Frame 生效；移除此可选键可在受控 Composition 中保留普通调查对照，不能运行中切换。
冻结规则为最低已观察证据覆盖及保守的 15 秒最终生成余时阈值（同时参考原 Profile estimated_latency）；模型/Tool 剩余额度仍取原 BudgetLedger，不新增预算设置。规则和版本摘要进入原 Frame pinned_config；没有该冻结键的旧 Run 不补开。详见 [v2 合同](agent_execution_v2.md)。

## 本地 Skill 目录

`LOCAL_AGENT_SKILL_ROOTS` 配置标准 Skill 包的父目录；默认 `skills`，相对路径基于项目根解析。
多个 roots 使用操作系统路径分隔符（Windows 为 `;`）；设为空字符串关闭发现。
Settings 保存为 `skill_roots`，应用启动时构建 `app.state.skill_catalog`，V1 不热更新。
每个 root 只扫描直接子目录的 `SKILL.md`；缺少该文件的目录跳过，显式 root 不存在、包无效或同名冲突则启动失败。
空 Catalog 视为可选能力关闭，不阻止其他 Agent 装配；非空 Catalog 会校验 Agent 声明的 Skill 名称。

AgentDefinition 的 `business_options.skills` 为名称列表；未声明则无默认可见 Skill。
CI Agent 声明两个 CI 包，Feature Impact Agent 仅声明影响分析包。
调用 `SkillCatalog.for_agent(definition)` 得到有效可见集合，`get(name)`/`list()` 提供应用级查询；应用级查询本身不代表 Agent 可见授权。
`allowed-tools` 仅保存标准元数据，不影响 ToolRegistry 或 Runtime 授权。
`skill_md_sha256` 仅覆盖 `SKILL.md` 原始字节，不覆盖 references；不能用作未来完整包冻结摘要。
Loop v2 在冻结配置 `skills` 中保存当前 Agent 可见名称、描述及文件 SHA-256；仅在两个 Reader 均实际可用时暴露目录。
注册的 Reader 通过现有治理加入声明 Skill 的 Agent 的 ToolResolutionSnapshot，不依赖用户是否提到工具名称。
初始 Seed 仅含名称/描述及使用说明，正文与 references 由模型按需调用 `load_skill` / `read_skill_resource`。
当前支持 SKILL.md 和 references/**/*.md 文本；文件身份在 Admission 固定，读取时校验摘要，变化则明确拒绝。
恢复继续校验当前 Agent、工具与模型配置；Skill 名称/文件身份沿用原 Frame 的冻结配置，不因当前磁盘变化替换历史身份。未加载内容在 Reader 调用时校验，不一致则 SKILL_READ_DENIED。
正文和资源随原 Tool Result / Observation / ContextSnapshot 进入后续请求，不新增表，不执行脚本。
仅 CI 与 Feature Impact Agent 增加两个 Reader 的显式 Tool grants；allowed-tools 依旧不授予权限。
Loop v2 从已提交 Observation 派生首次成功 load_skill 的 `(name, SKILL.md SHA-256)`，完整原子组在当前 Frame 内 mandatory。
同一冻结正文的后续重复组不额外永久保留，仍受最近组等原规则约束；references 继续按原规则压缩。
source_manifest 中 skill_loads 投影仅含 name/sha256/first，不存正文，不成为 loaded 状态 Authority。
恢复复用原 COMMITTED Tool Result 和冻结 Skill 身份，不重读已提交正文；未加载文件仍须校验原摘要。Child 在自身 Frame 独立派生。

## 基带输入调查与只读评价

`LOCAL_AGENT_BASEBAND_QUALITY_CONFIGURATION_PATH` 默认为空，未配置时不授予任何基带评价来源。非空值指向 UTF-8 JSON：`{"grants":[{"project_id":"...","service_user_id":"...","tenant_id":"...","owner_user_id":"...","incident_ids":["..."]}]}`。配置由部署者管理，启动时冻结；更改后重启。文件只含身份授权，不保存 token、GT 或模型报告。

`LOCAL_AGENT_REPAIR_QUALITY_CONFIGURATION_PATH` 默认为空。配置文件使用 UTF-8 JSON，`grants` 每项明确列出 `project_id`、`service_user_id`、`tenant_id`、`space_id`、`owner_user_id`。证据读取凭据需为同租户的 `SERVICE`，并具有 `localagent:ci-repair:evidence`。只读入口 `GET /api/ci/quality/repair-evidence/{workflow_run_id}/{evidence_digest}?project_id={project_id}` 返回固定 `ci-repair-evidence.v1` 正文与 `X-Content-SHA256`。`evidence_digest` 计算实际 UTF-8 响应字节，和内部 Receipt、Artifact、Diff 摘要有各自用途。

Workspace 的可选 `gate_sources` 每项填入 `project_id`、`api_origin`、`web_origin` 和 `token_env`。Origin 由部署者固定，要求 HTTPS 或环回 HTTP。`token_env` 指向只具备已配置 Project `Read` 的 AgentEvalOps API Key。Workspace 校验两侧 Run 的角色与证据定位后展示 Go 持久 Gate；无法从 Go 确认时显示未确认。

`POST /api/ci/quality/baseband/evaluate` 要求 SERVICE 和 `localagent:baseband:evaluate`，同时匹配配置中的 service、tenant、owner、project 和确切 incident。请求的 selector 仅选择已封存调查；不能授权新来源。输入使用 `baseband-input.v1`，请求摘要为排序、紧凑 UTF-8 canonical JSON 的 SHA-256。RULE 明示规则来源；AGENT 必须重验 SUCCEEDED Run、Session、DELIVERED FINAL、封存摘要和实际 COMMITTED/OBSERVED 引用。入口不启动模型、不修改执行，不接收 GT 或报告正文。

HUMAN 场景包含 `baseband_input_mismatch`、`baseband_compatible`、`baseband_missing_receipt`。服务端按执行 snapshot 的 schema 选择 `baseband_test_investigator/1.0.0`，只授权两项现有 CI 只读工具，不开启 parser adaptive stop。正常对照也创建可调查的 Incident 容器，但其原始 execution.outcome 保持 PASS。人工 `ALIGN_BASEBAND_INPUT` 只接受 `{"rule_version":"1"}`，沿 preview/confirm 与 SINGLE/GROUP 追加执行。应用旧库前执行正常 `uv run python -m alembic upgrade head`，0043 仅扩展现有动作 CHECK，不新增表；存在新动作记录时不能直接降级旧 CHECK。

此配置不授予 Token 计量例外。当前默认 HEURISTIC Profile 可能在模型调用前被 `CONTEXT_BUDGET_UNCERTAIN` 拒绝，必须与实际模型失败、证据不足诊断分别展示。

### Oracle/DAAS 联合调查

`baseband-input.v2` / `baseband-execution.v2` 在原场景/追加执行路径分派。`oracle_reference_scope`、`oracle_application_delay`、`oracle_output_divergence`、`oracle_partial_capture` 只选择参数初态；原始比较由整数实际输出与选用参考预测计算。参考范围单独判定，不自动重写原 verdict。DAAS 使用整数 `(tick, sequence)`，只有匹配请求且 ACK 接收后的 APPLIED 能更新配置，`tick < sample_tick` 才影响本次采样。

六类公开证据为 CI_SUMMARY、INPUT_MANIFEST、REFERENCE_RECORD、DAAS_TIMELINE、APPLIED_STATE、EXECUTION_RECEIPT。完整 recipe 仅用于重放/受信输入绑定；工具目录与原文、HUMAN 当前状态 DTO 均不暴露 initial state、替代实现 offset、未来 APPLIED 事件或 capture 控制。APPLIED_STATE 缺失不改变实际执行，其他 bundle 不复制该状态。

当前 Agent `baseband_test_investigator/1.1.0` 输出 `baseband-diagnosis.v2`，每项区分 finding_status 与 failure_relation；部分异常可确认而整体不可决。只保留原两项只读工具。SERVICE 同一路由新增严格 `baseband-quality-request.v2` / output.v2 分支；observed_reads 从 FINAL 前真实 COMMITTED/OBSERVED 读取计算，不由模型自报。旧 request/output.v1、report.v1 与已封存 1.0.0 来源保持独立。

HUMAN `SELECT_BASEBAND_REFERENCE` 明确指定 `reference_id=integer-reference`、`version=1/2`，服务端验证实际软件/条件适用性，沿 preview/digest/revision/confirm 修改未来状态，再执行 SINGLE/GROUP；原 FAIL/证据不变。迁移 `0044_oracle_reference_action` 仅扩展 action CHECK，存在此动作记录时不能直接降级旧 CHECK。

### 覆盖计划与本地 DAAS 合成资产

`sampling-interface` 是允许列表中的独立公开任务，分析合同 `interface-impact.v1`。仅 OPERATOR/ADMIN HUMAN 可按原公开任务入口创建；资料仍按 planning_cutoff、manifest/corpus/input digest 冻结。新 RULE `interface-coverage.v1` 读取新旧 Tag 值域、消息依赖和历史测试值，生成 `feature-impact-report.v2` 的 `DAAS_CASE` 分支；旧 Buffer/v1 报告、规则与执行分派保留。Feature Agent 模型开关不变，本链规划 RULE/HUMAN、诊断 RULE、模型 NOT_EXECUTED、增量价值 NOT_VALIDATED。

`POST /api/feature-impact/coverage-plans/{plan_id}/case-assets` 只接受 request_id/plan_digest/test_id/executor_ref。当前目标仅 `local-integer-executor@1`；服务端从原批准行和冻结资料构造 `ScenarioInstance`，分别保存公开 asset_digest 与内部 recipe_digest，记录 LOCAL_SIMULATED 分发。GET 同一路径用于恢复资产与 CI 引用。准备不调用 Oracle，不产生 CIExecution/Incident，不设置 exposed_at，不代表向真实执行机传输了文件。

HUMAN 通过原 `/api/ci/scenarios/{instance_id}/executions`，按服务端返回 execution_intent 明确选择资产并带 asset_digest。关联实例统一 Task→Scenario→Incident 锁顺序，校验 owner/tenant、Plan/批准 Test、资产、目标和修订；旧实例不强加新字段。trigger 由服务端认证身份构造，首次 CI/Incident 成功落库与 Task.exposed_at 在同一事务，失败全回滚；同 request 同意图重试返回原执行，不同意图冲突。新来源首次写入 snapshot，CI_SUMMARY 仅加公开 allowlist，保留六类证据及 baseband input_digest 原义。Feature 不插入另一份 Buffer 执行结果。

普通触发不得绕过原资产或借修订执行改后状态；原 IncidentVerification 人工复测仍追加 CIExecution，并记录原来源、verification_ref、action_id（若有 APPLIED 修改）、state_revision 与实际配置摘要。事务提交后由原验证批次引用这些执行，不新增审批体系。

`POST /api/ci/quality/coverage-execution/evaluate` 是只读 SERVICE 重验，复用 `localagent:baseband:evaluate` 与原精确 project/service/tenant/owner/incident grant。新 request/output.v1 绑定 Task/Report/Plan/Test/Asset/Distribution/Trigger/Execution/Incident，以及独立 baseband 子输入；不接受客户端 Plan/批准身份/资产正文或 GT。运行时使用正常计量准入；阶段临时例外已撤销，历史证据及恢复材料保留于交接目录。


### 接口条件覆盖公开实验

`interface-coverage-analysis.v1` / `feature-impact-report.v3` 以 ADD/REUSE/CLARIFY 区分新增要求、完整旧用例复用和资料不足。`PLANNING_ONLY` 表示需后续实现的测试条件，资产准备和 Buffer 执行入口均拒绝；只有合法 `DAAS_CASE` 可沿原 HUMAN 审核与手工 CI 触发。

`LOCAL_AGENT_FEATURE_COVERAGE_EXPERIMENT=1` 仅在 TEST 注册同 Agent 的 1.2.0 方法，且只能启动允许列表内被冻结的三类公开任务及其独立开发版本。默认关闭时保留旧 1.1.0 方法和原模型关闭行为。两项原只读工具、独立 Session/SCOPED Memory、已交付 FINAL 和真实 Run 来源按版本重验；历史报告不因开关关闭而被改写。


`/api/feature-impact/quality/evaluate-v2` 复用 SERVICE 原 scope，只读原库封存 RULE/AGENT 来源；共同 snapshot 在 Case.Input，候选版本与确切 selector 在 Subject，不携带 GT。`coverage-execution-request/output.v2` 仅认证新 Feature 1.2.0 来源，规划模型与 RULE 诊断分开；v1 继续拒绝 AGENT。不改变 Stage18 C3 或 WP1–WP3 冻结事实。


规划只读评价允许对 schema 可解析但资产业务校验失败的 REJECTED 候选导出“可信拒收规划投影”：重新认证原 Run/Memory/FINAL/全部引用，保留 `source_record.rejected_report` 的原拒收状态和封存 raw 摘要，不写回或批准 ReportRow。投影摘要与原封存 raw 摘要分开，原审批/资产 Validator 仍拒绝；Go 对业务错误判0。读取证明无法认证则HTTP明确拒绝；Target只封存独立HTTP拒绝传输回执，Evaluator判null，不伪造报告或Agent业务成功。已终结调查的同 request 重试只重封存原结果，不新增模型Run或调用。


### 接口覆盖评价语义 v2

新 `feature-planning-deterministic.v2` / `feature-planning-counts.v2` / `feature-planning-truth.v2` 对齐已有 `1.2.0` 方法、`feature-impact-report.v3` 的公开字段：`condition_codes` 是条件集合的唯一判分字段；`trigger_conditions` 是自由文本触发说明，不再重复要求其等于代码。路径、事件先后、观察点、缺失条件、版本、引用与澄清仍逐项核验。没有修改模型提示词、字段类型或 schema，因此本次不更换模型方法/报告版本。

`coverage_class` 表达验证义务及证据确定性，`recommendation` 表达下一步动作，两者分开。ADD 的已知必测要求仍 MUST_TEST；CLARIFY 必须 INSUFFICIENT_EVIDENCE/UNKNOWN 且不能生成测试。独立新参考核准 REUSE/FULL 可为 MUST_TEST 或 REASONABLE_CHECK：强制要求已被旧用例覆盖时仍应 REUSE，不意味着新增；必须具备真实等价旧用例引用、完整条件/顺序/观察点，不缺条件且无重复新增。其它风险标签不会因 REUSE 自动获准。

`supporting_evidence` 须包含支持该覆盖判断的要求与历史步骤来源，并满足新参考预先规定的支持组合；`counter_evidence` 表达反驳或限制性资料，不能替代必需的支持引用。一个历史用例既支持“部分覆盖”又反驳“完整覆盖”时，可按两种角色分别引用，二者仍须各自证明来源身份、版本、chunk、digest 和真实获取方式。错误/越域引用、缺条件、无依据多余建议和将在线重配伪装成 DAAS_CASE 继续失败。新参考没有按原模型B输出移动证据角色要求。

新评价器对已认证且可评分的 1/PASS 和 0/FAIL 都提供 applicability=APPLICABLE；拒收、缺失必要证据或GT保持 MISSING_EVIDENCE 与 null/INCONCLUSIVE。原拒绝回执 schema/Decision 内核/覆盖要求/模式比较不变。旧 evaluator/normalization/truth.v1 和原批次保留原行为，不自动复评。
### Workspace BYOR 受信目标

`LOCAL_AGENT_DSH_INSTANCE` 可增加 `workspace` 对象。已有固定直接执行的配置继续有效。没有 `workspace` 的 DSH 实例只沿原入口执行。部署者明确填写 `spaces`（允许绑定的 Space UUID 列表）、`daemon_id`（固定本地 Docker daemon ID）、`volume_identity`（命名卷标签 `localagent.dsh.workspace-id` 的 UUID）。目标继续从 `allowed_principals` 确定唯一租户及用户授权。相同物理卷跨部署的租户归属由部署者统一管理。

OpenCode 现有受信实例可通过可选 `workspace_spaces` UUID 列表启用普通文本绑定。配置非空列表时，使用固定实例 ID 提交 Workspace 单 Agent 文本任务也必须位于批准的 Space。未配置列表的旧固定实例、原直接执行入口和 Workflow 用途沿用原授权合同。Native 直接使用内置实例。目标 URL、Docker、镜像、卷、Profile、Provider 和凭据均由部署配置持有。

Workspace 从 `/api/v1/spaces/{space_id}/runtime-bindings` 读取批准目标与绑定并创建绑定。绑定详情同列表返回，修改用 `PUT /{binding_id}`，检查用 `POST /{binding_id}/check`，解除用 `DELETE /{binding_id}`。创建只接受 `target_id` 与 `name`，修改只接受 `name` 和 `enabled`。新绑定默认禁用，检查通过后方可启用。DSH 检查用无网络容器完成固定 SDK 握手，核对本地 daemon、Linux amd64 镜像、固定 Profile/Landlock、卷标签及配置凭据。检查结果没有模型推理证明。

DSH Workspace 创建任务应使用绑定 ID 作为 `runtime_instance_id`，应用内部仍使用固定目标 ID。新任务冻结绑定、目标修订、实际执行摘要、能力、用途和检查对应卷代次。卷被替换、目标修订变化、授权撤销、禁用或解除都阻止未取得派发资格的任务。已派发 Run 沿原生命周期完成，历史 Run READ 独立于当前绑定。

发布 `dsh_ci_artifact_review` 前设置 `LOCAL_AGENT_DSH_WORKFLOW_ARTIFACT_ROOT` 为 AgentCore 独占、已创建的本机绝对目录。保持该目录及文件身份供后续审批和 Resume 使用。发布配置沿现有 Workspace Workflow API 选择已启用的 DSH 绑定。启动仍由原任务 API 提供 CI 的 Incident ID 和 Execution ID。部署侧需在该批准卷的 `input/ci-execution.json` 放置对应的授权输入。产物源固定为 `out/<workflow_run_id>-ci-execution.json`，平台按既有 `workflow-runs/<workflow_run_id>/ci-execution.json` 冻结实际字节。
### Workspace 普通聊天

`LOCAL_AGENT_SESSION_IDLE_TIMEOUT_SECONDS` 为正整数，默认 120 秒。聊天只对持有原 Session 的当前有效 Space 成员开放。列表、创建、状态、提交、活动保护和唤醒位于 `/api/v1/spaces/{space_id}/chat-sessions`。消息提交接受客户端生成的 Run UUID，客户端用同一 UUID 查证不确定的提交。普通聊天复用 Native 的受信直接计划、持久 Run、Conversation Memory 和 Client Feed。

只在最近一轮成功且 Run 已关闭后计算惰性挂起，期限为确认完成时间与最近有效活动时间的较晚值加配置时长。输入活动节流更新，普通读取、心跳与 SSE 重连只读交互活动时间。闲置页面的计时器到点请求服务端核验，无访问时由下一次请求收口。唤醒只恢复原平台会话资格。
## Workspace 评测中心部署

AgentCore 使用 `LOCAL_AGENT_EVALUATION_ORIGIN` 连接 AgentEvalOps。生产使用 HTTPS，隔离本机可使用 IP 回环 HTTP。地址只接受 origin，禁止用户名、查询参数、子路径和重定向。

- `LOCAL_AGENT_EVALUATION_SIGNING_KEY` 由部署密钥源提供，至少 32 字节。Go API 通过 `PRODUCT_WORKSPACE_SIGNING_KEY` 配置同一密钥，两端重启后完成轮换。
- `LOCAL_AGENT_EVALUATION_BINDINGS_FILE` 指向受控 JSON 文件。顶层为 `{"bindings": [...]}`。每条包含 `tenant`、`space`、`organization`、`project` 与可选 `profiles`。同一租户对应一个 Organization，每个 Space 独占一个 Project。修改或移除映射后重启 AgentCore，已经接纳的 Go 评测继续按原生命周期执行。
- `profiles` 以标识为键，值包含 `label` 和 `run`。受控 `run` 保存 Go 合同的 `target`、`evaluators`、`subject`，以及可选 `intent`、`retry`。浏览器只提交 profile 标识、精确 Dataset 版本与去重标识。
- 统一用户使用 AgentCore 已验证的 UUID。评测管理员在 Go 中预先配置同一 UUID 的 HUMAN 用户、Organization 成员关系与 Project Capability。AgentCore 所有者及管理员可发起写操作，Space 成员由评测项目授予读取权限。Go 在每次操作前重新读取项目成员资格及 Capability。
- 签名请求仅有效 25 秒，绑定目标项目、方法、请求路径和查询。写请求绑定正文摘要和幂等标识，原用户、租户和 Space 用于审计。缺少配置只禁用评测页面。当前 Go Run 没有用户取消 API。提交超时的结果为未知，使用原提交标识查询或重试。
