"""Connector 到固定 AgentCore origin 的 HTTPS 身份客户端。"""

import json
import ssl
from datetime import datetime
from typing import Annotated
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from core.workspace.personal_runtime_protocol import Delivery


class PairResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    device_id: Annotated[str, Field(pattern=r"^prd:[0-9a-f]{32}$")]
    credential: SecretStr
    expires_at: datetime


class PresenceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    device_id: Annotated[str, Field(pattern=r"^prd:[0-9a-f]{32}$")]
    generation: Annotated[int, Field(strict=True, gt=0)]
    revision: Annotated[int, Field(strict=True, gt=0)]


class PersonalRuntimeClient:
    def __init__(self, origin: str, *, ca_file: str | None = None):
        url = urlsplit(origin)
        if (
            not url.hostname or url.username is not None or url.password is not None
            or url.path not in {"", "/"} or url.query or url.fragment or "\\" in origin
            or any(character.isspace() for character in origin)
        ):
            raise ValueError("AgentCore origin 必须是固定的协议、主机及端口")
        if url.scheme != "https":
            raise ValueError("AgentCore 要求 HTTPS")
        context = ssl.create_default_context(cafile=ca_file)
        self._http = httpx.AsyncClient(
            base_url=origin, verify=context, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(24, connect=5),
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self._http.aclose()

    async def _post(self, operation, credential, message, *, limit=2048):
        async with self._http.stream(
            "POST", f"/connector/v1/{operation}", json=message,
            headers={"Authorization": f"Bearer {credential}", "Accept-Encoding": "identity"},
        ) as response:
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=1024):
                if len(body) + len(chunk) > limit:
                    raise ValueError("AgentCore 设备响应超限")
                body.extend(chunk)
        return body

    async def pair(self, pairing_code, harness):
        return PairResponse.model_validate_json(await self._post("pair", pairing_code, {"harness": harness}))

    async def connect(self, credential, *, profile=None):
        request = {"profile": profile.model_dump()} if profile is not None else {}
        return PresenceResponse.model_validate_json(await self._post("connect", credential, request))

    async def heartbeat(self, credential, generation):
        return PresenceResponse.model_validate_json(await self._post("heartbeat", credential, {"generation": generation}))

    async def poll(self, credential, generation):
        body = await self._post("poll", credential, {"generation": generation}, limit=65_536)
        return None if body == b"null" else Delivery.model_validate_json(body)

    async def receipt(self, credential, event, message):
        return json.loads(await self._post(f"receipts/{event}", credential, message))
