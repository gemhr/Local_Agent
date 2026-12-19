# 独立 Sandbox Worker

Worker 提供私有执行 API 和本机持久回执。AgentCore 主 API 没有 Worker Docker socket。控制面从自己的任务归属和审批推导调用身份，使用独立的服务证书与签名许可。当前支持临时单执行与任务快照验证两种受控模式。默认 `persistent` 启动立即失败。两种模式的 `/health/ready` 均返回 HTTP 503，只有 `execution_ready=true` 标记对应实验条件可用。

## 私有 Linux 启动

准备 Linux Docker Engine 的本机 Unix socket、启用 cgroup v2 和 Docker builtin seccomp。将 Worker 账本放在本机 Linux 受信文件系统独立目录，启用 SQLite WAL/FULL，完成初始化后持久挂载。运维提供 Worker TLS 证书/私钥、控制面客户端 CA、批准客户端证书 DER SHA-256 及独立的 32 字节 HMAC 密钥。密钥文件使用 64 位十六进制文本，仅供受信 Worker 用户读。服务 TLS 最低 1.2，CA 校验证书链，额外对控制面叶证书作指纹校验，轮换客户端身份后需要重启 Worker。监听私有地址，由部署方限制对端。默认地址是回环。

```sh
docker build -f docker/sandbox-worker.Dockerfile -t localagent-sandbox-worker .
```

Worker 程序也可以在已有 Python 环境用 `python -m core.sandbox.worker` 启动。运行封装镜像时，只为 Worker 注入受控 Unix socket、账本和私有凭据文件。下面命令以同一账本、同一部署身份为例，`DAEMON_ID` 取运营已核对的 `docker info --format '{{.ID}}'`，`WORKLOAD_IMAGE_ID` 取经批准的本机 Linux 镜像完整 `sha256:` ID。镜像应包含 `/usr/local/bin/python` 和 `/bin/sh`，无镜像 Volumes。正常启动不创建新账本，丢失或替换时先核对 Docker 原资源。

```sh
python -m core.sandbox.worker --initialize --mode ephemeral --state-dir /srv/sandbox-ledger \
  --deployment dev-lab --daemon-id "$DAEMON_ID" --image-id "$WORKLOAD_IMAGE_ID"
python -m core.sandbox.worker --mode ephemeral --state-dir /srv/sandbox-ledger \
  --deployment dev-lab --daemon-id "$DAEMON_ID" --image-id "$WORKLOAD_IMAGE_ID" \
  --tls-cert /run/worker-tls/server.pem --tls-key /run/worker-tls/server.key \
  --client-ca /run/worker-tls/controller-ca.pem --client-sha256 "$CONTROLLER_SHA256" \
  --permit-key-file /run/worker-tls/permit.hex
```

## 协议 v1

所有端点位于 `/internal/sandbox/v1`；只有 TLS 已认证的控制面调用者可连接。除了两个健康端点，所有请求发送 `X-Sandbox-Permit: <base64url(UTF-8 JSON)>.<hex(HMAC-SHA256 over base64url text)>`。发送端用无填充 Base64URL 编码。许可包含 `deployment`、`audience=agentcore-sandbox-worker.v1`、`method`、`path`（实际规范路径，无 query）、`body_sha256`（实际正文原始字节）、UUID `owner`、UUID `sandbox`、整数 `generation`、整数 `fence`、UUID `operation`、`profile=tmpfs-v1`、`issued_at` 与 `expires_at`（Unix 秒）。默认 TTL 30 秒，部署可设 1–60 秒。执行期限从实际接纳计算，续签许可不续期。Owner 使用受信控制面实体 UUID。URL UUID 使用标准小写格式。

| 端点 | 请求体与行为 |
| --- | --- |
| `PUT /sandboxes/{sid}` | `{"storage":"ephemeral"}`，202 意味着已记创建意图。支持以原 operation 和完全相同正文安全重试 |
| `GET /sandboxes/{sid}` | 空正文。返回创建、READY、ACTIVE、RECONCILING、RECLAIMING、RECLAIMED 状态及经核对的容器观测 |
| `PUT /sandboxes/{sid}/executions/{eid}` | `{"language":"python","script":"print(42)","timeout_ms":3000}`，也支持 `shell`。202 表示 durable 接纳或原事实。operation 是逻辑执行 ID。工作超时 100–120000 ms |
| `GET /sandboxes/{sid}/executions/{eid}` | 空正文。返回原执行事实与有界授权正文 |
| `POST /sandboxes/{sid}/executions/{eid}/cancel` | 空正文。许可中的 operation 是独立持久取消 ID，重放使用原 ID |
| `GET /sandboxes/{sid}/usage` | 空正文。返回额度与运行时读样，当前无可用观测用 `UNAVAILABLE`，临时盘实际计数显式为 null |
| `POST /sandboxes/{sid}/reclaim` | 空正文。许可中的 operation 是独立持久回收 ID；正常活动执行先走取消 |
| `GET /health/live`、`GET /health/ready` | 验证模式经 TLS 认证后访问，正式 Ready 另需 HMAC 许可。持久直写模式保持关闭 |

响应字段含执行和代次 ID、状态、退出码、时长、stdout/stderr、各流已读总字节、保留字节、截断、停止确认与回收待确认。原始输入和输出字节上限分别为 HTTP 实体 64 KiB、UTF-8 脚本 16 KiB、两路保留输出合计 64 KiB。输出转 UTF-8 文本时使用替换字符，JSON wire 可能更大。终止时可能仍有未读出的管道数据，计数只覆盖已 drain 的字节。端点没有文件上传、下载或挂载选项。容器内合成文件仅活在当前代次。

`ACCEPTED/RUNNING` 不证明完成，`CANCEL_PENDING/STOP_PENDING` 表示停止意图已记录，`STOPPED` 表示原资源已确认停止且删除待确认。最终事实为 `SUCCEEDED/FAILED/CANCELLED/TIMED_OUT/NOT_STARTED/UNKNOWN`。保留 `termination_confirmed` 和 `resource_release_pending` 两个独立维度。Docker 失联或错误身份保持未知并保留资源凭证。容器启动后没有足够结果证据时重启只对账、停止和回收。Worker 回收只处理本账本的 intent、精确名称与容器身份，匹配原 daemon 和固定配置。

创建、启动和脚本交付在 Docker 写请求前重新核对本机已持久化的 Fence 高水位。旧作业未交付脚本时可在确认物理释放后结算 `NOT_STARTED`。已发出的 Docker 请求仍需对账。新 Fence 本身不停止已派发脚本，已记录的取消和安全回收仍继续收口。

## 临时执行安全边界

- 固定解释器、镜像 ID、UID/GID 65532、禁网、全部 capability drop、no-new-privileges、受限 builtin seccomp、私有 PID 和 cgroup namespace、只读 rootfs。请求无设备、卷、宿主环境和 Docker 参数入口。
- 每代 0.5 CPU、256 MiB 内存、无额外 swap、32 PID。工作 tmpfs 8 MiB/512 inode，控制 tmpfs 128 KiB/16 inode，均为 nodev、nosuid、noexec。Docker `json-file` 日志 256 KiB 单文件。Worker 每安装最多 4 个未释放代次，保留最多 4096 条 Sandbox 历史，达到上限拒绝新接纳。
- 容器内 PID 1 以固定 watchdog 启动脚本，保护回执描述符，按实际字节 drain。Worker 保存期限与停止意图，通过 daemon 停止、核实原 PID namespace 已结束，再删除和核对。没有确认停止和释放时不会宣称执行成功。
- 临时执行 Profile 每个 Sandbox 计算代次最多一次实际执行。下一代保存相同 Owner 并使用递增 Generation，Worker 安装没有全局调度功能。

已验证 Docker Desktop Linux 执行面。共享内核的隔离适用于所述私有实验，生产存储、独立节点及开放环境的边界需单独验收。旧本地 demo 仅在原可信 daemon 的成功精确空列表之后登记资源释放，daemon 错误或身份变化时保留隔离目录等待人工核对。

## 任务快照验证模式

在独立的 Worker 安装目录用 `--mode task-validation` 初始化并启动。固定任务镜像由 `docker/sandbox-task.Dockerfile` 构建，使用经过验收的完整本机 ID。现有 v1 SQLite 历史在原 Profile 和原镜像条件下持锁事务升级为 v2，保留安装、上下文、执行和 UNKNOWN。任务 Profile 使用另一个新建的受信安装和镜像 ID。默认 Worker 行为仍由 CLI 配置确定，外部许可不能切换 Profile。任务模式用 `profile=task-tmpfs-v1`，创建正文 `{"storage":"checkpointed"}`。查询及取消仍使用原 v1 路径。执行允许可选 `deadline_epoch_ms`，Worker 取它与自身接纳截止的较早时间。

| 新端点 | 语义 |
| --- | --- |
| `POST /sandboxes/{sid}/fence` | 推进 Worker Owner 的持久 Fence，operation 等于 sid。旧签名后续写入被拒绝，已交付的执行仍按实际状态收口 |
| `PUT /sandboxes/{sid}/workspace` | 新空代次恢复受控的规范 Workspace Bundle，操作需要独立签名与持久 intent |
| `GET /sandboxes/{sid}/executions/{eid}/workspace` | 只在同一 Fence、确认全部工作进程退出的 QUIESCING 状态返回原 Bundle |
| `POST /sandboxes/{sid}/executions/{eid}/commit` | 控制面发布成功后，以同一 Fence 和原摘要确认。此时 Worker 才允许同容器下一次执行 |

任务模式固定 Supervisor 为私有 PID namespace 的 PID 1，持有 `SETUID`、`SETGID`、`SETPCAP`、`KILL`。工作进程使用 UID/GID 65532、空补充组、零 capability bounding/effective set 和 no-new-privileges。根文件系统仍只读，所有节点和网络限制保留。控制 tmpfs 仅受信身份可读写。Supervisor 结束子进程后持续清理并由内核 `waitpid` 确认 `ECHILD`，覆盖 setsid 和重新归属，且清理时没有下一次准入。如果安全空闲未确认或 Workspace 无法提交，Worker 保守阻断复用并保留或销毁原容器。Supervisor 启动时间 时间绑定原 Docker Start，意外的容器重启会阻断复用。

规范 Bundle 仅含相对 ASCII 路径、长度、SHA-256 和正文，最多 24 个普通文件、深度 4、单文件 64 KiB、总正文 256 KiB，JSON wire 上限 384 KiB。拒绝歧义路径、链接和非普通文件。导出在隔离工作进程已全部收口时进行，恢复只写空 tmpfs。脚本进程不会获得控制目录或持久快照文件的访问权。仅有普通文件参与快照，空目录和文件权限不在恢复语义内。

## PostgreSQL Sandbox Manager

队列只统计仍具备有效 Run 租约、截止时间和执行资格的任务。已取消的等待请求立即退出容量和顺序计算。共用同一 Arena 的 Manager 通过 PostgreSQL 按存储身份串行预留槽位。若任务终止时尚有未发布的执行，对账会请求取消，继续等待 Worker 确认释放，已发布快照仍可读取。

AgentCore 用 `LOCAL_AGENT_SANDBOX_MANAGER_CONFIG_FILE` 指向受信只读部署 JSON。空值不装配 Manager。JSON 包含 `mode`、`deployment`、私有 HTTPS `origin`、Worker `installation`、`daemon`、`ca`、`cert`、`key`、`permit_key`、`store_file`、`store_id`、`store_slots` 与可选 `limits`，凭据字段仅保存受控路径。验证模式显式配置 `mode="validation"`。正式模式显式配置 `mode="checkpointed"`，并增加与 Worker `--image-id` 相同的完整不可变 `image` ID。使用独立目录以 `--mode checkpointed --initialize` 创建正式 SQLite 安装，启动时再次指定 `--mode checkpointed`，从可信安装账本取得 `installation`。已有验证账本保留原 Profile。正式 Worker 与正式 Manager 必须同时配置。

使用 `python -m core.sandbox.store --initialize /approved/path/workspace.data --slots 64` 创建并写满固定长度，命令返回 `store_id`。PostgreSQL 先独立执行 `alembic upgrade head`，控制面角色需要 `EXECUTE ON FUNCTION pg_catalog.pg_control_system()`。部署必须保留同一受控目录中的 Arena 文件和 `.sandbox-<store UUID>.authority`，标记以集群系统标识及数据库 OID 固定 PostgreSQL 权威。共用物理 Arena 的进程需共用标记和同一 PostgreSQL 写入权威。数据库克隆、切换独立集群或迁移文件需要离线核验并由部署方管理。不得并行运行克隆的 PostgreSQL 写入主库或拆开复制权威标记。

Manager 从现有持久 Workspace Native、当前 Run lease 与已 STARTED 的 Tool Invocation 推导 Owner，校验主体、参数摘要、Fence 和业务 Deadline。Worker 执行端点保持私有。重复调用复用已持久 Intent，不重发未能确认的执行。控制面退租或切换时送出 Worker Fence，文件发布还须通过 PostgreSQL Generation/Fence/父版本 CAS。已确认快照可离线读取。

默认全局 4 Slot、单用户 1 Slot、总队列 8、单用户排队 2、最长 10 秒。只有活动执行和 Workspace 提交都已收口，且原 Run 已终结或已证明处于安全审批等待，才开始默认 120 秒回收。用户聊天会话继续用自己的 120 秒状态。实际 Docker 回收确认后才归还 Slot。自动对账每轮最多扫描 4 个代次，连续失败有限退避并告警，正式模式继续低频核对原身份。

持久 Arena 槽覆盖正文和 staging 合并预算，默认 64 槽，每槽 384 KiB 固定。每 Owner 默认最多 8 个历史/失败版本，全局默认最多 4 个未完成 staging。正式派发前持久预约后续快照槽，容量用尽以 `SANDBOX_OWNER_SNAPSHOT_CAPACITY`、`SANDBOX_STAGING_CAPACITY` 或 `SANDBOX_SNAPSHOT_CAPACITY` 拒绝，服务可继续 Ready。失败预约、staging 或迟到快照可标为 `REJECTED`，历史槽位继续保留。目录要求受信、未压缩、非稀疏预分配。普通文件系统、数据库和 WAL 运维容量仍需规划，执行时的内核限制由独占 tmpfs 提供。

## 正式 Ready 与运行期准入

正式签名 Profile 为 `checkpointed-v1`。许可绑定安装 UUID、Deployment、Audience、HTTP 方法及路径、正文摘要、Owner、Generation、Fence 和 Operation。正式 `GET /health/ready` 需要固定 mTLS 证书及独立 HMAC 许可，Owner、Sandbox 和 Operation 取全零 UUID，Generation 和 Fence 均为 1。实际局部检查通过后返回 HTTP 200，依赖未满足时返回 503。两种验证模式继续返回 503，验证状态可用于原实验客户端。

Worker 检查账本身份与本机所有权、原 Linux daemon 及 cgroup 能力、镜像固定身份、启动对账和有界刷新容器清单。固定构建合同决定 Supervisor、控制通道和 tmpfs 配置。首次就绪使用固定合成脚本验证 restore、脚本执行、进程清理、导出、提交和物理回收。同一已验证安装重启时从账本复核证明，并重新核对当前 Docker 和容器清单。

Manager 在新建及派发前复核管理循环、初始对账、当前 Alembic Schema 和关键唯一约束、未确认资源、Arena 身份及对应的快照校验，以及经过认证的新鲜 Worker Ready。依赖变化后的状态和拒绝原因仅供内部诊断。正式执行继续经过原业务授权、Deadline、Cancel 和 Fence，Worker 在交付脚本前复查自身条件。恢复、查询、取消、回收及已发布快照读取可在各自依赖可达时继续执行。原 Worker 无法联系时，未确认资源继续保留。

## 工作台 Native 工具与正式 Artifact

正式配置启用后，具有工具授权的 Native Agent 可以在工作台创建 Sandbox 任务。最多接收四个文件名通过校验的 UTF-8 输入，每个 16 KiB，写入初始 Workspace 的 `inputs/`。服务端冻结任务归属及原权限范围，并在执行前重新核验用户与 Space。普通聊天、评测任务、固定 Workflow 及外部 Runtime 没有这项授权。

`execute_python` 与 `execute_shell` 只接受脚本和超时。调用沿用 durable loop、Tool Registry、Governance、持久审批、BudgetLedger、Invocation、Journal、Deadline 和 Cancel。Manager 保留原执行事实，Worker 确认停止及提交后才返回成功。模型和网页可见输出最多各保留 1,024 字节 stdout 与 stderr，并单独标明截断。

正式下载从已确认 Workspace 快照读取 `artifacts/` 文件。允许 UTF-8 CSV、纯文本、Markdown 与 JSON，并沿用 Bundle 的路径、大小和摘要校验。产物引用记录 Workspace 版本、Task、Run、Execution 和 SHA-256，通过原 RUN 权限及任务所有者校验下载。后续同名文件改动保存在新快照，原下载引用仍读取原冻结字节。浏览器断开时任务仍由原持久 Runtime 管理。
