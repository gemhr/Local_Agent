"""任务级可信 Supervisor 的 Docker Profile。"""

import base64
import json

from .docker import Docker, DockerUncertain, ID, PYTHON, WRITER, stdout_frames
from .workspace_bundle import WIRE_LIMIT

CAPS = ["SETUID", "SETGID", "SETPCAP", "KILL"]
STAGER = """import base64,sys
mode = 'xb' if sys.argv[1] == '0' else 'ab'
with open('/control/restore', mode) as stream:
    if stream.tell() != int(sys.argv[1]):
        raise ValueError('invalid staging offset')
    stream.write(base64.b64decode(sys.argv[2], validate=True))
"""


class TaskDocker(Docker):
    def configuration(self, labels):
        config = super().configuration(labels)
        config.update(User="0:0", WorkingDir="/", Entrypoint=PYTHON[:-1],
                      Cmd=["/opt/sandbox/task_supervisor.py"])
        host = config["HostConfig"]
        host["CapAdd"] = CAPS
        host["Tmpfs"]["/work"] = host["Tmpfs"]["/work"].replace("mode=0700", "mode=0711")
        host["Tmpfs"]["/control"] = "rw,noexec,nosuid,nodev,uid=0,gid=0,mode=0700,size=1048576,nr_inodes=16"
        return config

    async def _exec(self, cid, command, *, gate=lambda: True, before=lambda: True, limit=98304):
        await self.identity()
        if not gate():
            return None
        _, raw = await self._request("POST", f"containers/{cid}/exec", ok=(201,), json={
            "Cmd": command, "User": "0:0", "AttachStdout": True, "AttachStderr": True,
        })
        exec_id = self._object(raw).get("Id", "")
        if not ID.fullmatch(exec_id):
            raise DockerUncertain("DOCKER_RESPONSE_INVALID")
        if not gate() or not before():
            return None
        _, output = await self._request("POST", f"exec/{exec_id}/start",
                                        json={"Detach": False, "Tty": False}, limit=limit)
        info = self._object((await self._request("GET", f"exec/{exec_id}/json"))[1])
        if info.get("ContainerID") != cid or info.get("Running") is not False:
            raise DockerUncertain("SUPERVISOR_EXEC_UNCONFIRMED")
        if info.get("ExitCode") != 0:
            return None
        try:
            return stdout_frames(output)
        except ValueError:
            raise DockerUncertain("SUPERVISOR_RESPONSE_INVALID") from None

    async def supervisor_ready(self, cid):
        return await self._exec(cid, ["/bin/cat", "/control/ready"], limit=1024) == b"task-v1"

    async def command(self, cid, data, *, gate, before=lambda: True):
        envelope = json.dumps(data, separators=(",", ":"))
        return await self._exec(cid, [*PYTHON, WRITER, envelope], gate=gate, before=before) is not None

    async def task_deliver(self, cid, execution, payload, deadline, gate, before):
        return await self.command(cid, (
            "execute", execution, payload.language, base64.b64encode(payload.script.encode()).decode(), deadline,
        ), gate=gate, before=before)

    async def receipt(self, cid, execution):
        data = await self._exec(cid, ["/bin/cat", "/control/receipt"])
        if data is None:
            return None
        value = self._object(data)
        return value if execution in (value.get("execution"), value.get("restore")) else None

    async def workspace(self, cid):
        return await self._exec(cid, ["/bin/cat", "/control/workspace"], limit=WIRE_LIMIT + 2048)

    async def stage_restore(self, cid, raw, gate):
        for offset in range(0, len(raw), 49152):
            part = base64.b64encode(raw[offset:offset + 49152]).decode()
            if await self._exec(cid, [*PYTHON, STAGER, str(offset), part], gate=gate) is None:
                return False
        return True

    async def orphan_count(self, labels, known):
        # 此枚举仅报警。标签匹配也不能授权删除。
        await self.identity()
        filters = json.dumps({"label": [f"{key}={value}" for key, value in labels.items()]})
        _, raw = await self._request("GET", "containers/json", params={"all": "true", "filters": filters})
        await self.identity()
        try:
            rows = json.loads(raw)
            return sum(row["Id"] not in known for row in rows)
        except (TypeError, ValueError, KeyError):
            raise DockerUncertain("DOCKER_RESPONSE_INVALID") from None
