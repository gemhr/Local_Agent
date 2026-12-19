"""通过受信本机 Unix socket 操作固定 Sandbox 容器。"""

import asyncio
import base64
import json
from pathlib import Path
import re
import time
from urllib.parse import quote

import httpx

from .contracts import OUTPUT_LIMIT

ID = re.compile(r"[a-f0-9]{64}")
MEMORY = 256 * 1024**2
TMPFS_BYTES = 8 * 1024**2
TMPFS_INODES = 512
PIDS = 32
CPU = 500_000_000
LIMITS = {"nano_cpus": CPU, "memory_bytes": MEMORY, "memory_swap_bytes": MEMORY,
          "pids": PIDS, "workspace_bytes": TMPFS_BYTES, "workspace_inodes": TMPFS_INODES}
PYTHON = ["/usr/local/bin/python", "-I", "-B", "-u", "-c"]
RUNNER = Path(__file__).with_name("runner.py").read_text(encoding="utf-8")
# 输入仅在没有用户脚本运行时写入。PID 1 只读取一次原子发布的文件。
WRITER = """import os, sys
with open('/control/staged', 'xb') as file:
    file.write(sys.argv[1].encode('ascii'))
os.rename('/control/staged', '/control/input')
"""


class DockerUncertain(RuntimeError):
    """Docker 观察没有提供足够的确认事实。"""


class Docker:
    def __init__(self, socket: str, daemon: str, image: str, *, transport=None):
        self.daemon = daemon
        self.image = image
        self.client = httpx.AsyncClient(
            base_url="http://docker/v1.43/", trust_env=False,
            transport=transport or httpx.AsyncHTTPTransport(uds=socket),
            timeout=3, limits=httpx.Limits(max_connections=12),
        )

    async def _request(self, method, path, *, ok=(200,), limit=262144, **kwargs):
        try:
            async with asyncio.timeout(4):
                async with self.client.stream(method, path, **kwargs) as response:
                    if response.status_code not in ok:
                        raise DockerUncertain(f"DOCKER_HTTP_{response.status_code}")
                    data = bytearray()
                    async for chunk in response.aiter_bytes(8192):
                        data.extend(chunk)
                        if len(data) > limit:
                            raise DockerUncertain("DOCKER_RESPONSE_LIMIT")
                    return response.status_code, bytes(data)
        except (httpx.HTTPError, TimeoutError):
            raise DockerUncertain("DOCKER_UNREACHABLE") from None

    @staticmethod
    def _object(raw):
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            raise DockerUncertain("DOCKER_RESPONSE_INVALID") from None
        if not isinstance(value, dict):
            raise DockerUncertain("DOCKER_RESPONSE_INVALID")
        return value

    async def identity(self):
        info = self._object((await self._request("GET", "info"))[1])
        if info.get("ID") != self.daemon or info.get("OSType") != "linux":
            raise DockerUncertain("DOCKER_IDENTITY_MISMATCH")
        options = info.get("SecurityOptions") or []
        if ("name=seccomp,profile=builtin" not in options or info.get("CgroupVersion") != "2"
                or not all(info.get(flag) is True for flag in ("CpuCfsQuota", "MemoryLimit", "SwapLimit", "PidsLimit"))):
            raise DockerUncertain("DOCKER_PROFILE_UNSUPPORTED")

    async def ready(self):
        await self.identity()
        image = self._object((await self._request("GET", "images/" + self.image + "/json"))[1])
        if image.get("Id") != self.image or image.get("Os") != "linux" or (image.get("Config") or {}).get("Volumes"):
            raise DockerUncertain("DOCKER_IMAGE_MISMATCH")

    def configuration(self, labels):
        options = "rw,noexec,nosuid,nodev,uid=65532,gid=65532,mode=0700"
        return {
            "Image": self.image, "Entrypoint": PYTHON, "Cmd": [RUNNER], "User": "65532:65532",
            "WorkingDir": "/work", "NetworkDisabled": True, "Labels": labels, "StopSignal": "SIGTERM",
            "Env": ["PATH=/usr/local/bin:/usr/bin:/bin", "LANG=C.UTF-8", "HOME=/work", "TMPDIR=/work"],
            "Healthcheck": {"Test": ["NONE"]},
            "HostConfig": {
                "ReadonlyRootfs": True, "Privileged": False, "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"], "NetworkMode": "none", "IpcMode": "none",
                "CgroupnsMode": "private", "Memory": MEMORY, "MemorySwap": MEMORY, "NanoCpus": CPU,
                "PidsLimit": PIDS, "RestartPolicy": {"Name": "no"},
                "Tmpfs": {"/work": options + f",size={TMPFS_BYTES},nr_inodes={TMPFS_INODES}",
                          "/control": options + ",size=131072,nr_inodes=16"},
                "LogConfig": {"Type": "json-file", "Config": {"max-size": "256k", "max-file": "1"}},
            },
        }

    async def create(self, name, labels, *, before_create):
        await self.ready()
        if not before_create():
            return None
        started = time.monotonic()
        _, raw = await self._request("POST", "containers/create", params={"name": name},
                                     json=self.configuration(labels), ok=(201,))
        cid = self._object(raw).get("Id", "")
        if not ID.fullmatch(cid):
            raise DockerUncertain("DOCKER_RESPONSE_INVALID")
        return cid, int((time.monotonic() - started) * 1000)

    async def inspect(self, resource, name, labels):
        """只有原可信 daemon 的 HTTP 404 才表示未找到该精确 ID。"""
        await self.identity()
        status, raw = await self._request("GET", f"containers/{quote(resource, safe='')}/json", ok=(200, 404))
        await self.identity()
        if status == 404:
            return None
        value = self._object(raw)
        if not self.matches(value, resource, name, labels):
            raise DockerUncertain("DOCKER_CONTAINER_IDENTITY_MISMATCH")
        return value

    def matches(self, value, resource, name, labels):
        config = value.get("Config") or {}
        host = value.get("HostConfig") or {}
        expected = self.configuration(labels)
        return (
            bool(ID.fullmatch(value.get("Id", ""))) and (resource == name or value["Id"] == resource)
            and value.get("Name") == "/" + name and value.get("Image") == self.image
            and all((config.get("Labels") or {}).get(k) == v for k, v in labels.items())
            and all(config.get(k) == expected[k] for k in ("User", "Entrypoint", "Cmd", "NetworkDisabled", "WorkingDir"))
            and all(host.get(k) == expected["HostConfig"][k] for k in (
                "ReadonlyRootfs", "Privileged", "CapDrop", "SecurityOpt", "NetworkMode", "IpcMode",
                "Memory", "MemorySwap", "NanoCpus", "PidsLimit", "Tmpfs", "LogConfig", "CgroupnsMode",
            ))
            and (host.get("RestartPolicy") or {}).get("Name") == "no"
            and set(host.get("CapAdd") or ()) == set(expected["HostConfig"].get("CapAdd") or ())
            and not any(host.get(k) for k in ("Binds", "Mounts", "Devices", "DeviceRequests",
                                             "PidMode", "VolumesFrom", "PortBindings", "AutoRemove"))
            and not any(mount.get("Type") != "tmpfs" for mount in value.get("Mounts", []))
        )

    async def start(self, cid, *, may_start):
        await self.identity()
        if not may_start():
            return None
        start = time.monotonic()
        await self._request("POST", f"containers/{cid}/start", ok=(204,))
        return int((time.monotonic() - start) * 1000)

    async def deliver(self, cid, execution, payload, deadline, *, may_deliver, before_deliver):
        await self.identity()
        envelope = json.dumps((execution, payload.language, base64.b64encode(payload.script.encode()).decode(),
                               deadline), separators=(",", ":"))
        if not may_deliver():
            return
        _, raw = await self._request("POST", f"containers/{cid}/exec", ok=(201,),
                                     json={"Cmd": [*PYTHON, WRITER, envelope], "User": "65532:65532"})
        exec_id = self._object(raw).get("Id", "")
        if not ID.fullmatch(exec_id):
            raise DockerUncertain("DOCKER_RESPONSE_INVALID")
        if not before_deliver():
            return
        await self._request("POST", f"exec/{exec_id}/start", json={"Detach": True, "Tty": False})

    async def result(self, cid, execution):
        _, raw = await self._request("GET", f"containers/{cid}/logs",
                                     params={"stdout": "true", "stderr": "true"}, limit=98304)
        try:
            return self.decode_result(json.loads(stdout_frames(raw)), execution)
        except (TypeError, KeyError, ValueError):
            return None

    @staticmethod
    def decode_result(value, execution):
        try:
            if value["execution"] != execution or value["reason"] not in {
                "EXITED", "TIMED_OUT", "INTERRUPTED", "WORKSPACE_REJECTED",
            }:
                raise ValueError
            stdout = base64.b64decode(value["stdout_b64"], validate=True)
            stderr = base64.b64decode(value["stderr_b64"], validate=True)
            if (len(stdout) + len(stderr) > OUTPUT_LIMIT or type(value["exit_code"]) is not int
                    or type(value["duration_ms"]) is not int or value["duration_ms"] < 0
                    or type(value["truncated"]) is not bool
                    or type(value["stdout_observed_bytes"]) is not int or value["stdout_observed_bytes"] < len(stdout)
                    or type(value["stderr_observed_bytes"]) is not int or value["stderr_observed_bytes"] < len(stderr)):
                raise ValueError
        except (TypeError, KeyError, ValueError):
            return None
        return {
            "exit_code": value["exit_code"], "duration_ms": value["duration_ms"], "truncated": value["truncated"],
            "stdout": stdout.decode("utf-8", errors="replace"), "stderr": stderr.decode("utf-8", errors="replace"),
            "stdout_observed_bytes": value["stdout_observed_bytes"],
            "stderr_observed_bytes": value["stderr_observed_bytes"], "retained_bytes": len(stdout) + len(stderr),
            "reason": value["reason"],
        }

    async def stop(self, cid):
        await self.identity()
        await self._request("POST", f"containers/{cid}/stop", params={"t": 1}, ok=(204, 304, 404))

    async def delete(self, cid):
        await self.identity()
        await self._request("DELETE", f"containers/{cid}", ok=(204, 404))

    async def stats(self, cid):
        data = self._object((await self._request(
            "GET", f"containers/{cid}/stats", params={"stream": "false", "one-shot": "true"},
        ))[1])
        cpu = data.get("cpu_stats") or {}
        return {"cpu_total_ns": (cpu.get("cpu_usage") or {}).get("total_usage"),
                "memory_bytes": (data.get("memory_stats") or {}).get("usage"),
                "pids": (data.get("pids_stats") or {}).get("current"), "workspace_bytes": None}


def stdout_frames(raw):
    output = bytearray()
    offset = 0
    while offset < len(raw):
        header = raw[offset:offset + 8]
        size = int.from_bytes(header[4:], "big")
        offset += 8
        if len(header) != 8 or header[0] not in (1, 2) or size > len(raw) - offset:
            raise ValueError("invalid Docker stream")
        if header[0] == 1:
            output.extend(raw[offset:offset + size])
        offset += size
    return bytes(output)
