"""Space 对应用目录中受信 Runtime 目标的持久绑定。"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select

from core.agent_platform.runtime_adapter import RuntimeAdapterError
from core.auth import AUTHORIZATION_FORBIDDEN, AUTHORIZATION_OBJECT_NOT_OWNED, AuthError
from core.persistence.models import ExternalRunRow, SpaceRow, WorkspaceAgentSubmissionRow, WorkspaceRuntimeBindingRow
from core.workspace.service import WorkspaceError, WorkspaceService


class WorkspaceRuntimeBindings:
    def __init__(self, database, application):
        self.database = database
        self.application = application

    def execution_eligible(self, space, instance_id):
        return instance_id is None or space.kind == "PERSONAL" or self.application.is_company_runtime(instance_id)

    async def require_eligible(self, session, space_id, instance_id):
        if instance_id is None or space_id is None:
            return
        space = await session.get(SpaceRow, space_id)
        if space is None or not self.execution_eligible(space, instance_id):
            raise WorkspaceError("WORKSPACE_RUNTIME_LEGACY_TARGET", 409, "历史 Runtime 已禁止新执行，请选择合规目标")

    async def require_fixed_dispatch(self, session, *, principal, space_id, instance_id):
        try:
            await WorkspaceService.require_access_in_session(session, principal, space_id)
            await self.require_eligible(session, space_id, instance_id)
        except (AuthError, WorkspaceError) as exc:
            raise RuntimeAdapterError(exc.code, "工作台运行目标不可用") from None

    @staticmethod
    def target_view(target_id, adapter):
        return {
            "id": target_id, "kind": adapter.kind, "deployment": adapter.deployment,
            "revision": adapter.workspace_revision,
            "purposes": ["AGENT_TEXT"], "agent_ids": ["core_router"],
            "capabilities": sorted(getattr(adapter, "capabilities", ("text_execution",))),
            "shared": getattr(adapter, "workspace_shared", False),
            "approved": True,
        }

    async def _binding_view(self, session, row, adapter, principal, access):
        available = adapter is not None and adapter.workspace_revision == row.target_revision
        eligible = self.execution_eligible(access.space, row.target_id)
        checked = (row.environment or {}).get("passed") is True
        submissions = WorkspaceAgentSubmissionRow
        last = await session.scalar(select(ExternalRunRow).join(
            submissions, submissions.run_id == ExternalRunRow.run_id,
        ).where(
            submissions.space_id == row.space_id, submissions.tenant_id == row.tenant_id,
            submissions.configuration["runtime_instance_id"].astext == str(row.id),
        ).order_by(ExternalRunRow.created_at.desc()).limit(1))
        return {
            **(self.target_view(row.target_id, adapter) if adapter is not None else {}),
            "id": str(row.id), "target_id": row.target_id, "name": row.name,
            "space_id": row.space_id, "revision": row.target_revision, "approved": available,
            "enabled": row.enabled, "can_execute": eligible and available and checked and row.enabled,
            "legacy_target": not eligible,
            "can_manage": access.role in {"OWNER", "ADMIN"} or row.owner_user_id == principal.user_id,
            "environment": row.environment, "last_execution": (
                last.terminal_status or last.observation_state if last is not None else None
            ),
        }

    async def list(self, principal, space_id):
        async with self.database.session() as session:
            access = await WorkspaceService.require_access_in_session(session, principal, space_id)
            targets = self.application.workspace_targets(principal, space_id)
            rows = await session.scalars(select(WorkspaceRuntimeBindingRow).where(
                WorkspaceRuntimeBindingRow.space_id == space_id,
                WorkspaceRuntimeBindingRow.tenant_id == principal.tenant_id,
                WorkspaceRuntimeBindingRow.removed_at.is_(None),
            ).order_by(WorkspaceRuntimeBindingRow.created_at))
            return {
                "targets": [self.target_view(key, adapter) for key, adapter in targets.items()
                            if self.execution_eligible(access.space, key)],
                "bindings": [await self._binding_view(session, row, targets.get(row.target_id), principal, access)
                             for row in rows],
            }

    @staticmethod
    async def _row(session, principal, space_id, binding_id):
        row = await session.get(WorkspaceRuntimeBindingRow, binding_id)
        if row is None or row.space_id != space_id or row.tenant_id != principal.tenant_id or row.removed_at is not None:
            raise AuthError(AUTHORIZATION_OBJECT_NOT_OWNED, 404)
        return row

    def _target(self, principal, space_id, target_id):
        adapter = self.application.workspace_targets(principal, space_id).get(target_id)
        if adapter is None:
            raise AuthError(AUTHORIZATION_FORBIDDEN, 403)
        return adapter

    async def _manage(self, session, principal, space_id, binding_id):
        access = await WorkspaceService.require_write_access_in_session(session, principal, space_id)
        row = await self._row(session, principal, space_id, binding_id)
        if access.role not in {"OWNER", "ADMIN"} and row.owner_user_id != principal.user_id:
            raise AuthError(AUTHORIZATION_FORBIDDEN, 403)
        return row, access

    async def check(self, principal, space_id, binding_id):
        async with self.database.transaction() as session:
            row, _ = await self._manage(session, principal, space_id, binding_id)
            await self.require_eligible(session, space_id, row.target_id)
            adapter = self._target(principal, space_id, row.target_id)
            revision = row.target_revision
            if adapter.workspace_revision != revision:
                raise WorkspaceError("WORKSPACE_RUNTIME_DRIFT", 409, "运行目标已变更，请重新绑定")
        try:
            facts = {"passed": True, **await adapter.workspace_environment(handshake=True)}
        except RuntimeAdapterError as exc:
            facts = {"passed": False, "code": exc.error_code}
        async with self.database.transaction() as session:
            row, access = await self._manage(session, principal, space_id, binding_id)
            current = self._target(principal, space_id, row.target_id)
            if current.workspace_revision != row.target_revision or row.target_revision != revision:
                raise WorkspaceError("WORKSPACE_RUNTIME_DRIFT", 409, "运行目标已变更，请重新绑定")
            row.environment = {**facts, "checked_at": datetime.now(UTC).isoformat(), "revision": revision}
            return await self._binding_view(session, row, current, principal, access)

    async def mutate(self, principal, space_id, *, binding_id=None, payload=None, operation):
        async with self.database.transaction() as session:
            if operation == "create":
                access = await WorkspaceService.require_write_access_in_session(session, principal, space_id)
                await self.require_eligible(session, space_id, payload.target_id)
                adapter = self._target(principal, space_id, payload.target_id)
                row = WorkspaceRuntimeBindingRow(
                    id=uuid4(), space_id=space_id, tenant_id=principal.tenant_id, owner_user_id=principal.user_id,
                    target_id=payload.target_id, target_revision=adapter.workspace_revision, name=payload.name, enabled=False,
                )
                session.add(row)
                await session.flush()
            else:
                row, access = await self._manage(session, principal, space_id, binding_id)
                if operation == "remove":
                    row.enabled = False
                    row.removed_at = datetime.now(UTC)
                    return
                await self.require_eligible(session, space_id, row.target_id)
                adapter = self.application.workspace_targets(principal, space_id).get(row.target_id)
                if payload.enabled and (
                    adapter is None or adapter.workspace_revision != row.target_revision
                    or not (row.environment or {}).get("passed")
                ):
                    raise WorkspaceError("WORKSPACE_RUNTIME_UNAVAILABLE", 409, "实例需要通过当前目标环境检查")
                row.name, row.enabled = payload.name, payload.enabled
            return await self._binding_view(session, row, adapter, principal, access)

    async def resolve(self, session, principal, space_id, binding_id):
        row = await self._row(session, principal, space_id, binding_id)
        await self.require_eligible(session, space_id, row.target_id)
        adapter = self._target(principal, space_id, row.target_id)
        if adapter.workspace_revision != row.target_revision:
            raise WorkspaceError("WORKSPACE_RUNTIME_DRIFT", 409, "运行目标已变更，请重新绑定")
        if not row.enabled or not (row.environment or {}).get("passed"):
            raise WorkspaceError("WORKSPACE_RUNTIME_UNAVAILABLE", 409, "运行实例未启用或环境检查未通过")
        return row, adapter

    async def freeze_dsh_workflow(self, session, principal, space_id, binding_id):
        from core.agent_platform.dsh_workflow_artifact import frozen_root

        try:
            binding_id = UUID(binding_id)
            frozen_root()
        except ValueError:
            raise WorkspaceError("WORKFLOW_DSH_BINDING_UNAVAILABLE", 422, "请选择可用的 DSH 绑定") from None
        row, adapter = await self.resolve(session, principal, space_id, binding_id)
        if adapter.kind != "DSH" or not {"file_read", "file_write"} <= adapter.capabilities:
            raise WorkspaceError("WORKFLOW_DSH_BINDING_UNAVAILABLE", 422, "目标缺少受控文件能力")
        return {
            "runtime_kind": "DSH", "runtime_instance_id": str(row.id), "runtime_target_id": row.target_id,
            "runtime_revision": row.target_revision, "runtime_execution_digest": adapter.target_digest,
            "runtime_environment": {key: row.environment[key] for key in ("version", "volume_generation")},
        }

    async def require_dispatch(self, session, principal, space_id, snapshot):
        try:
            await WorkspaceService.require_write_access_in_session(session, principal, space_id)
            row, adapter = await self.resolve(session, principal, space_id, UUID(snapshot["runtime_instance_id"]))
            if (row.target_id, row.target_revision, adapter.kind) != (
                snapshot["runtime_target_id"], snapshot["runtime_revision"], snapshot["runtime_kind"],
            ):
                raise WorkspaceError("WORKSPACE_RUNTIME_DRIFT", 409, "目标与冻结配置不一致")
            environment = await adapter.workspace_environment(handshake=False)
            if any(environment.get(key) != snapshot["runtime_environment"].get(key)
                   for key in ("version", "volume_generation")):
                raise WorkspaceError("WORKSPACE_RUNTIME_DRIFT", 409, "运行环境与冻结配置不一致")
        except AuthError:
            raise RuntimeAdapterError(AUTHORIZATION_FORBIDDEN, "已失去工作台运行权限") from None
        except WorkspaceError as exc:
            raise RuntimeAdapterError(exc.code, "工作台运行目标不可用") from None
