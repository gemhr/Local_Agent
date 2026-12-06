# AgentCore Web 与 AgentEvalOps 联合部署

AgentCore Web 是正式用户入口。AgentEvalOps Go API 和 Go Worker 分开运行，使用同一个评测数据库；AgentCore 使用独立数据库和 Redis。浏览器只访问 AgentCore。

## 启动基础设施

- AgentCore 仓库默认位于 `D:/PythonProject/Local_Agent`。使用 [runtime_deployment_runbook.md](runtime_deployment_runbook.md) 中的 PostgreSQL、Redis、单进程后端和安装说明。
- AgentEvalOps 仓库默认位于 `D:/PythonProject/AgentEvalOps`。复用 `docker-compose.go-rehearsal.yml` 的 PostgreSQL、迁移与 Go 服务，或按下方命令运行。两个项目分别创建数据库，并在各自仓库执行 Alembic。AgentCore 为 `uv run alembic upgrade head`，AgentEvalOps 在 `backend/` 为 `python -m alembic upgrade head`。当前 head 分别为 `0058_workflow_evaluation_link` 与 `c17a00100001`。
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
