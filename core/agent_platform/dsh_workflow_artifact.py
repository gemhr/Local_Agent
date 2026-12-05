"""从受信 DSH 卷导出固定 CI 文件并冻结实际字节。"""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

from core.agent_platform import dsh_container
from core.agent_platform import workflow_artifacts as artifacts


# 在受信 Linux 镜像中以目录描述符逐层访问，输出只包含文件字节。
_READ = """
import os, stat, sys
parts = sys.argv[1].split('/')
if any(p in ('', '.', '..') for p in parts):
    raise SystemExit(2)
before_run = sys.argv[2] == 'absent'
directory = os.open('/workspace', os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    for part in parts[:-1]:
        child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
        os.close(directory)
        directory = child
    if before_run:
        os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
except FileNotFoundError:
    raise SystemExit(0 if before_run else 2)
if before_run:
    raise SystemExit(2)
fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
before = os.fstat(fd)
if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= 16384:
    raise SystemExit(2)
with os.fdopen(fd, 'rb') as stream:
    raw = stream.read(16385)
    after = os.fstat(stream.fileno())
named = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
def identity(st):
    return (st.st_dev, st.st_ino, st.st_mode, st.st_nlink, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
if len(raw) != before.st_size or identity(before) != identity(after) or identity(before) != identity(named):
    raise SystemExit(2)
sys.stdout.buffer.write(raw)
"""


def frozen_root():
    root = os.getenv("LOCAL_AGENT_DSH_WORKFLOW_ARTIFACT_ROOT")
    if not root or not Path(root).is_absolute():
        raise artifacts.WorkflowArtifactError("WORKFLOW_ARTIFACT_UNAVAILABLE")
    return root


def source_path(run_id):
    # 源卷的 out 已由部署批准。冻结位置仍使用原 Workflow 产物目录。
    return "out/" + artifacts.artifact_path(run_id).split("/", 1)[1].replace("/", "-", 1)


def producer_input(instruction, run_id):
    return (
        instruction + "\n实际读取 input/ci-execution.json，提取 incident_id 与 execution_id。"
        f"只写文件 {source_path(run_id)}，内容是包含 schema_version=ci-execution-ref.v1 与所读取 execution_id 的 JSON。"
        "最终仅回复严格 JSON，字段为 schema_version=ci-handoff.v1、所读取的 incident_id、"
        f"及 artifact_path={source_path(run_id)}。"
    )


async def read_volume(adapter, run, step, pin, *, absent=False):
    try:
        if (
            step.workflow_run_id != run.workflow_run_id or step.position != 0 or step.runtime_kind != "DSH"
            or step.runtime_instance_id != pin["runtime_target_id"]
            or step.runtime_target_digest != pin["runtime_revision"]
            or not adapter.owns_workflow_volume(step.platform_run_id)
        ):
            raise artifacts.WorkflowArtifactError("WORKFLOW_ARTIFACT_BINDING_INVALID")
        environment = await adapter.workspace_environment(handshake=False)
        if (
            adapter.workspace_revision != pin["runtime_revision"]
            or adapter.target_digest != pin["runtime_execution_digest"]
            or environment["volume_generation"] != pin["runtime_environment"]["volume_generation"]
        ):
            raise artifacts.WorkflowArtifactError("WORKFLOW_ARTIFACT_BINDING_INVALID")
        name = f"localagent-dsh-export-{uuid4().hex}"
        image, volume, daemon = adapter.workflow_volume_target()
        await adapter.check_workflow_volume_owner(step.platform_run_id)
        until = asyncio.get_running_loop().time()
        try:
            raw = await dsh_container._docker(
                "run", "--rm", "--name", name, "--pull", "never", "--network", "none",
                "--platform", "linux/amd64", "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--pids-limit", "32", "--user", "10001:10001",
                "--mount", f"type=volume,source={volume},target=/workspace,readonly,volume-nocopy",
                "--entrypoint", "python", image, "-I", "-B", "-c", _READ, source_path(run.workflow_run_id),
                "absent" if absent else "read", until=until + 8, strip_output=False,
            )
        finally:
            if await dsh_container.daemon_identity(asyncio.get_running_loop().time() + 2) != daemon:
                raise artifacts.WorkflowArtifactError("WORKFLOW_ARTIFACT_BINDING_INVALID")
            await adapter.check_workflow_volume_owner(step.platform_run_id)
            # --rm 正常退出后通常已清理。只定位本轮随机生成的容器名。
            try:
                await dsh_container._docker("container", "rm", "--force", name,
                                            until=asyncio.get_running_loop().time() + 2)
            except dsh_container.DockerUnavailable:
                pass
        await adapter.check_workflow_volume_owner(step.platform_run_id)
        if not absent and not raw:
            raise artifacts.WorkflowArtifactError("WORKFLOW_ARTIFACT_FILE_INVALID")
        return raw
    except (dsh_container.DockerUnavailable, TimeoutError, OSError) as exc:
        raise artifacts.WorkflowArtifactError("WORKFLOW_ARTIFACT_UNAVAILABLE") from exc


def freeze(run, raw, output, source):
    root = frozen_root()
    artifacts.validate_bytes(run, output, raw, expected_output_path=source)
    directory = artifacts.prepare_output(root, run.workflow_run_id, first=True, expected_directory=None)
    target = Path(root) / artifacts.artifact_path(run.workflow_run_id)
    # 先校验内容。目标目录由本平台独占，最终路径原子可见。
    temp = target.with_name(f".{uuid4().hex}.tmp")
    try:
        with temp.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(target)
    except OSError as exc:
        raise artifacts.WorkflowArtifactError("WORKFLOW_ARTIFACT_UNAVAILABLE") from exc
    finally:
        temp.unlink(missing_ok=True)
    return directory
