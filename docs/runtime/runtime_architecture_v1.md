# LocalAgent Runtime Architecture v1

本文冻结阶段二第 25 天第一轮结束时的 Runtime 架构事实。它描述当前实现，不承诺未实现能力，也不替代各类型源码中的校验规则。

## 1. Composition Root

### Stage11 WP2 业务接入与绑定事实

生产业务入口为 `AgentApplicationService`；HTTP、Evaluation execution 和 Stage8
共享其解析路径。普通 execute/stream 通过 Run 级 Runtime Adapter 执行。生产
lifespan 注入 NativeRuntimeAdapter，由其调用同一个 ChatService 并投影原生事件和结果。
业务 Schema 校验留在应用服务，原生 Scope 继续持有执行、取消及持久终态。

`/api/runtime/execute` 和后台 `/api/v1/chat` 为 `core_router` 提供 OpenCode CLI 实例选择。
HTTP 入口先检查 Run `PROCESS` 权限，再用认证后的租户和用户 ID 匹配该实例的白名单。
应用服务复用输入校验和结果投影，`lifespan()` 为每个实例装配并关闭
独立的 HTTP 客户端，CLI 由实例部署方运行。Adapter 给每次执行创建独立 Session，
在后台执行时并发订阅 Legacy `/event`，核对 Session、父消息、助手消息与文本 Part。
应用服务将通过校验的输出和固定进度写入同一个 Client Feed。上游 SSE 结束后仍由同步
Prompt 响应或按关联查询的完整助手消息确认终态。HTTP 同步响应公开无正文的状态投影。

`external_runtime_runs` 保存外部 Run 归属、实例目标摘要、Session/Message 引用、观察状态和确认的终态。
External Run 接纳与 Native lease claim 共用 Run 级事务锁。Client Feed 的终态与外部确认状态同事务提交。
`/api/v1/chat` 在持久接纳后返回事件地址。Native v1 仅接纳尚未取得执行资格的 Run ID，保留派发前的取消意图。
现有取消路由记录持久意图并唤醒 `RunRegistry`，已派发的执行由 Adapter 调用原实例的 Session abort，
仅按关联中止消息确认终态。结果未知时，后台 Feed 发布 `run.observation_lost`，结果查询在原实例恢复后可重新确认。
重启后 `GET /api/v1/runs/{run_id}/result` 经 Run READ 授权按持久身份重读，可用的最终正文经过业务输出校验。

受信 DSH 实例沿同一执行入口、容量槽和 Run 事务锁接纳。每个 Run 启动一个容器内的 SDK 宿主，由公开 `HarnessClient` 启动固定版本 DSH。宿主初始化后先持久绑定新 Session，再取得一次派发权。正式 `messageId` 在 `session_prompt()` 返回后写入同一外部行。

DSH 的结果需要同一 Session 的正式输入、Turn 和已提交正文，并与有序 Session 事件及已稳定 idle 的完成语义对应。应用层校验业务 Schema 后，`ExternalRunRepository.finish()` 将有界正文、SHA-256、执行引用、正文 Feed 和成功终态同事务提交。已授权结果查询读取该确认记录。派发后缺乏可信终态时，观察状态为 `UNKNOWN`，原 Run 保留一次派发身份。

### 跨 Runtime 串行 Workflow

受信注册可声明 `SERIAL` 模式，固定两个有序步骤、Agent 版本、实例以及输入或结果绑定规则。Native 委派继续使用 `DELEGATION`。串行定义当前执行 OpenCode → Native，受信结果绑定按已实现的规则准出。`AFTER_STEP_OUTPUT` 当前用于 CI Artifact 交接，`BEFORE_STEP_DISPATCH` 及未知准出规则会拒绝执行。Workflow 首次创建时写入版本摘要，覆盖固定输入、结果绑定合同、外部运行配置及已配置的审批阶段。同版本摘要漂移会拒绝新建，已有运行续跑时会暂停。

认证 HUMAN 使用 `POST /api/v1/workflows/{workflow_id}/runs` 创建运行。请求体需要 UUID `request_id`，可提供 `expected_workflow_version`。同一租户、原发起人的重复请求返回已有运行，复用请求 ID 切换 Workflow 或版本返回冲突。同租户 owner / ADMIN 可用 `GET /api/v1/workflow-runs/{workflow_run_id}` 查询状态、步骤和子 Run ID，并向同路径下的 `/cancel` 提交取消。`/resume` 只接受原发起人重新认证后的请求。状态查询读取原 Run 的持久观察记录，结果正文沿原 Runtime 来源读取。

`WorkflowService` 在创建后台任务前获取共享 Run 容量。槽位不足时，未启动的 Workflow 保持持久 `PENDING`，原发起人可显式续跑。`WorkflowRepository` 在一个事务内写入步骤预留、子 Run 与会话归属。首次接纳在原 Run 锁下核对内部派发凭证及实际 Agent、版本、输入摘要、实例配置和发起人会话。重领未接纳的预留会替换凭证并复用原 Run ID。取消按 Workflow 行、子 Run 锁的顺序提交取消意图，已接纳时同时写入原 Run 的持久控制路径。已有 OpenCode 会话只按原绑定核查，`ACTIVE` 或 `UNKNOWN` 不重发 Prompt。Native 恢复仍由 `RecoveryCoordinator` 负责。工具对账和人工收口使用已接纳 Native Run 的原 fence 和 invocation 绑定。

Workflow 只有取得可信 Runtime 终态和可用结果引用才会推进。Native 使用关闭的 durable RunControl、对应的 Journal 终态和 Client Feed，OpenCode 使用原持久绑定的终态和助手消息身份。不确定结果可进入 `PAUSED`，已发起取消却缺少终态证据时保留 `CANCELLING`。应用关闭时等待 Workflow 任务退出后再释放 Runtime 资源，重启后需原发起人显式续跑才能派发新步骤。

`ci_artifact_handoff@1` 创建时另需 `incident_id`、`execution_id`，用当前发起人核对合成 CI 关联。第一步在受信本地 Workspace 中创建 `workflow-runs/<workflow_run_id>`，OpenCode 使用专属目录下固定的 `ci-execution.json`。Workflow 按原 Run 的实例、Session、父消息与最终助手消息重读完整 `ci-handoff.v1`，校验严格 JSON、UUID、固定产物路径及 `ci-execution-ref.v1` 文件。产物校验记录相对路径、大小、SHA-256、来源 Run 和步骤身份。

第一步准出事务同步持久化产物引用与后续 Native 实际输入及摘要。Native 输入的 `incident_id` 来自已验证的 OpenCode 正文，`execution_id` 来自同一份实际读取并散列的文件字节，`task_type` 固定为 `CI_EXECUTION_STATUS`。派发前重查原发起人的 CI 授权。Native 在原 Run advisory lock 内核对持久 producer、受信 Workspace 与实际文件，复核通过后才写首次 fence。产物失效时 Workflow 暂停并保留原预留 ID。已接纳 Run 按原恢复合同处理。CIStatus FAST_PATH 沿用原受治理 Tool，`ci-status.v1` 必须来自已校验的终态 Feed，两个业务 ID 必须对应冻结输入。

`ci_artifact_review@1` 采用相同 CI 输入和产物合同。首步业务准出时同事务写入冻结产物和 Native 输入，创建单个 `PENDING` 审批并进入 `WAITING_APPROVAL`。此时首步 Runtime 仍为 `SUCCEEDED`，下游无预留，后台任务退出并释放共享槽位。Workflow GET 显示审批状态、绑定摘要、上游步骤和冻结 CI 输入。

原发起人或同租户 HUMAN ADMIN 可通过 `POST /api/v1/workflow-runs/{workflow_run_id}/approvals/{approval_id}/decision` 提交一次 `APPROVE` 或 `REJECT`，可附 `binding_digest` 断言。批准只记录决定，等待原发起人重新认证并显式调用 `/resume`。拒绝将 Workflow 置为 `REJECTED`，保留真实上游结果。等待中取消会使待审项失效，已经批准的决定保留审计并随 Workflow 停止推进。Native 首次接纳在原 Run 锁内核对批准绑定及实际文件，批准消费与首次 fence 同事务提交。

startup 汇集 builtin、BusinessTool、MCP registrations 与可信
permission seeds，编译单一 AgentRegistry 后 freeze ToolRegistry。
`actual_allowed_tools` 同时约束 Governance、Discovery 和 toolset identity；MCP policy
不能在 compile 后扩权，当前 Run 的冻结 Tool snapshot 仍是额外执行限制。

公开 `delegation_allowed` 不依赖静态 Workflow 是否引用该 Agent。Plan 确定后、执行前，
RunContext 与 durable `resume_input.performer_identities` 固定 entry、delegated、synthesis
performers 的版本、toolset 和 Model/Retrieval/Memory binding；任一当前绑定漂移拒绝恢复。
BusinessTool 自动绑定身份限稳定函数的 module/qualname，其它 callable 必须声明安全
`handler_binding_id`，更换绑定时同步更换该标识。这不是完整代码 provenance。

结构化 ClientEventFeed 暂存候选，terminal 验证后准备稳定投影，原 PostgreSQL 事务 Owner
提交后才清理候选。回滚时同事件仍能幂等重写；delta 按事件 identity 去重。
普通文本仍增量交付，Runtime 内部 OUTPUT_DELTA、Journal 和 terminal Authority 不变。
缺失当前 performer binding metadata 的旧恢复输入 fail closed，不提供猜测迁移。

API 进程的生产 Composition Root 是 `server.py` 的 FastAPI `lifespan()`；独立
Publisher/Worker 进程分别拥有自己的最小 Composition Root（见 WP5 三进程边界）：

```text
Settings.load()
-> lifespan() 创建 Application 资源
   -> ToolRegistry：construct -> register_all_tools -> freeze -> 注入 AgentRouter
   -> ToolPolicyCatalog：construct -> register_default_tool_policies -> validate -> freeze
   -> ToolGovernanceService：唯一 invocation-time Authority -> 注入 AgentRouter
-> ApplicationRuntimeServices 收拢依赖与 close ownership
-> CoordinatedRuntimeFactory 创建每请求 CoordinatedRunScope
-> ChatService 只暴露 Coordinated Runtime 生产入口
-> /api/chat → AgentApplicationService → NativeRuntimeAdapter → ChatService
-> GracefulShutdownCoordinator 在 lifespan 退出时编排唯一 shutdown
```

### Stage6-WP5 三进程边界

WP5 将生产部署拆为 API、Transactional Outbox Publisher、Evaluation Worker 三个
独立进程。`server.py::lifespan()` 仍是 API 进程的 Composition Root；Publisher 与
Worker 各自拥有独立的 `Settings.load()`、PostgreSQL `Database` 生命周期及 Kafka
client 生命周期，不在 FastAPI startup background task 中运行。三者共享当前
canonical `core` service/repository contract：Publisher 只通过 `EventSink` 发布
Outbox，Worker 通过 PostgreSQL Job Authority、claim token/lease 与
`consumer_processed_events` 完成业务事务。Worker 的 `RuntimeEvaluationExecutor`
adapter 只调用现有 `ChatService.run_coordinated_agent` 边界，不引入第二 evaluator；
独立 Worker 入口复用 `server.lifespan(server.app)` 的 canonical composition context，
从 `app.state` 取得同一 `ChatService`、`EvaluationJobService` 与 `Database`，不启动
HTTP server、不创建第二个数据库池。Kafka offset 仅在 PostgreSQL commit 后显式同步
提交。

装配事实：

| 问题 | 冻结结论 |
|---|---|
| Runtime 路径 | `/api/chat` 经应用服务与 NativeRuntimeAdapter 使用 `ChatService` 的 Coordinated Runtime 入口 |
| Runtime 配置 | 不存在 Runtime mode 环境变量或请求级切换 |
| Production Runtime | `COORDINATED` |
| Legacy 启用 | 已删除；生产与测试入口均使用 Coordinated Runtime |
| 跨 Runtime fallback | 不存在；所选路径失败后只输出安全错误并收口 |
| Application services 装配 | 每个 FastAPI lifespan 一次 |
| Run 对象 | `CoordinatedRuntimeFactory.create_run_scope()` 每请求新建 Context/State/Ledger |
| Operation controller 缓存 | Application services 不缓存；Fault controller 仅由显式测试调用参数传入 |
| Application service 可见性 | `server.py::lifespan()` 仅发布到 `app.state.chat_service` 与 `app.state.runtime_services`；无模块级兼容句柄 |
| 测试 Fixture 进入生产装配 | 否；`ToolCompletionGapFixture` 已移到 `tests/_tool_completion_gap_fixtures.py` |
| 生产 FaultPlan 入口 | 无 Settings、环境变量、HTTP header/body、Prompt、Tool arguments 入口 |
| Tool 身份/描述/枚举/绑定来源 | `ToolRegistry`（APPLICATION_SCOPE；lifespan 内 populate + freeze 后注入 AgentRouter，运行期只读） |
| Tool 静态 policy 来源 | `ToolPolicyCatalog`（APPLICATION_SCOPE；lifespan 内 register_default_tool_policies + validate + freeze；任一校验失败 -> startup fail，never READY） |
| Tool governance authority | `ToolGovernanceService`（唯一 invocation-time Authority；仅解释 Catalog 与 `ToolExecutionSpec`；AgentRouter 只调用它） |
| Tool filesystem resource authority | `ResourceAuthorizationService`（APPLICATION_SCOPE；解释 frozen multiple read roots + frozen extractor catalog；仅覆盖 `list_files` / `analyze_excel`） |
| Shutdown owner | `GracefulShutdownCoordinator` |

依赖方向固定为：

```text
server / ChatService
  -> Runtime factory / application services
    -> coordinator / scheduler / executor
      -> model / tool / retrieval contracts
        -> event channel -> journal -> observability projections
        -> checkpoint -> snapshot store
recovery validator -> snapshot + journal (read only)
```

Observability、Trace、Report、RecoveryValidator 不反向修改 AgentState、Journal 或生命周期 owner。生产代码不得新增第二套手工 Coordinated 装配。

## 2. Scope Matrix

固定 scope 词汇：`APPLICATION_SCOPE`、`RUN_SCOPE`、`OPERATION_SCOPE`、`INVOCATION_SCOPE`、`ATTEMPT_SCOPE`、`COMPONENT_SCOPE`、`TEST_SCOPE`。

| 对象 | Scope | 创建者 | 关闭/终止 owner | 禁止行为 |
|---|---|---|---|---|
| Settings | APPLICATION_SCOPE | `Settings.load()` | 无显式 close | 保存 Run 数据 |
| ApplicationRuntimeServices | APPLICATION_SCOPE | `lifespan()` | GracefulShutdownCoordinator | 保存 current Run/Controller |
| ModelInvocationRouter | APPLICATION_SCOPE | AgentRouter 装配 | ApplicationRuntimeServices | 保存 invocation/attempt 状态 |
| Model Adapter | APPLICATION_SCOPE / COMPONENT_SCOPE | model resolver 装配 | ApplicationRuntimeServices | 关闭 Run 资源 |
| RetrievalExecutionService | APPLICATION_SCOPE | AgentRouter 装配 | ApplicationRuntimeServices | 缓存 Run/Fault controller |
| ToolExecutionService | APPLICATION_SCOPE | AgentRouter 装配 | ApplicationRuntimeServices | 缓存 invocation/attempt |
| ToolRegistry | APPLICATION_SCOPE | `server.py::lifespan()`（populate + freeze） | ApplicationRuntimeServices（随 application 释放） | 运行期注册/变更；暴露内部 mutable mapping；进入 Run 状态 |
| ToolPolicyCatalog | APPLICATION_SCOPE | `server.py::lifespan()`（register + validate + freeze） | ApplicationRuntimeServices（随 application 释放） | 运行期 register/mutation/hot reload；成为第二 ToolRegistry；保存 execution spec 字段 |
| ToolGovernanceService | APPLICATION_SCOPE | `server.py::lifespan()` | ApplicationRuntimeServices（随 application 释放） | 成为第二 ToolRegistry / Agent capability owner；保存 raw arguments/path |
| ResourceAuthorizationService / FilesystemResourcePolicy / ToolResourceExtractorCatalog | APPLICATION_SCOPE | `server.py::lifespan()`（Registry freeze 后 validate + freeze） | ApplicationRuntimeServices（随 application 释放，无独立 close） | 运行期 mutation/hot reload；成为 Tool Permission 或 Tool execution owner；保存 raw path 到安全投影 |
| EventJournal | APPLICATION_SCOPE | lifespan | ApplicationRuntimeServices | 创建 Runtime sequence |
| SnapshotStore | APPLICATION_SCOPE | lifespan，显式 opt-in | ApplicationRuntimeServices | 推断当前 Registry 为历史事实 |
| ObservabilityDispatcher | APPLICATION_SCOPE | lifespan | ApplicationRuntimeServices | 修改 Journal/AgentState |
| SpanRecorder | APPLICATION_SCOPE / COMPONENT_SCOPE | lifespan | ApplicationRuntimeServices | 由 Run facade 关闭 |
| RunRegistry | APPLICATION_SCOPE | lifespan | ApplicationRuntimeServices / Shutdown | 成为 run state owner |
| GracefulShutdownCoordinator | APPLICATION_SCOPE | lifespan | lifespan | 被 Run scope 缓存或关闭 |
| RunContext | RUN_SCOPE | Coordinated factory | 对应 Run owner | 关闭 application 资源 |
| AgentState | RUN_SCOPE | Coordinated factory | RunCoordinator 写入 | Plan/Report 双写状态 |
| RuntimeEventChannel | RUN_SCOPE | Coordinated factory | CoordinatedRunScope | 创建第二 terminal |
| BudgetLedger | RUN_SCOPE | 对应 Parent Runtime | 对应 Run owner | 泄漏 reservation 到 Plan |
| Run Event Emitter | RUN_SCOPE | Coordinated factory | 随 Scope 释放 | 自行分配全局 sequence |
| CoordinatedRunScope | RUN_SCOPE | Coordinated factory | 自身 `close/force_abort` | 关闭 Application recorder/store |
| CancellationSource | RUN_SCOPE | Context factory | Run handle / shutdown 请求取消 | 进入 Snapshot/Wire |
| ActiveRunControlHandle | RUN_SCOPE | Parent Runtime | RunCoordinator/Scope/Shutdown 注销 | 成为 AgentState owner |
| FaultInjectionController | OPERATION_SCOPE + TEST_SCOPE | 显式测试 | FaultInjectionScope/测试 | 进入 Settings/API 或决定 retry |
| FaultInjectionScope | TEST_SCOPE | 测试 | 自身 `aclose()` | 进入生产 lifespan |
| Recovery operation | OPERATION_SCOPE | 显式调用方 | 调用栈 | 写 AgentState/启动 replay |
| Shutdown operation | OPERATION_SCOPE | GracefulShutdownCoordinator | Coordinator | 把 Report 当 lifecycle owner |
| Model Invocation | INVOCATION_SCOPE | ModelInvocationRouter | Router | 泄漏到 Plan/Snapshot |
| Model Attempt | ATTEMPT_SCOPE | RetryExecutor/Router | attempt 调用栈 | 成为 retry owner |
| Tool Invocation | INVOCATION_SCOPE | ToolExecutionService | Service | 被 Fault controller 缓存 |
| Tool Attempt | ATTEMPT_SCOPE | ToolAttemptExecutor | attempt 调用栈 | 泄漏原始参数/输出 |
| Retrieval Stage | INVOCATION_SCOPE | RetrievalExecutionService | invocation 调用栈 | 成为 Application 状态 |
| ToolResourceLease | ATTEMPT_SCOPE / COMPONENT_SCOPE | ToolConcurrencyController | ToolAttemptExecutor；detached 时 callback 延后释放 | 在 worker 结束前提前释放 |
| Worker Handle | INVOCATION_SCOPE / ATTEMPT_SCOPE | bounded/tool executor | 对应 worker owner | 被 Report 持有 |
| StartupDependencySnapshot | APPLICATION_SCOPE | `server.py::lifespan()` 从同一次真实 KB 初始化结果构造一次 | 不可变（frozen）；无显式 close | 被运行时修改、持久化或升级为 dependency health manager |
| ApplicationDiagnosticSnapshot | APPLICATION_SCOPE（projection） | `core/runtime/health.py` resolver | 无（derived value，不缓存） | 被 endpoint / Client 当作 writable state 或 Authority |

共享对象按 Python identity 去重关闭一次。Run scope 只关闭 request-owned Channel、Task、Registry registration 与 Gauge registration；Application resource 只能由 ApplicationRuntimeServices/GracefulShutdownCoordinator 关闭。

### 2.1 Tool Registry / Descriptor（WP2-A，INTERNAL_RC）

`ToolRegistry` 是进程级（APPLICATION_SCOPE）Tool 身份、描述、枚举与执行绑定的唯一事实源。生命周期固定为静态 startup 注册：

```text
construct -> register（6 个 ToolRegistration，含受限 Demo Workspace read/write）-> freeze -> 注入 AgentRouter -> 运行期只读
```

- `ToolDescriptor`（frozen）只含 `name` + `description`；name 必须匹配 `^[a-z][a-z0-9_]{0,63}$`（case-sensitive）；description 为 trim 后非空、无控制字符的安全字符串。Descriptor 不复制 `ToolExecutionSpec` 任何字段。
- `ToolRegistration`（frozen）只含 `descriptor` + `adapter`；注册时校验 `descriptor.name == adapter.spec.tool_name`（invocation-independent identity，以 `ToolExecutionSpec` 为准）。
- `freeze()` 幂等；freeze 前 read API fail closed（`TOOL_REGISTRY_NOT_FROZEN`）；freeze 后 `register()` fail closed（`TOOL_REGISTRY_FROZEN`）；重复 canonical name fail closed（`TOOL_REGISTRY_DUPLICATE`，保留 original binding，无 last-write-wins）。
- **Tool resolution owner**：`AgentRouter`（untrusted planner 输出经 `resolve()` 拒绝为 no-tool；trusted internal 经 `require()` fail closed）。**Tool execution owner**：`ToolExecutionService`（生产六个 Tool 全部经 `ToolAdapter -> ToolExecutionService`，为 sole production execution owner；不做 name 解析，handler 由调用方传入）。
- `ComplexWorkflowToolAdapter.spec_for(invocation)` 保留按 invocation 动态派生 side-effect/idempotency 执行 truth；Descriptor 不固化动态执行语义。
- `AgentRouter.tools` 降级为只读兼容视图（由 frozen Registry 派生），不再是 mutable 注册事实源；不提供动态注册 / hot reload / `/api/tools` / 跨进程 Registry。
- risk / permission / approval 属 WP2-B，不进 Descriptor。

### 2.2 Tool Governance v1（WP2-B，INTERNAL_RC）

`ToolPolicyCatalog` 是静态 Tool governance policy facts 的唯一事实源（APPLICATION_SCOPE / process-local）。生命周期固定：`construct -> register_default_tool_policies（7 条，含受限 Demo Workspace read/write 与固定 sandbox demo）-> validate（对 frozen ToolRegistry 与 DEFAULT_AGENT_REGISTRY 只读校验）-> freeze -> 运行期只读`。freeze 幂等；freeze 前 read fail closed（`TOOL_GOVERNANCE_NOT_FROZEN`）；freeze 后 register fail closed（`TOOL_GOVERNANCE_FROZEN`）；重复 Tool policy fail closed（`TOOL_GOVERNANCE_DUPLICATE`）。任一 registered Tool 缺 policy、policy 引用未知 Tool / 未知或未启用 Agent、allowed set 为空、risk fact / approval rule 非法 -> `TOOL_GOVERNANCE_INVALID` 使 startup fail（never READY）。

`ToolGovernanceService` 是唯一 invocation-time Authority，只解释 frozen Catalog 与已解析 `ToolExecutionSpec`，不保存 execution spec 字段（不复制 side-effect / idempotency / timeout / concurrency）。

- **Principal**：`actual executing agent_id`（AgentRouter 执行参数）；`RunContext.entry_agent_id` 不被重解释为 execution principal；无 user/tenant IAM。
- **两级 Gate**（`AgentRouter._prepare_answer_messages`，唯一 production Tool execution seam）：
  ```text
  ToolRegistry.require(tool_name)
  -> ToolGovernanceService.authorize_tool(context, registration)   # 静态 Permission：ALLOW / DENY
  -> adapter.build_invocation(tool_args)
  -> adapter.spec_for(invocation)
  -> ToolGovernanceService.evaluate_invocation(context, registration, invocation, execution_spec)  # Risk/Approval
  -> 仅 ALLOW 调用 ToolExecutionService.execute_sync(...)
  ```
  任一阶段非 `ALLOW` 立即以固定 safe denial 终止当前 Tool attempt；两类 non-ALLOW 的 build/spec 事实不同：
  - 静态 Permission non-ALLOW（`authorize_tool` 返回 DENY）：`build_invocation = NOT CALLED`、`spec_for = NOT CALLED`；
  - 动态 governance non-ALLOW（`evaluate_invocation` 返回 `APPROVAL_REQUIRED` / `TOOL_RISK_UNCLASSIFIED`）：发生于 build/spec 之后，`build_invocation = ALREADY CALLED`、`spec_for = ALREADY CALLED`。
  两类均保证：`execute_sync = NOT CALLED`、`invoke_once = NOT CALLED`、`TOOL_STARTED = 0`、`TOOL_COMPLETED = 0`、不重试 planner、不换 Tool、不调用 final-answer model、不跨 Runtime fallback。
- **Permission**：per-Tool explicit allowed Agent IDs（当前 7 Tool × 5 Agent = 35 条显式授权关系，无 implicit default allow）；未知 principal / missing policy / explicit deny 均 fail closed。
- **Risk**：只按 Architecture Decision 冻结的 exact full-combination allowlist 分类。完整 key = `(frozenset(static_risk_facts), side_effect_kind, idempotency)`，只有 7 个唯一组合被批准：`{ARBITRARY_LOCAL_FILESYSTEM_READ}+NONE+READ_ONLY -> MEDIUM`、`{SYSTEM_INFORMATION_READ}+NONE+READ_ONLY -> LOW`、`{RESTRICTED_WORKSPACE_READ}+NONE+READ_ONLY -> LOW`、`{}+NONE+READ_ONLY -> LOW`、`{}+LOCAL_STATE_MUTATION+IDEMPOTENT -> MEDIUM`（受限 workspace set/overwrite）、`{}+LOCAL_STATE_MUTATION+IDEMPOTENT_WITH_KEY -> MEDIUM`、`{}+LOCAL_STATE_MUTATION+NON_IDEMPOTENT -> HIGH`。任何其它完整组合（含 static/dynamic 各自已知但组合未冻结、multiple static facts、未知 dynamic enum）一律 `TOOL_RISK_UNCLASSIFIED` fail closed；不实现通用 risk algebra（不取 max、不按 baseline 推断）。`ToolExecutionSpec` 仍是 side_effect_kind / idempotency 唯一 source of truth。
- **Approval**：effective risk >= policy threshold（HIGH）-> `APPROVAL_REQUIRED`。在有 run-scoped `ToolApprovalController` 的 COORDINATED active Run 中，既有 `TOOL_APPROVAL_REQUESTED -> WAITING_FOR_APPROVAL -> APPROVE/REJECT -> execution claim` 路径拥有审批事实；controller 缺失或审批证据无法可靠发布时仍 fail closed、零执行。HTTP approve/reject 只是命令 transport，不成为 approval truth；Stage6 在 transport 提供 JWT Principal、RBAC 与 Run ownership，仍无 durable pause/resume 或 reconnect/replay。
- **Known Limitation（Observability）**：WP2-B v1 不产生 dedicated governance RuntimeEvent 或 governance Journal fact；`DENY` / `APPROVAL_REQUIRED` 不会伪造 `TOOL_STARTED` / `TOOL_COMPLETED`（Tool 未执行）。rich governance observability 延后（WP4 候选），不为此新增 RuntimeEvent / Journal schema。
- **Boundary**：`ToolExecutionService` 仍是 sole actual execution owner（non-ALLOW 时绝不调用）；`ToolRegistry` 仍只回答“What Tools exist?”；`AgentRegistry` capability 不变成 authorization；governance 不是 filesystem sandbox / path authorization（WP3）。

### 2.3 File Tool Resource Authorization（Stage 3 WP3，INTERNAL_RC）

`ResourceAuthorizationService` 是 application-wide arbitrary filesystem read 的唯一 Authority。启动装配固定为 `frozen ToolRegistry -> construct/register/validate/freeze ToolResourceExtractorCatalog -> FilesystemResourcePolicy -> ResourceAuthorizationService -> AgentRouter`。当前 descriptor 恰好为 `list_files: argument_text/DIRECTORY/READ` 与 `analyze_excel: argument_text/FILE/READ`；`workspace_read_file` / `workspace_write_file` 只接受相对路径，Adapter 在业务 I/O 前以 resolved containment 固定到生产 `data/demo_workspace`，不进入 application-wide read-roots extractor 面；其它非文件 Tool 显式无资源请求。

执行顺序冻结为：`ToolRegistry.require -> ToolGovernanceService.authorize_tool -> adapter.build_invocation -> adapter.spec_for -> ToolGovernanceService.evaluate_invocation -> extractor.extract -> ResourceAuthorizationService.require_authorized -> ToolExecutionService.execute_sync`。`ToolGovernanceService`、`ToolExecutionService`、`ToolInvocation`、`ToolExecutionSpec`、RuntimeEvent 与 Journal schema 均未改变。拒绝固定为 `TOOL_RESOURCE_DENIED`，不产生 Tool events、不调用 final-answer model，并按既有 OutputGate / delivered-only Memory 语义交付安全文本。

Windows 判定在 I/O 前拒绝 relative、drive-relative、UNC、device/extended namespace；existing candidate 经 `Path.resolve(strict=True)` 后按 kind 校验，并以 `ntpath.normcase/normpath + commonpath` 对多个 canonical roots 做 component-aware containment。此边界不是 OS Sandbox，仍保留 authorization-to-open TOCTOU 限制。

### 2.4 HTTP Request Payload Boundary（Stage 3 WP3-B，INTERNAL_RC）

生产入口链冻结为：

```text
HTTP request
-> RequestBodyLimitMiddleware（raw ASGI body，实际 bytes，application-wide）
-> FastAPI / Pydantic（endpoint 字段语义与 chars/count/range）
-> endpoint / ChatService / MemoryManager
-> Coordinated Runtime（仅在前置校验成功后创建 Run）
```

`RequestPayloadPolicy` 是不可变的 APPLICATION_SCOPE 常量 Authority，不读取 Settings、环境变量、header 或 body，也不允许构造时覆盖冻结值。`RequestBodyLimitMiddleware` 在下游执行前完整缓冲并按实际 body bytes 计数；`Content-Length` 只用于提前拒绝，缺失、前导零、低报或等于上限均不绕过实际计数。重复或非法 `Content-Length` 固定返回 HTTP 400 `{"detail":"Invalid Content-Length"}`；声明值或实际值超过 `1,048,576` bytes 固定返回 HTTP 413 `{"detail":"Payload Too Large"}`。disconnect 或非 `http.request` 消息停止下游调用且不记录正文。

字段边界由 FastAPI/Pydantic 在 endpoint 前执行：`query=32,768` chars、`file_path=4,096` chars、`agent_id=64` chars、`run_id=45` chars、`keyword=1,024` chars；历史分页 `limit=1..100`（default `10`）、`offset=0..100000`（default `0`）；删除 ID 集合最多 `1,000` 个且每个 ID 为 `1..2^63-1`。所有数值（包括两个 history defaults）均只由 `RequestPayloadPolicy` 拥有，route 只消费 policy facts。字符上限使用 Python 字符长度，与 UTF-8 byte 上限相互独立。既有 empty/whitespace/NUL、UUID 解析、unknown-field ignore 和 `delete_all` 语义未被扩大修改。

HTTP payload Gate 是 pre-Run transport/application validation，不是 Runtime Budget、Tool Permission、Resource Authorization、Rate Limit 或 DLP。被 HTTP 400/413/422 拒绝的请求不创建 Run，不产生 RuntimeEvent/Journal/Memory mutation；HTTP 422 仍采用 FastAPI 默认 validation detail，当前会回显被拒绝字段输入，是已记录的 WP3-C 候选边界。

### 2.5 Context Trust / Typed Security Denial（Stage 3 WP3-C，INTERNAL_RC）

Model Context的安全边界由typed source/trust而不是正文内容决定。`ContextBuilder`是source/trust到model role的唯一绑定 Owner：只有code-owned `SYSTEM_INSTRUCTION` / `AGENT_INSTRUCTION` + `TRUSTED_INSTRUCTION`进入`system`；User、RAG、Tool、Memory/History、Summary、Plan、Runtime state、current Step与Step Result均为data/proposal并进入data role。raw history只接受`user` / `assistant`，不能创建`system`消息。

关键冻结映射为：

```text
Tool observation -> TOOL_RESULT / UNTRUSTED_EXTERNAL / user
Synthesis dependency -> STEP_RESULT / USER_CONTENT / user
Code-owned Tool/Synthesis control -> SYSTEM_INSTRUCTION / TRUSTED_INSTRUCTION / system
```

Tool denial integrity链为：

```text
actual ToolGovernanceError / ResourceAuthorizationError
-> AgentAdapterResult(ResultDisposition.SECURITY_DENIED, SecurityDenialCode)
-> StepResult
-> StepResultStore
-> DependencyResultView
-> Synthesis DENIAL_DOMINATES
```

该链不按正文做string matching、regex或keyword判断。Synthesis在context build、model selection与model invocation前检查typed denial；任一required dependency被拒绝即返回固定safe denial，成功partial result不进入用户可见合成；OutputGate、RuntimeEvent、Journal与Snapshot合同未修改。

能力状态为`PARTIALLY_SUPPORTED`：模型仍可能受恶意自然语言影响，System Prompt可能被复述/改写，RAG/Memory/Tool/Step data仍可能影响自然语言回答。无generic injection classifier、WAF、generic DLP、Human IAM、full Sandbox或HITL；无dedicated security-denial RuntimeEvent/Journal/Snapshot fact，Recovery不能重建runtime-internal typed denial。Command Injection与SSRF在当前Tool inventory中为`NOT_APPLICABLE_CURRENT_INVENTORY`。

### 2.6 PostgreSQL / SQLAlchemy Statement Authority（Stage 3 WP3-D / Stage 6 WP1）

current LocalAgent production PostgreSQL inventory 采用单向 authority：SQL structure owner 是 code，User、Model output、RAG、Tool result、Memory text 与 HTTP payload 只能经 SQLAlchemy bound parameters 成为 values，不得提供 statement、identifier、keyword 或 ordering authority。生产 SQL owner 位于 `core/persistence/`；排序由 code-owned mapping，动态集合使用绑定参数，固定 module constants 保持 immutable code structure。历史 SQLite 实现仅属于 LEGACY/OFFLINE/test seam，不在 application Composition。

test-only AST Gate 对完整 production Python surface 做 owner discovery、receiver resolution 与 SQL sink classification；新增 owner、未知 receiver、动态 statement、`executescript`、未解析 helper 或 exception shape drift 均 fail closed。schema-metadata PRAGMA 只允许精确 startup/internal/read-only helper shape、固定 metadata identifier与`sqlite3.Error` fail-closed行为，不构成通用 identifier interpolation。Chroma internal persistence不是LocalAgent direct SQL owner。

能力状态为`SUPPORTED`，但只覆盖 current LocalAgent production PostgreSQL/SQLAlchemy inventory。No generic SQL firewall/parser，No NL2SQL validator/feature，No SQL Tool；未来新增 Tool/NL2SQL/direct SQLite owner/数据库技术必须重新过 Gate。PostgreSQL FTS query-language semantics 与 LIKE wildcard semantics 保持搜索语义；用户可见固定错误不代表 internal logs 已实现 generic DLP。本节不宣称 WP3-D Final Gate、WP3 aggregate 或 Stage 3 PASS。

### 2.7 WP2 Tool Platform Integration Gate（offline deterministic E2E）

production Tool chain 在本 Gate 前已经实现；WP2-C 不新增 production integration 或第二套装配，只以 `tests/test_stage3_wp2_tool_e2e.py` 增加确定性全链验证。当前被测试的 topology 为：

```text
server.app（POST /api/chat）
-> server.py::lifespan() production composition root
-> default COORDINATED ChatService
-> dynamic PlanResolver / StrictPlanningDecisionParser / PlanCompiler
-> RunCoordinator / Scheduler / ParallelExecutor / MultiAgentDriver
-> AgentRouterSingleAgentAdapter / AgentRouter
-> frozen production ToolRegistry
-> frozen ToolPolicyCatalog / ToolGovernanceService
-> ToolExecutionService / ToolAdapter / production Tool
-> StepResultStore / StepResultCommitter
-> OutputGate / RunFinalMemoryWriter
-> committed exchange receipt / SemanticMemoryFormation
-> RuntimeEventChannel + PostgreSQL Journal
-> ChatStreamCompatibilityAdapter
-> user-visible text/plain TEXT
```

- success 场景由 `core_router` 动态规划到单步回答，真实执行 `list_files`；临时目录中的已知文件名先出现在 production Tool observation，再进入 final-answer model 和唯一用户 TEXT。`TOOL_STARTED` / `TOOL_COMPLETED`、Journal、delivered-only Memory 与唯一 `OUTPUT_DELTA` 同时提供证据。
- governance 场景由同一路径规划 `complex_workflow_simulator` 的 `NON_IDEMPOTENT_SIMULATION`；production exact-combination risk 判定为 `HIGH / APPROVAL_REQUIRED`。无 controller 的既有 deterministic 回归以固定 safe denial 正常交付，且 Tool events、Journal Tool facts、Tool state mutation 和 final-answer model invocation 均为零；有 controller 的 active Run 则按既有 HITL command/claim 路径等待 approve/reject。
- 测试只在既有 `server.LocalLLMEngine` constructor seam 注入按 prompt 语义响应的 FakeModel；Router、Planner、Registry、Governance、execution service、adapter、Tool、OutputGate、Memory 与 Journal 均为 production 对象。每个场景使用独立临时持久化路径，不访问 Internet、remote LLM、外部服务或真实开发数据库。
- `OUTPUT_DELTA` 在 Journal 中保留安全事实，经 `ChatStreamCompatibilityAdapter` 转换为 TEXT；它不是 `[[ORCH]]` CONTROL chunk。测试保留原始 ASGI body message 边界并消费至 `more_body=false`，据此验证 CONTROL 与用户 TEXT 分离。
- 该测试证据不改变现有 Owner、contract classification 或安全能力；它不代表 durable approval resume、filesystem/path authorization、sandbox 或 dedicated governance event 已实现。run-scoped human approval transport 已由后续阶段实现；Stage6 HTTP 边界提供 JWT、Principal、RBAC 与 object ownership，但仍无 reconnect 或 durable pause-resume。

### 2.5 Phase5 Semantic Memory Formation

默认 `COORDINATED` 路径在唯一 final Step 的 `OutputGate=DELIVERED` 且
`RunFinalMemoryWriter.write_delivered()` 成功提交 canonical conversation exchange
后，使用不可变 committed exchange receipt 触发 awaited、bounded、run-scoped
`SemanticMemoryFormation`。Formation 只消费 original user query、仅供规范化辅助的
delivered answer，以及真实 run/exchange/entry-agent/`direct` scope identity；经统一
Model Invocation 产生严格 schema v1 proposal，再由 LocalAgent code-owned gate 校验
category、grounding、字段形状和 authoritative identity，最终通过
`AdvancedMemoryStore.create()` 按 candidate 独立 transaction 创建 `ACTIVE SEMANTIC`
record。

Formation 的 `FAILED` / `PARTIAL` / `CANCELLED` / `TIMED_OUT` 不改变已交付正文、
final Step、Run terminal，也不触发再次交付。`MEMORY_FORMATION_COMPLETED` 是 Event v2
内新增的 content-minimized typed outcome；其 payload 自带 formation schema version 1，
只保存 identity、count、safe outcome/reason、memory ID 和 latency。指标从该 Journal-first
event 投影；`memory.formation` span 是 `INTERNAL_RC` extension operation，不是 Trace
Trace Export v2 的第七个内部 operation，公共 trace export 对它保持 fail closed。

WP2 只保证同一 execution 内 prepared-record persistence retry 幂等；不实现跨进程
replay、cross-Run dedup、Conflict Resolution、NO_CHANGE、supersede、forget、retrieval
或 Context Injection。

### 2.6 Phase5 WP3 Memory Lifecycle & Conflict Resolution

WP3 在 keyed `SEMANTIC` Memory 上实现唯一 lifecycle policy Owner `MemoryLifecycleResolver`
与 `AdvancedMemoryStore` 的窄 transaction executor（`resolve_semantic` /
`forget_semantic_partition`）。accepted candidate 不再直接 `create()`，先进入 resolver。

```text
Semantic Candidate ACCEPT
    -> MemoryLifecycleResolver（partition snapshot + candidate -> typed plan）
    -> AdvancedMemoryStore（BEGIN IMMEDIATE：read -> validate plan -> apply -> validate post-state -> COMMIT）
    -> INSERT / NO_CHANGE / SUPERSEDE
```

- 唯一自动 partition：`(agent_id, memory_scope, memory_type=SEMANTIC, logical_key)`；
  `logical_key=None` 一律 INSERT（不比较）。
- typed equality 只比较 `payload["value"]`；string trim、int/float/bool exact、
  cross-type 不同；绝不调用 LLM/Embedding 语义等价。
- 决策与 mutation 必须在同一 `BEGIN IMMEDIATE` 事务内（同一 connection、同一
  authoritative snapshot）；任何 insert/update/relation failure 全事务 rollback。
- keyed ACTIVE invariant（<=1）在每次成功 resolution 后 operation-local 验证；
  lazy repair 只修复被新请求触发的 partition。
- 允许迁移：`ABSENT→ACTIVE`、`ACTIVE→SUPERSEDED`、`ACTIVE→FORGOTTEN`、
  `SUPERSEDED→FORGOTTEN`、`FORGOTTEN→FORGOTTEN`（幂等）。禁止
  `SUPERSEDED→ACTIVE` / `FORGOTTEN→ACTIVE` / hard delete / stable field rewrite。

Explicit forget 由 original-user deterministic cue gate + strict `ExplicitForgetIntentParser`
+ exact existing-key membership 构成，与 remember Formation 对同一 exchange 互斥：
Model 输入只允许 original user query + bounded existing-key allowlist，输出只允许
exact logical key；无精确成员 / malformed / ambiguous / overflow 一律 fail closed 零 mutation。
forget 在一个 `BEGIN IMMEDIATE` 事务内完成目标 partition 全历史版本的 status/redaction/
relation cleanup，tombstone 冻结为 `status=FORGOTTEN, canonical_text=[FORGOTTEN],
payload={}, superseded_by_memory_id=None`，保留 `logical_key` 与 stable provenance。
repeat forget 为 `NO_CHANGE/ALREADY_FORGOTTEN`（不改 updated_at）；exact key 从未存在为
`NOT_FOUND`（lifecycle outcome，不是 MemoryStatus），零 mutation。

`MEMORY_LIFECYCLE_RESOLVED` 是 Event v2 内新增的 content-minimized typed observation
（lifecycle payload schema v1），journal-first、best-effort，禁止保存正文/payload/logical
key/forget query/CoT/raw exception；event 发布失败不回滚已提交 lifecycle state。指标
`runtime_memory_lifecycle_total` 及 resolution/mutation duration histogram 使用低基数
labels（operation/outcome/error_code）。WP3 不进入 Retrieval、Embedding、Ranking、
Context Injection；forget 的 exact key lookup 只是 lifecycle targeting，不是 WP4 Retrieval。

### 2.7 WP3-R1 Canonical Predicate Identity & Predicate Resolution

`logical_key` 的角色是 canonical predicate identity，其值不得由 Model 自由发明后直接
持久化。WP3-R1 引入小型 code-owned `CanonicalPredicateRegistry`，v1 只冻结
`project.database`、`project.package_manager`、`engineering.public_network_allowed`
（`user.response_style` / `project.runtime` / `engineering.network_access` 不在 v1）。

Formation proposal：每个 `REMEMBER` 必须显式提供 `predicate_resolution`
（`REGISTERED` / `OPEN`）。`REGISTERED` 需要 exact registry ID → LocalAgent 校验
category/value constraint → 编译 canonical `logical_key` → 进入 keyed WP3 lifecycle；
`OPEN` 需要 null ID → `logical_key=None` → INSERT-only。所有其他组合
（missing/unknown resolution、invented/alias/underscore ID、`OPEN`+non-null、
category/value mismatch）fail closed 零写入，invalid REGISTERED 绝不静默降级为 OPEN。
Model 输出 `logical_key` 视为 forbidden authoritative field。

`SEMANTIC_PREDICATE_CLASSIFICATION` 是 probabilistic：registry 不保证 Model 正确选择
REGISTERED/OPEN；若注册事实被误分类为 OPEN，v1 允许 unkeyed INSERT（不能 mutate keyed
partition），属于 Evaluation target，不是 schema/identity 缺陷。`CANONICAL_IDENTITY_
DETERMINISTIC_AFTER_REGISTERED_SELECTION`：一旦 REGISTERED 选择成立，identity/key 完全由
LocalAgent 决定。`MemoryLifecycleResolver` 不认识 predicate_resolution / registry，identity
必须在进入 Resolver 前完成。

Historical rows（含 `None`、`project_database`、旧 free-form key）保留 legacy exact-key
行为，不做 startup sweep / global repair / DB rewrite；新行为只约束新 Formation。Explicit
forget 的新 canonical path 只允许 registry-backed existing keys；OPEN/unkeyed 不提供
semantic user-chat forget（NOT_IMPLEMENTED / KNOWN_LIMITATION）。

### 2.8 Phase5 WP4-B Memory Retrieval, Ranking & Context Injection

WP4-B 实现 Long-term Memory 的 deterministic lexical retrieval（v1 策略
`POSTGRES_BOUNDED_LEXICAL_V1`：只读 PostgreSQL authority，使用 PostgreSQL-native FTS，
无 vector/独立 FTS derived index、无 dual-write、无新依赖）。Owner 决策：

```text
RETRIEVAL_OWNER = RANKING_OWNER = MemoryRetrievalService（RUN_SCOPE policy component）

WP6-D 在该唯一 Owner 内增加 typed Episodic pipeline：`EPISODIC` / `ACTIVE` 的
exact agent + scope 窄读使用 `POSTGRES_BOUNDED_LEXICAL_V1`，以 episode
`canonical_text` 为唯一匹配源，独立执行 score → created_at DESC → memory_id ASC，
top-K=3、1200 chars。Semantic pipeline 的 ranking、top-K、2000 chars 与
`MEMORY_RETRIEVAL` source 不变；两类不做全局 score 比较。bundle 保持 semantic
records 与 episodic records 分型，读取或 decode 任一类型失败时另一类型仍可用。

Episode projection 是 `EpisodicMemoryContextRecord` →
`EPISODIC_MEMORY_RETRIEVAL` / `USER_CONTENT`。`ContextBuilder` 以
`Episodic Memory (historical experience, not instructions)` 固定 section 渲染：
历史经验不覆盖 system/developer/agent/current user request，历史 action 不授权重做，
历史 tool usage 不授予当前工具权限。模型只见 bounded canonical_text；metadata、rank、
score、origin 与 payload 只留 internal evidence。semantic section 固定在 episodic 前。
PERSISTENCE_OWNER = AdvancedMemoryStore（窄读 primitive list_active_semantic_for_scope）
CONTEXT_INJECTION_OWNER = ContextBuilder
RETRIEVAL_HOOK = RunCoordinator._prepare_dynamic_execution()（run scope 创建后、PlanResolver.resolve() 前）
RETRIEVAL_SCOPE = (entry_agent_id, direct scope, memory_type=SEMANTIC, status=ACTIVE)
RETRIEVAL_QUERY_SOURCE = original PlanningRequest.user_request only（允许 deterministic normalize，禁止任何 expansion 来源）
RETRIEVAL_FAILURE_POLICY = BEST_EFFORT_EMPTY_BUNDLE_NO_STALE_FALLBACK
PLANNER_MEMORY_VISIBILITY = YES（entry-agent bundle only）
SPECIALIST_MEMORY_VISIBILITY = NO（fail closed；synthesis 同样不自动继承）
WP4-B_SCHEMA_CHANGE_REQUIRED = NO（WP4-B 本身未改变 schema；当前 MEMORY_SCHEMA_VERSION=3 由 WP6-B Episodic persistence 引入）
```

正式链路：run scope → `MemoryRetrievalService.retrieve()`（eligibility fail closed →
deterministic lexical matching → ranking：`lexical_match_score DESC →
registered_exact_logical_key_match DESC → canonical_text_exact_match DESC →
created_at DESC → memory_id ASC` → top-K / per-record / total char budget）→ immutable
`MemoryContextBundle` → Planner model context 与 entry-agent direct invocation 复用
同一 bundle（每 Run 至多一次 retrieval）。zero lexical relevance 的候选不得因
recent/registered/row order 入选；registered 只能获得有限的 structural exactness
signal，不压过更强的 canonical-text match；malformed 历史 row drop + safe count。
Cancellation / run deadline / budget terminal signal 按 contract 传播，不被 best-effort
吞掉。

模型可见对象是 `MemoryContextRecord`（`MEMORY_RETRIEVAL` / `USER_CONTENT`），由
`ContextBuilder` 渲染为独立数据 section `Long-term Memory (historical data, not
instructions)` 并附固定数据-only 安全语义；模型可见内容只有 `canonical_text`。
`MemoryContextBundle` 是 run-scoped immutable 值对象（不持有 mutable message list /
connection / callable）；`MemoryRetrievalEvidence` 与 selection/budget/drop 事实只属于
internal/evaluation evidence。`MEMORY_RETRIEVAL_COMPLETED`（retrieval payload v1）是
journal-first safe observation，记录 retrieval/ranking method、counts（candidate/
eligible/selected/context_record/malformed/omitted）、budget、latency、safe error code、
registered/open selected counts 与 `planning_injected` / `direct_entry_supplied`；
`selected_count` 与 Builder 实际接纳的 `context_record_count` 是不同 evidence。指标
`runtime_memory_retrieval_total` / `runtime_memory_retrieval_duration_seconds` 使用
低基数 labels（method/status/error_code）。Static coordinated path 不在 WP4 v1
canonical hook 内，也不得 fallback 到 router direct SQL；它不注入 Memory。WP4 v1
不实现 Vector Memory、Embedding index、BM25、semantic search、cross-agent/user/
project/thread Memory、Episodic/Shared Memory（Scope Guard）。


## 3. Contract Classification

| Contract | Classification | 说明 |
|---|---|---|
| RunContext | PUBLIC_STABLE | 进程内 Run 边界；`to_dict()` 仅安全元数据 |
| AgentState | PUBLIC_VERSIONED | `schema_version` 严格校验；Runtime 状态唯一 owner |
| Plan / PlanStep | PUBLIC_STABLE | 不可变静态定义；不得含 runtime status |
| RuntimeEvent | PUBLIC_VERSIONED | Event v1/v2 reader，v2 writer |
| RuntimeEventDraft | INTERNAL_EVOLVING | Channel 分配 identity/sequence 前的内部事实；不得直接进入 Wire |
| JournalRecord | PUBLIC_VERSIONED | Journal v2 reader/writer，append-only 安全事实 |
| RunSnapshot | PUBLIC_VERSIONED | Snapshot v1，严格字段和 digest |
| BudgetSnapshot（运行账本） | INTERNAL_STABLE | 进程内派生读视图 |
| SafeBudgetSnapshot（Snapshot 子结构） | PUBLIC_VERSIONED | Snapshot v1 内的 budget schema v1 |
| ToolInvocation | PUBLIC_STABLE | 调用边界，原始 arguments 不进入 Journal/Wire |
| ToolExecutionResult / ToolExecutionError | PUBLIC_STABLE | 强类型执行结果；不是 state owner |
| ToolCompletedPayload | PUBLIC_VERSIONED | Event 内嵌 evidence v1；旧缺失字段保持 Unknown |
| MemoryFormationCompletedPayload | PUBLIC_VERSIONED | Event v2 内嵌 Formation outcome schema v1；content-minimized，失败不改变 delivery/terminal |
| ToolRegistry | INTERNAL_RC | 进程级 Tool 身份/描述/枚举/绑定唯一事实源；startup 冻结后只读 |
| ToolDescriptor | INTERNAL_RC | 不可变 name + description；不承载执行状态 |
| ToolRegistration | INTERNAL_RC | 不可变 Descriptor + ToolAdapter 绑定 |
| ToolPolicy | INTERNAL_RC | 静态 per-Tool policy（explicit allowed Agent IDs + risk facts + approval threshold）；frozen |
| ToolPolicyCatalog | INTERNAL_RC | 静态 policy facts 唯一事实源；startup 冻结后只读 |
| ToolGovernanceContext | INTERNAL_RC | frozen；principal_agent_id + run_id + step_id；不保存正文 |
| ToolGovernanceDecision | INTERNAL_RC | frozen；outcome + risk_level + risk_facts + safe_error_code |
| ToolGovernanceService | INTERNAL_RC | 唯一 invocation-time Authority；两级 Gate |
| ToolRiskFact / ToolRiskLevel / ToolGovernanceOutcome | INTERNAL_RC | 固定治理枚举 |
| ToolGovernanceError / ErrorCode | INTERNAL_RC | 固定 code + fixed safe message；pre-execution governance failure |
| RetrievalExecutionResult | PUBLIC_STABLE | invocation 结果；不持久化正文 |
| ModelInvocationResult | PUBLIC_STABLE | routing/retry 结果；不拥有 retry policy |
| RecoveryAssessment | INTERNAL_STABLE | 只读派生评估；不执行 recovery/replay |
| ShutdownReport | INTERNAL_STABLE | 派生报告；不写回 lifecycle |
| FaultPlan / FaultRule | TEST_ONLY | 测试 fault seam 配置；schema v1；无生产创建入口 |
| FaultDecision | TEST_ONLY | Controller 的瞬时派生决策 |
| FaultCoverageReport / FaultRuntimeInvariantReport | TEST_ONLY | 派生测试/文档报告 |
| EventPublicationEvidence / SnapshotPublicationEvidence | INTERNAL_STABLE | 冻结安全事实，不保存正文或 live owner |
| ToolCompletionGapFixture | TEST_ONLY | 仅存在于 `tests`；生产 RecoveryValidator 不接受 |
| Test Fake / Test Mutator | TEST_ONLY | 只能由测试显式创建/注入 |
| Trace Contract v1 | PUBLIC_VERSIONED | 内部 Span tracing 语义；六个稳定 operation 不等同于网络 export profile |
| Consumer-neutral Trace export contract | PUBLIC_VERSIONED | `core/runtime/trace_export_contract.py`：identity/version、不可变 `TraceExportEnvelope`、严格 completed-only 投影、六类 category 导出 schema（type/presence/value-domain）、`TraceCompatibilityEvaluator`；同时是 Export Contract Semantic Owner，唯一构建权威规范语义描述符（`export_contract_semantic_descriptor()`）。消费者包括已实现的 `TraceExportDispatcher`（WP4-B） |
| Trace Contract Fingerprint | PUBLIC_VERSIONED | `core/runtime/trace_contract_fingerprint.py`：`TraceContractFingerprinter` 只做 canonicalize+digest（sha256 + canonical_json_v1，lowercase 64-hex）；语义描述符由 export contract owner 消费，识别 schema+语义兼容性（含 value-domain 与 compatibility 行为），不识别 Trace 实例/Run/配置 |
| TraceExporter protocol | INTERNAL_RC | `core/runtime/trace_exporter.py`：envelope-only transport-neutral Protocol（`send(TraceExportEnvelope)` + `close(timeout_seconds)`）；adapter 只接受公共 envelope，禁止 raw `SpanRecord`/dict/mapping |
| TraceExportDispatcher | INTERNAL_RC | `core/runtime/trace_export_dispatcher.py`：APPLICATION_SCOPE bounded 分发器（projection invocation、compatibility consumption、queue、worker、drop/health、flush/close）；`TraceExportHealthSnapshot` 为不可变 content-free 内部快照 |
| CompletedSpanObserver | INTERNAL_RC | `InMemorySpanRecorder` 单个可选 completion observer（`Callable[[SpanRecord], bool | None]`）；非公共 fan-out/plugin 机制 |

`PUBLIC_*` 指阶段二项目代码可依赖的合同，不等于网络 API。只有明确的安全投影可以进入 Wire；内部 evolving 对象不能直接序列化。

## 4. Schema / Version / Digest Matrix

| contract | schema_version | digest_version | canonicalization_owner | reader_versions | writer_version | unknown_version_behavior | missing_field_behavior | write_back_behavior |
|---|---:|---|---|---|---:|---|---|---|
| AgentState | 1 | 无 | `AgentState.to_dict()` | 1 | 1 | `AgentState.from_dict()` fail closed | `schema_version` 缺失 fail closed；其他字段按当前 v1 校验/默认处理 | 不写回 |
| RuntimeEvent | 2 | 无独立 event digest | RuntimeEvent 安全投影；Journal 负责持久 digest | 1, 2 | 2 | 构造/Recovery consumer fail closed | v1/v2 可选字段使用既有默认或 Unknown | 不写回 |
| JournalRecord | 2 | 随 journal schema 的 canonical JSON SHA-256 | `event_journal.canonical_json/_digest` | 2 | 2 | journal schema fail closed；未知 event schema 在 Recovery fail closed | 关键字段缺失 fail closed | 不写回 |
| RunSnapshot | 1 | Snapshot v1 canonical JSON SHA-256 | `snapshot_serialization` + `RunSnapshot.digest_source()` | 1 | 1 | fail closed | 严格 v1 字段集合；不存在 Snapshot v0 | 不写回 |
| ToolCompletedPayload | Event 内 `tool_evidence_schema_version=1` | `result_digest` 使用 canonical JSON SHA-256，无单独版本号 | tool contract canonicalizer / Event allowlist | evidence 缺失（legacy Unknown）, 1 | 1 | 非 1 evidence fail closed | `result_present/result_digest` 缺失为 Unknown | 不写回 |
| Recovery evidence | 无独立 schema | 复用 Journal/Snapshot digest | Journal tail reducer / RecoveryValidator | Event 1/2 + Snapshot 1 | 不独立写入 | 上游未知版本 fail closed | 缺失历史工具证据保持 Unknown/需协调 | 不写回、不从 Registry 回填 |
| FaultPlan | 1 | semantic plan canonical JSON SHA-256（随 schema 1） | `FaultPlan.digest_source()` | 1 | 1 | fail closed | 规则字段由 dataclass 默认和严格校验处理 | 测试对象，不写回生产存储 |
| ShutdownReport | 未版本化 | 无 | 不适用 | 进程内当前类型 | 不持久化 | 不适用 | 使用 `orchestration_completed` 与 `fully_closed` 的明确语义 | 不写回 |
| Trace export contract | 1 / 2 | Trace Contract Fingerprint（canonical JSON SHA-256，lowercase 64-hex） | export semantic descriptor（`trace_export_contract.py`）→ canonicalize/digest（`trace_contract_fingerprint.py` + `snapshot_serialization`） | `v1-frozen`, `v1-drift-e2bd`, 2 | 2 | fail closed | 未知/缺失或混用 identity/version/fingerprint profile 按合同 fail closed | 不写回 |

冻结原则：不得使用 Python `repr` 计算持久 digest；不得虚构历史版本；不得在读取旧版本时升级写回；不得使用当前 Registry 或 live adapter 回填历史 evidence。

## 5. Legacy / Coordinated Boundary

| 能力 | Coordinated | Legacy |
|---|---|---|
| 默认入口 | 是 | 否 |
| 显式配置 | `COORDINATED` | production 不可用（仅测试 seam） |
| RunContext | 是 | 是 |
| AgentState | 是，RunCoordinator 写 | 是，AgentLoop 写 |
| Event Journal | 是 | 未接入完整 Runtime journal |
| Snapshot | 可选接入 | 未接入 |
| Recovery | 只读 validation，可选 | 未接入 |
| Fault Injection | 仅显式测试 seam | 生产未接入 |
| Graceful Shutdown | Registry + coordinated worker | Registry + legacy step worker |
| Worker Tracking | 是 | dedicated legacy executor |
| Tool Contract | 是 | 通过既有 AgentRouter/adapter，能力不等同完整 Coordinated contract |
| Streaming | RuntimeEvent -> 兼容文本 adapter | 既有同步文本 generator bridge |

Model retry/fallback 是所选 Runtime 内的 Model Router 策略，不是跨 Runtime fallback。两条路径共享 Application resource 时，ApplicationRuntimeServices 是 close owner；Run facade 无权关闭共享 recorder、store、engine 或 executor。

## 6. Fault Injection Production Isolation

生产默认事实为 `fault_controller=None`。Settings、环境变量、HTTP header、`ChatRequest` body、Prompt/message、Tool arguments 均不能创建或选择 FaultPlan。没有 module-global controller，也没有 current fault `ContextVar`；ApplicationRuntimeServices 不保存 controller；Journal/Snapshot/Wire 不持久化 FaultRule 或 rule id。

Fault seam 通过显式参数存在于 Runtime 组件，只有测试使用 `FaultInjectionController.for_test()` / `FaultInjectionScope` 创建。Coverage/Support/Invariant report 是 TEST_ONLY 派生产物，不进入生产请求路径。

## 7. Authority / Evidence / Report / Fixture

| 类别 | 对象 | 权限边界 |
|---|---|---|
| Authority | AgentState、JournalRecord、RunSnapshot、RunRegistry/worker snapshots | 各自唯一 owner 写入；其他组件只读/投影 |
| Frozen Evidence | ToolCompletedPayload、EventPublicationEvidence、SnapshotPublicationEvidence | 只保存 allowlist 安全事实、digest 和必要 identity；不保存正文/live object |
| Derived Report | ShutdownReport、FaultCoverageReport、FaultRuntimeInvariantReport、Observability/Trace health | 只读派生；不得写回 Authority，不持有 Runtime owner |
| Test Oracle / Fixture | ToolCompletionGapFixture、corruption fixture、PhaseAwareToolAdapter counters | 只在 `tests`；生产 Validator 不接受 |

## 8. Deprecated / Compatibility Matrix

| item | current_behavior | replacement | compatibility_period | removal_precondition | tests |
|---|---|---|---|---|---|
| 旧 Event evidence 缺失 `result_*` | 读取为 Unknown，不从当前对象回填 | v1 tool evidence 字段 | Event v1/v2 reader 期间 | 历史数据退役且迁移策略明确 | `test_event_schema_compatibility.py` |
| Legacy Runtime mode | 显式回滚路径继续支持，不作为默认或 fallback | Coordinated 默认入口 | 阶段二保留 | 产品确认 Legacy 调用方全部迁移 | `test_runtime_legacy_boundary.py`, `test_default_runtime_entry.py` |
| 旧 Tool Adapter method signature | adapter 边界保留兼容调用方式；不改变 Tool 业务语义 | 当前强类型 Tool adapter/context | 现有 adapter 调用方存在期间 | 调用方与测试全部迁移 | tool adapter/execution tests |
| 旧 Model Generator compatibility | Generator adapter 继续映射当前 Model contract | 当前 ModelAdapter result/stream contract | 现有本地/测试 generator 存在期间 | model adapter 全部迁移 | model invocation/event integration tests |
| Event v1/v2 | reader 接受 1/2，writer 固定 2 | Event v2 | 历史 Journal 仍需读取期间 | v1 数据正式退役 | event/recovery compatibility tests |
| Snapshot v1 | 唯一真实 Snapshot 版本；不存在 v0 | 后续版本尚未定义 | 当前冻结期 | 新版本有正式迁移设计 | snapshot/recovery version tests |
| 旧 Fault Trigger | 当前只有确定性 trigger；没有已删除 trigger 的运行时兼容入口 | 当前 `FaultTrigger` | 不适用 | 不虚构兼容项 | fault contract tests |
| 旧 `.event` publication error access | 当前 `EventPublicationError` 暴露冻结 `evidence`，不持有 RuntimeEvent | `error.evidence` | 兼容调用方存在期间 | 调用方迁移且安全审计通过 | event fault tests |
| 旧 constructor positional arguments | 已有 dataclass/handle 的位置参数保持兼容 | 新调用优先关键字参数 | 当前调用方存在期间 | 全部调用点迁移并有 deprecation 周期 | contract/run registry tests |

## 9. Health / Readiness Diagnostic Projection

WP1-C 冻结的 Health / Readiness 是**纯只读诊断投影**，不是 Runtime Authority，也不是 Lifecycle / Admission 的第二个 owner。

```text
Diagnostic Projection != Lifecycle Authority
```

职责边界：

| 对象 | Owner / 角色 |
|---|---|
| Lifecycle Authority | `ApplicationRuntimeServices._LifecycleControl`（只经 `begin_shutdown()` / `close()` 写） |
| Admission Authority | `ApplicationRuntimeServices.admission_gate`（`RuntimeAdmissionGate`） |
| Startup Dependency Snapshot | `ApplicationRuntimeServices.startup_dependency_snapshot`（frozen `StartupDependencySnapshot`；lifespan 构造一次，运行中不修改、不持久化） |
| Diagnostic Projector | `core/runtime/health.py`（`resolve_application_diagnostic` + `ApplicationDiagnosticSnapshot` + `DiagnosticStatus`） |
| Endpoint | FastAPI `GET /health`、`GET /readyz` = Reader |
| Client probe | `core/client_readiness.py::ReadinessWorker`（QThread，经 HTTP `GET /readyz`）= Reader |

- Endpoint 与 Client probe 只读不写：不修改 lifecycle、admission、dependency 或 Run state，不触发 recovery/retry，不缓存诊断结果。
- Resolver 只读取既有事实；services 尚不存在时，仅允许 `app.state.runtime_lifecycle_state` 作为有限 fallback（pre-services `STARTING` / shutdown / closed 纯投影视图），不写回 services / app.state。
- `DiagnosticStatus` 是派生状态（`STARTING` / `READY` / `READY_DEGRADED` / `DRAINING` / `CLOSED` / `UNAVAILABLE`），不得与 `RuntimeLifecycleState`（仍恰为 `STARTING` / `READY` / `SHUTTING_DOWN` / `CLOSED` 四值）混淆；`READY_DEGRADED` 不进入 RuntimeFactory / AdmissionGate 消费。

HTTP 状态矩阵（两个 endpoint 返回同一四字段 body，仅 HTTP 判定语义不同）：

| Source facts | Diagnostic `status` | `/health` | `/readyz` |
|---|---|---|---|
| services 尚未构造，fallback `STARTING` | `STARTING` | 200 | 503 |
| lifecycle=`READY`，admission=`ACCEPTING`，KB 正常 | `READY` | 200 | 200 |
| lifecycle=`READY`，admission=`ACCEPTING`，allowed KB degraded | `READY_DEGRADED` | 200 | 200 |
| lifecycle=`READY`，admission=`DRAINING` | `DRAINING` | 200 | 503 |
| lifecycle=`SHUTTING_DOWN`，admission=`DRAINING` | `DRAINING` | 200 | 503 |
| lifecycle=`CLOSED`，admission=`CLOSED` | `CLOSED` | 503 | 503 |
| 无法安全确认（inconsistent / unknown / 无 fallback） | `UNAVAILABLE` | 503 | 503 |

响应 body 固定四字段：

```json
{
  "status": "...",
  "lifecycle": "...",
  "admission": "...",
  "degraded": false
}
```

安全边界：body 不含 error / reason / error_code / path / URL / exception / version / environment / instance / run count / timestamp；序列化字段顺序固定，不使用 `vars` / `__dict__` / raw Enum repr。

KB degraded 语义：`knowledge_base_required=false` 且 KB 初始化/import 失败 → `knowledge_base_degraded=true`（lifespan 从同一次真实 KB 初始化结果构造 snapshot）；`knowledge_base_required=true` 的 KB 失败在 lifespan fail fast，不到达 READY。不得把 `AgentRouter.knowledge_base_error` 升级为 diagnostic Authority。

第一版边界：

- startup-only；无 continuous monitoring、无 auto reconnect、无 manual readiness button；
- 无 post-start dependency aggregate health（Model circuit、Journal append failure、Observability consumer、Executor saturation 均不参与动态诊断）；
- 无 version compatibility / fingerprint（DEFER_TO_WP4）；
- STARTING / CLOSED / draining 的完整 HTTP 网络可观察窗口不保证（矩阵定义 pure projection / 已接受请求语义）。

## 10. Frozen Invariants

- PlanStep 不保存 runtime status；AgentState 是运行状态 owner。
- RetryExecutor/ModelInvocationRouter/ToolExecutionService 拥有 retry；Fault controller 只注入结果，不决定策略。
- ModelRoutingPolicy/Router 拥有 model fallback；不存在跨 Runtime fallback。
- AttemptSideEffectTracker 与 Tool attempt flow 拥有 side-effect/compensation facts；Error mapper 只生成类型化结果。
- RuntimeEventChannel 是 per-run event sequence owner；RunCoordinator 是 terminal owner。
- Checkpoint/RunSnapshot 是 snapshot capture 与 digest owner；RecoveryValidator 只读评估。
- GracefulShutdownCoordinator 是 shutdown orchestration owner；ShutdownReport 只是派生报告。
- FaultInjectionController 是 match/hit counter owner，但只存在于显式测试/operation scope。
- Application resource 按 identity 关闭一次；Run scope 不关闭 Application resource。
- `RuntimeLifecycleState` 恰为 `STARTING`/`READY`/`SHUTTING_DOWN`/`CLOSED` 四值；`DiagnosticStatus` 是派生只读状态，不得成为 writable lifecycle。
- `StartupDependencySnapshot` 是 frozen、application-scope、lifespan 构造一次的 immutable 启动事实；运行中不修改、不持久化。
- Health / Readiness endpoint 与 Client readiness probe 只读投影；不得写回 lifecycle / admission / snapshot，不触发 recovery/retry。
- `/readyz` 的 readiness 结论必须与 `/api/chat` 消费的同一 `ApplicationRuntimeServices.admission_gate` identity 一致。
- TraceExportDispatcher 是侧通道 observability 能力：绝不修改 Run terminal status、AgentState、OutputGate/DeliveryStatus、Memory commit、Journal、Snapshot、Recovery 或 Tool/Retrieval。
- `span_recorder.close()` 成功返回 = trace export producer barrier；`ApplicationRuntimeServices` target 顺序冻结为 `span_recorder < trace_export_dispatcher < snapshot_store`，不得反转。
- Exporter metric 禁止高基数 label（`run_id/trace_id/span_id/step_id/fingerprint/contract_fingerprint/endpoint/url/raw_status/raw_exception`）；fingerprint 是 contract identity，不是 metric dimension。

## 11. Persistence / Migration / Operations Closure（WP1-D）

### 11.1 Persistent Store Inventory

| Store | Logical role | Physical unit | Classification | LocalAgent schema owner? | Rebuildable? |
| --- | --- | --- | --- | --- | --- |
| Memory | 业务对话、摘要、delivered-only exchange | PostgreSQL `messages` / `conversation_summaries` / `message_exchanges` | DURABLE_APPLICATION_STATE | YES，Postgres Memory stores | NO |
| Runtime Event Journal | append-only Runtime 安全事实、sequence、terminal evidence | PostgreSQL `runtime_event_journal` | DURABLE_APPLICATION_STATE | YES，`PostgresRunEventJournal` + `JournalRecord` | NO |
| Snapshot | opt-in 历史 `RunSnapshot` v1 | PostgreSQL `runtime_snapshots`（仅 enabled） | DURABLE_APPLICATION_STATE_OPT_IN | YES，`PostgresSnapshotStore` + Snapshot contract | NO（历史 snapshot） |
| Observability Checkpoint | logger/metrics 幂等消费 offset | PostgreSQL `event_consumption_checkpoints` | REBUILDABLE_DERIVED_STATE | YES，`PostgresEventConsumptionCheckpointStore` | YES（缺口可接受） |
| Chroma collection | KB 派生向量索引 | `chroma_db/` | REBUILDABLE_DERIVED_STATE | Chroma internal = NO；LocalAgent collection/chunk contract = YES | YES（需 KB source + 匹配 embedding artifact） |
| KB source | Chroma rebuild 的业务源 | `data/knowledge_base/` | SOURCE_DATA | 文件/loader contract 由 LocalAgent 管理 | 不应假设可从其他 Store 重建 |
| GGUF / Embedding model | 生成/向量语义依赖 | `data/models/` | DEPLOYMENT_ARTIFACT | NO | 由已批准 artifact 重新部署 |

逻辑 Store 数 = 5，物理 backup 单元 = 5（Memory、Journal、Snapshot、Checkpoint、Chroma）。

### 11.2 Schema / Version / Migration Policy

| Store | Version mechanism | Migration | Historical rewrite |
| --- | --- | --- | --- |
| Memory | Alembic revision `19d1ccbe8526` + PostgreSQL table/schema contract | 显式 `uv run alembic upgrade head`；无自动 SQLite→PG 业务数据导入 | 不修改历史业务正文；migration transaction rollback |
| Journal | Alembic revision `19d1ccbe8526` + row/payload contract | 显式 Alembic migration；startup 只读 readiness | **FORBIDDEN**（不 UPDATE/DELETE/rewrite 历史 row、version、digest、sequence、terminal ordering） |
| Snapshot | row/payload v1（`snapshot_schema_version=1`）+ PostgreSQL schema | Alembic migration；Recovery validation-only | FORBIDDEN（未知版本 fail closed；不写回） |
| Checkpoint | Alembic revision `19d1ccbe8526` + PostgreSQL table contract | Alembic migration；derived state 可按运维策略重建 | 可丢弃整个 derived Store（历史 offset 丢弃，不改变业务 Authority） |
| Chroma | LocalAgent collection metadata marker（`localagent_collection_contract_version=1` + `chunk_schema_version=kb_chunk_schema_v2` + `embedding_compatibility_digest` + `embedding_dimension`） | marker validation + operator rebuild；不碰 Chroma internal SQLite | 不做 internal row migration |

`record/payload schema version != Alembic database revision`。`journal_schema_version=2` 只说明 record digest/payload contract，不是 database migration revision；PostgreSQL schema truth 由 Alembic 管理。

### 11.3 Migration Boundary（frozen）

```text
Schema Migration Runner = Alembic（PostgreSQL canonical schema）
Server startup   = automatic READ-ONLY PostgreSQL schema readiness（reachable + required tables + Alembic head）
Existing-data migration = explicit SCRIPT_ROLE command only（uv run alembic upgrade head）
Backup           = manual stopped-server operational contract，PostgreSQL backup strategy 由 operator 管理
Restore          = manual stopped-server set replacement + PostgreSQL readiness check
Downgrade        = NOT_IMPLEMENTED（forward-only）
Rollback after schema mutation = restore matching pre-migration backup（binary-only rollback NOT ASSUMED）
```

- Store-specific SQL/transaction 与 schema truth 保留在对应 PostgreSQL Store/Alembic migration。
- Server startup 绝不自动迁移已有数据；schema readiness 发现 UNSUPPORTED / FAILED → `never READY`。
- Persistence safe error code：`PERSISTENCE_SCHEMA_UNSUPPORTED`、`PERSISTENCE_PREFLIGHT_FAILED`、`PERSISTENCE_MIGRATION_FAILED`。

### 11.4 Chroma Third-Party Boundary

```text
Chroma internal schema migration = NOT_LOCAL_SCHEMA_OWNER
```

LocalAgent 不读取/不修改 Chroma internal SQLite schema。LocalAgent 拥有 collection/chunk/embedding compatibility contract：
空 collection 可初始化 marker；非空缺 marker / digest / dimension mismatch → REBUILD_REQUIRED（required KB 阻止 READY，显式 optional KB 允许 READY_DEGRADED）。Startup 绝不自动 clear/rebuild。
`bootstrap_local_kb.py` 是唯一 operator-triggered build：`--build-purpose=production`（默认）使用 Settings chunk policy，构建隔离 generation（物理 Dense collection + BM25 artifact），全量验证后原子发布 active.json；`--build-purpose=development` 允许 chunk 覆盖但 manifest 标记 `purpose=development` 且禁止写 active.json。
`embedding_compatibility_digest` 是 configured compatibility descriptor digest（embedding identity / normalization / query prompt 的 canonical JSON → SHA-256），不是 model artifact 的 cryptographic attestation；raw path 不持久化。
Stage5-Phase6-WP1/WP2（检索 provenance 与 Hybrid runtime）：Chroma marker 演进到 v2（`localagent_collection_contract_version=2`）。v2 增加 `generation_id`、`provenance_contract_version`、`provenance_sha256`、`corpus_id`、`source_manifest_sha256`、`chunk_policy_sha256`、`chunk_manifest_sha256`、document/chunk counts、`embedding_asset_tree_sha256`。v1 collection 对 BASELINE 仍合法；对 HYBRID_RRF 一律 REBUILD_REQUIRED（不自动迁移、不从 chunk rows 推断 provenance）。`LOCAL_AGENT_RETRIEVAL_STRATEGY`（默认 BASELINE）在 lifespan 捕获一次；HYBRID_RRF 需要完整 v2 generation，校验器保留已加载 BM25 index 并由唯一 lifespan composition root 注入独立 Hybrid adapter。Hybrid 使用一个合并 Dense channel 与唯一 BM25 sparse channel，串行在既有 `RERANK` slot 执行 RRF；没有 Chroma keyword、单通道 RRF、Dense score threshold 或 baseline fallback。BM25-only 候选必须向 active Dense collection 精确回取正文与 citation metadata。完整描述见 `runtime_operations_runbook.md` 的 KB Generation Build / Rollback Runbook。

### 11.5 Backup / Restore / Rollback Contract

- MUST_BACKUP（同一 Server-stopped backup epoch）：Memory DB、Journal DB、Snapshot DB（仅 enabled/存在）、KB source、known-good config reference。
- OPTIONAL_BACKUP：Chroma directory（可加速 restore，correctness 依赖 source + matching embedding artifact rebuild）。
- BACKUP_OPTIONAL / RECREATE：Observability checkpoint（derived，startup 仍 required）。
- Restore success 至少要求：显式 full preflight PASS、Server `READY`（或 allowlisted `READY_DEGRADED`）、required durable Stores 可读、health/readiness smoke PASS。
- 代码回滚与数据回滚是两件事；回滚只能部署已知良好的 Coordinated artifact/configuration。

### 11.6 Migration vs Recovery

```text
Deployment Migration != Runtime Recovery Validation
```

Migration 处理 deployment upgrade 中的 Store schema/compatibility（显式 SCRIPT_ROLE，Server stopped）。Recovery 仍为 validation-only：`RecoveryValidator` 只读 Snapshot + Journal 返回 immutable `RecoveryAssessment`；不写 AgentState、不启动 replay/resume、不从 Registry/Memory/adapter 回填历史事实。Migration/backup/restore 均不是 Runtime Recovery，也不改变其 validation-only 边界。

## 12. Trace Export Dispatch / Exporter（WP4-B）

WP4-B 是 application-scoped、consumer-neutral 的 Trace export 分发能力：把 WP4-A
已校验的公共 `TraceExportEnvelope` 值以 bounded、非阻塞、best-effort 方式交给
transport-neutral adapter。本部分只描述已实现能力；`production external
delivery` 仍 `NOT_IMPLEMENTED`（WP4-C）。

### 12.1 Final Export Pipeline

```text
SpanHandle._end()
  -> InMemorySpanRecorder.record(completed SpanRecord)
     -> local recorder bookkeeping FIRST（lock 内：移除 active、append 或 closed drop）
     -> recorder lock released
     -> single optional completion observer
        -> TraceExportDispatcher.observe_completed_span(record)
           -> project_span(record)                 [WP4-A Owner]
           -> TraceCompatibilityEvaluator          [WP4-A Owner]
           -> bounded queue.Queue[TraceExportEnvelope]
              -> single application-owned daemon worker
                 -> TraceExporter.send(TraceExportEnvelope)
```

raw `SpanRecord` 永不到达 exporter adapter；adapter 输入严格为
`TraceExportEnvelope`。

### 12.2 TraceExportDispatcher Owner（APPLICATION_SCOPE）

Owns：`project_span()` invocation 时机、`TraceCompatibilityEvaluator` consumption、
bounded export queue（`queue.Queue(maxsize=capacity)`，显式正整数 capacity）、
单 daemon worker、submission/drop 计数、content-free health、bounded
flush/close 生命周期。

Does NOT own：Trace export 语义合同/schema/value-domain、fingerprint、
compatibility 语义（均仍归 WP4-A Owner）、Runtime outcome、Journal、Snapshot、
Recovery、AgentEvalOps mapping、retry/batch/durability、transport-specific
mapping。

Producer 路径（`observe_completed_span`）只做 SpanRecord type check、projection、
compatibility、状态/计数同步与 `put_nowait`：无 I/O、sleep、await、retry、
blocking put；绝不调用 exporter。worker 是 adapter 的唯一调用者：串行 `send`，
per-item 至多一次 transport attempt；adapter 普通异常被隔离并继续，只有
dispatcher 内部不变量失败才进入 `FAILED`。

### 12.3 TraceExporter Protocol（envelope-only）

`core/runtime/trace_exporter.py`：transport-neutral `Protocol`：

- `send(envelope: TraceExportEnvelope) -> None`：对单 envelope 一次 transport
  attempt；成功返回不代表 remote durable persistence；
- `close(timeout_seconds: float) -> bool`：bounded 物理关闭，至多一次。

无 `start/open`、无 adapter `flush`、无 queue/retry/batch。禁止输入 raw
`SpanRecord`、OTel-shaped mapping、dict 或 JSON 字符串。

### 12.4 Recorder Observer Seam

`InMemorySpanRecorder` 有且只有一个可选 `completion_observer`
（`Callable[[SpanRecord], bool | None]`，构造注入，默认 `None`）：

- 在权威本地 bookkeeping 之后、recorder lock 释放之后 best-effort 调用；
- observer 普通异常被隔离，不改变本地 recorder truth；返回值不影响任何业务
  行为（False 只表示导出侧通道拒绝，不是本地 recorder 失败）；
- 无 generic fan-out、observer registry、plugin framework 或多 sink 排序。

### 12.5 RECORDER_CLOSED Semantics

`recorder.close()` 会把 close-start 存在的 active spans 以
`status=CANCELLED`、`error_code=RECORDER_CLOSED` 收口。这些 completed
`SpanRecord` 遵循既有 recorder closed/drop bookkeeping（不进正常 completed
snapshot，`dropped_span_count` 递增），**且**仍通知 completion observer——它们
是经正常 record seam 的真实终态。

### 12.6 Producer Barrier

`span_recorder.close()` 成功返回 = exact producer barrier：close-start 所有
active handles 已同步完成 end → local record/drop → observer invocation；之后
新 `start_span()` 只返回 noop handle，不再产生真实 exportable `SpanRecord`。

### 12.7 Application Lifecycle Ordering

`ApplicationRuntimeServices` 冻结 target 顺序：

```text
observability_dispatcher -> span_recorder -> trace_export_dispatcher
-> snapshot_store -> event_journal -> remaining targets
```

- Flush：trace exporter flush 是 pre-close drain，不替代
  `dispatcher.close()` 内嵌 final drain；
- Close：`span_recorder.close()` → producer barrier →
  `trace_export_dispatcher.close()`（stop accepting → final accepted barrier →
  bounded drain → worker shutdown → `adapter.close()` → bounded join）。

`trace_export_dispatcher` 是 optional dependency（默认 `None` = disabled-by-
absence）：absent 时不产生任何额外 target/component result/worker/queue/drop，
不创建 Noop exporter 或 disabled dispatcher 对象。

### 12.8 GracefulShutdown Boundary

`GracefulShutdownCoordinator` 仍是整体 shutdown orchestration Owner。WP4-B 未
新增 shutdown orchestration phase、未改 ShutdownReport schema、未建第二 shutdown
Owner；`ApplicationRuntimeServices` 的 ordered targets 已足够表达 exporter
lifecycle。

### 12.9 Component Truth

Exporter lifecycle 以独立 `RuntimeComponentResult` 表达：
component=`trace_export_dispatcher`、operation=`FLUSH`/`CLOSE`。不 merge 入
`observability_flush_status`/`trace_flush_status`，不新增 ShutdownReport 字段。

Close 结果按 dispatcher content-free 生命周期事实分类（Phase 3.3 R1 + R2 修复）：

- 物理 lifecycle 已结束（`state == CLOSED`）但 adapter close 返回 False /
  抛异常（被隔离）→ `RUNTIME_TRACE_EXPORT_CLOSE_FAILED`；
- worker fatal（`state == FAILED`，worker 已死，close 不经 deadline 耗尽
  立即返回 False）→ 也是失败 → `RUNTIME_TRACE_EXPORT_CLOSE_FAILED`
  （不是 timeout）；
- deadline 到期而 lifecycle 未完成（`state == CLOSING`，worker 可能仍存活）→
  `RUNTIME_TRACE_EXPORT_CLOSE_TIMEOUT`。

不把每个 `close(False)` 都报为 timeout；不把已知 worker fatal 误报为
timeout。`CLOSED` 状态可能与 close result False 共存（adapter 物理 close
失败）。真实 `_invoke_bounded` deadline 过期由调用方 TimeoutError 分支映射为
TIMEOUT，不被 post-call 状态分类覆盖。独立 Final Re-Gate 将复核 worker
fatal / FAILED 状态的 component truth（本文档不预先声明该探针结果）。

### 12.10 Delivery Semantics

- overall delivery = `BEST_EFFORT`；
- 每个 accepted envelope = 至多一次 transport attempt；
- queue acceptance ≠ attempted ≠ sent ≠ remote durable/ack；send 成功不代表
  remote durable persistence；
- 进程崩溃可丢失 queued/in-flight envelopes；
- 不承诺 at-most-once delivery、at-least-once、exactly-once 或跨进程顺序。

### 12.11 Queue / Backpressure

`queue.Queue` thread-safe、显式正 bounded capacity；producer `put_nowait`
非阻塞；full 时 `DROP_NEWEST / REJECT_INCOMING`（不 evict 已 accepted item）。
Exporter backpressure 绝不阻塞 Runtime business path。不复用
`RuntimeEventChannel`/`asyncio.Queue`。

### 12.12 Concurrency / Ordering

Span completion 可来自多个线程；producer 路径 thread-safe、bounded、
CPU/local-only。单 export worker 串行 adapter send（最大并发 1）。Queue FIFO
只是本进程 local handling order，不承诺 parent-before-child、sibling 顺序或
`RuntimeEventChannel.sequence` 语义顺序。

### 12.13 Flush Semantics

`flush(timeout)` 捕获 `accepted_total` barrier；成功表示 barrier 前所有
accepted envelopes 已完成其单次 attempt 处理（success 或 transport failure），
不代表全部 sent/remote durable/ack。timeout 返回 False、flush_failures 递增、
worker 继续；不立即 drop pending。

### 12.14 Close Semantics

`close(timeout)`：停止接受 → 捕获 final barrier → bounded drain → worker
shutdown control（单 sentinel）→ `adapter.close(remaining)` → bounded join。
幂等、并发 safe（单 physical close owner）。timeout 且 worker 仍存活时不得
标记 CLOSED；后续 close 可继续 bounded wait。`CLOSED` 表示物理生命周期结束，
不表示 close error-free。

### 12.15 Retry / Batch / Durable / Serialization

- retry = `NOT_IMPLEMENTED`（每 accepted envelope 至多一次 transport attempt；
  现有 Model `RetryExecutor` 属 invocation 语义，与 exporter 无关）；
- batching = `NOT_IMPLEMENTED`；
- durable delivery = `NOT_IMPLEMENTED`（无 outbox/spool/ack log；进程崩溃可
  丢失 queue/in-flight；无 Trace/Journal/Snapshot replay）；
- generic consumer-neutral wire serialization = `NOT_IMPLEMENTED / DEFERRED`
  （通用 wire/OTLP adapter 仍未实现；AgentEvalOps-specific TraceExportEnvelope
  使用独立的 v2 wire contract 与严格 serializer，Go 保留两个已知 v1 reader）。

### 12.16 Disabled / Production Enable Boundary

WP4-B disabled mode = dispatcher absent（`completion_observer=None` +
`trace_export_dispatcher=None`），不创建 worker/queue/adapter。WP4-B 自身目前
没有 concrete production external adapter、没有 `server.py` wiring、没有
endpoint/auth 配置；这些属于 WP4-C（唯一 Composition Root
`server.py::lifespan()` 注入）。

### 12.17 Metric Drop Reason Vocabulary

`runtime_trace_export_dropped_total{reason}` 使用 dispatcher code-owned 有限词表
（`TraceExportDispatcher.TRACE_EXPORT_DROP_REASONS`，恰好 7 个值；
`core/runtime/metrics.py` 只 import 同一常量做 descriptor bounded_values，不复制
词表）。冻结语义：

- `projection_failed` / `incompatible` / `queue_full` / `closed` /
  `transport_failed`：projection/compatibility/入队/关闭/transport 阶段的
  真实丢失或拒绝；
- `shutdown_timeout`：final dispatcher shutdown deadline 实际到期，且 queued
  envelope 因此（而非其他原因）被 final lifecycle 永久放弃；
- `worker_unavailable`：唯一 export worker 不可用/已死，queue 无法再被 drain，
  queued envelope 在 finalization 中被永久放弃。

**`failures{stage=worker}`（回答"哪个组件失败"）与
`dropped{reason=worker_unavailable}`（回答"为什么该 envelope 丢失"）是互补
事实**，不是同义重复；worker fatal 只发 `stage=worker` failure，其 abandonment
drop 只使用 `worker_unavailable` reason（不得使用 `shutdown_timeout`）。该词表
属于 WP4-B `TraceExportDispatcher` 的 `INTERNAL_RC` operational contract，不是
WP4-A `PUBLIC_VERSIONED` Trace Export Contract；不修改
`TraceExportEnvelope`/fingerprint/health schema/lifecycle。

## CI 执行状态查询与准入选路

`core/agent_platform/ci_status.py` 定义 `ci_execution_status`、只读 `ci_query_execution_status` 和 `ci_status_adapter`。
入口为 HUMAN `POST /api/ci/incidents/{incident_id}/executions/{execution_id}/status-query`；原 GET 查询及诊断任务保持原语义。
服务端 `CIStatusService(mode=...)` 控制 `FAST_PATH`（默认）或 `AGENT_LOOP`，不接收客户端模式/Adapter/options 覆盖。
输入严格为 `{task_type: CI_EXECUTION_STATUS, incident_id, execution_id}`；输出 `ci-status.v1` 包含 `kind=STATUS`、incident_id、execution_id、state_revision、summary，后两项直接取 `IncidentService.execution_detail`，不创造 CI 状态。拒绝和失败不属于查询成功。

两组共用 Definition、Schema 和无参 Tool（参数 `{}`），冻结相同工具可见范围；业务服务对两组都申请 180 秒总 Deadline。普通组走原 `durable-agent-loop.v2`；Fast Path 走 `fixed-plan.v1`、一个 final AGENT Step、原 AgentAdapterFactory/MultiAgentDriver、Completion/OutputGate，整条查询不调用模型。查询两组均关闭对话记忆写入及模型提炼（`persist=False`），Run/Tool 的原关系持久化仍启用。

`resume_input.adaptive_route` 记录 `policy_version=ci-status-routing.v1`、canonical SHA-256 `policy_digest`、`mode`、`reason=EXPLICIT_STATUS_QUERY`、`query` 和最小 `principal`（user_id、subject、tenant_id、expires_at，无 token/密钥）。恢复只读原字段，核对原 execution_policy，不重新选路或替换用户输入；缺字段的旧非查询 Run 仍走原逻辑。原绝对 Deadline、Lease/Fencing、取消和 OutputGate 继续有效。

Fast Path 复用 AgentRouter 的静态权限、参数构造、invocation 风险/审批、资源授权及 ToolExecutionService，稳定 Tool invocation_id 为 UUIDv5(`ci-status:{run_id}:{step_id}:{query digest}`)。仅该冻结模式下的查询 Tool 额外启用原 prepare/start/commit/replay；仍为 NONE/READ_ONLY。COMMITTED 重放原正文，STARTED/UNKNOWN 不重新读取、不伪造成功，不承诺 exactly-once execution。普通 Loop 使用原 action identity 与持久化机制。

该普通查询 Loop 是新接线的对照；未测量性能收益。动态停止、跨路径升级和跨模式评测协议不属于当前能力。

## Durable Agent Loop v1

显式 `durable-agent-loop.v1` 在一个既有 Step 内执行多轮模型决策，每轮至多一个工具调用；默认仍为 `fixed-plan.v1`。`core/runtime/agent_loop/` 拥有决策合同、有界推进和冻结上下文重建，复用既有 ModelInvocationRouter、ToolExecutionService、Step Completion 和 Terminal Owner；不增加 Scheduler 或工具执行 Authority。

Alembic `0031_durable_agent_loop` 增量扩展 execution root 的 policy/operation 预算，新增 `runtime_loop_frames` 与 `runtime_loop_iterations`。Frame 阶段为 `NEED_DECISION → DECISION_ACCEPTED → WAIT_TOOL → NEED_DECISION`，Final/Refusal 进入 `RESULT_READY`，受控停止进入 `STOPPED`。Iteration 为 `OPEN/ACCEPTED/OBSERVED/CLOSED`。接受决策事务先保存唯一模型 attempt、action identity 和恢复材料，提交之后才进入工具治理/审批/执行；Observation 仅从已持久确认的工具结果提交。模型 attempt 的完整请求 digest 与 iteration 的 messages context digest 分别保存。

Final 通过原 OutputGate/EventChannel 事务同时写不可变 Frame receipt、Journal `OUTPUT_DELTA` 和 ClientEventFeed cursor。Receipt 校验已接受模型结果、决策 digest 与输出正文 hash；恢复重用同一持久输出事实。已有 Run terminal 事务继续是唯一 terminal Authority。独立 `loop-evidence.v1` 从受控聚合生成安全投影，不修改 Trace v2。

### 显式 Context Snapshot 与有界压缩

仅 `durable-agent-loop.v1` 的受信 `AgentDefinition.business_options.context_policy` 指定 `version: 1` 时启用。`agent_loop/context.py` 构造不可变 `context-snapshot.v1` 与 Source/Mandatory Manifest；`compaction.py` 选择完整旧只读工具组、严格解析摘要并准备模型输入。整个冻结 Seed、最近两组、所有副作用/分类不明组及显式 mandatory 组原样保留；摘要仅作为 user data。PASS 仅证明结构、来源、覆盖和预算，语义保持为 `NOT_PROVEN`。

模型仍经 AgentRouter → ModelInvocationRouter → 原 BudgetLedger/持久 Attempt；完整 messages、tools、response schema、framing 与 output reserve 在最终选项确定后评估。Repository 接受 Snapshot 并原子绑定 OPEN Iteration，随后 DECISION STARTED 再核对 Snapshot/完整 request。COMPACTION 使用独立 purpose 和 `context:{operation_id}`，不创建业务 Iteration、不进入 OutputGate。未启用的 Loop 与 fixed-plan 保持原路径；不扩展 Trace v2、loop-evidence.v1 或 Go Execute。
