"""受信 DSH 容器的固定命令及资源观察。业务终态由外部 Run 仓储持有。"""

import asyncio
from dataclasses import dataclass
import json
import os
import re
import shutil


FRAME_LIMIT = 256 * 1024
_RUN_LABEL = "localagent.dsh.run"
_RESOURCE_LABEL = "localagent.dsh.resource"
_ID = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(r"localagent-dsh-run-[0-9a-f]{32}")


@dataclass(slots=True)
class DshContainer:
    run_id: str
    name: str
    image: str
    container_id: str | None = None
    daemon_id: str | None = None
    create_started: bool | None = False

    def record(self) -> dict:
        return {
            "name": self.name, "image": self.image, "container_id": self.container_id,
            "daemon_id": self.daemon_id, "state": "PENDING", "create_started": self.create_started,
        }


class DockerUnavailable(RuntimeError):
    """Docker 调用失败或资源身份无法证实。"""


def docker_client() -> tuple[tuple[str, ...], dict[str, str]]:
    executable = shutil.which("docker")
    if executable is None:
        raise DockerUnavailable
    endpoint = "npipe:////./pipe/dockerDesktopLinuxEngine" if os.name == "nt" else "unix:///var/run/docker.sock"
    environment = {
        key: value for key, value in os.environ.items()
        if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"}
    }
    return (executable, "--host", endpoint), environment


async def _docker(*args: str, until: float, strip_output: bool = True) -> bytes:
    command, environment = docker_client()
    async with asyncio.timeout_at(until):
        process = await asyncio.create_subprocess_exec(
            *command, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env=environment, limit=FRAME_LIMIT,
        )
        try:
            output, _ = await process.communicate()
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
    if process.returncode:
        raise DockerUnavailable
    return output.strip() if strip_output else output


async def check_workspace_volume(volume: str, until: float) -> None:
    info = await _docker("volume", "inspect", "--format", "{{.Driver}} {{json .Options}} {{.Scope}}", volume, until=until)
    if info not in {b"local null local", b"local {} local"}:
        raise DockerUnavailable


async def create_container(ref: DshContainer, volume: str, until: float, *, offline: bool = False) -> str:
    value = (await _docker(
        "create", "--rm", "-i", "--name", ref.name, "--pull", "never", "--platform", "linux/amd64",
        *(("--network", "none") if offline else ()),
        "--label", f"{_RUN_LABEL}={ref.run_id}", "--label", f"{_RESOURCE_LABEL}={ref.name}",
        "--user", "10001:10001", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--read-only", "--pids-limit", "64",
        "--tmpfs", "/run-dsh:rw,exec,nosuid,nodev,uid=10001,gid=10001,mode=0700",
        "--tmpfs", "/tmp:rw,exec,nosuid,nodev,uid=10001,gid=10001,mode=0700",
        "--mount", f"type=volume,source={volume},target=/workspace,volume-nocopy", ref.image, until=until,
    )).decode("ascii")
    if not _ID.fullmatch(value):
        raise DockerUnavailable
    return value


async def inspect_workspace_volume(volume: str, until: float) -> dict:
    await check_workspace_volume(volume, until)
    return json.loads(await _docker("volume", "inspect", "--format", "{{json .}}", volume, until=until))


async def inspect_image(image: str, until: float) -> dict:
    return json.loads(await _docker("image", "inspect", "--format", "{{json .}}", image, until=until))


async def daemon_identity(until: float) -> str:
    value = (await _docker("info", "--format", "{{.ID}}", until=until)).decode("ascii")
    if not re.fullmatch(r"[A-Za-z0-9:_-]{1,128}", value):
        raise DockerUnavailable
    return value


async def attach_container(container_id: str):
    command, environment = docker_client()
    return await asyncio.create_subprocess_exec(
        *command, "start", "--attach", "--interactive", container_id,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env=environment, limit=FRAME_LIMIT,
    )


async def _observe(ref: DshContainer, until: float) -> tuple[str, str | None]:
    if not _NAME.fullmatch(ref.name) or not ref.image.startswith("sha256:") or not _ID.fullmatch(ref.image[7:]):
        raise DockerUnavailable
    candidates = (await _docker(
        "container", "ls", "--all", "--no-trunc", "--filter", f"label={_RESOURCE_LABEL}={ref.name}",
        "--format", "{{.ID}}", until=until,
    )).decode("ascii").splitlines()
    if not candidates:
        if ref.container_id and await _docker(
            "container", "ls", "--all", "--no-trunc", "--filter", f"id={ref.container_id}",
            "--format", "{{.ID}}", until=until,
        ):
            raise DockerUnavailable
        return "ABSENT", None
    if (
        len(candidates) != 1 or not _ID.fullmatch(candidates[0])
        or ref.container_id not in (None, candidates[0])
    ):
        raise DockerUnavailable
    container_id = candidates[0]
    try:
        data = json.loads(await _docker("container", "inspect", "--format",
                             '{{json .}}', container_id, until=until))
    except DockerUnavailable:
        # --rm 可能在 list 与 inspect 之间完成。再次确认 daemon 可达且原资源已不存在。
        still_present = await _docker(
            "container", "ls", "--all", "--no-trunc", "--filter", f"label={_RESOURCE_LABEL}={ref.name}",
            "--format", "{{.ID}}", until=until,
        )
        if not still_present:
            return "ABSENT", None
        raise
    labels = data["Config"]["Labels"]
    if (
        data["Id"] != container_id or data["Name"] != "/" + ref.name or data["Image"] != ref.image
        or labels.get(_RUN_LABEL) != ref.run_id or labels.get(_RESOURCE_LABEL) != ref.name
    ):
        raise DockerUnavailable
    state = data["State"]["Status"]
    ref.container_id = container_id
    return ("STOPPED" if state in {"created", "exited", "dead"} else "RUNNING"), container_id


async def remove_container(ref: DshContainer, *, check_owner=None) -> str:
    """只通过已核实 ID 清理，不用 CLI 退出码推断 daemon 或实际容器状态。"""
    if ref.create_started is False and ref.container_id is None:
        return "NOT_CREATED"
    now = asyncio.get_running_loop().time
    try:
        if ref.daemon_id is None or ref.daemon_id != await daemon_identity(now() + 2):
            return "UNCONFIRMED"
        observed, container_id = await _observe(ref, now() + 2)
        if container_id is None:
            if ref.container_id is None and ref.create_started is not False:
                return "UNCONFIRMED"
            return observed
        try:
            if check_owner is not None:
                await check_owner()
            await _docker("container", "rm", "--force", container_id, until=now() + 3)
        except (DockerUnavailable, OSError, TimeoutError):
            pass
        if ref.daemon_id != await daemon_identity(now() + 2):
            return "UNCONFIRMED"
        observed, _ = await _observe(ref, now() + 2)
        return observed
    except (DockerUnavailable, OSError, TimeoutError, ValueError, KeyError, TypeError):
        return "UNCONFIRMED"


async def close_attachment(process) -> bool | None:
    """关闭自己的 stdin，短暂收取 Host 的 shutdown 应答；本地 CLI 退出不是资源结论。"""
    process.stdin.close()
    acknowledged = None
    try:
        async with asyncio.timeout(3):
            while line := await process.stdout.readline():
                try:
                    frame = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(frame, dict) and frame.get("kind") == "shutdown" and type(frame.get("ack")) is bool:
                    acknowledged = frame["ack"]
            await process.wait()
    except (OSError, ValueError, TimeoutError):
        pass
    return acknowledged


async def reap_attachment(process) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        try:
            async with asyncio.timeout(1):
                await process.communicate()
        except (OSError, TimeoutError):
            pass
