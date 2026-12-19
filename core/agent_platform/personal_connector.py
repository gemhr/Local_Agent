"""个人设备上的有界 OpenCode 文本 Connector。"""

import argparse
import asyncio
from dataclasses import asdict
from datetime import UTC, datetime
from getpass import getpass
import ipaddress
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from core.agent_platform.opencode_runtime_adapter import OpenCodeSessionClient, _user_message_id
from core.agent_platform.dsh_container import DockerUnavailable, DshContainer
from core.agent_platform.personal_connector_ledger import open_ledger
from core.agent_platform.personal_dsh_host import PersonalDshHost
from core.agent_platform.runtime_adapter import ExecutionResult, RuntimeAdapterError, RuntimeRequest
from core.runtime.cancellation import CancellationReason
from core.runtime.execution_aggregate import canonical_payload_digest
from core.runtime.state import RunStatus, StopReason
from core.settings import OpenCodeInstanceSettings
from core.workspace.personal_runtime_client import PersonalRuntimeClient
from core.workspace.personal_runtime_protocol import OpenCodeProfile, Permit

SUPPORTED_OPENCODE_VERSION = "1.18.26"


class PersonalConnector:
    def __init__(self, platform, harness, ledger, credential, *, profile=None):
        self.platform = platform
        self.harness = harness
        self.ledger = ledger
        self.credential = credential
        self.profile = profile
        self.presence = None
        self.running = None
        self.running_id = None
        self.stop_prompt = asyncio.Event()

    @staticmethod
    def _receipt(delivery):
        return {"delivery_id": str(delivery.id), "generation": delivery.generation, "digest": delivery.digest}

    async def _send(self, delivery, event, **facts):
        return await self.platform.receipt(self.credential, event, {**self._receipt(delivery), **facts})

    @staticmethod
    def _identity(delivery):
        return ExecutionResult(
            run_id=str(delivery.run_id), trace_id="", session_id=None, agent_id="core_router",
            agent_version=None, workflow_id=None, workflow_version=None, status=RunStatus.FAILED,
            stop_reason=StopReason.UNHANDLED_ERROR, error_code=None, safe_message="", output=None,
        )

    async def _store_result(self, delivery, row, result):
        status = "ABORTED" if result.status is RunStatus.CANCELLED else result.status.value
        text = result.output if result.status is RunStatus.SUCCEEDED else None
        if text is not None and (not text.strip() or "\x00" in text or len(text.encode()) > 16_384):
            await self._send(delivery, "unknown")
            return
        facts = {
            "session_id": row["session_id"], "user_message_id": row["user_message_id"],
            "assistant_message_id": result.external_assistant_id, "status": status, "text": text,
        }
        if result.dsh_turn is not None:
            facts["dsh_turn"] = asdict(result.dsh_turn)
        facts["result_digest"] = canonical_payload_digest({"digest": delivery.digest, **facts})
        self.ledger.finish(delivery.operation_id, facts)
        await self._post_result(delivery, facts)

    async def _post_result(self, delivery, facts):
        await self._send(delivery, "result", **facts)
        self.ledger.settle(delivery.operation_id)

    async def _start(self, delivery):
        row = self.ledger.get(delivery.operation_id)
        if row["state"] != "RECEIVED" or self.ledger.occupied(delivery.operation_id):
            return
        if self.profile.harness == "DSH":
            await self._start_dsh(delivery)
            return
        loop = asyncio.get_running_loop()
        grant_started = loop.time()
        try:
            permit = Permit.model_validate(await self._send(delivery, "grant"))
            now = datetime.now(UTC)
            if now >= permit.expires_at or loop.time() - grant_started >= 10:
                await self._send(delivery, "unknown")
                return
            local_expiry = min(grant_started + 10, loop.time() + (permit.expires_at - now).total_seconds())
            local_deadline = loop.time() + (permit.deadline - now).total_seconds()
            if self.stop_prompt.is_set() or local_deadline <= loop.time():
                await self._send(delivery, "unknown")
                return
            self.ledger.session_intent(delivery.operation_id)
            async with asyncio.timeout_at(local_expiry):
                session_id = await self.harness._create_session()
                message_id = _user_message_id()
                self.ledger.bind(delivery.operation_id, session_id, message_id)
                await self._send(delivery, "bound", session_id=session_id, user_message_id=message_id)
            if self.stop_prompt.is_set() or loop.time() >= local_expiry:
                await self._send(delivery, "unknown")
                return
            self.ledger.prompt_intent(delivery.operation_id)
            async with asyncio.timeout_at(local_deadline):
                prompt = await self.harness._prompt(
                    RuntimeRequest("core_router", delivery.request["text"], ""),
                    session_id, message_id, max(.001, local_deadline - loop.time()),
                )
            self.harness.require_reported_model(prompt)
            result = self.harness._interpret(
                prompt, self._identity(delivery), session_id, message_id, CancellationReason.REQUEST_CANCELLED,
            )
            await self._store_result(delivery, self.ledger.get(delivery.operation_id), result)
        except (TimeoutError, RuntimeAdapterError):
            row = self.ledger.get(delivery.operation_id)
            if row["state"] == "PROMPT_INTENT" and datetime.now(UTC) >= delivery.deadline:
                accepted = await self.harness.abort_session(row["session_id"])
                self.ledger.record_abort(delivery.operation_id, accepted)
            await self._send(delivery, "unknown")

    async def _observe(self, delivery, row):
        if row and row["result"]:
            if self.profile is not None and self.profile.harness == "DSH":
                await self._send(delivery, "bound", session_id=row["session_id"], user_message_id=row["user_message_id"])
            await self._post_result(delivery, json.loads(row["result"]))
            return
        if delivery.kind == "CANCEL":
            self.stop_prompt.set()
        if self.profile is not None and self.profile.harness == "DSH":
            await self._observe_dsh(delivery)
            return
        if row is None or row["state"] != "PROMPT_INTENT":
            if self.running_id != delivery.operation_id:
                await self._send(delivery, "unknown")
            return
        session_id, user_message_id = row["session_id"], row["user_message_id"]
        if delivery.kind == "CANCEL":
            accepted = row["abort_accepted"]
            if accepted is None:
                accepted = await self.harness.abort_session(session_id)
                self.ledger.record_abort(delivery.operation_id, accepted)
            await self._send(delivery, "cancel_observed", status="ACCEPTED" if accepted else "UNKNOWN")
        if self.running_id == delivery.operation_id:
            return
        try:
            result = await self.harness._message_result(
                self._identity(delivery), session_id, user_message_id, cancel_reason=CancellationReason.REQUEST_CANCELLED,
                enforce_model=True,
            )
        except RuntimeAdapterError:
            await self._send(delivery, "unknown")
        else:
            await self._store_result(delivery, row, result)

    async def _handle(self, delivery):
        if delivery.generation != self.presence.generation or delivery.revision != self.presence.revision:
            raise RuntimeError("PERSONAL_RUNTIME_DELIVERY_FENCE")
        if delivery.kind == "START":
            request = delivery.request
            if (not isinstance(request, dict) or request.get("harness") != self.profile.harness
                    or not isinstance(request.get("text"), str) or len(request["text"].encode()) > 32_768
                    or canonical_payload_digest(request) != delivery.digest):
                raise RuntimeError("PERSONAL_RUNTIME_DELIVERY_PAYLOAD")
            if request.get("target", {}).get("profile") != self.profile.model_dump():
                raise RuntimeError("PERSONAL_RUNTIME_DELIVERY_PROFILE")
        row = self.ledger.receive(delivery)
        await self._send(delivery, "ack")
        if delivery.kind == "START":
            if self.running is None:
                self.stop_prompt.clear()
                self.running_id = delivery.operation_id
                self.running = asyncio.create_task(self._start(delivery))
        else:
            await self._observe(delivery, row)

    async def run(self):
        if self.profile.harness == "OPENCODE":
            health = await self.harness.workspace_environment(handshake=True)
            if health["version"] != SUPPORTED_OPENCODE_VERSION:
                raise RuntimeError("PERSONAL_RUNTIME_OPENCODE_VERSION_UNSUPPORTED")
        loop = asyncio.get_running_loop()
        heartbeat_due = 0.0
        try:
            while True:
                try:
                    if self.running is not None and self.running.done():
                        done, self.running = self.running, None
                        self.running_id = None
                        await done
                    if self.presence is None:
                        self.presence = await self.platform.connect(self.credential, profile=self.profile)
                        heartbeat_due = loop.time() + 15
                    if loop.time() >= heartbeat_due:
                        await self.platform.heartbeat(self.credential, self.presence.generation)
                        heartbeat_due = loop.time() + 15
                    delivery = await self.platform.poll(self.credential, self.presence.generation)
                    if delivery:
                        await self._handle(delivery)
                        await asyncio.sleep(.75)
                except httpx.TransportError:
                    self.presence = None
                    await asyncio.sleep(2)
                except httpx.HTTPStatusError as error:
                    status = error.response.status_code
                    if status in {409, 429, 503}:
                        if status == 409:
                            self.presence = None
                        await asyncio.sleep(2)
                        continue
                    raise RuntimeError(f"PERSONAL_RUNTIME_HTTP_{status}") from None
        finally:
            if self.running is not None:
                self.running.cancel()
                await asyncio.gather(self.running, return_exceptions=True)

    async def _start_dsh(self, delivery):
        if await self.harness.profile() != self.profile:
            raise RuntimeError("PERSONAL_RUNTIME_DSH_PROFILE_DRIFT")
        loop = asyncio.get_running_loop()
        requested_at = loop.time()
        permit = Permit.model_validate(await self._send(delivery, "grant"))
        now = datetime.now(UTC)
        expires = min(requested_at + 30, loop.time() + (permit.expires_at - now).total_seconds())
        deadline = loop.time() + (permit.deadline - now).total_seconds()
        if min(expires, deadline) <= loop.time() or self.stop_prompt.is_set():
            await self._send(delivery, "unknown")
            return
        session_id = f"session-{uuid4()}"
        ref = DshContainer(
            str(delivery.run_id), f"localagent-dsh-run-{delivery.operation_id.hex}", self.profile.image,
            daemon_id=self.harness.daemon, create_started=True,
        )
        operation = delivery.operation_id
        self.ledger.session_intent(operation)
        self.ledger.record_resource(operation, ref.record())
        result = None

        async def accepted(message_id):
            self.ledger.bind_accepted_message(operation, message_id)
            try:
                await self._send(delivery, "bound", session_id=session_id, user_message_id=message_id)
            except httpx.HTTPError:
                # 原 Host 继续返回原 Turn。下次对账再提交该身份。
                pass

        try:
            async with asyncio.timeout_at(expires):
                await self.harness.start(ref, session_id, expires, lambda item: self.ledger.record_resource(operation, item))
                self.ledger.bind(operation, session_id, None)
                await self._send(delivery, "bound", session_id=session_id)
            if not self.stop_prompt.is_set() and loop.time() < expires:
                self.ledger.prompt_intent(operation)
                async with asyncio.timeout_at(deadline):
                    result = await self.harness.prompt(
                        delivery.request["text"], session_id, self._identity(delivery), accepted,
                    )
        except (TimeoutError, RuntimeAdapterError, DockerUnavailable, OSError, ValueError, KeyError):
            pass
        finally:
            cleanup = await self.harness.close(ref)
            self.ledger.record_resource(operation, {**ref.record(), "observed": cleanup})
        if result is not None and cleanup == "ABSENT":
            row = self.ledger.get(operation)
            await self._store_result(delivery, row, result)
        else:
            await self._send(delivery, "unknown")

    async def _observe_dsh(self, delivery):
        if self.running_id == delivery.operation_id:
            if delivery.kind == "CANCEL":
                self.harness.request_cancel()
                if self.harness.shutdown_accepted is not None:
                    await self._send(delivery, "cancel_observed",
                                     status="ACCEPTED" if self.harness.shutdown_accepted else "UNKNOWN")
            return
        if delivery.kind == "CANCEL":
            await self._send(delivery, "cancel_observed", status="UNSUPPORTED")
        await self._send(delivery, "unknown")


async def _run(args, workspace, instance):
    async with PersonalRuntimeClient(args.origin, ca_file=args.ca_file) as platform:
        credential = os.environ.get("LOCAL_AGENT_CONNECTOR_DEVICE_CREDENTIAL")
        if not credential:
            if args.pair:
                code = os.environ.get("LOCAL_AGENT_CONNECTOR_PAIRING_CODE") or getpass("一次性配对码 ")
                paired = await platform.pair(code, args.harness)
                credential = paired.credential.get_secret_value()
                print(f"设备 {paired.device_id} 已配对。请在个人空间启用。", flush=True)
                while True:
                    try:
                        await platform.connect(credential)
                    except httpx.HTTPStatusError as error:
                        if error.response.status_code != 401 or datetime.now(UTC) >= paired.expires_at:
                            raise
                        await asyncio.sleep(3)
                    else:
                        break
            else:
                credential = getpass("设备运行凭证 ")
        if args.harness == "DSH":
            harness = PersonalDshHost(args.dsh_image, args.dsh_volume, args.dsh_volume_id,
                                      os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("LOCAL_AGENT_REMOTE_API_KEY"))
            profile = await harness.profile()
        else:
            harness = OpenCodeSessionClient(instance)
            profile = OpenCodeProfile(
                harness="OPENCODE", version=SUPPORTED_OPENCODE_VERSION,
                provider=instance.provider_id, model=instance.model_id,
            )
        try:
            with open_ledger(workspace) as ledger:
                await PersonalConnector(platform, harness, ledger, credential, profile=profile).run()
        finally:
            if args.harness == "OPENCODE":
                await harness.close()


def main():
    parser = argparse.ArgumentParser(description="连接 AgentCore 与本机文本 Runtime")
    parser.add_argument("--origin", required=True)
    parser.add_argument("--ca-file")
    parser.add_argument("--harness", choices=("OPENCODE", "DSH"), default="OPENCODE")
    parser.add_argument("--workspace")
    parser.add_argument("--opencode-origin", default="http://127.0.0.1:4096")
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--dsh-image")
    parser.add_argument("--dsh-volume")
    parser.add_argument("--dsh-volume-id")
    parser.add_argument("--agent")
    parser.add_argument("--pair", action="store_true")
    args = parser.parse_args()
    try:
        if args.harness == "DSH":
            if (not re.fullmatch(r"sha256:[0-9a-f]{64}", args.dsh_image or "")
                    or not re.fullmatch(r"localagent-dsh-[a-z0-9][a-z0-9-]{0,47}", args.dsh_volume or "")
                    or not args.dsh_volume_id or not (os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("LOCAL_AGENT_REMOTE_API_KEY"))):
                raise ValueError("DSH 需要批准的镜像摘要、专用卷身份和本机 Provider 凭证")
            workspace = Path.home() / args.dsh_volume
            asyncio.run(_run(args, workspace, None))
            return
        if not (args.workspace and args.provider and args.model):
            raise ValueError("OpenCode 需要明确工作区、Provider 和 Model")
        url = urlsplit(args.opencode_origin)
        if (url.scheme != "http" or not ipaddress.ip_address(url.hostname or "").is_loopback
                or url.username is not None or url.password is not None or url.path not in {"", "/"}
                or url.query or url.fragment):
            raise ValueError("OpenCode 仅允许字面环回 HTTP origin")
        workspace = Path(args.workspace).resolve(strict=True)
        if not workspace.is_dir():
            raise ValueError("工作目录不可用")
        password = os.environ.get("OPENCODE_SERVER_PASSWORD")
        if not password:
            raise ValueError("缺少本地 OpenCode 服务认证")
        instance = OpenCodeInstanceSettings(
            instance_id="personal-local", deployment="LOCAL", base_url=args.opencode_origin, workspace=str(workspace),
            username=os.environ.get("OPENCODE_SERVER_USERNAME", "opencode"), password=password,
            provider_id=args.provider, model_id=args.model, agent=args.agent,
        )
        asyncio.run(_run(args, workspace, instance))
    except KeyboardInterrupt:
        return
    except httpx.HTTPError:
        parser.exit(1, "PERSONAL_RUNTIME_TRANSPORT_FAILURE\n")
    except DockerUnavailable:
        parser.exit(1, "PERSONAL_RUNTIME_DSH_ENVIRONMENT_UNAVAILABLE\n")
    except RuntimeAdapterError as error:
        parser.exit(1, f"{error.error_code}\n")
    except (ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
