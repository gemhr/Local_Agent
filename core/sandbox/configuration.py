"""受信本机配置。正式工具仍不在 Sandbox Manager 装配中注册。"""

from pathlib import Path
import re
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .client import WorkerClient
from .manager import Limits, SandboxManager
from .store import MAX_SLOTS, SnapshotStore


class Configuration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["validation", "checkpointed"]
    deployment: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
    origin: str
    installation: UUID
    daemon: Annotated[str, Field(pattern=r"^[A-Za-z0-9:_-]{1,128}$")]
    image: Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")] | None = None
    ca: Path
    cert: Path
    key: Path
    permit_key: Path
    store_file: Path
    store_id: UUID
    store_slots: Annotated[int, Field(ge=1, le=MAX_SLOTS)] = 64
    limits: Limits = Limits()
    tool_approval_required: bool = True

    @model_validator(mode="after")
    def check_mode(self):
        if (self.mode == "checkpointed") != (self.image is not None):
            raise ValueError("checkpointed Manager requires a pinned task image")
        return self

    def compose(self, database):
        store = SnapshotStore(self.store_file, self.store_slots,
                              expected_id=self.store_id if self.mode == "checkpointed" else None)
        if self.store_id != store.id:
            raise ValueError("sandbox snapshot arena mismatch")
        secret = self.permit_key.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[a-fA-F0-9]{64}", secret):
            raise ValueError("invalid sandbox permit key")
        tls = WorkerClient.tls(self.ca, self.cert, self.key)
        worker = WorkerClient(self.origin, self.deployment, self.installation, self.daemon, bytes.fromhex(secret),
                              tls=tls, image=self.image)
        return SandboxManager(database, worker, store, self.limits, formal=self.mode == "checkpointed",
                              tool_approval_required=self.tool_approval_required)
