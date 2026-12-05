# Runtime Error Code Catalog

## 外部 Runtime 执行

| 安全错误码 | HTTP | 触发条件 |
| --- | --- | --- |
| `RUNTIME_INSTANCE_UNAVAILABLE` | 422 | 实例未登记或 Agent 入口无此实例选择能力。 |
| `AUTHORIZATION_FORBIDDEN` | 403 | 通过 Run 授权的调用者未获所选实例的使用权。 |
| `RUN_ALREADY_ACCEPTED` | 409 | v1 或外部同步入口使用了已接纳的 Run ID。 |
| `RUNTIME_RESULT_NOT_FOUND` | 404 | 已获 Run READ 权限但该 Run 没有外部执行映射。 |
| `OPENCODE_AUTH_FAILED` | 503 | CLI Server 拒绝 HTTP 认证。 |
| `OPENCODE_CONNECTION_FAILED` | 503 | 无法连接实例，或 Session 创建阶段发生传输错误。 |
| `OPENCODE_SESSION_CREATE_FAILED` | 502 | 实例未返回可确认的 Session 和已批准目录。 |
| `OPENCODE_SESSION_NOT_FOUND` | 502 | 提交 Prompt 时目标 Session 不存在。 |
| `OPENCODE_PROMPT_REJECTED` | 502 | 实例通过 HTTP 明确拒绝 Prompt。 |
| `OPENCODE_TASK_FAILED` | 200，状态 `FAILED` | 已完成且身份匹配的助手消息包含明确错误或异常结束原因。 |
| `OPENCODE_RESULT_UNKNOWN` | 同步 502，后台或重读为安全错误码 | 暂时无法确认外部最终状态或读取确认过的结果。后台用 `run.observation_lost` 结束本次订阅。 |
| `DSH_INSTALLATION_UNAVAILABLE` | 同步 503，后台为持久失败 | 配套 SDK 或 Runtime 缺失、包版本不符或可执行文件摘要不符。 |
| `DSH_STARTUP_FAILED` | 同步 503，后台启动后失败 | 受信凭据、镜像、工作卷、宿主或初始化不可用。已接纳时记入失败终态。 |
| `DSH_TURN_FAILED` | 200，状态 `FAILED` | 已绑定 Turn 明确以 `error`、`blocked` 或 `max-tokens` 结束。 |
| `DSH_RESULT_UNKNOWN` | 同步 502，后台为 `run.observation_lost` | 派发后缺失回执、身份、稳定终态或可交付正文。保留原 Run 并禁止重派。 |
| `DSH_RESOURCE_CLEANUP_PENDING` | 503 | 本数据库有旧 DSH 容器未确认回收，暂不接纳新 DSH 执行。 |
| `DSH_OWNER_UNAVAILABLE` | 初始化失败或 503 | 当前宿主未取得或无法确认数据库的独占 DSH 执行权。 |
| `DSH_CAPABILITY_UNAVAILABLE` | 422 | 已声明的 Agent 必需能力超出当前 DSH Profile，未派发。 |
| `DEADLINE_EXCEEDED` | 200，状态 `FAILED` | 跑到截止时间且确认 Prompt 尚未派发，或匹配的助手消息已中止。 |
| `RUN_CANCELLED` | 200，状态 `CANCELLED` | 在取消意图下确认 Prompt 尚未派发，或匹配的助手消息已中止。 |

## 串行 Workflow

| 安全错误码 | HTTP 或持久状态 | 触发条件 |
| --- | --- | --- |
| `WORKFLOW_DEFINITION_UNAVAILABLE` | 404 / `PAUSED` | 静态定义缺失或非串行。 |
| `WORKFLOW_VERSION_MISMATCH` / `WORKFLOW_DEFINITION_DRIFT` | 409 / `PAUSED` | 当前注册版本或语义摘要与请求或持久记录不一致。 |
| `WORKFLOW_REQUEST_CONFLICT` | 409 | 发起者将已使用的 `request_id` 绑定到其他 Workflow 或版本。 |
| `WORKFLOW_STEP_CONSTRAINT_UNSUPPORTED` | 422 / `PAUSED` | 已声明未知的结果校验规则或不支持的审批配置。 |
| `WORKFLOW_RUN_ID_CONFLICT` | `PAUSED` | 新生成的 Run ID 已有归属或运行记录。 |
| `WORKFLOW_RUNTIME_BINDING_MISMATCH` | `PAUSED` | 外部 Run 的实例、Agent 或发起人会话与预留步骤不符。 |
| `WORKFLOW_RUN_<观察状态>` | `PAUSED` | 原 Run 仍待接纳或缺少确定终态，且没有更具体的 Runtime 错误码。 |
| `NATIVE_TERMINAL_UNVERIFIED` / `WORKFLOW_RESULT_UNAVAILABLE` | `PAUSED` | Native 关闭记录缺少对应 Journal 终态，或成功步骤缺少可用结果引用。 |
| `WORKFLOW_CI_INPUT_INVALID` | 422 | CI 交接创建缺少有效 UUID，或其他定义收到 CI 专用字段。 |
| `WORKFLOW_ARTIFACT_WORKSPACE_UNAVAILABLE` | 422 / `PAUSED` | 实例未启用本地文件交接。 |
| `WORKFLOW_OUTPUT_INVALID` / `WORKFLOW_ARTIFACT_JSON_INVALID` / `WORKFLOW_CI_BINDING_MISMATCH` | `FAILED` | 正文或文件未通过严格 JSON / Schema 校验，或业务标识不匹配。 |
| `WORKFLOW_ARTIFACT_PATH_INVALID` / `WORKFLOW_ARTIFACT_FILE_INVALID` | `FAILED` / `PAUSED` | 产物路径、文件类型、大小或本机目录边界不合法。 |
| `WORKFLOW_ARTIFACT_PREEXISTS` / `WORKFLOW_ARTIFACT_UNAVAILABLE` | `PAUSED` | 专属目录或目标文件在首发前已存在，或运行时缺少文件读取证据。 |
| `WORKFLOW_ARTIFACT_CHANGED` / `WORKFLOW_ARTIFACT_BINDING_INVALID` / `WORKFLOW_BOUND_INPUT_INVALID` | `PAUSED` | 派发前复核无法证明原文件、产物引用或冻结输入一致。首次收件发现产物变化时步骤失败。 |
| `WORKFLOW_DSH_BINDING_UNAVAILABLE` / `WORKFLOW_DSH_EXPORT_NOT_CONFIRMED` | 422 / `FAILED` | DSH 模板缺少当前受信绑定或冻结目录，或者原生产周期没有可信导出。 |
| `WORKFLOW_VALIDATION_REQUIRED` / `WORKFLOW_NATIVE_OUTPUT_INVALID` | `PAUSED` / `FAILED` | 第一步缺少持久准出证据，或 Native 交付结构或业务标识与冻结输入不一致。 |
| `WORKFLOW_APPROVAL_NOT_FOUND` | 404 | 审批 ID 不属于指定 Workflow。 |
| `WORKFLOW_APPROVAL_BINDING_MISMATCH` | 409 / `PAUSED` | 审批摘要断言与原决定不符，或原绑定与持久步骤内容不一致。 |
| `WORKFLOW_APPROVAL_DECISION_CONFLICT` / `WORKFLOW_APPROVAL_INVALIDATED` | 409 | 反向决定、不同审批人试图重复决定，或 Workflow 已取消。 |
| `WORKFLOW_APPROVAL_REQUIRED` | `PAUSED` | 下游实际派发缺少有效、未消费的批准。正常等待审批时保持 `WAITING_APPROVAL`。 |

## Stage 3 WP3 Security Codes

| Code | Domain | Phase | Owner | Trigger | Retry | Side effect | User/log projection | Operator action | Evidence | Tests |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `TOOL_RESOURCE_DENIED` | Tool Resource Authorization | pre-execution | ResourceAuthorizationService -> AgentRouter | File Tool resource invalid、outside roots、nonexistent或kind mismatch | no planner retry/fallback | not started；TES/Adapter/business I/O=0 | 固定 `Tool 调用未执行：请求的资源不在允许访问范围内（TOOL_RESOURCE_DENIED）`；无raw path/root/reason | 修正startup roots或请求resource后发起新请求 | safe output + zero Tool events | WP3 baseline + full HTTP E2E |
| `WIKI_REMOTE_FILENAME_INVALID` | Wiki output security | pre-write | WikiCrawler | remote `sn` 不是安全单一Windows leaf | skip item | no write | fixed low-card log code；无raw sn/title/path | 修正upstream metadata | outside marker absent | WP3 Wiki regression |
| `WIKI_OUTPUT_PATH_DENIED` | Wiki output security | pre-write | WikiCrawler | final `.md/.pdf` target canonical containment失败 | skip item | no outside write | fixed low-card log code；无raw path | 修正configured output root / filesystem links | outside marker absent | WP3 Wiki regression |

## Phase5 WP2 Semantic Memory Formation Codes

这些 code 只进入独立 Formation result/event/metric/span；不得写入
`StepCompletionResult.error_code`、改变 delivered output/final Step/Run terminal，或复用
`FINAL_OUTPUT_MEMORY_COMMIT_FAILED`。

| Code | Trigger | Retry | Side effect / outcome |
| --- | --- | --- | --- |
| `FORMATION_MODEL_FAILED` | unified Model Invocation 最终失败 | 仅既有 invocation policy；Formation 外层不重跑 extraction | `FAILED`，0 Advanced Memory write |
| `FORMATION_OUTPUT_INVALID` | JSON/schema/required field 形状非法 | 不重试 | `FAILED`，0 write |
| `FORMATION_OUTPUT_UNKNOWN_FIELD` | proposal 含未知字段 | 不重试 | fail closed，0 write |
| `FORMATION_OUTPUT_FORBIDDEN_FIELD` | Model 提议 ID/type/status/origin/timestamp/SQL 等 authoritative 字段 | 不重试 | fail closed，0 write |
| `FORMATION_BATCH_TOO_LARGE` | candidate 数超过固定上限 | 不重试 | fail closed，0 write |
| `FORMATION_DUPLICATE_EXECUTION` | 同一 run/exchange execution guard 命中但无已缓存结果 | 不重试 | `FAILED`；不是 durable/cross-Run dedup |
| `FORMATION_IDENTITY_INVALID` | receipt/run/entry-agent/`direct` scope 不匹配 | 不重试 | `FAILED`，0 write |
| `FORMATION_PERSISTENCE_FAILED` | accepted candidate 的 create 最终失败 | 仅可用同一 immutable prepared record 有限重试 | `FAILED` 或 `PARTIAL`；已提交 candidate 不回滚 |
| `FORMATION_TIMED_OUT` | Formation operation timeout | 不重放 whole Formation | `TIMED_OUT` 或已提交部分存在时 `PARTIAL`；当前 transaction 先到安全边界 |
| `FORMATION_CANCELLED` | post-delivery Formation cancellation/shutdown | 不重放 whole Formation | `CANCELLED` 或已提交部分存在时 `PARTIAL`；delivery 保持成功 |
| `FORMATION_INTERNAL_ERROR` | 非预期内部错误的安全收口 | 不盲重试 | `FAILED`；不投影 raw exception |
| `FORMATION_FORGET_NOT_ATTEMPTED` | explicit-forget branch fail-closed（无 forget model / proposal 失败 / exact key 不命中 / allowlist overflow） | 不重试 | `FAILED_CLOSED`，0 mutation；logical_key 永不进入 result/event |

### WP3-R1 Canonical Predicate Identity（proposal validation outcome）

`logical_key` 由 LocalAgent 从 accepted `CanonicalPredicateRegistry` entry 编译，Model
不得输出。这些 outcome 不进入 `StepCompletionResult.error_code`；只作为 per-candidate
`IGNORED_INVALID` / `OUTPUT_FORBIDDEN_FIELD` 安全投影。

- `REMEMBER` 缺 `predicate_resolution`：fail closed，candidate invalid，0 write；
- `predicate_resolution` 未知（非 REGISTERED/OPEN）：fail closed，candidate invalid，0 write；
- `REGISTERED` + null/missing/invented/alias predicate ID：exact registry lookup 失败，
  candidate invalid，0 write；
- `REGISTERED` + category 不在 slot allowlist：fail closed，candidate invalid，0 write；
- `REGISTERED` + value 不满足 slot constraint（`"false"` 不能 coercion 成 bool）：
  fail closed，candidate invalid，0 write；
- `OPEN` + non-null predicate ID：fail closed，candidate invalid，0 write；
- Model 输出 `logical_key`：forbidden authoritative field，batch `OUTPUT_FORBIDDEN_FIELD`，
  0 write；
- `OPEN` + null：accepted，`logical_key=None` → INSERT-only；
- `REGISTERED` + exact registry ID + category/value 匹配：accepted，canonical
  `logical_key` 编译 → keyed lifecycle。

## Phase5 WP3 Memory Lifecycle & Conflict Codes

这些 code 只进入 lifecycle result/`MEMORY_LIFECYCLE_RESOLVED` event/metric；
不得写入 `StepCompletionResult.error_code` 或改变 delivered output/final
Step/Run terminal。Business Authority 始终是 PostgreSQL `SemanticMemoryRecord`。

| Code / outcome | Trigger | Retry | Side effect / outcome |
| --- | --- | --- | --- |
| LifecycleOperation.INSERT | no-key 或 keyed 无 ACTIVE | 不重试 | 新 ACTIVE row；`candidate_outcome=PERSISTED` |
| LifecycleOperation.NO_CHANGE | 等价 ACTIVE + relation invariant clean，或 forget 全安全 tombstone | 不重试 | 零 business mutation；`outcome=OK` 或 `ALREADY_FORGOTTEN` |
| LifecycleOperation.SUPERSEDE | 冲突/duplicate repair / new winner | 不重试 | 单事务：insert（可选）+ displaced ACTIVE → SUPERSEDED + historical relation 重指；`candidate_outcome=PERSISTED` 或 `NO_CHANGE` |
| LifecycleOperation.FORGET | explicit user forget exact key | 不重试 | 单事务 all-version redaction；`outcome=OK` |
| `NOT_FOUND`（lifecycle outcome） | exact key 从未存在 | 不重试 | 零 mutation；不伪造 MemoryStatus |
| `MEMORY_MALFORMED_KEYED_PAYLOAD` | keyed 历史 row payload 非精确 `{"value": scalar}` | 不重试 | typed fail closed；事务零 mutation |
| `MEMORY_FORGET_NOT_ATTEMPTED` | forget branch 无 forget model / allowlist 读取失败 | 不重试 | `FAILED_CLOSED`，0 mutation |
| `FORGET_TARGET_MISSING` | strict forget parser 缺少 target | 不重试 | 0 mutation；不允许 fuzzy/canonical/vector 定位 |
| `FORGET_TARGET_INVALID_SYNTAX` | logical key 语法非法 | 不重试 | 0 mutation；不允许 fuzzy/canonical/vector 定位 |
| `FORGET_TARGET_NOT_MEMBER` | exact membership 校验失败 | 不重试 | 0 mutation；不允许 fuzzy/canonical/vector 定位 |
| `FORGET_TARGET_AMBIGUOUS` | target proposal 不唯一 | 不重试 | 0 mutation；不允许 fuzzy/canonical/vector 定位 |
| `FORGET_ALLOWLIST_OVERFLOW` | existing-key allowlist 超过固定上限 | 不重试 | 0 mutation；不允许 fuzzy/canonical/vector 定位 |

## Phase5 WP4-B Memory Retrieval Codes

这些 code 只进入 `MemoryRetrievalError` / `MEMORY_RETRIEVAL_COMPLETED`
event / metric；不得写入 `StepCompletionResult.error_code` 或改变
delivered output / final Step / Run terminal。失败策略固定为
`BEST_EFFORT_EMPTY_BUNDLE_NO_STALE_FALLBACK`：Run 携带空
`MemoryContextBundle` 继续，不伪造 stale Memory。

| Code | Trigger | Retry | Side effect / outcome |
| --- | --- | --- | --- |
| `MEMORY_RETRIEVAL_UNAVAILABLE` | PostgreSQL authority read 失败（Store 不可用 / `PERSISTENCE_FAILED`） | 不重试（不跑第二次 retrieval） | `status=FAILED` safe observation + 空 bundle；Run 继续 |
| `MEMORY_RETRIEVAL_FAILED` | 检索/排序/bundle 构造中的非预期内部错误的安全收口 | 不重试 | `status=FAILED` safe observation + 空 bundle；Run 继续；不投影 raw exception |

Cancellation、run deadline 与 budget terminal signal 不映射为上述 code，
按既有 Runtime contract 原样传播。

### HTTP pre-Run rejection（不是 Runtime error code）

| HTTP | Fixed detail / owner | Trigger | Run / side effect | Retry semantics | Evidence |
| --- | --- | --- | --- | --- | --- |
| 400 | `Invalid Content-Length` / `RequestBodyLimitMiddleware` | 重复、空或非十进制ASCII digit的 `Content-Length` | endpoint、Run、RuntimeEvent、Journal、Memory均未启动 | 修正请求后发起新请求 | `tests/test_stage3_wp3b_payload_e2e.py` |
| 413 | `Payload Too Large` / `RequestBodyLimitMiddleware` | 声明或实际ASGI body超过1,048,576 bytes | endpoint、Run、RuntimeEvent、Journal、Memory均未启动 | 缩小请求后发起新请求 | payload E2E |
| 422 | FastAPI/Pydantic validation detail | endpoint字段chars/count/range不满足冻结policy | service/Run未启动；Memory无mutation | 修正字段后发起新请求 | payload policy + E2E |

400/413 使用固定 JSON detail 且不回显 header/body；422 保留现有 FastAPI 默认投影，可能包含被拒绝输入，属于已知 WP3-C 候选，不得宣称为通用 DLP。HTTP payload Gate 与 Runtime Budget、Provider错误、Tool权限错误是不同 Owner 和阶段。

`SETTINGS_SECURITY_POLICY_ERROR` 现同时覆盖 `LOCAL_AGENT_TOOL_ALLOWED_READ_ROOTS` 的缺失/空/非法root，以及PRODUCTION local API host/base URL非numeric loopback安全策略；异常仅含env name与固定reason code。

本目录只收录源码枚举或固定字符串。它不保存原始异常、业务正文、路径、Provider URL、Fault Rule ID、Tool argument/output。`RUNTIME_CONFIGURATION_ERROR` 是真实固定码，但仅覆盖 ChatService 缺少 Coordinated factory 的局部 Runtime/Chat configuration failure，不得扩大为 Settings 全域错误。

Settings/startup 错误使用独立 taxonomy：`SettingsValidationError`（`ValueError` 子类）只保存 `safe_error_code`、env/field 名与 `reason_code`，不保存 raw value、secret、Provider URL 或绝对路径。Parse/Semantic/Role failure 均发生在首个 Application Resource 构造前。资源构造与 rollback 继续由 `RuntimeInitializationError` 与 `RuntimeInitializationStack` 固定码覆盖。

| safe_error_code | domain | phase | owner | trigger_summary | retry_semantics | side_effect_semantics | user_visibility | operator_action | related_health_field | related_test |
|---|---|---|---|---|---|---|---|---|---|---|
| `RUNTIME_EXECUTION_FAILED` | Runtime | request | ChatService/stream adapter | selected path failed safely | do not cross-runtime retry | preserve started facts | fixed wire code | inspect Journal/terminal | terminal/error event | `test_runtime_full_e2e.py::test_runtime_error_is_safe_single_terminal_and_never_falls_back` |
| `SETTINGS_PARSE_ERROR` | Configuration | settings parse | `core/settings.py` | 显式 bool/int/float 词法解析失败（如 `tru`、`abc`） | restart after fix | not started | safe startup error | 对照 configuration reference 修正并重启 | 无 | `tests/test_settings_validation.py` |
| `SETTINGS_VALIDATION_ERROR` | Configuration | settings semantic validation | `core/settings.py` | range/finite/cross-field/未知 Profile/Model Profile/backend/identifier 等 | restart after fix | not started | safe startup error | 对照 configuration reference 修正并重启 | 无 | `tests/test_settings_validation.py`、`tests/test_environment_profile.py` |
| `SETTINGS_SECURITY_POLICY_ERROR` | Configuration | security invariant | `core/settings.py` role validator | PRODUCTION remote 非 HTTPS 或 verify_tls 关闭 | restart after fix | not started | safe startup error | 修正 endpoint/TLS 后重启 | 无 | `tests/test_environment_profile.py`、`tests/test_startup_configuration.py` |
| `STARTUP_CONFIGURATION_ERROR` | Configuration | role startup validation | `core/settings.py` role validator（entrypoint 调用） | SERVER role 缺 remote endpoint 等当前进程必填配置 | restart after fix | not started | safe startup error | 修正配置后重启 | 无 | `tests/test_startup_configuration.py` |
| `RUNTIME_CONFIGURATION_ERROR` | Runtime configuration | coordinated entry | ChatService | Coordinated runtime factory is absent | do not switch Runtime/retry same request | provider not started | fixed wire code | correct assembly/config and restart before a new request | transport error | `test_default_runtime_entry.py::test_factory_missing_returns_fixed_configuration_error` |
| `RUNTIME_INITIALIZATION_FAILED` | Runtime | resource construction | `RuntimeInitializationStack`/resource constructor | required component 构造失败（含 Production required KB） | restart after fix | not started/rollback | safe startup error | 按 component 修复资源后重启 | 无 | `tests/test_startup_configuration.py`、`test_application_runtime_services.py` |
| `KNOWLEDGE_BASE_IMPORT_FAILED` | Startup degradation | optional dependency | `server.py::lifespan()` | VectorDB 模块 import 失败 | degrade 时继续；required 时 startup fail | not started | safe log | 修复 KB 依赖或显式 opt-in degraded | 无 | `tests/test_startup_configuration.py` |
| `KNOWLEDGE_BASE_INITIALIZATION_FAILED` | Startup degradation | optional dependency | `server.py::lifespan()` | VectorDB 构造/初始化失败 | degrade 时继续；required 时 startup fail | not started | safe log | 修复 KB 路径/依赖或显式 opt-in degraded | 无 | `tests/test_startup_configuration.py` |
| `RUNTIME_INITIALIZATION_CLEANUP_TIMEOUT` | Startup rollback | rollback | `RuntimeInitializationStack` | 初始化失败回滚中组件 close 超时 | report only | cleanup incomplete | report only | 人工检查未关闭资源 | 无 | `test_application_runtime_services.py` |
| `RUNTIME_INITIALIZATION_CLEANUP_FAILED` | Startup rollback | rollback | `RuntimeInitializationStack` | 初始化失败回滚中组件 close 异常 | report only | cleanup incomplete | report only | 人工检查未关闭资源 | 无 | `test_application_runtime_services.py` |
| `PERSISTENCE_SCHEMA_UNSUPPORTED` | Persistence | startup readiness / store read | Store owner | PostgreSQL schema/revision 或 Chroma marker 不属于支持集合 | required Store 阻止 READY；`RUNTIME_INITIALIZATION_FAILED` 包装 | 不修改 DB/collection | safe startup error | 按 runbook 恢复匹配版本数据后重启 | readiness result | `test_chroma_persistence_contract.py` |
| `PERSISTENCE_PREFLIGHT_FAILED` | Persistence | startup readiness | Store owner | PostgreSQL 连接、required object 或安全 probe 失败 | 阻止 READY；`RUNTIME_INITIALIZATION_FAILED` 包装 | 不创建/修改 DB 文件 | safe startup error | 停止 Server、按 backup/restore runbook 处理损坏数据 | readiness result | `test_startup_configuration.py` |
| `PERSISTENCE_MIGRATION_FAILED` | Persistence | explicit schema migration | PostgreSQL Store migration function | Alembic migration transaction/step 失败或 unsupported from-state | migration non-zero；Server 不应启动 | 单 migration transaction rollback | safe migration code | 修复后按 runbook 重试或恢复匹配备份 | 无 | Store migration tests |
| `RUNTIME_ADMISSION_SETTLE_TIMEOUT` | Admission | shutdown | GracefulShutdownCoordinator | admission lease did not settle | no business retry | no new work admitted | report only | inspect active leases/runs | ShutdownReport component | `test_graceful_shutdown.py` |
| `RUNTIME_RUN_DRAIN_TIMEOUT` | Shutdown | run drain | GracefulShutdownCoordinator | active runs exceeded grace | bounded force-abort follows | preserve run facts | report only | inspect remaining handles | remaining_run_count | `test_graceful_shutdown.py::test_shutdown_cancels_active_run_forces_timeout_and_is_idempotent` |
| `RUNTIME_RUN_FORCE_ABORT_TIMEOUT` | Shutdown | force abort | GracefulShutdownCoordinator | force abort timed out | no automatic rerun | outcome may remain unknown | report only | manual inspection | components/remaining_run_count | `test_graceful_shutdown.py` |
| `RUNTIME_RUN_FORCE_ABORT_FAILED` | Shutdown | force abort | GracefulShutdownCoordinator | force abort failed | no automatic rerun | outcome may remain unknown | report only | manual inspection | components/remaining_run_count | `test_graceful_shutdown.py` |
| `RUNTIME_MODEL_CLOSE_DEFERRED_ACTIVE_WORKER` | Worker/Shutdown | model close gate | GracefulShutdownCoordinator | active/detached/unknown worker exists | retry shutdown only after worker truth changes | do not close shared client | report only | wait/escalate; retain record | has_deferred_resources/worker counts | `test_shutdown_report_truthfulness.py::test_report_distinguishes_unexecuted_drain_and_deferred_model` |
| `MODEL_ENGINE_CLOSE_FAILED` | Model/Shutdown | close | model resource owner | model close raised | no blind double close | close outcome unknown | log safe code | inspect resource state | ShutdownReport component | `test_application_runtime_services.py` |
| `REMOTE_CLIENT_CLOSED` | Model | provider admission | RemoteLLMEngine | shared client already closed | no retry on closed owner | provider not started | safe internal code | fix lifecycle/startup | model attempt | `test_remote_llm_engine.py` |
| `REMOTE_HTTP_ERROR` | Model | provider response | RemoteLLMEngine | HTTP status ≥400 | category/policy decides | provider responded; no assumed side effect | safe internal code | inspect provider health without raw body | model attempt/span | `test_remote_llm_engine.py` |
| `REMOTE_RESPONSE_NOT_JSON` | Model | output validation | RemoteLLMEngine | provider payload invalid | not blind retry | provider responded | safe internal code | validate provider contract | model attempt/span | `test_remote_llm_engine.py` |
| `REMOTE_OUTPUT_TRUNCATED` | Model | output validation | RemoteLLMEngine | finish reason length without final content | policy/category decides | output unusable | safe internal code | adjust supported limits before new request | model attempt/span | `test_remote_llm_engine.py` |
| `REMOTE_EMPTY_CONTENT` | Model | output validation | RemoteLLMEngine | empty final content | policy/category decides | provider responded | safe internal code | inspect provider/model contract | model attempt/span | `test_remote_llm_engine.py` |
| `BUDGET_EXHAUSTED` | Budget | pre-call/reservation | BudgetLedger/caller | budget cannot reserve/commit | do not bypass via Legacy | provider may be not started; inspect evidence | terminal safe code | adjust future request/config, not current replay | budget snapshot | `test_tool_execution.py::test_budget_failure_does_not_enter_adapter` |
| `RETRIEVAL_EVENT_EMISSION_FAILED` | Retrieval/Event | publication | RetrievalExecutionService | stage event could not publish | do not repeat search automatically | publication may be partial | safe internal code | inspect Journal vs channel | stage record/event evidence | `test_retrieval_execution.py` |
| `RETRIEVAL_CANCELLED` | Retrieval | stage | cancellation owner | cancellation first-wins | no automatic retry | inspect provider_started | safe event code | wait for bounded cleanup | stage status/worker snapshot | `test_retrieval_execution.py::test_budget_cancellation_and_timeout_have_distinct_statuses` |
| `RETRIEVAL_TIMEOUT` | Retrieval | stage | deadline owner | stage deadline elapsed | new request only after review | inspect provider_started/detached | safe event code | inspect deadline and worker | stage status/worker snapshot | `test_retrieval_execution.py::test_queued_provider_call_deadline_releases_budget_and_never_executes` |
| `RETRIEVAL_STAGE_FAILED` | Retrieval | stage | RetrievalExecutionService | typed stage failure | category-specific; search failure fail closed | no fabricated empty result | safe event code | inspect safe stage record | stage status | `test_retrieval_execution.py::test_embedding_and_vector_failures_are_not_reported_as_empty` |
| `TOOL_TIMEOUT` | Tool | attempt | ToolExecutionService | attempt timed out | only policy+idempotency may retry | outcome may be unknown | safe event code | inspect side-effect evidence | worker/evidence | `test_tool_execution.py` |
| `SANDBOX_BACKEND_UNAVAILABLE` | Tool execution | isolated backend start | DockerIsolatedExecutionBackend | Docker executable/daemon unavailable | no in-process fallback | not started or isolated outcome unknown | safe execution code | provide approved isolated backend | tool completion | `tests/test_wp12_sandbox_execution.py` |
| `SANDBOX_POLICY_INVALID` / `SANDBOX_POLICY_UNSUPPORTED` | Tool execution | policy validation | ToolExecutionBackendResolver / DockerIsolatedExecutionBackend | immutable policy or fixed capability boundary invalid | no execution | not started | safe execution code | fix code-owned ToolExecutionSpec | tool completion | `tests/test_wp12_sandbox_execution.py` |
| `SANDBOX_START_FAILED` / `SANDBOX_PROTOCOL_INVALID` | Tool execution | isolated attempt | DockerIsolatedExecutionBackend | fixed worker/container start or protocol failed | no backend-local retry | inspect container/side-effect evidence | safe execution code | inspect backend health | tool completion | `tests/test_wp12_sandbox_execution.py` |
| `SANDBOX_CLEANUP_FAILED` | Tool execution | isolated attempt cleanup | DockerIsolatedExecutionBackend | container absence cannot be verified | no backend-local retry | `worker_terminated=false` | safe execution code | inspect Docker backend and remove leaked container | tool completion | `tests/test_wp12_sandbox_execution.py` |
| `SANDBOX_TIMEOUT` / `SANDBOX_OUTPUT_LIMIT` | Tool execution | isolated attempt | DockerIsolatedExecutionBackend | worker deadline or bounded stdout/stderr capture exceeded | retry remains ToolExecutionService decision | timeout outcome may be unknown | safe execution code | inspect cleanup and side-effect evidence | worker/evidence | `tests/test_wp12_sandbox_execution.py` |
| `TOOL_CANCELLED` | Tool | attempt | cancellation owner | cancellation observed | no automatic replay | outcome based on evidence | safe event code | inspect started/commit facts | worker/evidence | `test_tool_execution.py::test_started_then_cancellation_emits_unknown_completed_state` |
| `TOOL_DEADLINE_EXCEEDED` | Tool | attempt | deadline owner | deadline elapsed | policy and evidence required | outcome may be unknown | safe event code | reconcile if provider started | worker/evidence | `test_tool_post_commit_fault_injection.py` |
| `TOOL_INTERNAL_ERROR` | Tool | attempt | ToolExecutionService | unclassified safe failure | not universally retryable | evidence governs | safe event code | inspect fixed category/evidence | tool completion | `test_tool_execution.py` |
| `TOOL_COMPLETION_PUBLICATION_FAILED` | Tool/Event | completion publication | ToolExecutionService/channel | completion fact failed to publish | do not re-execute tool | outcome may be committed; partial publication | safe internal code | preserve Journal and reconcile | publication evidence | `test_tool_execution.py` |
| `TOOL_REGISTRY_INVALID` | Tool Registry/startup | registration | ToolRegistry / ToolDescriptor / ToolRegistration | 非法 Tool name / description，或 descriptor-adapter Tool identity 不一致，或注册项非 ToolRegistration | startup fail（`RuntimeInitializationError` 包装），never READY | not started（尚未执行任何 Tool） | safe startup error | 修复注册定义/适配器后重启 | 无 | `tests/test_tool_registry.py` |
| `TOOL_REGISTRY_DUPLICATE` | Tool Registry/startup | registration | ToolRegistry.register | 同 canonical Tool name 第二次注册 | startup fail，保留 original binding（无 last-write-wins） | not started | safe startup error | 移除重复注册定义后重启 | 无 | `tests/test_tool_registry.py` |
| `TOOL_REGISTRY_FROZEN` | Tool Registry/startup | freeze 后 mutation | ToolRegistry | freeze 后调用 `register()` | fail closed；不接受 ignore/overwrite/queue | not started | safe internal/startup error | 修正装配顺序（先注册后 freeze） | 无 | `tests/test_tool_registry.py` |
| `TOOL_REGISTRY_NOT_FROZEN` | Tool Registry/startup | freeze 前 read | ToolRegistry | freeze 前调用 read API（resolve/require/registrations/descriptors/contains） | fail closed；不泄漏 partially populated Registry | not started | safe internal error | 修正装配顺序（先 freeze 后注入） | 无 | `tests/test_tool_registry.py` |
| `TOOL_NOT_REGISTERED` | Tool Registry/internal | trusted lookup | ToolRegistry.require | trusted internal 请求未注册 Tool | fail closed（不静默降级为 no-tool） | not started | safe internal error（不向用户暴露 planner hallucination） | 修复调用方/装配引用 | 无 | `tests/test_tool_registry.py` |
| `TOOL_PERMISSION_DENIED` | Tool Governance | static permission | ToolGovernanceService.authorize_tool → AgentRouter boundary | principal 真实存在但不在该 Tool 的 allowed Agent 集合 | 不重试 planner / 不换 Tool / 不跨 Runtime fallback | not started（build/spec/execute/invoke 均 0；TOOL_STARTED=0） | 固定中文 safe denial（不含 principal/args/path） | 调整 ToolPolicyCatalog allowed set 后重启 | 无 | `tests/test_tool_governance.py` |
| `TOOL_APPROVAL_REQUIRED` | Tool Governance | invocation approval | ToolGovernanceService.evaluate_invocation → AgentRouter boundary | effective risk >= policy threshold（HIGH）且无 approval evidence | 无 run-scoped controller / evidence 无法可靠发布时 terminal pre-execution denial；有 controller 时进入 run-scoped HITL wait（Step WAITING_FOR_APPROVAL） | not started（build/spec 已完成，execute/invoke 0；state_store 无变更；TOOL_STARTED=0） | 固定中文 safe denial | 无 controller 装配时需调整 policy/architecture；HITL path 见 WP1 | 无 | `tests/test_tool_governance.py` |
| `TOOL_APPROVAL_REJECTED` | Tool Approval | REJECT decision | ToolApprovalController / executor | 人类 REJECT（或等效 typed domain command） | Step WAITING_FOR_APPROVAL → FAILED；zero resource authorization / ToolExecution / TOOL_STARTED；不等价 cancel Run | not started（mutation 0；TOOL_STARTED=0） | Step error_code 固定 `TOOL_APPROVAL_REJECTED` | 由 DAG semantics 决定依赖与 Run 终态 | Step FAILED / STEP_COMPLETED | `tests/test_tool_approval_router_integration.py`、`tests/test_tool_approval_runtime_e2e.py` |
| `APPROVAL_UNKNOWN` | Tool Approval | command | ToolApprovalController / RunRegistry | active Run 下未知 approval_id（command correlation 为 `run_id + approval_id + invocation_binding_digest`，不接受 raw invocation_id） | typed non-mutating command result | no state change | safe internal code | 检查 approval_id 与 stream 事件回执 | ApprovalCommandResult / HTTP 404 | `tests/test_tool_approval_controller.py`、`tests/test_tool_approval_http_api.py` |
| `APPROVAL_UNKNOWN_RUN` | Tool Approval | command | ToolApprovalController / RunRegistry | run_id 与 controller 不一致 | typed non-mutating command result | no state change | safe internal code | 检查 run 身份 | ApprovalCommandResult / HTTP 404 | `tests/test_tool_approval_controller.py` |
| `APPROVAL_RUN_INACTIVE` | Tool Approval | command/claim | RunRegistry / ToolApprovalController | missing active handle / Run 已终结（含 disconnect、deadline 后 handle 注销） | typed inactive result；late approve 零执行；不从 Journal 恢复 | no state change | safe internal code | inspect run terminal | ApprovalCommandResult / HTTP 410 | `tests/test_tool_approval_controller.py`、`tests/test_tool_approval_http_api.py` |
| `APPROVAL_INVALIDATED` | Tool Approval | command | ToolApprovalController | decision 作用在已 invalidated（cancel/timeout）的 request 上；controller 已 close 的 transport race 亦投影为该码 | typed non-mutating；零执行；response 保留 effective_status=INVALIDATED_* | no state change | safe internal code | 检查 Run terminal / 事件流 | ApprovalCommandResult / HTTP 410 | `tests/test_tool_approval_controller.py`、`tests/test_tool_approval_http_api.py` |
| `APPROVAL_INVALID_STATE` | Tool Approval | command | ToolApprovalController | controller/step 状态不允许操作 | typed non-mutating / fail closed | no execution | safe internal code | inspect controller/loop state | ApprovalCommandResult | `tests/test_tool_approval_controller.py` |
| `APPROVAL_BINDING_MISMATCH` | Tool Approval | decide/claim | ToolApprovalController | decide command 携带的 `invocation_binding_digest` 与 frozen `ApprovalRequest.invocation_binding_digest` 不一致，或 claim invocation 与 request binding 不一致 | typed non-mutating；approval A 不能授权 invocation B | no state change / no execution | safe internal code | 使用原 immutable invocation / stream 回执中的 binding digest | ApprovalCommandResult / HTTP 409 | `tests/test_tool_approval_controller.py`、`tests/test_tool_approval_http_api.py` |
| `APPROVAL_DUPLICATE_INVOCATION` | Tool Approval | create | ToolApprovalController | 同一 invocation 已有 active approval | 拒绝创建第二个 active approval | no second pending | safe internal code | 检查既有 approval | ApprovalError | `tests/test_tool_approval_controller.py` |
| `APPROVAL_ALREADY_DECIDED` | Tool Approval | decide | ToolApprovalController | request 已有首次有效决定 | 返回既有 effective decision（idempotent） | no re-publish / no re-wake / no re-claim | safe internal code | 读取 effective status | ApprovalCommandResult | `tests/test_tool_approval_controller.py` |
| `APPROVAL_DECISION_CONFLICT` | Tool Approval | decide | ToolApprovalController | APPROVE 与 REJECT 竞争，非首胜方 | typed conflict；不改变首个 decision | no state change | safe internal code | 读取 effective status | ApprovalCommandResult | `tests/test_tool_approval_controller.py` |
| `APPROVAL_CONTROLLER_CLOSED` | Tool Approval | lifecycle | ToolApprovalController | controller 已在 Run terminal close 后收到请求 | fail closed | no new pending | safe internal code | 检查 Run 是否已终结 | ApprovalError | `tests/test_tool_approval_controller.py` |
| `APPROVAL_JOURNAL_UNAVAILABLE` | Tool Approval | decide | ToolApprovalController | 无 step emitter / journal 可用 | fail closed；approve 不成为 execution authorization | tool 不执行 | safe internal code | 检查事件通道装配 | ApprovalCommandResult | `tests/test_tool_approval_controller.py` |
| `APPROVAL_CLAIM_NOT_APPROVED` | Tool Approval | claim | ToolApprovalController | claim 前 request 未 APPROVED（REJECT/INVALIDATED） | typed non-mutating；零执行 | no claim / no execution | safe internal code | 检查 decision status | ApprovalCommandResult | `tests/test_tool_approval_controller.py` |
| `APPROVAL_CLAIM_ALREADY_EXECUTED` | Tool Approval | claim | ToolApprovalController | claim 已成功（EXECUTION_CLAIMED）再次 claim | 拒绝第二次 claim | single claim exactly-once | safe internal code | 已执行事实不可撤销 | ApprovalCommandResult | `tests/test_tool_approval_controller.py` |
| `APPROVAL_CLAIM_BINDING_MISMATCH` | Tool Approval | claim | ToolApprovalController | claim invocation 与 request binding 不一致 | typed non-mutating；零执行 | no execution | safe internal code | 使用原 invocation | ApprovalCommandResult | `tests/test_tool_approval_controller.py` |
| `APPROVAL_STATE_TRANSITION_FAILED` | Tool Approval | state | ToolApprovalController / AgentStateMachine | approval 无法安全推进 Step 状态 | fail closed；零执行 | no execution | safe internal code | 检查 Step/StateMachine 状态 | ApprovalCommandResult | `tests/test_tool_approval_controller.py` |
| `APPROVAL_PUBLICATION_FAILED` | Tool Approval | journal | ToolApprovalController | Requested/Decided evidence 无法可靠 publish | fail closed；不进入 wait / 不成为 execution authorization | tool 不执行 | safe internal code | 检查 Journal/Channel | ApprovalError / ApprovalCommandResult | `tests/test_tool_approval_controller.py` |
| `TOOL_GOVERNANCE_UNKNOWN_PRINCIPAL` | Tool Governance | static permission | ToolGovernanceService.authorize_tool | principal_agent_id 不在 AgentRegistry | fail closed；不 build/execute | not started | 固定中文 safe denial（不泄漏 raw principal） | 修复执行 Agent 引用 | 无 | `tests/test_tool_governance.py` |
| `TOOL_GOVERNANCE_POLICY_MISSING` | Tool Governance | static permission / runtime defense | ToolGovernanceService（Catalog.find） | registered Tool 缺 policy（正常 startup 应已被 coverage 校验阻止） | fail closed；绝不 implicit allow | not started | 固定中文 safe denial | 补 policy 后重启 | 无 | `tests/test_tool_governance.py` |
| `TOOL_RISK_UNCLASSIFIED` | Tool Governance | invocation risk | ToolGovernanceService.evaluate_invocation | 未识别 dynamic `side_effect_kind + idempotency` 组合 | fail closed；不猜 risk、不执行 | not started（execute/invoke 0） | 固定中文 safe denial | 若需支持该组合，先经 Architecture Decision 扩展映射 | 无 | `tests/test_tool_governance.py` |
| `TOOL_GOVERNANCE_INVALID` | Tool Governance/startup | construction/validation | ToolPolicyCatalog / ToolPolicy / ToolGovernanceService | policy 引用未注册 Tool 或未知/未启用 Agent、allowed set 为空、非法 risk fact / approval rule、context 字段非法 | startup fail（`RuntimeInitializationError("tool_governance")` 包装），never READY | not started | safe startup error | 修复 policy 定义/装配后重启 | 无 | `tests/test_tool_governance.py`、`tests/test_startup_configuration.py` |
| `TOOL_GOVERNANCE_DUPLICATE` | Tool Governance/startup | registration | ToolPolicyCatalog.register | 同 canonical Tool name 第二次 policy 注册 | startup fail；保留 original policy（无 last-write-wins） | not started | safe startup error | 移除重复 policy 后重启 | 无 | `tests/test_tool_governance.py` |
| `TOOL_GOVERNANCE_NOT_FROZEN` | Tool Governance/startup | freeze 前 read | ToolPolicyCatalog | freeze 前调用 find/policies/contains | fail closed；不读取 partially built catalog | not started | safe internal/startup error | 修正装配顺序（先 freeze 后注入） | 无 | `tests/test_tool_governance.py` |
| `TOOL_GOVERNANCE_FROZEN` | Tool Governance/startup | freeze 后 mutation | ToolPolicyCatalog | freeze 后调用 register() | fail closed；不修改既有 policy | not started | safe internal/startup error | 修正装配顺序（先注册后 freeze） | 无 | `tests/test_tool_governance.py` |
| `EVENT_ID_CONFLICT` | Journal | append | RunEventJournal | same event id changed content | never retry business | committed record authoritative | internal/report | investigate corruption/identity | journal health | `test_event_journal.py` |
| `SEQUENCE_CONFLICT` | Journal | append/read | RunEventJournal | sequence reused with different event | never reuse sequence | preserve existing record | internal/report | stop run/release | journal/recovery status | `test_event_journal.py` |
| `OUT_OF_ORDER` | Journal/Consumer | append/consume | Journal/consumer | non-monotonic sequence | no business replay | preserve committed prefix | internal/report | inspect sequence owner | journal/consumer health | `test_event_journal.py` |
| `RUN_ALREADY_TERMINAL` | Journal | append | RunEventJournal | event after terminal | never append second terminal | terminal remains authority | internal/report | investigate producer | journal terminal invariant | `test_event_journal.py` |
| `JOURNAL_APPEND_FAILED` | Journal/Event | append | RunEventJournal | append backend/encoding failure | do not publish as committed | business may already have run | safe transport/report | inspect partial publication | journal failure counter | `test_event_journal_integration.py::test_channel_failure_does_not_repeat_committed_business_work` |
| `JOURNAL_CORRUPTED` | Journal/Recovery | verify | RunEventJournal | digest/content invalid | never treat as empty tail | evidence corrupted | report only | preserve original and escalate | RecoveryStatus.CORRUPTED | `test_recovery_tail_corruption.py` |
| `SNAPSHOT_ID_CONFLICT` | Snapshot | save | SnapshotStore | same id changed content | no overwrite/retry | existing snapshot authoritative | report only | preserve both evidence references | snapshot error | `test_snapshot_store.py` |
| `SNAPSHOT_CORRUPTED` | Snapshot/Recovery | read | SnapshotStore | digest/integrity invalid | no automatic recovery | evidence corrupted | report only | preserve original and escalate | RecoveryStatus.CORRUPTED | `test_snapshot_corruption.py` |
| `SNAPSHOT_SCHEMA_UNSUPPORTED` | Snapshot/Recovery | read | SnapshotStore/Validator | unknown schema | capability unsupported | no writeback | report only | use compatible reader | RecoveryStatus.INCOMPATIBLE_SCHEMA | `test_recovery_version_compatibility.py` |
| `SNAPSHOT_STORE_FAILED` | Snapshot | I/O | SnapshotStore | store operation failed | only retry when evidence says not persisted | inspect publication evidence | report only | inspect persisted/partial flags | snapshot publication evidence | `test_snapshot_partial_persistence.py` |
| `TOOL_OUTCOME_UNKNOWN` | Recovery | validation | RecoveryValidator | Tool started without authoritative completion | no automatic Tool call | manual reconciliation required | assessment only | follow recovery runbook | RecoveryReason/status | `test_recovery_tool_completion_gap.py` |
| `TOOL_EVIDENCE_INSUFFICIENT` | Recovery | validation | RecoveryValidator | persisted evidence cannot prove outcome | no automatic retry | manual/insufficient | assessment only | external authoritative reconciliation | RecoveryReason/status | `test_recovery_tool_completion_gap.py` |
| `RECOVERY_VALIDATION_FAILED` | Recovery | validation | RecoveryValidator | validator did not complete | no replay/resume | no business mutation | assessment only | inspect snapshot/journal safely | RecoveryStatus.FAILED | `test_recovery_fault_injection.py` |
| `OBSERVABILITY_RECORD_FAILED` | Observability | record | RuntimeObservabilityDispatcher | diagnostic enqueue/project failed | never rerun business | business authority unchanged | health only | inspect health/checkpoint | record_failures/last_safe_error_code | `test_observability_fault_injection.py` |
| `OBSERVABILITY_FLUSH_FAILED` | Observability | shutdown flush | RuntimeObservabilityDispatcher | flush fault | may retry shutdown operation, not business | business authority unchanged | health/report | inspect pending diagnostics | flush_failures | `test_observability_flush_fault.py` |
| `OBSERVABILITY_FLUSH_TIMEOUT` | Observability | shutdown flush | RuntimeObservabilityDispatcher | bounded flush expired | no business replay | diagnostics may remain pending | health/report | retain degraded status | flush_failures | `test_observability_flush_fault.py` |
| `TRACE_SPAN_END_FAILED` | Trace | span end | SpanRecorder | span end recording failed | never rerun business | business authority unchanged | health only | inspect trace health | end_failures/last_safe_error_code | `test_trace_lifecycle_fault.py` |
| `TRACE_FLUSH_FAILED` | Trace | shutdown flush | SpanRecorder/services | trace flush failed | no business replay | diagnostic degraded | health/report | inspect trace backend | flush_failures | `test_trace_lifecycle_fault.py` |
| `LEGACY_TOOL_INVOCATION_FAILED` | Legacy compatibility | tool adapter | LegacyToolAdapter | legacy invocation raised | not a Runtime fallback signal | evidence limited to Legacy path | safe code | assess before any new request | legacy error result | `test_tool_adapters.py` |
| `FINAL_OUTPUT_DELIVERY_FAILED` | Runtime/Output delivery | final publish | OutputGate | OUTPUT_DELTA failed before journal append | never retry output; Step stays SUCCEEDED | no user-visible text event | terminal safe code | inspect gate/delivery report | run terminal error | `tests/test_step_completion_delivery.py::test_final_step_stays_succeeded_on_delivery_failure` |
| `FINAL_OUTPUT_DELIVERY_UNKNOWN` | Runtime/Output delivery | final publish | OutputGate/EventChannel | OUTPUT_DELTA journaled but enqueue failed | never retry output; outcome unknown | may be partially persisted | terminal safe code | inspect Journal vs channel | run terminal error | `tests/test_partial_publication_sequence.py::test_partial_persisted_output_consumes_sequence_and_fails_unknown` |
| `OUTPUT_GATE_DUPLICATE_ATTEMPT` | Runtime/Output delivery | final publish | OutputGate | duplicate publish attempt after terminal state | fail closed; no second OUTPUT | gate state never rewound | internal/report | do not retry; inspect completion report | gate state | `tests/test_output_gate.py::test_duplicate_after_published_fails_closed` |
| `FINAL_OUTPUT_MEMORY_COMMIT_FAILED` | Runtime/Memory | delivered commit | RunFinalMemoryWriter | delivered final Memory write failed | never resend delivered text | delivered fact preserved | terminal safe code | reconcile Memory separately | run terminal error | `tests/test_final_memory_boundary.py` |
| `PLANNING_FAILED` | Runtime/Planning | planning | RunCoordinator/PlanResolver | planning schema/compile/model failed | no Core fallback; new request after review | no Plan/Step started | terminal safe code | inspect planning span/Journal | planning total/duration | `tests/test_dynamic_planning_lifecycle.py` |
| `AGENT_STEP_FAILED` | Runtime/Step | execution | ParallelExecutor/Driver | specialist execution failed | fail closed; blocked propagation | no result committed | terminal safe code | inspect step span/safe error | step metrics | `tests/test_multi_agent_execution.py` |
| `MODEL_SELECTION_BUDGET_UNAVAILABLE` | Runtime/Step | execution | ParallelExecutor/ModelSelection | 固定映射 budget_unavailable、forced_remote_budget_unavailable、forced_profile_budget_unavailable | 原失败终态不变 | 不启动本次模型调用 | 原 Step.safe_error / STEP_COMPLETED | 不记录原异常字符串；未知原因仍走通用错误 | 无新增指标 | `tests/test_ci_targeted_remediation.py` |
| `SYNTHESIS_FAILED` | Runtime/Synthesis | execution | SynthesisAgentAdapter | synthesis model/result failed | no partial fallback | no final output | terminal safe code | inspect synthesis span | runtime_synthesis_total | `tests/test_synthesis_adapter.py` |
| `REQUIRED_DEPENDENCY_FAILED` | Runtime/Dependency | scheduling | RunCoordinator | required producer failed/blocked | no degrade; BLOCKED propagation | consumer not invoked | terminal safe code | inspect step states | step metrics | `tests/test_plan_graph.py` |
| `STEP_RESULT_INVALID` | Runtime/Step | completion | StepResultCommitter | result invalid vs claim/Plan | duplicate/late rejected | no store write | internal/report | inspect claim/result identity | completion report | `tests/test_step_completion.py` |
| `STEP_COMPLETION_EVENT_FAILED` | Runtime/Event | completion event | StepResultCommitter | STEP_COMPLETED publication failed | no business replay | Store/Step committed | report only | inspect Journal vs channel | event health | `tests/test_step_completion.py` |
| `RUNTIME_TERMINAL_PUBLICATION_FAILED` | Runtime/Event | terminal publication | RunCoordinator | terminal event publication failed | no second terminal | run state already terminal | report only | inspect Journal/terminal | terminal error | `tests/test_event_partial_publication.py` |
| `FINAL_OUTPUT_JOURNAL_FACT_MISSING` | Recovery/Delivery | validation | RecoveryValidator | final Step SUCCEEDED without OUTPUT journal fact | UNSUPPORTED; do not assume not delivered | no replay/rewrite | assessment only | inspect Journal completeness | RecoveryStatus.UNSUPPORTED | `tests/test_recovery_delivery_boundary.py` |
| `FINAL_OUTPUT_MEMORY_COMMIT_UNKNOWN` | Recovery/Memory | validation | RecoveryValidator | DELIVERED known, Memory commit unknown | no auto rewrite; manual coordination | prevent duplicate exchange | assessment only | manual/upper-layer coordination | RecoveryReason | `tests/test_recovery_delivery_boundary.py` |
| `MEMORY_COMMITTED_WITHOUT_TERMINAL` | Recovery/Memory | validation | RecoveryValidator | Memory committed but terminal missing | no rewrite, no re-output | preserve committed exchange | assessment only | reconcile terminal separately | RecoveryReason | `tests/test_recovery_delivery_boundary.py` |
| `POST_PLAN_BINDINGS_NOT_RECOVERABLE` | Recovery/Planning | validation | RecoveryValidator | post-plan run needs unp persisted bindings | fail closed; no resume | bindings not persisted | assessment only | do not resume dynamic run | RecoveryReason | `tests/test_recovery_delivery_boundary.py` |
| `PLANNING_MODEL_FAILED` | Runtime/Planning | planning | PlanResolver | planner model call failed | no Core fallback; new request after review | no Plan/Step started | terminal safe code | inspect planning span/Journal | planning total/duration | `tests/test_stage2_5_wp6_planning_faults.py::test_planning_resolve_injected_fault_is_planning_failed` |
| `PLANNER_TIMEOUT` | Runtime/Planning | planning | RunCoordinator | planner independent cap elapsed | distinct from Run deadline | no Plan/Step started | terminal safe code | inspect planner timeout metric | planning total/duration | `tests/test_dynamic_planning_lifecycle.py::test_independent_planner_timeout_maps_to_planning_failed` |
| `PLANNER_SCHEMA_INVALID` | Runtime/Planning | parser | StrictPlanningDecisionParser | planner output not valid JSON/schema | no Core fallback | no Plan/Step started | terminal safe code | inspect planner output contract | planning total | `tests/test_multi_agent_planning.py` |
| `PLANNER_FIELD_FORBIDDEN` | Runtime/Planning | parser | StrictPlanningDecisionParser | planner declared forbidden runtime field | no Core fallback | no Plan/Step started | terminal safe code | inspect planner output contract | planning total | `tests/test_multi_agent_planning.py` |
| `PLANNER_DECISION_UNKNOWN` | Runtime/Planning | parser | StrictPlanningDecisionParser | planner decision enum unknown | no Core fallback | no Plan/Step started | terminal safe code | inspect planner output contract | planning total | `tests/test_multi_agent_planning.py` |
| `PLANNER_SCHEMA_VERSION_UNSUPPORTED` | Runtime/Planning | parser | StrictPlanningDecisionParser | planner schema version unsupported | no Core fallback | no Plan/Step started | terminal safe code | upgrade planner contract | planning total | `tests/test_multi_agent_planning.py` |
| `OPTIONAL_DEPENDENCY_UNSUPPORTED` | Runtime/Planning | parser/compiler | PlanResolver/PlanCompiler | planner or plan declared optional edge | fail closed; MVP required-only | compile rejected | terminal safe code | do not degrade dependencies | planning total | `tests/test_multi_agent_planning.py` |
| `PLANNING_MODEL_REQUIRED` | Runtime/Planning | planning | PlanResolver | request needs planner model but none configured | no Core fallback | no Plan/Step started | terminal safe code | fix assembly | planning total | `tests/test_multi_agent_planning.py` |
| `POST_PLAN_PRE_EXECUTION_CHECKPOINT_FAILED` | Runtime/Planning/Checkpoint | checkpoint | RunCoordinator/CheckpointCoordinator | POST_PLAN checkpoint not persisted | fail closed; no execution without checkpoint | no Step started | terminal safe code | inspect snapshot publication evidence | snapshot health | `tests/test_stage2_5_wp6_planning_faults.py::test_post_plan_checkpoint_failure_fails_closed` |
| `COORDINATOR_INFRASTRUCTURE_ERROR` | Runtime/Coordinator | infrastructure | RunCoordinator | unclassified infrastructure failure | no business replay | plan fact may be frozen | terminal safe code | inspect Journal/terminal facts | terminal error | `tests/test_stage2_5_wp6_planning_faults.py::test_plan_created_publication_failure_has_no_steps` |
| `STEP_RESULT_PREPARE_FAILED` | Runtime/Step | store prepare | StepResultCommitter/StepResultStore | write_prepared failed or result over capacity | fail closed; producer Step FAILED | no Store entry | internal/report | inspect result size/identity | completion report | `tests/test_stage2_5_wp6_execution_faults.py::test_store_write_prepared_failure_fails_closed` |
| `STEP_RESULT_COMMIT_FAILED` | Runtime/Step | store readable | StepResultCommitter/StepResultStore | mark_readable failed | no output publish; Step stays SUCCEEDED | PREPARED entry only | internal/report | inspect Store entry state | completion report | `tests/test_stage2_5_wp6_execution_faults.py::test_mark_readable_failure_keeps_final_succeeded` |
| `STEP_RESULT_DUPLICATE_COMMIT` | Runtime/Step | completion guard | StepResultCommitter | duplicate completion callback | reject; never second OUTPUT | once-write preserved | internal/report | inspect completion report | completion report | `tests/test_step_completion.py::test_duplicate_commit_is_rejected` |
| `STEP_RESULT_LATE_COMMIT` | Runtime/Step | completion guard | StepResultCommitter | completion after Store seal/clear | reject late result | no late write | internal/report | inspect worker lifecycle | completion report | `tests/test_step_completion.py::test_late_commit_after_seal_is_rejected` |
| `OUTPUT_GATE_INTERNAL_STEP` | Runtime/Output delivery | authorize | OutputGate | INTERNAL Step attempted publish | reject; never user text | gate untouched | internal/report | inspect output_policy | gate state | `tests/test_output_gate.py::test_internal_step_is_rejected` |
| `OUTPUT_GATE_NOT_FINAL` | Runtime/Output delivery | authorize | OutputGate | non-unique final source attempted publish | reject | gate untouched | internal/report | inspect Plan final set | gate state | `tests/test_output_gate.py` |
| `OUTPUT_GATE_STEP_NOT_SUCCEEDED` | Runtime/Output delivery | authorize | OutputGate | final Step not SUCCEEDED yet | reject | gate untouched | internal/report | inspect Step state | gate state | `tests/test_output_gate.py::test_step_not_succeeded_is_rejected` |
| `OUTPUT_GATE_STORE_NOT_READABLE` | Runtime/Output delivery | authorize | OutputGate | final Store entry not READABLE | reject | gate untouched | internal/report | inspect Store entry | gate state | `tests/test_output_gate.py::test_store_not_readable_is_rejected` |
| `OUTPUT_GATE_STORE_SEALED` | Runtime/Output delivery | authorize | OutputGate | Store sealed before publish | reject | gate untouched | internal/report | inspect Run terminal | gate state | `tests/test_output_gate.py::test_store_sealed_is_rejected` |
| `OUTPUT_GATE_RUN_NOT_ACTIVE` | Runtime/Output delivery | authorize | OutputGate | Run no longer active | reject | gate untouched | internal/report | inspect Run status | gate state | `tests/test_output_gate.py::test_run_not_active_is_rejected` |
| `DUPLICATE_EXCHANGE` | Runtime/Memory | exchange idempotency | MemoryManager | same run/exchange already committed | reject; never re-send user text | committed exchange preserved | internal/report | inspect exchange table | Memory health | `tests/test_final_memory_atomicity.py::test_atomic_exchange_commits_both_or_nothing` |
| `MEMORY_EXCHANGE_FAILED` | Runtime/Memory | exchange transaction | MemoryManager | exchange transaction failed | no auto retry inside Run | rollback leaves no half exchange | internal/report | reconcile Memory separately | Memory health | `tests/test_stage2_5_wp6_memory_faults.py::test_memory_exchange_faults_fail_run_without_resend` |
| `MEMORY_EXCHANGE_INVALID_ARGUMENT` | Runtime/Memory | exchange validation | MemoryManager | exchange arguments invalid | reject before transaction | no write | internal/report | inspect caller | Memory health | `tests/test_final_memory_atomicity.py` |
| `CLIENT_DISCONNECTED` | Cancellation | planning/execution | RunCoordinator | client disconnect observed | no auto resume | cooperative cancel | terminal safe code | allow new request | cancellation reason | `tests/test_stage2_5_wp6_planning_faults.py::test_client_disconnect_during_planning_is_cancelled` |
| `SERVER_SHUTDOWN` | Cancellation | planning/execution | RunCoordinator | server shutdown cancel | bounded cleanup follows | cooperative cancel | terminal safe code | inspect ShutdownReport | cancellation reason | `tests/test_stage2_5_wp6_planning_faults.py::test_shutdown_during_planning_is_cancelled` |
| `REQUEST_CANCELLED` | Cancellation | planning/execution | RunCoordinator | user request cancel | no auto resume | cooperative cancel | terminal safe code | allow new request | cancellation reason | `tests/test_dynamic_planning_lifecycle.py::test_user_cancellation_during_planning_is_not_planning_failed` |

## Phase9 MCP Integration Codes（WP1/WP2/WP3）

MCP boundary 的 safe codes 只表达 MCP boundary 失败事实（config / transport /
protocol / discovery / registration / runtime adapter），全部 content-free：
不携带 raw server payload、command、arguments、stderr、session token 或路径。
它们不改变 Tool Runtime 的 timeout/cancellation/retry authority；typed tool
failure 的 category 归属与 retry disposition 仍由既有 `ToolExecutionService`
和 `ToolExecutionSpec` 拥有。

### Boundary exception codes（`mcp/errors.py` 类级 `safe_error_code`）

| Code | Phase | Owner | Trigger | Retry / fallback | Side effect | Evidence |
| --- | --- | --- | --- | --- | --- | --- |
| `MCP_BOUNDARY_ERROR` | any | `mcp/` boundary | 未细分的 MCP boundary 失败基类 | 无自动 retry | not started（discovery/registration 阶段） | typed exception safe code |
| `MCP_CONFIG_INVALID` | startup config | `mcp/config.py` load | 配置文件缺失/非 JSON/schema/字段/数量边界非法（startup fatal） | restart after fix | not started | safe reason detail（`config_file_unavailable`/`unknown_field`/`tool_local_name_duplicate` 等） |
| `MCP_TRANSPORT_ERROR` | transport | `mcp/client.py` | 未细分的 stdio transport 失败基类 | 无 retry/reconnect | attempt evidence 决定 | typed exception safe code |
| `MCP_SERVER_UNAVAILABLE` | transport / startup | `mcp/client.py` spawn、`mcp/discovery.py` | 子进程 spawn 失败或 discovery 期间 transport 不可用 | discovery 降级 `DISCOVERY_FAILED`；运行期 adapter → typed INTERNAL failure | not started / evidence 决定 | discovery result safe code / tool failure |
| `MCP_TRANSPORT_TIMEOUT` | transport / startup | `mcp/client.py` | initialize/tools/list/connect 等有界 IO 超时；运行期 `tools/call` 请求超时（connection 标记 broken，不重连） | discovery 降级；运行期 → `ToolErrorCategory.TIMEOUT`，retry 由既有 policy 决定 | mutation 且 attempt 已 start → UNKNOWN | tool failure safe code |
| `MCP_TRANSPORT_CLOSED` | transport / runtime | `mcp/client.py` | stdout EOF、连接已 broken、client 已 close | 无重连；后续调用持续 fail closed | evidence 决定 | tool failure safe code |
| `MCP_PROTOCOL_ERROR` | protocol | `mcp/client.py`、`mcp/models.py` | JSON-RPC/response/结果 形状非法（`malformed_json_line`、`error_response`、`tool_result_not_object`、embedded text resource 的 resource/text/URI/mimeType 非法或文本无法 UTF-8 encode 等） | fail closed | evidence 决定 | typed exception / tool failure |
| `MCP_PROTOCOL_VERSION_UNSUPPORTED` | startup handshake | `mcp/client.py` | server 返回非 `2025-06-18` protocolVersion | discovery 降级，不部分采纳 | not started | discovery result safe code |
| `MCP_CAPABILITY_MISSING` | startup handshake | `mcp/client.py` | server capabilities 缺少 `tools` | discovery 降级 | not started | discovery result safe code |
| `MCP_DISCOVERY_INVALID` | startup discovery | `mcp/client.py` `list_tools` | tools/list 页数/工具数/重复 remote name/非法 entry | 整个 server snapshot fail closed（零采纳） | not started | discovery result safe code |

### Registration / adapter safe codes（freeze 前与 invocation 期）

| Code | Phase | Owner | Trigger | 行为 |
| --- | --- | --- | --- | --- |
| `MCP_TOOL_POLICY_MISSING` | startup registration | `mcp/registration.py` | discovery 到的 remote tool 缺 operator mapping（或 config 无对应 server） | 该 server registration 整体 fail closed（零注册），startup 继续 |
| `MCP_TOOL_POLICY_INVALID` | startup registration | `mcp/registration.py` | mapping 字段无法映射到既有 `ToolPolicy`/`ToolExecutionSpec` enum | 同上 |
| `MCP_TOOL_RISK_UNCLASSIFIED` | startup registration | `mcp/registration.py` | `(risk_facts, side_effect_kind, idempotency)` 组合不在 Governance full-combination allowlist（`classify_full_risk_combination` 返回 None） | 同上（不产生“已注册但 invocation 时 DENY”的中间态） |
| `MCP_TOOL_NAME_COLLISION` | startup registration | `mcp/registration.py` | canonical local name 与 builtin 或其它 server 冲突 | 同上 |
| `MCP_TOOL_INPUT_SCHEMA_INVALID` / `MCP_TOOL_INPUT_SCHEMA_UNSUPPORTED` | startup registration | `mcp/registration.py` | inputSchema 非法 JSON object / type≠object | 同上 |
| `MCP_TOOL_DESCRIPTOR_INVALID` | startup registration | `mcp/registration.py` | `ToolDescriptor` 构造失败（safe-name/长度） | 同上 |
| `MCP_SESSION_UNAVAILABLE` | invocation | `mcp/adapter.py` | session resolver 返回 None / client closed / broken | typed INTERNAL tool failure，不执行 outbound call |
| `MCP_TOOL_REPORTED_ERROR` | invocation | `mcp/adapter.py` | server 返回 `isError=true` result | read-only → `OUTPUT_INVALID`（authoritative NOT_STARTED）；mutation → `SIDE_EFFECT_UNKNOWN`（retry OUTCOME_UNKNOWN）；raw remote body 不进入错误文本 |
| `MCP_TOOL_RESULT_UNSUPPORTED` | invocation | `mcp/adapter.py` | BlobResourceContents（含 text+blob 歧义形状）/ResourceLink/image/audio/unknown/structured-only 等不在 `TextContent` + `EmbeddedResource(TextResourceContents)` 子集内的合法结果 | typed `OUTPUT_INVALID` safe failure；mutation 且协议成功时副作用事实仍为 COMMITTED |

`MCP_SESSION_UNAVAILABLE`、`MCP_TOOL_REPORTED_ERROR`、`MCP_TOOL_RESULT_UNSUPPORTED`
经既有 `ToolExecutionError.safe_error_code` 通道进入 Tool failure
evidence；其 category/phase/side_effect_state 语义见 Phase9-WP2 Gate C/E
（`40_codex_mcp_runtime_final_confirmation.md`）。

## Stage6-WP4 Durable Job / Outbox Codes

| Code | Owner | Trigger | HTTP / publisher behavior |
| --- | --- | --- | --- |
| `JOB_NOT_FOUND` | `EvaluationJobService` | Job 不存在 | 隐藏 404 |
| `JOB_NOT_CANCELLABLE` | `EvaluationJobService` | 非 `QUEUED` Job 请求取消 | 409；不修改状态 |
| `JOB_STATE_CONFLICT` | `EvaluationJobService` | 条件状态迁移失败或第二个结果冲突 | 409 / typed worker failure；不生成第二 Result |
| `OUTBOX_CLAIM_CONFLICT` | Outbox repository | 保留的显式 claim 冲突分类；空 batch 不是错误 | 不发布、不改变 Job |
| `OUTBOX_STALE_CLAIM` | `OutboxPublisherService` | owner/token 不匹配或 lease 已过期 | 拒绝 mark/retry receipt；后续 event 继续处理 |
| `OUTBOX_PUBLISH_FAILED` | `OutboxPublisherService` | sink 失败或 payload digest 不匹配 | attempt + 1、数据库时间 backoff、清除 claim；at-least-once retry |

## Semantic Categories

- Retryable provider failure：仅 Model/Tool policy 明确允许且预算、deadline、幂等证据均允许时重试。
- Publication partially persisted：Journal 或 Snapshot evidence 显示 committed/partial 时禁止重做业务或自动重存。
- Outcome unknown / Manual reconciliation required：Tool/worker started 但 completion 不权威时人工对账。
- Capability unsupported / Evidence corrupted：fail closed，不升级写回，不当作空数据。
- Diagnostic degraded：Observability/Trace 失败不等于业务未执行。
- Shutdown deferred：保留 worker/resource 真值，不能强关 Model 或伪造 idle。

## Durable Agent Loop v1 内部停止码

下列细分码只属于 Loop aggregate/Evidence，不增加 Trace v2 字段或公共 `stop_reason` domain。

| 内部码 | 既有 Run 映射 |
| --- | --- |
| `LOOP_ITERATION_LIMIT`、`LOOP_BUDGET_EXHAUSTED` | FAILED / BUDGET_EXHAUSTED；预算维度、请求与剩余额度来自真实停止异常 |
| `LOOP_NO_PROGRESS`、`LOOP_REPEATED_ACTION` | FAILED / REPEATED_ACTION |
| `LOOP_DECISION_INVALID` | FAILED / UNHANDLED_ERROR；不接受动作、不做参数 repair |
| `LOOP_CONTEXT_EXHAUSTED` | FAILED / UNHANDLED_ERROR；不压缩或丢弃必需 transcript |
| `LOOP_PINNED_CONFIG_UNAVAILABLE` | FAILED / UNHANDLED_ERROR；不以当前配置猜测历史输入 |
| `LOOP_MODEL_RECOVERY_EXHAUSTED`、`LOOP_RESULT_UNAVAILABLE` | FAILED / UNHANDLED_ERROR；保留未知/缺失事实 |

审批与工具 UNKNOWN 等待抛内部 `LoopSuspended`，不是 Run terminal。取消和 deadline 仍由原 Owner 收口，已确认交付事实不会被取消抹除。

### Context Policy 的受控失败

| Code | 行为 |
| --- | --- |
| `CONTEXT_SNAPSHOT_UNAVAILABLE` | 新 Policy 所需接受 Snapshot 或绑定缺失/不一致；不回退旧路径。 |
| `CONTEXT_VALIDATION_FAILED` | 摘要格式、来源覆盖、mandatory、pair、角色或缩减目标验证失败；无 repair。 |
| `CONTEXT_BUDGET_UNCERTAIN` | 没有可靠完整请求计数/上界或完整 options Adapter 合同；不发新调用。 |
| `CONTEXT_COMPACTION_FAILED` | 有限压缩操作失败/额度不可用；不递归压缩。 |
| `LOOP_CONTEXT_EXHAUSTED` | 可靠硬窗口超限、无安全可压缩源或已完成一次拒绝重绑定后再次拒绝。 |

CAS/过期 parent/cursor/旧 generation 是内部拒绝，不能制造第二个 Run terminal。Token/cost/retry 仍用原 `BUDGET_EXHAUSTED`；取消/deadline 沿原映射，其余上述停止使用原 UNHANDLED_ERROR + safe code，不扩 Trace stop_reason。`CONTEXT_POLICY_INVALID` / `CONTEXT_COUNTING_MODE_INVALID` / `CONTEXT_FRAMING_INVALID` 是受信配置构造失败，不代表 Provider 错误。

## Scoped Memory 固定错误

| code | 行为 |
| --- | --- |
| MEMORY_PRINCIPAL_REQUIRED / MEMORY_SCOPED_ACCESS_REQUIRED | 缺可信身份或调用旧 agent-only PG API，拒绝读写 |
| MEMORY_ACCESS_DENIED / MEMORY_SCOPE_DENIED / MEMORY_PRIVATE_SCOPE_DENIED / MEMORY_PROJECT_GRANT_REQUIRED | 身份、Scope 或精确 action grant 不满足 |
| MEMORY_IDENTITY_CONFLICT / MEMORY_BINDING_CONFLICT | typed 身份与 Run/Session 或已有 Binding 冲突 |
| MEMORY_CONTEXT_REVOKED / MEMORY_CONTEXT_EXPIRED / MEMORY_CONTEXT_UNVERIFIABLE | 停止新使用，旧事实/UNKNOWN/receipt 保持原 Owner |
| MEMORY_VERSION_CONFLICT / MEMORY_OPERATION_CONFLICT / MEMORY_CORRECTION_DENIED | 拒绝 stale CAS、异内容 replay 或未授权更正 |
| MEMORY_ERASURE_SCOPE_UNSUPPORTED | ALL_COPIES 等模式在 mutation 前拒绝 |
| MEMORY_SOURCE_INVALID / MEMORY_PROVENANCE_UNSUPPORTED / MEMORY_DEPENDENCIES_UNVERIFIABLE / MEMORY_CAS_UNVERIFIABLE | 来源/候选/有界证明不足，fail closed |
| FORMATION_EXPLICIT_MUTATION_REQUIRED | 聊天 forget 不运行旧 agent/key 删除，使用 scoped mutation |
| MEMORY_GLOBAL_ACCESS_UNSUPPORTED | 旧全局 HTTP Memory/search 返回410 |

操作回执 VERSION_CONFLICT 是业务拒绝；UNKNOWN/PARTIAL 不是成功。完整边界见 [Scoped Memory Lifecycle v1](scoped_memory_lifecycle_v1.md)。

## CI 状态查询

| 代码 | 行为 |
| --- | --- |
| CI_STATUS_INPUT_INVALID | 可信查询与请求绑定不一致，或服务端查询模式/输入无效，拒绝准入 |
| CI_STATUS_SCOPE_DENIED | 当前人类身份、RUN 归属、有效期或 incident/execution 范围不允许读取；工具不返回业务正文 |
| CI_TOOL_INPUT_INVALID | 查询 Tool 参数不是空对象，调用前拒绝 |
| CI_STATUS_RESULT_INVALID | Service/Adapter 的状态结果不符合共同 Schema，拒绝成功输出 |

`CI_STATUS_ROUTE_INVALID` / `CI_STATUS_TRUSTED_BINDING_REQUIRED` / `CI_STATUS_DEFINITION_BINDING_INVALID` 是受信装配/恢复校验的内部异常原因；不作为新的公开 Runtime 错误码。Runtime 仍沿现有 Step/Tool 失败路径收敛；不把 REFUSAL 视作查询成功。

## v2 Batch / Handoff

### CI 调查动态停止

`LOOP_EVIDENCE_INSUFFICIENT`：到达最终生成预留边界但没有合法已读来源，不生成无来源报告。FINAL_ONLY 下仍请求 Tool/Handoff、越过生效轮次或把不足报告改成完整诊断，沿 `LOOP_DECISION_INVALID` 停止。原 `BUDGET_EXHAUSTED`、`LOOP_ITERATION_LIMIT`、`LOOP_CONTEXT_EXHAUSTED`、`DEADLINE_EXCEEDED` 不变，终结限制不授予额外额度。

`LOOP_ADAPTIVE_POLICY_INVALID`、`LOOP_ADAPTIVE_DECISION_INVALID`、`LOOP_ADAPTIVE_SOURCE_INVALID` 为持久配置、决定或来源绑定无效的内部拒绝原因；`LOOP_ADAPTIVE_DECISION_IMMUTABLE` 为数据库拒绝重写已冻结决定的原因。它们不成为新的业务成功状态或可忽略的恢复 fallback。

### 原有 Batch / Handoff 错误

LOOP_BATCH_MULTIPLE_WRITES / LOOP_BATCH_INCOMPLETE / LOOP_NOT_EXECUTED_UNPROVEN：拒绝不合法安排或不完整来源；LOOP_DECISION_INVALID 仍表示协议/工具整轮非法。DELEGATION_TARGET_DENIED / DELEGATION_MODEL_DENIED / DELEGATION_DEPTH_LIMIT / DELEGATION_COUNT_LIMIT：受信授权及有限树准入拒绝。DELEGATION_BUDGET_EXHAUSTED / DELEGATION_BUDGET_INFLIGHT / DELEGATION_STOP_UNPROVEN：原预算或停止证明不足。DELEGATION_OUTCOME_UNKNOWN：非终态等待，不补造失败。DELEGATION_RESULT_INVALID / DELEGATION_SOURCE_INVALID：拒绝错误来源。UNSUPPORTED_EXECUTION_POLICY：旧 Loop/Context/Memory Evidence 不支持 v2，不能送入旧 Go Gate。固定原因保持安全代码，不输出异常正文。

### 基带业务评价错误

`BASEBAND_SOURCE_DENIED` / `BASEBAND_SERVICE_REQUIRED`（403）：SERVICE 类型、可信项目或确切来源授权不符。`BASEBAND_INPUT_INVALID` / `BASEBAND_INPUT_BINDING_INVALID`（422）：冻结输入摘要或原执行 snapshot 不符。严格请求 Schema 失败返回 HTTP 422，不能提交 GT、报告正文或任意读取路径。

`BASEBAND_RULE_SELECTOR_INVALID` / `BASEBAND_AGENT_BINDING_INVALID` / `BASEBAND_AGENT_OWNER_INVALID` / `BASEBAND_AGENT_NOT_COMPLETE` / `BASEBAND_SEALED_REPORT_CHANGED`（422）：规则/Agent selector、归属、封存或执行事实不满足重验。诊断沿用 `CI_REPORT_IDENTITY_INVALID`、`CI_REPORT_RESULT_INVALID`、`CI_REPORT_SOURCE_INVALID`、`CI_REPORT_UNSUPPORTED`；这类错误不等于业务诊断正确。`INSUFFICIENT_EVIDENCE` 是 `baseband-diagnosis.v1` 的业务不可决值，与 Runtime UNKNOWN 无关。

`CI_REFERENCE_NOT_APPLICABLE`（422）：HUMAN `SELECT_BASEBAND_REFERENCE` 指定的有限参考不适用于当前软件、条件或输入；不得以预期 PASS 代替适用性校验。联合诊断 v2 继续使用上述来源错误；缺实际生效证据却确认迟应用、或无适用参考/一致生效证据却确认产品候选，返回 `CI_REPORT_UNSUPPORTED`。报告整体 `INSUFFICIENT_EVIDENCE` 可以同时包含某项 `CONFIRMED` 异常，不表示执行管道失败。

覆盖资产：`TEST_NOT_APPROVED`、`PLAN_VERSION_CONFLICT`、`REQUEST_CONFLICT`（409）拒绝未批准 Test、错误计划摘要及同准备 key 的不同意图；新请求的非法版本/值域/目标按 `FEATURE_INPUT_INVALID`（422）拒绝。`DAAS_CASE_REQUIRES_CI_ASSET_TRIGGER`（409）阻止 DAAS Test 进入旧 Buffer 执行入口。`COVERAGE_ASSET_TRIGGER_INVALID`、`COVERAGE_ASSET_REVISION_INVALID`、`COVERAGE_DERIVATION_INVALID`（409）拒绝缺少或错误的资产意图、非原批准状态和无原人工验证依据的派生；执行 key 不同意图仍为 `CI_REQUEST_CONFLICT`。`COVERAGE_SOURCE_DENIED`（403）、`COVERAGE_INPUT_INVALID`/`COVERAGE_BINDING_INVALID`（422）表示 SERVICE 来源授权、外层输入或封存绑定不符，不能将其评分为业务成功。


接口条件规划：`PLANNING_ONLY_NOT_EXECUTABLE`（409）拒绝把采纳的规划条件交给当前资产或 Buffer 执行。`PLANNING_REPORT_BINDING_INVALID` / `PLANNING_SEALED_REPORT_CHANGED` / `PLANNING_SOURCE_INVALID`（422）拒绝无法重验的封存来源；`AGENT_MEMORY_OWNER_INVALID` / `AGENT_FINAL_MODEL_SOURCE_INVALID` 拒收新方法中 Memory 或 FINAL 模型来源不符。来源认证错误不能改写为业务正确。
