"""个人 Connector v1 有限消息合同。"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

Generation = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
SessionId = Annotated[str, StringConstraints(pattern=r"^(ses_[A-Za-z0-9]{1,120}|session-[0-9a-f-]{36})$")]
MessageId = Annotated[str, StringConstraints(pattern=r"^(msg_[A-Za-z0-9]{1,120}|[0-9a-f-]{36})$")]


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class OpenCodeProfile(Message):
    harness: Literal["OPENCODE"]
    version: Literal["1.18.26"]
    provider: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
    model: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_./:-]{1,128}$")]


class DshProfile(Message):
    harness: Literal["DSH"]
    version: Literal["0.2.2rc2"]
    image: Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
    workspace_generation: Digest


class Poll(Message):
    generation: Generation


class Delivery(Message):
    id: UUID
    operation_id: UUID
    run_id: UUID
    generation: Generation
    revision: Generation
    digest: Digest
    kind: Literal["START", "QUERY", "CANCEL"]
    deadline: AwareDatetime
    request: dict | None


class Receipt(Message):
    generation: Generation
    delivery_id: UUID
    digest: Digest


class Identity(Receipt):
    session_id: SessionId
    user_message_id: MessageId | None = None


class DshEvidence(Message):
    session_id: SessionId
    message_id: MessageId
    turn: Annotated[int, Field(strict=True, ge=1, le=511)]
    input_seq: Annotated[int, Field(strict=True, ge=0, le=511)]
    assistant_seq: Annotated[int, Field(strict=True, ge=-1, le=511)] | None
    terminal_seq: Annotated[int, Field(strict=True, ge=1, le=511)]
    model_steps: Annotated[int, Field(strict=True, ge=1, le=511)]
    retry_events: Annotated[int, Field(strict=True, ge=0, le=511)]


class Result(Identity):
    user_message_id: MessageId
    assistant_message_id: MessageId | None
    status: Literal["SUCCEEDED", "FAILED", "ABORTED"]
    text: Annotated[str, Field(max_length=16_384)] | None = None
    result_digest: Digest
    dsh_turn: DshEvidence | None = None


class CancelObserved(Receipt):
    status: Literal["ACCEPTED", "UNKNOWN", "UNSUPPORTED"]


class Permit(Message):
    expires_at: datetime
    deadline: datetime
