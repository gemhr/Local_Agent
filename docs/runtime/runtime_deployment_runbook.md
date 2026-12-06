# Runtime Deployment Runbook

Stage6 当前部署合同：Windows Native 仍可用；backend 同时支持 Docker Compose 与 Kubernetes。API Runtime 固定单 active replica，Publisher/Worker 可横向重叠；本地验证不等于 production HA。

## 1. Deployment Topology

```text
AgentCore Web（浏览器）
  → LocalAgent API（Windows native / Docker Compose / Kubernetes，单 active replica）
      → PostgreSQL + Redis
      → Kafka → Publisher / Worker（允许重叠实例）
```

- Windows Native 的 Server 在启动时执行 `Settings.load()`。
- Docker Compose 与 Kubernetes 使用同一 non-root backend image、多角色 entrypoint。
- API 单 active replica 是合同；Publisher/Worker 的并发正确性由 PostgreSQL 与 Kafka 合同承担。

### 禁止的启动方式

```text
uvicorn --workers N
gunicorn multi-worker
multi-process Runtime
```

多进程会破坏以下 process-local Owner（RunRegistry 取消、OutputGate terminal 唯一性、StepResultStore 可见性、Circuit breaker state、Budget ledger、Tool lease、GracefulShutdownCoordinator 唯一 shutdown 编排）。`uvicorn.run` 当前不传 `workers=` 参数，`server.py` 与 `README` 中的 `uvicorn server:app` 均为单进程。

## 2. Windows Prerequisites

| 项 | 要求 |
| --- | --- |
| OS | Windows 11 / Windows Server |
| Python | `>=3.12,<3.13`（以 `pyproject.toml` 为准） |
| uv | 当前 lock/install 工作流以 `uv` 为标准 |
| llama wheel | 当前 Windows 本机 wheel 前置：`llama_cpp_python-0.2.90-cp312-cp312-win_amd64.whl`（`pyproject.toml`/`uv.lock` 引用，与目标平台一致） |
| Linux / Docker | Stage6 backend image 与 Compose/Kubernetes 已完成本地真实验证 |

## 3. Installation

以当前真实 lock/install 工作流为准：

```powershell
uv sync
```

不得修改 `pyproject.toml` 或 `uv.lock`。本地模型（GGUF）与 Embedding 模型属于 Deployment Artifact，需按 §8 单独放置。

## 4. Server Startup

```powershell
uv run python server.py
```

启动链：`Settings.load()` → `validate_role_configuration(SERVER_ROLE)` → lifespan 装配 → `READY`。

明确**单进程**：本命令启动且只启动一个 server application process。

> Server 就绪以 lifespan READY 为界；`GET /readyz` 返回 200（`READY` / `READY_DEGRADED`）即可确认 API ready。Server 本身无 continuous monitoring。

可选替代启动（同样单进程）：

```powershell
uv run uvicorn server:app
```

## 5. Web 工作台

从 `web/` 执行 `npm run build` 后启动后端。就绪后访问 `http://127.0.0.1:8000/workspace/`。开发热更新可使用 `npm run dev`。API 就绪由 `GET /readyz` 表达。

启动评测依赖与独立服务的步骤见 [统一工作台部署](workspace_deployment.md)。

## 6. Configuration Injection

配置输入只有环境变量（PowerShell 示例），经 `Settings.load()` 唯一解析：

```powershell
# 非 secret 配置
$env:LOCAL_AGENT_ENVIRONMENT_PROFILE="PRODUCTION"
$env:LOCAL_AGENT_ENVIRONMENT_ID="prod-region-1"
$env:LOCAL_AGENT_LLM_BACKEND="local"
$env:LOCAL_AGENT_CLIENT_TRUST_ENV="0"
```

配置名称/模板同步见仓库根 `.env.example`（**Application 不自动加载该文件**，只作为 operator 模板文档；不存在 dotenv loader）。

Environment ID 合同（WP1-A）：

```text
LOCAL_AGENT_ENVIRONMENT_ID = operator-provided deployment identity
```

Production 必填。不得自动派生 `hostname`、`machine name`、Windows SID、`instance_id` 或 `git sha`。

## 7. Secrets

第一版 Production Secret Interface = **Environment-only**。以下 secret 只通过进程环境变量注入，不进入源码、日志、Trace/Event/Journal、配置错误原始值或启动脚本：

```text
LOCAL_AGENT_REMOTE_API_KEY    # provider credential（provider-dependent）
LOCAL_AGENT_WIKI_COOKIE       # 仅 client sync 使用
LOCAL_AGENT_REMOTE_API_BASE_URL  # 按 internal endpoint 对待
```

示例（**只展示名称与 placeholder，不展示真实值**）：

```powershell
$env:LOCAL_AGENT_REMOTE_API_KEY="<secret-store-reference>"
$env:LOCAL_AGENT_WIKI_COOKIE="<secret-store-reference>"
```

不实现 Vault/KMS、不实现 `*_FILE` secret interface。`.env.example` 不含 secret 字面值。

## 8. Persistent State / Deployment Artifacts

### Durable State（Windows 持久化路径）

| 数据 | 默认路径 | 分类 | Schema/version | 说明 |
| --- | --- | --- | --- | --- |
| Memory DB | `LOCAL_AGENT_DATABASE_URL` 指向 PostgreSQL | Durable State（required） | Alembic canonical revision `19d1ccbe8526`（含 `messages`、`long_term_memory` 与 Episodic partial indexes） | 业务 Memory（Conversation History + Advanced Long-term Memory 独立结构）；startup readiness 通过后才构造；初始化失败 fail fast |
| Runtime Event Journal | `LOCAL_AGENT_DATABASE_URL` 指向 PostgreSQL | Durable State（required） | Alembic canonical revision `19d1ccbe8526` | append-only；损坏/追加失败 fail closed；startup 只读 readiness，migration 由显式 Alembic 命令执行 |
| Observability checkpoint | `LOCAL_AGENT_DATABASE_URL` 指向 PostgreSQL | Rebuildable derived state（startup required） | Alembic canonical revision `19d1ccbe8526` | 不兼容时 startup fail；checkpoint 为 derived state，backup optional |
| Snapshot DB | `LOCAL_AGENT_DATABASE_URL` 指向 PostgreSQL | Durable State（opt-in） | Alembic canonical revision `19d1ccbe8526`（`snapshot_schema_version=1`） | 仅 `LOCAL_AGENT_SNAPSHOT_ENABLED=true` 时装配；startup 不自动 migration |
| Chroma | `chroma_db/` | Rebuildable derived state（startup required 视 KB_REQUIRED） | LocalAgent collection marker（`localagent_collection_contract_version=1` + `chunk_schema_version=kb_chunk_schema_v2` + embedding digest/dimension） | 缺失时 allowlisted degradation（PRODUCTION 默认 required）；marker mismatch → REBUILD_REQUIRED |
| Knowledge Base | `data/knowledge_base/` | SOURCE_DATA（MUST_BACKUP） | 文件/loader contract（chunk `schema_version=kb_chunk_schema_v2`） | 业务 KB source；Chroma rebuild 的唯一业务输入 |

### Deployment Artifact（非 Runtime durable state）

| 项 | 默认路径 | 分类 |
| --- | --- | --- |
| GGUF model | `data/models/qwen2.5-7b-instruct-q4_k_m.gguf` | Deployment Artifact（只读加载） |
| Embedding model | `data/models/Qwen3-Embedding-0.6B/` | Deployment Artifact（只读、离线加载） |

模型视为 **deployment artifact，不是 durable state**；模型文件变化时由 operator 更新，不依赖自动恢复。

### Client-local log

| 项 | 路径 |
| --- | --- |
| Client crash log | `data/logs/ui_crash.log`（client 进程启动即打开 append） |

### 边界（禁止声称）

```text
automatic backup              → NOT_IMPLEMENTED（manual stopped-server only）
automatic restore             → NOT_IMPLEMENTED（manual stopped-server set replacement + validation）
automatic deployment rollback → NOT_IMPLEMENTED（code/artifact rollback 需匹配 pre-migration data restore）
downgrade migration           → NOT_IMPLEMENTED
online backup                 → NOT_IMPLEMENTED（live raw copy unsupported）
automatic recovery            → NOT_IMPLEMENTED
disaster recovery             → NOT_IMPLEMENTED
Chroma internal schema migration → NOT_LOCAL_SCHEMA_OWNER（LocalAgent 不修改 Chroma internal SQLite）
```

## 8b. Persistence Preflight / Migration

### Server startup preflight（automatic，READ ONLY）

每次 Server 启动、在任何持久 Store constructor 之前自动执行 PostgreSQL schema readiness：

```text
Settings Parse / Semantic Validation → SERVER_ROLE Validation → lifecycle STARTING
→ read-only PostgreSQL schema readiness（reachable + required tables + Alembic head；不执行 migration）
→ required Resource Construction → Chroma open + marker validation → 其余构造 → READY
```

- PostgreSQL 不可达、required table 缺失、Alembic revision 非 head，或 Snapshot（enabled）schema/digest 不兼容：
  startup fail，`never READY`，safe code `PERSISTENCE_*` 由 startup failure boundary 包装。
- Chroma marker mismatch：`knowledge_base_required=true` → 阻止 READY；显式 `false` → `READY_DEGRADED`。
  Startup 绝不自动 clear / rebuild Chroma，绝不自动迁移已有数据。
- `/health`、`/readyz` 不执行 preflight / migration / repair / restore / rebuild（保持只读投影）。

### Explicit PostgreSQL migration（Server stopped）

需要变更 schema 时由 operator 执行 `uv run alembic upgrade head`；迁移提交后为 forward-only，旧 binary compatibility 不作保证。
Client 进程绝不打开或修改 Server persistence。

持久化目录存在**不等于** Runtime Recovery 或 automatic resume。

## 9. Client HTTP Proxy Governance

两个 transport scope，完全独立：

```text
LOCAL_AGENT_REMOTE_TRUST_ENV  = Server → Remote LLM httpx.AsyncClient
```

浏览器使用自身的网络代理配置。历史 `LOCAL_AGENT_CLIENT_TRUST_ENV` 解析仍兼容开发调用方，Web 工作台无需此配置。服务器模型 transport 独立使用 `LOCAL_AGENT_REMOTE_TRUST_ENV`。

PowerShell 示例：

```powershell
# 禁止 Client 继承系统 proxy
$env:LOCAL_AGENT_CLIENT_TRUST_ENV="0"
# Server → Remote LLM 独立控制
$env:LOCAL_AGENT_REMOTE_TRUST_ENV="0"
```

## 10. Shutdown Operations

### 正常关闭（graceful）

```text
Ctrl+C / graceful process stop
→ uvicorn
→ FastAPI lifespan exit
→ GracefulShutdownCoordinator
```

完整链：admission settle → run cancel → run drain（`RUNTIME_SHUTDOWN_GRACE_SECONDS`，默认 5.0s）→ force abort remaining → worker drain（`RUNTIME_COMPONENT_CLOSE_TIMEOUT_SECONDS`，默认 5.0s）→ observability/trace flush → model safety gate → component close → CLOSED。

外部进程托管器必须给予足够 shutdown grace（≥ run drain + component close 的坏上界，即默认 5.0 + 5.0 = 10.0s），不能立即强制 kill。

### 强制终止（不保证 graceful）

```text
Stop-Process -Force
taskkill /F
```

**无法保证 graceful shutdown**：不运行 lifespan finally、不做 graceful drain。这是 operator 必须避免的操作。

### Shutdown Truth

```text
ShutdownReport.orchestration_completed
ShutdownReport.fully_closed  # 运维判断完整安全关闭应看这个
```

`completed != fully_closed`。判断完整资源关闭必须查看 `fully_closed`（额外要求 remaining run=0、active/detached/unknown worker=0、worker drain IDLE、无 deferred 资源、无 required failure）。

## 11. Windows Process Management

LocalAgent 当前**不提供** Windows Service wrapper，也不引入第三方 wrapper（NSSM、WinSW 等）。正式部署合同是 **single foreground process**；由 operator / 企业内部运行环境负责托管 foreground server process（如企业监控、计划任务、手动启动）。不得虚构企业实际使用了哪种工具。

## 12. Backup / Restore Boundary

Backup/restore 是 **manual stopped-server operational contract**，不是 automatic recovery。

### MUST_BACKUP（correctness，必须来自同一次 Server-stopped backup epoch）

1. PostgreSQL database（Memory、Journal、Snapshot、Checkpoint；由 operator 采用一致 backup epoch）；
2. PostgreSQL backup metadata / known-good Alembic revision；
4. KB source data（`data/knowledge_base/`）；
5. 同一次 deployment 的 known-good environment configuration reference（不记录 secret 明文到报告/仓库）。

Memory / Journal / Snapshot 必须来自同一 PostgreSQL backup epoch；不得分别从两个不同时间点恢复后宣称 recovery evidence 一致。

### OPTIONAL_BACKUP

- Chroma directory：可加速 restore，但 correctness 可由 KB source + matching embedding artifact rebuild。

### BACKUP_OPTIONAL / RECREATE

- Observability checkpoint：derived，可 recreate；不是 correctness backup requirement。

### Database backup contract

```text
live database copy           = unsupported（必须使用 PostgreSQL 一致性备份机制）
backup unit                  = PostgreSQL database backup + matching migration/config metadata
backup 文件创建成功          != 备份可恢复；副本必须通过显式 schema/readiness 与业务 smoke 验证
```

### Restore（manual）

```text
stop Server（确认进程退出；force-kill 不算可信前置）
→ 把当前失败/待调查数据整体移动到隔离位置（不直接覆盖）
→ restore target 为空或已完成整组替换（禁止目录内混合覆盖）
→ 从同一 backup epoch 恢复 Memory / Journal / Snapshot（if enabled）/ KB source
→ 恢复兼容 Chroma（整体恢复并验证 marker）或使用匹配 embedding artifact 从 source 显式 rebuild
→ PostgreSQL schema/readiness 检查（Server 启动前；不兼容则不启动）
→ 启动 known-compatible code/config/artifact
→ /health + /readyz + Memory/Journal/KB safe functional smoke
```

任一步失败都停止；不对备份原件执行修复/迁移。`files copied != restore validated`。

## 13. Deployment Rollback

Deployment Rollback 是**人工操作边界**，且必须区分 **code/artifact rollback** 与 **persistent-data rollback**：

```text
known-good code/artifact
+ known-good environment configuration
+ persistent-data compatibility check（PostgreSQL schema / Alembic revision 兼容）
+ smoke validation（新 identity 请求）
```

**Forward-only migration 数据安全合同：**

```text
schema-changing migration committed
→ old binary compatibility NOT ASSUMED
→ binary-only rollback UNSAFE / NOT ASSUMED
→ code rollback 必须同时恢复 matching pre-migration MUST_BACKUP set
```

- 任何 schema migration 提交前必须已取并验证 backup；migration 失败（在任何 commit 前）可只回滚 code/artifact/config。
- 不实现 downgrade migration / reverse SQL；需要回滚旧 binary 时恢复 pre-migration backup set。
- Runtime mode 配置入口已删除。代码回滚必须部署 matching known-good coordinated artifact/config；不能通过切换旧 Runtime 替代 data rollback。

**不实现 automatic deployment rollback。**

## 14. Stage6 Deployment Status

本节由 Stage6-WP7/WP8 的当前部署事实取代早期 Stage3 Windows-only 结论。

| 项 | 状态 |
| --- | --- |
| Linux backend image | SUPPORTED（Python 3.12 Debian slim，同镜像多进程角色） |
| Docker | SUPPORTED（non-root application image） |
| Docker Compose | SUPPORTED（真实本地单节点验证） |
| Kubernetes | SUPPORTED（Kustomize manifests + Docker Desktop real smoke） |
| API multi-worker / multi-replica Runtime | NOT_SUPPORTED（process-local Run Owner；API 固定单 active replica） |
| Publisher / Worker overlap | SUPPORTED（PG claim/lease/fencing 与 Kafka group/dedup 保证正确性基础） |
| Windows Service wrapper | NOT_IMPLEMENTED（NSSM/WinSW/Task Scheduler 集成代码不提供） |
| Continuous Health/Readiness monitoring | NOT_IMPLEMENTED（Health / Readiness endpoint 与 startup readiness handshake 已 SUPPORTED，但无连续轮询 / auto reconnect / manual readiness button） |
| version compatibility / fingerprint | NOT_IMPLEMENTED（DEFER_TO_WP4；无 `/metadata` / `/version`，无 version compatibility contract） |
| Automatic backup | NOT_IMPLEMENTED（manual stopped-server only；见 §12） |
| Automatic restore | NOT_IMPLEMENTED（manual stopped-server set replacement + full preflight；见 §12） |
| Automatic deployment rollback | NOT_IMPLEMENTED（见 §13） |
| Downgrade migration | NOT_IMPLEMENTED（forward-only） |
| Online backup | NOT_IMPLEMENTED（live raw copy unsupported） |
| Chroma internal schema migration | NOT_LOCAL_SCHEMA_OWNER（LocalAgent 不修改 Chroma internal SQLite；operator rebuild） |

## 15. Known Limitations

- Desktop 仍是 Windows 客户端；backend 已支持 Linux container runtime。
- API Agent Runtime 仍是单 active replica，Recreate rollout 有短暂不可用。
- Docker Compose 与 Kubernetes 只证明当前单节点/本地部署，不代表生产 HA。
- 无 Windows Service wrapper。
- Continuous Health/Readiness monitoring NOT_IMPLEMENTED（Health / Readiness endpoint 与 startup handshake 为 SUPPORTED，但仅 startup-only，无连续轮询）。
- version compatibility / fingerprint NOT_IMPLEMENTED（DEFER_TO_WP4）。
- 无 automatic backup / restore（manual stopped-server only）。
- 无 automatic deployment rollback；无 downgrade migration。
- force kill（`taskkill /F`、`Stop-Process -Force`）绕过 graceful shutdown。
- Planning executor starvation remains accepted P2。
