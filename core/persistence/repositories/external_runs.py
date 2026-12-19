"""外部 Run 的接纳、身份和终态。与 Native 共用 Run 级事务锁。"""

from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256
from typing import TYPE_CHECKING, Literal

from sqlalchemy import func, or_, select

from core.agent_platform.runtime_adapter import DSH_CONFIRMED_OUTPUT_BYTES
from core.persistence.models import ExternalRunRow, PersonalRuntimeOperationRow, RunControlRow, RuntimeRunExecutionRow
from core.persistence.repositories.runtime import lock_run_scope, workflow_claim_allowed
from core.runtime.cancellation import CancellationReason
from core.runtime.run_control import DurableRunControlService

if TYPE_CHECKING:
    from core.agent_platform.runtime_adapter import ExecutionResult, RuntimeRequest
    from core.persistence.database import Database
    from core.runtime.client_event_feed import PostgresClientEventFeed


class ExternalRunConflict(RuntimeError):
    """Run ID 已被某次执行占用。"""


class DshCleanupPending(RuntimeError):
    """旧容器尚未确认清理，限制新的 DSH 接纳。"""


def legacy_dsh_absence_unverified(resource: dict) -> bool:
    """旧版一次空查询可能过早写入 REMOVED，缺少创建收口证据。"""
    return (
        resource["state"] == "REMOVED" and resource.get("observed") == "ABSENT"
        and resource["daemon_id"] is not None and resource["container_id"] is None
        and resource.get("create_started") is None
    )


class ExternalRunRepository:
    def __init__(self, database: Database, feed: PostgresClientEventFeed) -> None:
        self._database = database
        self._feed = feed

    async def get(self, run_id: str) -> ExternalRunRow | None:
        async with self._database.session() as session:
            return await session.get(ExternalRunRow, run_id)

    async def personal_observation(self, run_id: str):
        async with self._database.session() as session:
            return await session.scalar(select(PersonalRuntimeOperationRow).where(
                PersonalRuntimeOperationRow.run_id == run_id,
            ))

    async def claim(
        self, request: RuntimeRequest, result: ExecutionResult, target_digest: str, *,
        workflow_target_digest: str | None = None, repair_only: bool = False,
        runtime_kind: str = "OPENCODE", dsh_resource: dict | None = None,
    ) -> str | None:
        async with self._database.transaction() as session:
            return await self.claim_in_transaction(
                session, request, result, target_digest, workflow_target_digest=workflow_target_digest,
                repair_only=repair_only, runtime_kind=runtime_kind, dsh_resource=dsh_resource,
            )

    async def claim_in_transaction(
        self, session, request: RuntimeRequest, result: ExecutionResult, target_digest: str, *,
        workflow_target_digest: str | None = None, repair_only: bool = False,
        runtime_kind: str = "OPENCODE", dsh_resource: dict | None = None,
    ) -> str | None:
        access = request.memory_access_context
        if access is None:
            raise ValueError("External Run requires a trusted owner context")
        await lock_run_scope(session, result.run_id)
        if not await workflow_claim_allowed(
            session, result.run_id, runtime_kind, request, runtime_target_digest=workflow_target_digest,
            repair_only=repair_only,
        ):
            raise ExternalRunConflict(result.run_id)
        control = await session.get(RunControlRow, result.run_id)
        if (
            (control is not None and (control.fencing_token > 0 or control.state == "CLOSED"))
            or await session.get(RuntimeRunExecutionRow, result.run_id) is not None
            or await session.get(ExternalRunRow, result.run_id) is not None
        ):
            raise ExternalRunConflict(result.run_id)
        if runtime_kind == "DSH" and not request.runtime_instance_id.startswith("prd:") and await session.scalar(select(ExternalRunRow.run_id).where(
            ExternalRunRow.runtime_kind == "DSH",
            ExternalRunRow.dsh_resource["state"].astext == "UNCONFIRMED",
        ).limit(1)) is not None:
            raise DshCleanupPending
        session.add(ExternalRunRow(
            run_id=result.run_id, trace_id=result.trace_id,
            instance_id=request.runtime_instance_id, target_digest=target_digest, runtime_kind=runtime_kind,
            tenant_id=access.tenant_id, user_id=access.user_id, conversation_id=access.conversation_id,
            session_id=access.session_id, agent_id=result.agent_id, agent_version=result.agent_version,
            observation_state="CREATED", cancel_reason=control.cancel_reason if control else None,
            dsh_resource=dsh_resource,
        ))
        await self._feed.append_external_in_transaction(session, result.run_id, "run.started", {"status": "running"})
        return control.cancel_reason if control else None

    async def recoverable_dsh_runs(self) -> list[ExternalRunRow]:
        async with self._database.session() as session:
            rows = await session.scalars(select(ExternalRunRow).where(
                ExternalRunRow.runtime_kind == "DSH",
                ~ExternalRunRow.instance_id.startswith("prd:"),
                or_(
                    ExternalRunRow.observation_state.in_(("CREATED", "ACTIVE")),
                    ExternalRunRow.dsh_resource["state"].astext.in_(("PENDING", "UNCONFIRMED")),
                    (ExternalRunRow.dsh_resource["state"].astext == "REMOVED")
                    & (ExternalRunRow.dsh_resource["observed"].astext == "ABSENT")
                    & ExternalRunRow.dsh_resource["daemon_id"].astext.is_not(None)
                    & ExternalRunRow.dsh_resource["container_id"].astext.is_(None)
                    & ExternalRunRow.dsh_resource["create_started"].astext.is_(None),
                ),
            ))
            return list(rows)

    async def bind_dsh_resource(
        self, run_id: str, name: str, field: Literal["daemon_id", "container_id", "create_started"], value: str | bool,
    ) -> None:
        async with self._database.transaction() as session:
            await lock_run_scope(session, run_id)
            row = await session.get(ExternalRunRow, run_id)
            resource = row.dsh_resource
            if (
                row.runtime_kind != "DSH" or row.observation_state != "CREATED" or resource is None
                or resource["name"] != name or resource["state"] != "PENDING"
                or (resource.get(field) is not False if field == "create_started" else resource[field] is not None)
            ):
                raise ExternalRunConflict(run_id)
            row.dsh_resource = {**resource, field: value}
            row.updated_at = func.now()

    async def finish_dsh_resource(
        self, run_id: str, name: str, observed: str, shutdown_ack: bool | None, *, container_id: str | None,
    ) -> None:
        async with self._database.transaction() as session:
            await lock_run_scope(session, run_id)
            row = await session.get(ExternalRunRow, run_id)
            resource = row.dsh_resource
            if row.runtime_kind != "DSH" or resource is None or resource["name"] != name:
                raise ExternalRunConflict(run_id)
            if container_id is not None and resource["container_id"] not in (None, container_id):
                raise ExternalRunConflict(run_id)
            if resource["state"] == "REMOVED" and not legacy_dsh_absence_unverified(resource):
                return
            known_id = container_id or resource["container_id"]
            if (
                observed == "ABSENT" and known_id is None and resource["daemon_id"] is not None
                and resource.get("create_started") is not False
            ):
                observed = "UNCONFIRMED"
            updated = {
                **resource, "state": "REMOVED" if observed in {"ABSENT", "NOT_CREATED"} else "UNCONFIRMED",
                "container_id": known_id,
                "observed": observed,
                "shutdown_ack": shutdown_ack if shutdown_ack is not None else resource.get("shutdown_ack"),
            }
            if resource != updated:
                row.dsh_resource = updated
                row.updated_at = func.now()

    async def bind_session(self, run_id: str, session_id: str, user_message_id: str | None = None) -> None:
        async with self._database.transaction() as session:
            await lock_run_scope(session, run_id)
            row = await session.get(ExternalRunRow, run_id)
            if row.runtime_kind == "DSH" and (
                row.observation_state != "CREATED" or row.external_session_id is not None
                or not session_id or user_message_id is not None
            ):
                raise ExternalRunConflict(run_id)
            row.external_session_id = session_id
            row.user_message_id = user_message_id
            row.updated_at = func.now()

    async def bind_dsh_prompt(self, run_id: str, session_id: str, message_id: str) -> None:
        async with self._database.transaction() as session:
            await lock_run_scope(session, run_id)
            row = await session.get(ExternalRunRow, run_id)
            if (
                row.runtime_kind != "DSH" or row.observation_state != "ACTIVE"
                or row.external_session_id != session_id or row.user_message_id is not None
                or not message_id or len(message_id) > 255
            ):
                raise ExternalRunConflict(run_id)
            row.user_message_id = message_id
            row.updated_at = func.now()

    async def dispatch(self, run_id: str, *, before_dispatch=None) -> str | None:
        """在取消写入使用的同一锁下确认是否仍可派发。"""
        async with self._database.transaction() as session:
            await lock_run_scope(session, run_id)
            row = await session.get(ExternalRunRow, run_id)
            control = await session.get(RunControlRow, run_id)
            if row.observation_state != "CREATED" or (row.runtime_kind == "DSH" and not row.external_session_id):
                raise ExternalRunConflict(run_id)
            row.updated_at = func.now()
            if control is not None and control.cancel_reason is not None:
                row.cancel_reason = control.cancel_reason
                return row.cancel_reason
            if before_dispatch is not None:
                await before_dispatch(session)
            row.observation_state = "ACTIVE"
            return None

    async def remember_cancel(self, run_id: str, reason: str) -> None:
        async with self._database.transaction() as session:
            await lock_run_scope(session, run_id)
            row = await session.get(ExternalRunRow, run_id)
            if row.terminal_status is None and row.cancel_reason is None:
                row.cancel_reason = reason
                row.updated_at = func.now()

    async def request_dsh_cancel(self, run_id: str) -> bool:
        """在现有 Run 锁内确认终态和写入用户取消意图。"""
        async with self._database.transaction() as session:
            await lock_run_scope(session, run_id)
            row = await session.get(ExternalRunRow, run_id)
            if row.terminal_status is not None:
                return False
            intent = await DurableRunControlService.request_cancel_locked(
                session, run_id, CancellationReason.REQUEST_CANCELLED.value,
            )
            if row.cancel_reason is None:
                row.cancel_reason = intent.reason
                row.updated_at = func.now()
                if row.observation_state != "UNKNOWN":
                    await self._feed.append_external_in_transaction(
                        session, run_id, "run.progress", {"phase": "dsh.cancel_requested"},
                    )
            return True

    async def append_update(self, run_id: str, event_type: str, payload: dict) -> None:
        async with self._database.transaction() as session:
            await lock_run_scope(session, run_id)
            row = await session.get(ExternalRunRow, run_id)
            if row.observation_state in {"CREATED", "ACTIVE"}:
                await self._feed.append_external_in_transaction(session, run_id, event_type, payload)

    async def observe_unknown(self, run_id: str, *, reason: str | None = None) -> None:
        async with self._database.transaction() as session:
            await lock_run_scope(session, run_id)
            row = await session.get(ExternalRunRow, run_id)
            await self.observe_unknown_locked(session, row, reason=reason)

    async def observe_unknown_locked(self, session, row, *, reason=None):
        if row.observation_state in {"CREATED", "ACTIVE"}:
            row.observation_state = "UNKNOWN"
            row.error_code = f"{row.runtime_kind}_RESULT_UNKNOWN"
            row.updated_at = func.now()
            payload = {"error_code": row.error_code}
            if row.runtime_kind == "DSH" and reason is not None:
                payload["reason"] = reason
            await self.append_locked(session, row.run_id, "run.observation_lost", payload)

    async def append_locked(self, session, run_id, event_type, payload):
        await self._feed.append_external_in_transaction(session, run_id, event_type, payload)

    async def finish(self, result: ExecutionResult) -> ExternalRunRow:
        """已确认状态与客户端终态使用同一事务。迟到结果不能改写终态。"""
        async with self._database.transaction() as session:
            await lock_run_scope(session, result.run_id)
            return await self.finish_locked(session, result)

    async def finish_locked(self, session, result: ExecutionResult) -> ExternalRunRow:
        """调用方持有 Run 锁，派发事实可与权威终态一起提交。"""
        row = await session.get(ExternalRunRow, result.run_id)
        if row.terminal_status is not None:
            return row
        personal_dsh = row.runtime_kind == "DSH" and row.instance_id.startswith("prd:")
        if row.runtime_kind == "DSH" and (
            (row.observation_state == "UNKNOWN" and not personal_dsh) or row.trace_id != result.trace_id
        ):
            raise ExternalRunConflict(result.run_id)
        if row.runtime_kind == "DSH" and result.status.value == "SUCCEEDED":
            evidence, body = result.dsh_turn, result.output
            if (
                (row.observation_state != "ACTIVE" and not (personal_dsh and row.observation_state == "UNKNOWN"))
                or row.trace_id != result.trace_id or evidence is None
                or not row.external_session_id or row.external_session_id != evidence.session_id
                or not row.user_message_id or row.user_message_id != evidence.message_id
                or evidence.turn < 1 or not 0 <= evidence.input_seq < evidence.assistant_seq < evidence.terminal_seq
                or result.output_disposition not in {"ACCEPTED", "NOT_REQUIRED"}
                or not body or len(body.encode("utf-8")) > DSH_CONFIRMED_OUTPUT_BYTES
            ):
                raise ExternalRunConflict(result.run_id)
            row.dsh_confirmed_result = {
                "version": 1, **asdict(evidence), "body": body,
                "sha256": sha256(body.encode("utf-8")).hexdigest(),
                "output_disposition": result.output_disposition,
            }
            await self._feed.append_external_in_transaction(
                session, result.run_id, "output.delta", {"text": body},
            )
        row.observation_state = "TERMINAL"
        row.terminal_status = result.status.value
        row.stop_reason = result.stop_reason.value
        row.error_code = result.error_code
        row.assistant_message_id = result.external_assistant_id
        row.updated_at = func.now()
        event_type = {"SUCCEEDED": "run.completed", "FAILED": "run.failed", "CANCELLED": "run.cancelled"}[
            result.status.value
        ]
        payload = {"status": result.status.value.lower(), "stop_reason": row.stop_reason}
        if row.error_code is not None:
            payload["error_code"] = row.error_code
        await self._feed.append_external_in_transaction(session, result.run_id, event_type, payload)
        return row
