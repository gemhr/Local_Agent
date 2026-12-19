"""受信控制面只通过 mTLS Worker API 读取和驱动物理状态。"""

import asyncio
import base64
import hashlib
import hmac
import json
from pathlib import Path
import ssl
import time
from urllib.parse import urlsplit

import httpx

from .worker.contracts import AUDIENCE, FORMAL_MODE, FORMAL_PROFILE, PREFIX, TASK_PROFILE
from .worker.workspace_bundle import WIRE_LIMIT


class WorkerError(RuntimeError):
    def __init__(self, code, status=None):
        super().__init__(code)
        self.status = status


def wire(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class WorkerClient:
    def __init__(self, origin, deployment, installation, daemon, key, *, tls, transport=None, image=None):
        parsed = urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in {"", "/"} or parsed.fragment or parsed.query or len(key) != 32):
            raise ValueError("invalid sandbox Worker origin or key")
        self.client = httpx.AsyncClient(
            base_url=origin, trust_env=False, verify=tls, transport=transport, timeout=4,
            limits=httpx.Limits(max_connections=12), follow_redirects=False,
        )
        self.deployment, self.installation, self.daemon = deployment, installation, daemon
        self.key = key
        self.image = image
        self.profile = FORMAL_PROFILE if image else TASK_PROFILE

    @staticmethod
    def tls(ca: Path, cert: Path, key: Path):
        context = ssl.create_default_context(cafile=str(ca))
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        return context

    async def _send(self, method, path, *, raw=b"", headers=None, binary=False, health=False):
        try:
            async with asyncio.timeout(5):
                async with self.client.stream(method, path, headers=headers, content=raw) as response:
                    data = bytearray()
                    async for chunk in response.aiter_bytes(16384):
                        if len(chunk) + len(data) > (WIRE_LIMIT if binary else 512 * 1024):
                            raise WorkerError("WORKER_RESPONSE_LIMIT")
                        data.extend(chunk)
                    if response.status_code not in ({200, 503} if health else {200, 202}):
                        if self.image and response.status_code == 503 and json.loads(data) == {"error": "WORKER_ADMISSION_CLOSED"}:
                            raise WorkerError("WORKER_ADMISSION_CLOSED", 503)
                        raise WorkerError("WORKER_REQUEST_REJECTED", response.status_code)
                    if binary:
                        return bytes(data)
                    result = json.loads(data)
                    if not isinstance(result, dict):
                        raise WorkerError("WORKER_INVALID_RESPONSE")
                    return (response.status_code, result) if health else result
        except (httpx.HTTPError, TimeoutError, ValueError):
            raise WorkerError("WORKER_UNAVAILABLE") from None

    async def health(self):
        path = PREFIX + "/health/ready"
        nil = "00000000-0000-0000-0000-000000000000"
        headers = self._permit("GET", path, nil, nil, 1, 1, nil, b"") if self.image else None
        status, result = await self._send("GET", path, headers=headers, health=True)
        if (result.get("installation") != str(self.installation) or result.get("daemon") != self.daemon
                or result.get("checkpoint_protocol") is not True):
            raise WorkerError("WORKER_IDENTITY_MISMATCH")
        if self.image:
            observed = result.get("observed_at")
            if (result.get("mode") != FORMAL_MODE or result.get("profile") != self.profile
                    or result.get("deployment") != self.deployment or result.get("audience") != AUDIENCE
                    or result.get("image") != self.image or type(observed) not in (float, int)
                    or not -5 <= time.time() - observed <= 10):
                raise WorkerError("WORKER_IDENTITY_MISMATCH")
            return status == 200 and result.get("ready") is True and result.get("execution_ready") is True
        if status != 503 or result.get("ready") is True:
            raise WorkerError("WORKER_IDENTITY_MISMATCH")
        return result.get("execution_ready") is True

    async def request(self, owner, lease, method, suffix="", *, operation=None, raw=b"", binary=False):
        path = f"{PREFIX}/sandboxes/{lease.id}{suffix}"
        headers = self._permit(method, path, owner.id, lease.id, lease.generation, owner.fence, operation or lease.id, raw)
        return await self._send(method, path, raw=raw, headers=headers, binary=binary)

    def _permit(self, method, path, owner, sandbox, generation, fence, operation, raw):
        now = int(time.time())
        data = {
            "deployment": self.deployment, "audience": AUDIENCE, "method": method, "path": path,
            "body_sha256": hashlib.sha256(raw).hexdigest(), "owner": str(owner), "sandbox": str(sandbox),
            "generation": generation, "fence": fence, "operation": str(operation),
            "profile": self.profile, "issued_at": now, "expires_at": now + 30,
        }
        if self.image:
            data["installation"] = str(self.installation)
        payload = base64.urlsafe_b64encode(wire(data)).rstrip(b"=")
        permit = payload.decode("ascii") + "." + hmac.digest(self.key, payload, "sha256").hex()
        return {"X-Sandbox-Permit": permit}

    async def close(self):
        await self.client.aclose()
