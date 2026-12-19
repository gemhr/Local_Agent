"""个人 Connector 调用既有受控 SDK Host，不支持冷启动重读旧 Turn。"""

import asyncio
import json
from uuid import UUID

from core.agent_platform.dsh_container import (
    FRAME_LIMIT, DockerUnavailable, DshContainer, attach_container, create_container, daemon_identity,
    inspect_image, inspect_workspace_volume, reap_attachment, remove_container,
)
from core.agent_platform.dsh_runtime_adapter import DshRuntimeAdapter
from core.runtime.execution_aggregate import canonical_payload_digest
from core.workspace.personal_runtime_protocol import DshProfile


class PersonalDshHost:
    def __init__(self, image, volume, volume_id, credential):
        self.image = image
        self.volume = volume
        self.volume_id = str(UUID(volume_id))
        self.credential = credential
        self.daemon = None
        self.process = None
        self.shutdown_accepted = None

    async def profile(self):
        now = asyncio.get_running_loop().time
        until = now() + 8
        self.daemon = await daemon_identity(until)
        volume = await inspect_workspace_volume(self.volume, until)
        image = await inspect_image(self.image, until)
        if ((image.get("Id"), image.get("Os"), image.get("Architecture")) != (self.image, "linux", "amd64")
                or (volume.get("Labels") or {}).get("localagent.dsh.workspace-id") != self.volume_id
                or not volume.get("CreatedAt")):
            raise DockerUnavailable("PERSONAL_RUNTIME_DSH_INVENTORY")
        return DshProfile(
            harness="DSH", version="0.2.2rc2", image=self.image,
            workspace_generation=canonical_payload_digest({
                "daemon": self.daemon, "volume": self.volume_id, "created": volume["CreatedAt"],
            }),
        )

    async def _write(self, payload):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        if len(body) > FRAME_LIMIT:
            raise ValueError("DSH frame too large")
        self.process.stdin.write(body)
        await self.process.stdin.drain()

    async def _frame(self):
        wire = await self.process.stdout.readline()
        if not wire or not wire.endswith(b"\n"):
            raise ValueError("DSH frame missing")
        frame = json.loads(wire)
        if not isinstance(frame, dict):
            raise ValueError("DSH frame invalid")
        return frame

    async def start(self, ref, session_id, expires, persist):
        if ref.daemon_id != await daemon_identity(expires):
            raise DockerUnavailable("PERSONAL_RUNTIME_DSH_DAEMON_CHANGED")
        ref.container_id = await create_container(ref, self.volume, expires)
        persist(ref.record())
        self.process = await attach_container(ref.container_id)
        self.shutdown_accepted = None
        await self._write({"session_id": session_id, "credential": self.credential})
        if await self._frame() != {"kind": "ready", "session_id": session_id, "sdk": "0.2.2rc2", "runtime": "0.2.2rc2"}:
            raise ValueError("DSH handshake mismatch")

    async def prompt(self, text, session_id, identity, on_accepted):
        await self._write({"text": text})
        ack = await self._frame()
        if ack.get("kind") != "accepted" or ack.get("session_id") != session_id:
            raise ValueError("DSH prompt receipt missing")
        message_id = ack["message_id"]
        if str(UUID(message_id)) != message_id:
            raise ValueError("DSH receipt invalid")
        await on_accepted(message_id)
        last_seq = -1
        while True:
            frame = await self._frame()
            kind = frame.get("kind")
            if kind == "shutdown":
                self.shutdown_accepted = frame.get("ack") is True
            elif kind == "tool":
                sequence = frame["seq"]
                if (frame["name"] not in {"read", "write", "edit"}
                        or frame["phase"] not in {"call", "completed", "failed"}
                        or type(sequence) is not int or not last_seq < sequence < 512):
                    raise ValueError("DSH tool update invalid")
                last_seq = sequence
            else:
                break
        result = DshRuntimeAdapter._result(frame, identity, session_id, message_id)
        if await self.process.stdout.readline() or await self.process.wait():
            raise ValueError("DSH Host did not close with one terminal frame")
        return result

    def request_cancel(self):
        if self.process is not None and not self.process.stdin.is_closing():
            self.process.stdin.close()

    async def close(self, ref: DshContainer):
        if self.process is not None:
            self.request_cancel()
        try:
            return await remove_container(ref)
        finally:
            if self.process is not None:
                await reap_attachment(self.process)
                self.process = None
