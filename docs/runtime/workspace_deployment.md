# AgentCore Web 与 AgentEvalOps 联合部署

AgentCore Web 是正式用户入口。AgentEvalOps Go API 和 Go Worker 分开运行，使用同一个评测数据库；AgentCore 使用独立数据库和 Redis。浏览器只访问 AgentCore。

## 启动基础设施

- AgentCore 仓库默认位于 `D:/PythonProject/Local_Agent`。使用 [runtime_deployment_runbook.md](runtime_deployment_runbook.md) 中的 PostgreSQL、Redis、单进程后端和安装说明。
- AgentEvalOps 仓库默认位于 `D:/PythonProject/AgentEvalOps`。复用 `docker-compose.go-rehearsal.yml` 的 PostgreSQL、迁移与 Go 服务，或按下方命令运行。两个项目分别创建数据库，并在各自仓库执行 Alembic。AgentCore 为 `uv run alembic upgrade head`，AgentEvalOps 在 `backend/` 为 `python -m alembic upgrade head`。当前 head 分别为 `0063_workflow_checkpoints` 与 `c17a00100001`。
- AgentEvalOps 使用已授权的 Go writer cutover 流程及各自受限的 API 和 Worker 数据库角色。API 角色授权由 `go run ./cmd/api -print-role-grants <role>` 展开，再由数据库运营人员执行。应用启动只检查权限，不修改 writer epoch 或自行授予权限。

## 工作台、身份和签名

AgentCore 配置 `LOCAL_AGENT_DATABASE_URL`、`LOCAL_AGENT_REDIS_URL`、用户 JWT 公钥、Issuer 和 Audience，随后按部署选择 Native 模型配置。AgentEvalOps 项目管理员预配相同 UUID 的 HUMAN 用户，加入对应 Organization 和 Project，授予实际需要的 Capability。Space 与 Project 绑定格式见 [runtime_configuration_reference.md](runtime_configuration_reference.md)。

- 两端配置独立 BFF 委托密钥 `LOCAL_AGENT_EVALUATION_SIGNING_KEY` 与 `PRODUCT_WORKSPACE_SIGNING_KEY`，使用同一个高熵值。AgentCore 同时配置 `LOCAL_AGENT_EVALUATION_ORIGIN` 和 `LOCAL_AGENT_EVALUATION_BINDINGS_FILE`。
- 在线目标使用另一把密钥。AgentCore 和 Go Worker 均配置 `LOCAL_AGENT_WORKSPACE_EVALUATION_WORKER_KEY`，Worker 配置 `LOCALAGENT_WORKSPACE_ENABLED=1` 和 `LOCALAGENT_TARGET_CONFIG`。Target JSON 包含 `base_url`、`token_env`、`max_response_bytes`、`call_milliseconds` 和已有 `http` 超时策略。 `token_env` 指向前述 Worker 密钥变量。生产服务通信使用 HTTPS，本机回环演练可用 HTTP。
- 评测 Profile 中将 `run.target.kind` 配为 `WORKSPACE_AGENTCORE`，保留现有冻结 Evaluator、Subject 和超时合同。浏览器选择具体 Agent 修订或合法 Workflow 发布版本。Native Case 输入包含 `query`。固定文本 Workflow 的 Case 必须显式声明 `workflow_fixed_input: true`。需要审批、CI 输入或未获准 Runtime 实例的 Workflow 不接纳自动评测。
- 更改模型配置或 Runtime 部署语义时更新 `LOCAL_AGENT_WORKSPACE_EVALUATION_RUNTIME_REVISION`。旧已接纳尝试继续查询原 Run，新接纳重新检查冻结配置。
- Workflow 在线评测从接纳起绑定评测 Run、Attempt、Case 版本和冻结授权。迁移 0058 前的旧 Workflow Run 继续通过普通历史接口读取。没有该绑定的旧 Run 经 Worker 查询时拒绝关联为评测证据。
- `LOCAL_AGENT_WORKSPACE_SHARED_KB=1` 仅用于运营人员已确认整个部署的知识库对用户共享的配置。聊天附件只供相同私有会话读取。私有资料不要纳入共享部署知识库。

## 按顺序启动

AgentEvalOps 的 `go-backend/` 以各自受限数据库角色的 `DATABASE_URL` 分终端运行。API 还需 `PRODUCT_API_PEPPER`。

```powershell
go run ./cmd/api -listen 127.0.0.1:8081
go run ./cmd/worker -worker-id workspace-local
```

AgentCore 在仓库内构建 Web，并启动 API。

```powershell
npm --prefix web ci
npm --prefix web run build
uv run python server.py
```

用户打开 `http://127.0.0.1:8000/workspace/`，登录后选择已绑定 Space。原独立 Next.js 由 Compose `legacy-ui` profile 保留给兼容维护。Native 聊天、任务和审批可以在评测未配置或 Go API 不可用时继续使用。OpenCode、DSH 仍按各自 Runtime 受信实例及 Workspace Binding 配置启动。

## 验证和关闭

- AgentCore `GET /readyz` 与 Go `GET /health/ready` 分别检查。工作台找不到静态资源时先构建 `web/dist` 并重启 AgentCore。评测显示未配置时检查 Secret、绑定文件及 Project 成员关系。服务不可用时检查 Go API 与通信地址。
- Worker 的日志和 PostgreSQL 中的 Attempt、Work、Result 是执行诊断来源。AgentCore 的 Run、Trace 和确认输出由原接口核验。服务重启后通过原标识查询，未知接纳使用原幂等标识。
- 使用各进程的正常终止信号。先让 Worker 停止获取任务并收口，再按既有部署流程停止 Go API、AgentCore 和基础设施。短期停止 Go API 不结束已有 Worker 或任务。重新启动时保留原数据库卷及部署身份。

## 工作台只读核验任务

升级到 `0063_workflow_checkpoints` 后，原 Workflow 仍使用 `legacy`。已有新版任务、任务事件或已发布图时拒绝降级。无需新增服务。只读核验按以下合同运行。

- `POST /api/v1/spaces/{space_id}/tasks` 接受 `DYNAMIC`、`GRAPH` 和 `PUBLISHED_GRAPH`。前两者包含 request_id、goal、source、targets。2 至 6 个 target 分别给出 Native 配置的 config_id、revision 和完整单行中必须包含的 contains。服务端为其分配 a1、a2 等别名。同一配置可绑定不同关键词。动态目标可用 after 指定必须在前序目标之后出现。控制器传递已验证行号、摘要和依赖引用，复核来源与顺序，不能据此证明材料本身真实。动态计划拒绝额外字段及越权目标。
- 管理员可用 `POST /api/v1/spaces/{space_id}/workflow-graphs/publish` 发布 GRAPH，包含 workflow_id、name、goal、targets、graph，不含 source。版本为冻结快照摘要。GET 同级 workflow-graphs 列举版本。PUBLISHED_GRAPH 需要 workflow_id、version、request_id、source。审批图限具备管理权限的发起人。动态私有定义不进入发布目录。
- 图首节点为入口，按正向拓扑顺序声明 nodes。每个节点含 key、kind、default。agent 节点指定 agent 别名，可设 approval。verify 节点不调用模型。fact 为目标别名，值为原文匹配行数。cases 按 value 严格类型相等匹配，未匹配走 default。边含 target，返回自身或前序必须声明正 back_limit。出口为 SUCCESS、WAIT_USER 或 INCOMPLETE，成功仍须满足所有冻结目标。visits 最大 12。
- workflow_runs 拥有业务状态、checkpoint、deadline、lease、fence 和 revision，workflow_task_events 记录有序转移与原 Run 引用。子 Run 由 RunControl 接纳。常规步骤只允许 core_router Native 配置，每次最多 1 模型请求，规划零工具，核验最多 1 次绑定原文的 task_evidence_line。常规步骤无外部 Runtime、个人设备、Sandbox 或 MCP 派发。专业固定版本步骤见下文。总期限 10 分钟，最多 12 次访问和 Run、1 次重规划、1 次非法计划纠正。可通过 limits 配置冻结 input_tokens、output_tokens、total_tokens 和 no_progress，默认 131072、24576、155648、3。每次预扣输入序列化字节数加 2048 及输出上限 2048，最终请求仍须符合可靠计数或绑定的字节上界。供应商完整报告按实际 Token 结算，否则保守占用，不推算费用。未接纳且封锁派发后才退还运行额度。等待不消耗无进展次数，版本更新不清零。

动态任务按材料顺序采集首条匹配。多个独立候选会增加首条来源复核，后续证据同时匹配并更新既有目标时使旧引用与依赖闭包失效。顺序不符可改取符合顺序的行，引用错误可收窄到指定源行。重规划沿用原额度并保留历史计划、失效引用和独立成果。无可行路径、无进展或额度不足时停止。
- 详情 `GET /api/v1/workspace/tasks/WORKFLOW/{task_id}` 的 loop 返回版本、证据引用和余额。追加 `/events?after_cursor=N` 按任务序号短连接补流，409 时刷新快照。产物为依托原 Run 已确认输出的文本摘要引用。任务操作 `POST /api/v1/spaces/{space_id}/task-loops/{task_id}/{action}` 需 request_id、revision、visit、digest。approve 和 reject 还需 binding，WAIT_USER 的 resume 需 supplement。cancel 先封锁新派发，未证实终止的 Run 继续对账。截止也向原 Run 请求取消，UNKNOWN 或 DEADLINE_UNKNOWN 保留预约，约每 30 秒按原 ID 重查。只有可信终态才结算，迟到产物仅记录在历史访问中，不恢复推进。
- WorkflowService 周期扫描仅对账既有事实。无人登录时不发起新执行。LOGIN_REQUIRED 可由原发起人重新鉴权后继续。UNKNOWN 保留预约，DEADLINE 和 INCOMPLETE 通过 PAUSED 的 reason 表示。断开浏览器不取消任务。

## 长期任务 Mission

设置 `LOCAL_AGENT_MISSION_SCHEDULER_ENABLED=1` 并完成 0064 迁移后，在本人个人空间打开“长期任务”。开关默认关闭，关闭时不接受新建，仍可读取及撤销。每个启用进程一个调度循环，正常间隔 2 秒，每批最多 16 个，短租约 30 秒。数据库不可用时等待 5 秒。等待只保留数据库事实，不常驻模型、工具和 Run Slot。关闭全部调度进程会延迟唤醒和结算，期限和授权仍按数据库时间判定。

1. 通过 `POST /api/ci/scenarios` 创建 stale_case_input。使用同一用户在个人空间发布 Native 固定图，两次串行 Agent 访问，目标依次为 FAIL、CASE，无分支、回边或审批。只支持 core_router 及其 task_evidence_line 只读能力。
2. 在工作台选择版本、填写实例 ID、同意受限委托。API 根为 `/api/v1/spaces/{space_id}/missions`，创建需 request_id、instance_id、workflow_id、version、含时区的 deadline_at、grant_until 和 consent。最长 90 天。interval_seconds 默认 300，最短 5。默认 limits 为 3 个子任务、6 次模型、6 次工具、540 活跃秒、65536 输入 / 12288 输出 / 77824 总 Token、288 次检查、320 次唤醒、3 次重试和 288 次连续无进展检查。
3. 原场景 executions 产生失败后，服务从首个匹配故障提取错误、用例及环境。诊断产物保存在原 Task 及 Run。通过原故障 actions 预览并由用户确认 REFRESH_CASE_INPUT 后，再执行 verifications。仅同故障、同用例、同环境及有效修复版本的可信 PASS 才能完成，普通 PASS 不关闭任务。
4. 详情 last_sequence 用于 `/{id}/stream?after=N` 短连接补流，游标越界 409 后重新读取详情。历史可用 events 和 cycles 读取。pause、resume、cancel、revoke 需 expected_revision。撤销不支持恢复授权，需要新建。暂停使旧执行意图失效，继续仅重新检查可信事实，不重放已登记动作。取消或过期不证明外部执行已终止，结算未完成时按原 ID 对账，不强制释放 UNKNOWN。

子任务通过原 Task 创建事务和 Supervisor 入场。父级按单轮最多 180 秒预约并限制子任务绝对期限，按预约到结算的访问时间向上取整保守扣账，最多扣除本轮预约。此数可能包含恢复等待，非供应商计费时间。不可用的 Token 用量按预约上界计。只允许个人空间当前 USER 主体，禁止自动修复、个人设备、动态代码和外部 Runtime。原 Stage8 Mission 路由保持独立。

## 工作台资产版本与发布

升级至 `0065_workspace_asset_versions` 后，在工作台资产页保存个人 Skill 或冻结已有 Agent。API 使用 `/api/v1/spaces/{space_id}/assets` 和 `/publications`。个人 Agent 使用固定的 Native core_router。启用 `LOCAL_AGENT_WORKSPACE_CHAT_DURABLE_LOOP=1`，远程模型需具备可用的请求计数策略。仅在部署方接受估算准入时启用 `LOCAL_AGENT_ORDINARY_ESTIMATED_REQUEST_ADMISSION=1`。无法建立持久循环时资产执行失败关闭。

Skill 保存为 UTF-8 文本与最多 31 个 `references/**/*.md` 虚拟资源，包含正文的每个文件按 JSON 转义后最多 60000 字节，原文合计最多 1 MiB。资源不访问宿主文件系统，脚本和权限声明不受支持。先发布团队 Skill，再按目标团队的 Skill 版本与只读 MCP 绑定冻结 Agent。申请人与批准人必须不同。仅使用运维已配置的受信服务与执行主体授权。绑定变化后需重新冻结和审核。撤销阻止后续执行，历史记录继续按当前空间和对象权限读取。

提交任务使用 `asset_version`，不同时指定个人设备、Sandbox 或其他配置。图目标使用 `config_id`、`revision` 和 `version_id` 固定正式版本。允许单一正式目标或混合图。动态任务和 Mission 不接纳正式版本。图节点 `tools` 省略时采用版本授权上界，指定时只允许子集，空数组强制纯文本，读取引用须同时允许加载正文。旧配置保留原取证授权。含依赖且启用工具的步骤复用持久循环，每次最多 5 次模型及 5 次工具调用，预约输入 49152、输出 8192、合计 57344 Token，受整图 12 次模型、12 次工具和共享 Token 总量限制。审批等待只恢复原预留 Run。调查结果投影 `asset.investigation` 只接受同一 Run 的完整成功回执与输出中一致的 job_id、case_id、failure 和 evidence_id，附操作 ID 和回执摘要。其他文本不声明核实。存在已保存版本时禁止降级删除资产表。

正式 MCP 资产要求运维在受信 HTTP 服务配置中指定稳定的 `deployment_id`（1 至 128 位字母、数字、点、下划线、加减号），重启后由管理员重新保存空间绑定。与端点摘要、server_id、初始化 name/version、TaskMesh 专属版本共同冻结。协议自报仅用于识别漂移，服务认证仍依赖受信配置和传输授权。身份变化或旧版本缺少身份时必须重新绑定、冻结和审核，不回填旧版本。普通未版本化连接沿用原合同。审批后启动前确定性拒绝保留原审批和领取，记录 NOT_COMMITTED、空 started_at 和安全错误码，不重试。已启动且结果不确定时沿用 UNKNOWN 对账。

## TaskMesh 合成信号调查与定向回归

部署端为同一个 workspace_managed TaskMesh server 指定稳定 deployment_id。按租户、团队空间、成员分别配置 get_ci_evidence 的 LOCAL_AGENT_MCP_READ_GRANTS 和 submit_job 的 LOCAL_AGENT_MCP_WRITE_GRANTS，禁止凭证跨主体复用。保留专用 get_submission 供系统按原操作只读恢复，不向模型开放。TaskMesh 操作员需独立配置来源和发布许可。撤销时同步禁用空间工具并在 TaskMesh 重载授权。

团队审核 Native Agent 和 Skill 后发布 signal_ci 单步固定图，只授予来源读取和 Skill 工具。成员从已发布图提交 Job、Cluster 和 Revision。每空间每簇固定一个调查，修订变化要求人工复核。按 Next 读完同一快照才接纳失败证据。每步最多五次工具调用，超出上限的调查会暂停。来源数据和模型诊断均无写权限。

在个人空间创建 SIGNAL_RELEASE_WAIT，引用自己已完成的团队调查、原失败资源和 Case、预期新摘要及限时授权。开启 LOCAL_AGENT_MISSION_SCHEDULER_ENABLED。所有者可向 Mission 的 release-hint 提交 event_id 和 build；该提示只触发重新查询。定时检查同样消耗预算。确认发布后需由成员申请 Native 回归并单独批准。审批后原提交失联时只查原 Operation，禁止换键重发。仅当独立结果吻合目标、输入、有效 Attempt 且安全结算后显示 VERIFIED。取消本地等待不代表远端已停止，物理资源以 TaskMesh 为准。

## 受治理的团队资产

先在 AgentEvalOps 空闲写窗口升级至 c18a00100001，再将 AgentCore 升至 0066_workspace_releases。
API 使用 eval-api -print-role-grants 的受限角色，确认 evaluation_runs 仅就状态原因追加 UPDATE(status_reason)，撤掉遗留的 evaluation_attempts.UPDATE(task_ref)。
在线 Worker 沿用独立执行角色，在已有离线权限上读取 evaluation_observations 和 evaluation_online_* 规则、绑定、额度、任务及结果表。
授予 evaluation_online_admissions、evaluation_online_works、evaluation_online_results 的 INSERT 和 evaluation_online_works、evaluation_online_project_limits、evaluation_online_rule_usage、evaluation_online_backfills 的 UPDATE。以 -online-concurrency 1 起步，启用前设置项目与规则预算。不要给 Worker 资产审批或业务写权限。

在原有空间评测绑定中配置 releases.AGENT 和 releases.SKILL，每项包含 profile、dataset、policy，后两项使用 entity_id 和 version。SKILL 还需指定已发布的代表 Agent UUID 作为 host。使用 WORKSPACE_AGENTCORE 目标和必需的 task_success.v1，日常回流要求首个指标为任务成功枚举。启用 durable loop 和适用的模型准入策略，变更部署时递增 workspace_evaluation_runtime_revision。候选仅支持无外部工具的 core_router 和文本 Skill。
quality_key_env 指向 LOCAL_AGENT_QUALITY_KEY_ 前缀的环境变量，使用对应项目的 WRITE 机器密钥。quality_examples 按明确授权问题配置 answers 短答案白名单及 criteria，未授权不投递正文。配置低比例抽样的 workspace-run.v1 TRACE 规则。日常确认账户同时需要团队管理、项目 REVIEW 和 PUBLISH_DATASET 权限，盲审与仲裁沿用原分权要求。

升级前的 PUBLISHED 团队 Agent、Skill 不自动接收新流量。管理员在资产页按 UUID 核对审批、依赖和可用性，显式认领历史稳定版本。新任务、显式选版、图发布和新图运行受路由约束。旧检查点保留原绑定，危险版本用紧急撤销。后续评测需要作者向目标团队授权对应源版本。
回退时暂停新增发布及流量，停用在线 Worker 和质量投递配置，保留数据库、历史回执与检查点。旧应用缺少路由守卫，不应直接恢复团队资产写入或新任务入口。恢复支持治理的应用后再开放。

### 线上质量投递与补评

绑定文件在进程启动时加载。撤权、变更标准或改绑时先停止各旧副本的补扫，再以统一新配置重启所有副本。已在途或已接收的数据无法靠修改配置撤回。每次领取及发送前按当前 Run、团队、项目、正文许可和机器密钥环境变量复核。密钥暂缺或远端暂不可用时退避，结果未知只按原身份原内容重试。绑定或许可失效、身份被拒或内容改变时隔离并保留原记录，不自动迁移、改写或重发。

负反馈可从原运行重取获准的证据，不重跑业务。相同评测器版本、指标和有效判分输入跨规则复用工作。同一执行和口径已有完整证据工作时，迟到缺证观察只留准入记录。按评测端接收次序在已建工且正文完整的观察中选择最新组，组内失败优先，必要结果全部通过才算通过，待评、异常或只有缺证均为 UNKNOWN，历史仍可查。失败回流复核当前有效结果与正文授权。两端同步部署，评测端返回证据完整性、组序、必要性和明确无观察的运行 ID。质量查询每批最多 20 个运行，临时失败仅该批未知，明确身份或项目失效则停止并撤下已取结果。仅 RANDOM、TARGETED 算确认抽样。运行数、超时、审批拒绝和权限拒绝按 Run 去重，工具失败按调用计数。技术失败统计排除审批及权限拒绝。角色和版本在分页前筛选，实际 Skill 加载和远端抽样来源按页复核，空页仍可沿游标继续。
