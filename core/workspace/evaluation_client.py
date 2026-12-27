"""AgentEvalOps 的部署绑定和有界服务客户端。"""

import asyncio
import base64
import hashlib
import hmac
import json
import time
from pathlib import Path
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
from pydantic import Field, model_validator

from core.workspace.contracts import Identifier, Name, WorkspaceInput
from core.workspace.service import WorkspaceError

MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class EvaluationProfile(WorkspaceInput):
    label: Name
    # 受信部署直接保存 Go 的冻结配置。浏览器只能选择 profile 和数据集版本。
    run: dict

    @model_validator(mode="after")
    def validate_run(self):
        if set(self.run) - {"intent", "evaluators", "target", "subject", "retry"} or not {
            "evaluators", "target", "subject"
        }.issubset(self.run):
            raise ValueError("Invalid evaluation profile")
        return self


class ReleaseRequirement(WorkspaceInput):
    profile: Identifier
    dataset: dict[str, str]
    policy: dict[str, str]
    host: UUID | None = None


class QualityExample(WorkspaceInput):
    answers: list[Name]
    criteria: Name


class EvaluationBinding(WorkspaceInput):
    quality_key_env: str | None = Field(default=None, pattern=r"^LOCAL_AGENT_QUALITY_KEY_[A-Z0-9_]+$")
    quality_examples: dict[Name, QualityExample] = Field(default_factory=dict)
    releases: dict[str, ReleaseRequirement] = Field(default_factory=dict)
    tenant: str = Field(min_length=1, max_length=64)
    space: UUID
    organization: UUID
    project: UUID
    profiles: dict[Identifier, EvaluationProfile] = Field(default_factory=dict)


class EvaluationBindings(WorkspaceInput):
    bindings: list[EvaluationBinding]

    @model_validator(mode="after")
    def validate_ownership(self):
        organizations, tenants, spaces, projects = {}, {}, set(), set()
        for row in self.bindings:
            if (row.space in spaces or row.project in projects
                or organizations.setdefault(row.organization, row.tenant) != row.tenant
                or tenants.setdefault(row.tenant, row.organization) != row.organization):
                raise ValueError("Evaluation binding overlaps resource ownership")
            spaces.add(row.space)
            projects.add(row.project)
        return self


def segment(value: str | UUID) -> str:
    value = str(value)
    if value in {".", ".."} or any(ch in value for ch in ("/", "\\", "\x00", "\r", "\n")):
        raise WorkspaceError("EVALUATION_INVALID_REQUEST", 422, "无效评测资源标识")
    return quote(value, safe="")


def _encode(raw: bytes) -> bytes:
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


class EvaluationClient:
    def __init__(self, origin, secret, bindings):
        url = httpx.URL(origin)
        if (
            not url.host or url.userinfo or url.query or url.fragment or url.path not in {"", "/"}
            or (url.scheme != "https" and not (url.scheme == "http" and url.host in {"127.0.0.1", "::1"}))
            or len(secret) < 32
        ):
            raise ValueError("Invalid evaluation service configuration")
        self.secret = secret
        self.bindings = {(row.tenant, row.space): row for row in bindings}
        self.http = httpx.AsyncClient(
            base_url=url, timeout=httpx.Timeout(6, connect=2), follow_redirects=False, trust_env=False,
            limits=httpx.Limits(max_connections=24, max_keepalive_connections=8),
        )

    @classmethod
    def from_settings(cls, settings):
        origin = settings.workspace_evaluation_origin
        key = settings.workspace_evaluation_signing_key
        binding_file = settings.workspace_evaluation_bindings_file
        if not any((origin, key, binding_file)):
            return None
        if not all((origin, key, binding_file)):
            raise ValueError("Incomplete evaluation service configuration")
        bindings = EvaluationBindings.model_validate_json(Path(binding_file).read_text(encoding="utf-8"))
        return cls(origin, key.encode(), bindings.bindings)

    async def close(self):
        await self.http.aclose()

    def _credential(self, request, principal, binding, manage):
        now = int(time.time())
        raw = _encode(json.dumps({
            "aud": "agentevalops-workspace-v1", "sub": str(principal.user_id),
            "tenant": binding.tenant, "space": str(binding.space),
            "organization": str(binding.organization), "project": str(binding.project),
            "manage": manage, "method": request.method, "path": request.url.raw_path.decode("ascii"),
            "body_sha256": hashlib.sha256(request.content).hexdigest() if request.method == "POST" else "",
            "command": request.headers.get("Idempotency-Key", ""),
            "iat": now, "exp": now + 25,
        }, separators=(",", ":")).encode())
        signature = _encode(hmac.digest(self.secret, raw, "sha256"))
        return "AgentCore " + (raw + b"." + signature).decode("ascii")

    async def send(self, principal, binding, manage, method, route, *, query=None, body=None, command=None,
                   request_id=""):
        try:
            request_id = str(UUID(request_id))
        except ValueError:
            request_id = str(uuid4())
        request = self.http.build_request(method, f"/api/v1/projects/{binding.project}{route}",
            params=query, json=body, headers={"Accept-Encoding": "identity", "X-Request-ID": request_id})
        if command is not None:
            request.headers["Idempotency-Key"] = str(command)
        request.headers["Authorization"] = self._credential(request, principal, binding, manage)
        try:
            async with asyncio.timeout(8):
                response = await self.http.send(request, stream=True)
                try:
                    status = response.status_code
                    if status == 401 and route.startswith("/quality-runs/"):
                        raise WorkspaceError("EVALUATION_ACCESS_DENIED", 403, "评测身份失效")
                    if status not in {200, 201, 202}:
                        self._reject(status, command is not None)
                    raw = bytearray()
                    async for chunk in response.aiter_raw():
                        raw.extend(chunk)
                        if len(raw) > MAX_RESPONSE_BYTES:
                            raise ValueError("Evaluation response is too large")
                    return status, json.loads(raw), request_id
                finally:
                    await response.aclose()
        except (httpx.HTTPError, TimeoutError, ValueError):
            self._reject(503, command is not None)

    @staticmethod
    def _reject(status, write):
        if status in {403, 404}:
            raise WorkspaceError("EVALUATION_ACCESS_DENIED" if status == 403 else "EVALUATION_NOT_FOUND",
                status, "评测项目权限不足或项目内资源不存在")
        if status in {400, 413, 422}:
            raise WorkspaceError("EVALUATION_INVALID_REQUEST", 422, "请求不符合评测服务合同")
        if status == 409:
            raise WorkspaceError("EVALUATION_CONFLICT", 409, "评测资源版本或提交标识冲突")
        if status == 412:
            raise WorkspaceError("EVALUATION_PRECONDITION", 412, "评测资源当前状态不允许此操作")
        if status == 429:
            raise WorkspaceError("EVALUATION_RATE_LIMITED", 429, "评测请求过于频繁")
        if write:
            raise WorkspaceError("EVALUATION_SUBMISSION_UNKNOWN", 503, "接纳结果未知，请查任务列表或重试同一提交")
        raise WorkspaceError("EVALUATION_UNAVAILABLE", 503, "评测服务暂不可用")

