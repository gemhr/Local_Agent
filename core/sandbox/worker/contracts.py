"""独立 Sandbox Worker v1 的输入和短期认证。"""

import base64
import hashlib
import hmac
import re
import time
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

PREFIX = "/internal/sandbox/v1"
AUDIENCE = "agentcore-sandbox-worker.v1"
PROFILE = "tmpfs-v1"
TASK_PROFILE = "task-tmpfs-v1"
FORMAL_PROFILE = "checkpointed-v1"
FORMAL_MODE = "TASK_CHECKPOINT_FORMAL"
BODY_LIMIT = 65536
OUTPUT_LIMIT = 65536
SCRIPT_LIMIT = 16384
MAX_EXECUTION_MS = 120_000
POSITIVE = Annotated[int, Field(ge=1, le=2**53 - 1)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Permit(Contract):
    deployment: str
    audience: Literal[AUDIENCE]
    method: Literal["GET", "PUT", "POST"]
    path: str
    body_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    owner: UUID
    sandbox: UUID
    generation: POSITIVE
    fence: POSITIVE
    operation: UUID
    profile: Literal[PROFILE, TASK_PROFILE, FORMAL_PROFILE]
    installation: UUID | None = None
    issued_at: int
    expires_at: int


class SandboxInput(Contract):
    storage: Literal["ephemeral", "checkpointed"]


class WorkspaceCommit(Contract):
    digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class ExecutionInput(Contract):
    language: Literal["python", "shell"]
    script: str
    timeout_ms: Annotated[int, Field(ge=100, le=MAX_EXECUTION_MS)]
    deadline_epoch_ms: POSITIVE | None = None

    @field_validator("script")
    @classmethod
    def check_script(cls, value: str) -> str:
        try:
            valid = 0 < len(value.encode("utf-8")) <= SCRIPT_LIMIT and "\0" not in value
        except UnicodeEncodeError:
            valid = False
        if not valid:
            raise ValueError("invalid script")
        return value


def digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def authorize(header: str, key: bytes, ttl: int, deployment: str,
              method: str, path: str, body: bytes, profile: str = PROFILE, installation: str | None = None) -> Permit:
    encoded, separator, signature = header.partition(".")
    if len(header) > 4096 or not separator or not re.fullmatch(r"[0-9a-f]{64}", signature):
        raise ValueError("invalid permit")
    expected = hmac.digest(key, encoded.encode("ascii"), "sha256").hex()
    if not hmac.compare_digest(expected, signature):
        raise ValueError("invalid permit")
    raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
    permit = Permit.model_validate_json(raw)
    now = int(time.time())
    if not (permit.deployment == deployment and permit.profile == profile and permit.method == method and permit.path == path
            and hmac.compare_digest(permit.body_sha256, digest(body))
            and permit.issued_at <= now < permit.expires_at
            and 0 < permit.expires_at - permit.issued_at <= ttl):
        raise ValueError("invalid permit")
    if profile == FORMAL_PROFILE and (installation is None or str(permit.installation) != installation):
        raise ValueError("invalid formal installation")
    return permit
