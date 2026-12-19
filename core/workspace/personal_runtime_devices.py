"""个人 Runtime 的所有者授权、配对和设备连接代际。"""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_urlsafe
from uuid import uuid4

from anyio import CapacityLimiter
from sqlalchemy import func, select

from core.auth import AUTHORIZATION_OBJECT_NOT_OWNED, AuthError
from core.persistence.models import PersonalRuntimeDeviceRow, SpaceRow, UserRow
from core.workspace.service import WorkspaceError, WorkspaceService

PAIR_TTL = timedelta(minutes=5)
CREDENTIAL_TTL = timedelta(days=7)
OFFLINE_AFTER = timedelta(seconds=45)
MAX_DEVICES_PER_SPACE = 16


def _bearer_digest(authorization: str | None, prefix: str) -> str:
    token = (authorization or "").removeprefix("Bearer ")
    if (
        authorization != f"Bearer {token}" or not token.startswith(prefix)
        or len(token) != len(prefix) + 43 or not token.isascii()
    ):
        raise AuthError("PERSONAL_RUNTIME_INVALID_CREDENTIAL")
    return sha256(token.encode("ascii")).hexdigest()


def _new_token(prefix: str) -> tuple[str, str]:
    token = prefix + token_urlsafe(32)
    return token, sha256(token.encode("ascii")).hexdigest()


def device_view(row: PersonalRuntimeDeviceRow) -> dict:
    now = datetime.now(UTC)
    status = "OFFLINE"
    if row.revoked_at:
        status = "REVOKED"
    elif row.pair_digest and row.pair_expires_at > now:
        status = "PAIRING"
    elif (
        row.enabled and row.credential_expires_at and row.credential_expires_at > now
        and row.last_seen_at and now - row.last_seen_at < OFFLINE_AFTER
    ):
        status = "ONLINE"
    return {
        "id": row.id, "name": row.name, "harness": row.harness, "revision": row.revision,
        "enabled": row.enabled, "status": status, "last_seen_at": row.last_seen_at,
        "paired": bool(row.credential_expires_at and row.credential_expires_at > now),
        "capabilities": ["text_execution"] if row.execution_profile and status == "ONLINE" else [],
    }


class PersonalRuntimeDevices:
    def __init__(self, database, *, dsh_allowed_image=None):
        self.database = database
        self.dsh_allowed_image = dsh_allowed_image
        self.connections = CapacityLimiter(64)
        self.poll_connections = CapacityLimiter(32)

    @staticmethod
    async def _require_owner(session, principal, space_id, *, write=False):
        if write:
            access = await WorkspaceService.require_write_access_in_session(session, principal, space_id)
        else:
            access = await WorkspaceService.require_access_in_session(session, principal, space_id)
        if access.space.kind != "PERSONAL" or access.space.owner_user_id != principal.user_id:
            raise AuthError(AUTHORIZATION_OBJECT_NOT_OWNED, 404)

    async def list(self, principal, space_id):
        async with self.database.session() as session:
            await self._require_owner(session, principal, space_id)
            rows = await session.scalars(select(PersonalRuntimeDeviceRow).where(
                PersonalRuntimeDeviceRow.space_id == space_id,
                PersonalRuntimeDeviceRow.tenant_id == principal.tenant_id,
                PersonalRuntimeDeviceRow.owner_user_id == principal.user_id,
            ).order_by(PersonalRuntimeDeviceRow.created_at))
            return [device_view(row) for row in rows]

    @classmethod
    async def freeze_binding(cls, session, principal, space_id, binding):
        row = await cls.require_binding(session, principal, space_id, binding)
        return {"device_id": row.id, "harness": row.harness, "revision": row.revision}

    @classmethod
    async def require_binding(cls, session, principal, space_id, binding):
        await cls._require_owner(session, principal, space_id)
        row = await session.get(PersonalRuntimeDeviceRow, binding.device_id, with_for_update=True)
        if (
            row is None or row.space_id != space_id or row.tenant_id != principal.tenant_id
            or row.owner_user_id != principal.user_id
        ):
            raise AuthError(AUTHORIZATION_OBJECT_NOT_OWNED, 404)
        if row.harness != binding.harness or row.revision != binding.revision:
            raise WorkspaceError("PERSONAL_RUNTIME_BINDING_DRIFT", 409, "设备或绑定修订与当前配置不符")
        if (
            not row.enabled or row.revoked_at or not row.credential_expires_at
            or row.credential_expires_at <= datetime.now(UTC)
        ):
            raise WorkspaceError("PERSONAL_RUNTIME_DEVICE_UNAVAILABLE", 409, "设备需要配对并启用")
        return row

    @staticmethod
    def _reissue(row):
        token, row.pair_digest = _new_token("prpair_")
        row.pair_expires_at = datetime.now(UTC) + PAIR_TTL
        row.credential_digest = row.credential_expires_at = row.last_seen_at = None
        row.generation += 1
        return {"device": device_view(row), "pairing_code": token, "expires_at": row.pair_expires_at}

    async def create(self, principal, space_id, name, harness):
        async with self.database.transaction() as session:
            await self._require_owner(session, principal, space_id, write=True)
            count = await session.scalar(select(func.count()).select_from(PersonalRuntimeDeviceRow).where(
                PersonalRuntimeDeviceRow.space_id == space_id,
                PersonalRuntimeDeviceRow.revoked_at.is_(None),
            ))
            if count >= MAX_DEVICES_PER_SPACE:
                raise WorkspaceError("PERSONAL_RUNTIME_DEVICE_LIMIT", 409, "个人设备数已达上限")
            row = PersonalRuntimeDeviceRow(
                id="prd:" + uuid4().hex, tenant_id=principal.tenant_id,
                owner_user_id=principal.user_id, space_id=space_id, name=name, harness=harness,
                enabled=False, generation=0, revision=1,
            )
            response = self._reissue(row)
            session.add(row)
            return response

    async def manage(self, principal, space_id, device_id, operation):
        async with self.database.transaction() as session:
            await self._require_owner(session, principal, space_id, write=True)
            row = await session.get(PersonalRuntimeDeviceRow, device_id, with_for_update=True)
            if (
                row is None or row.space_id != space_id or row.tenant_id != principal.tenant_id
                or row.owner_user_id != principal.user_id
            ):
                raise AuthError(AUTHORIZATION_OBJECT_NOT_OWNED, 404)
            if row.revoked_at:
                if operation == "revoke":
                    return device_view(row)
                raise WorkspaceError("PERSONAL_RUNTIME_REVOKED", 409, "个人设备已撤销")
            if operation == "rotate":
                return self._reissue(row)
            if operation == "enable" and (
                row.credential_expires_at is None or row.credential_expires_at <= datetime.now(UTC)
            ):
                raise WorkspaceError("PERSONAL_RUNTIME_DEVICE_UNAVAILABLE", 409, "请先完成设备配对")
            if operation == "revoke":
                row.revoked_at = datetime.now(UTC)
                row.enabled = False
                row.revision += 1
                row.generation += 1
                row.pair_digest = row.pair_expires_at = None
                row.credential_digest = row.credential_expires_at = row.last_seen_at = None
            elif row.enabled != (operation == "enable"):
                row.enabled = operation == "enable"
                row.revision += 1
                row.generation += 1
                row.last_seen_at = None
            return device_view(row)

    @staticmethod
    async def _require_active_owner(session, row):
        owner = await session.get(UserRow, row.owner_user_id)
        if owner is None or owner.disabled_at or owner.principal_kind != "HUMAN" or owner.tenant_id != row.tenant_id:
            raise AuthError("PERSONAL_RUNTIME_INVALID_CREDENTIAL")
        space = await session.get(SpaceRow, row.space_id)
        if space is None or space.kind != "PERSONAL" or space.owner_user_id != owner.id or space.tenant_id != owner.tenant_id:
            raise AuthError("PERSONAL_RUNTIME_INVALID_CREDENTIAL")

    async def pair(self, authorization, harness, *, check_limits=None):
        digest = _bearer_digest(authorization, "prpair_")
        async with self.database.transaction() as session:
            row = await session.scalar(select(PersonalRuntimeDeviceRow).where(
                PersonalRuntimeDeviceRow.pair_digest == digest,
            ).with_for_update())
            now = datetime.now(UTC)
            if row is None or row.revoked_at or row.pair_expires_at <= now or row.harness != harness:
                raise AuthError("PERSONAL_RUNTIME_INVALID_CREDENTIAL")
            await self._require_active_owner(session, row)
            if check_limits is not None:
                await check_limits(row)
            token, row.credential_digest = _new_token("prdev_")
            row.credential_expires_at = now + CREDENTIAL_TTL
            row.pair_digest = row.pair_expires_at = None
            return {
                "device_id": row.id, "credential": token, "expires_at": row.credential_expires_at,
            }

    async def authenticate(self, session, authorization, *, generation=None):
        digest = _bearer_digest(authorization, "prdev_")
        row = await session.scalar(select(PersonalRuntimeDeviceRow).where(
            PersonalRuntimeDeviceRow.credential_digest == digest,
        ).with_for_update())
        now = datetime.now(UTC)
        if row is None or row.revoked_at or not row.enabled or row.credential_expires_at <= now:
            raise AuthError("PERSONAL_RUNTIME_INVALID_CREDENTIAL")
        await self._require_active_owner(session, row)
        if generation is not None and row.generation != generation:
            raise WorkspaceError("PERSONAL_RUNTIME_STALE_GENERATION", 409, "连接代际已失效")
        return row

    async def connect(self, authorization, *, generation=None, check_limits=None, profile=None):
        async with self.database.transaction() as session:
            row = await self.authenticate(session, authorization, generation=generation)
            if check_limits is not None:
                await check_limits(row)
            if generation is None:
                if profile is not None and profile.harness != row.harness:
                    raise AuthError("PERSONAL_RUNTIME_INVALID_PROFILE", 403)
                if row.harness == "DSH" and profile is not None and profile.image != self.dsh_allowed_image:
                    raise AuthError("PERSONAL_RUNTIME_INVALID_PROFILE", 403)
                row.generation += 1
                row.execution_profile = profile.model_dump() if profile is not None else None
            row.last_seen_at = datetime.now(UTC)
            return {"device_id": row.id, "generation": row.generation, "revision": row.revision}
