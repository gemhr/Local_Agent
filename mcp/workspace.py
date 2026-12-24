"""Space 管理员在运维预配置目录内绑定 MCP 服务和工具。"""

import asyncio
import json
import os
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from core.auth import AUTHORIZATION_FORBIDDEN, AuthError
from core.workspace.service import WorkspaceError, WorkspaceService
from mcp.config import TASKMESH_WRITE_TOOLS
from mcp.discovery import discover_server
from mcp.errors import McpProtocolError
from mcp.taskmesh_operations import model_schema


class WorkspaceMcpBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    tools: set[str] = Field(max_length=128)


class WorkspaceMcp:
    def __init__(self, database, configs, snapshot=None):
        self.database = database
        self.configs = {
            cfg.server_id: cfg
            for cfg in configs
            if cfg.workspace_managed and cfg.endpoint
        }
        self.snapshot = snapshot
        self.check_slots = asyncio.Semaphore(2)

    @staticmethod
    def _tools(principal, space_id, config):
        from mcp.remote_authorization import credential_refs

        granted = {}
        for mapping in config.tools:
            name = mapping.remote_name
            try:
                refs = credential_refs(
                    config,
                    principal.tenant_id,
                    space_id,
                    principal.user_id,
                    name,
                    write=mapping.side_effect_kind != "NONE",
                )
            except McpProtocolError:
                continue
            if all(os.environ.get(ref) for ref in refs):
                granted[name] = mapping
        return granted

    def _target(self, principal, space_id, server_id):
        config = self.configs.get(server_id)
        grants = (
            self._tools(principal, space_id, config)
            if config and config.enabled
            else {}
        )
        if not grants:
            raise AuthError(AUTHORIZATION_FORBIDDEN, 403)
        return config, grants

    @staticmethod
    def _schemas(config, grants, result):
        schemas = {}
        for tool in result.tools if result else ():
            if tool.remote_name not in grants:
                continue
            schema = json.loads(tool.input_schema_json)
            try:
                schemas[tool.remote_name] = (
                    model_schema(schema, tool.remote_name)
                    if config.taskmesh_version
                    else schema
                )
            except McpProtocolError:
                continue
        return schemas

    def asset_tool(self, principal, space, server, name):
        from core.runtime.execution_aggregate import canonical_payload_digest as digest
        config, grants = self._target(principal, space.id, server)
        mapping = grants.get(name)
        binding = (space.mcp_bindings or {}).get(server, {})
        result = self.snapshot.result_for(server) if self.snapshot else None
        descriptor = next((t for t in result.tools if t.remote_name == name), None) if result else None
        deployment = config.asset_deployment(result.server_info_name, result.server_info_version) if result else None
        if not deployment or deployment != binding.get("deployment") or not binding.get("revision"):
            raise WorkspaceError("ASSET_DEPLOYMENT_DENIED", 403, "缺少可信部署身份或绑定已变化")
        if (not descriptor or not mapping or not binding.get("enabled") or name not in binding["tools"]
                or mapping.side_effect_kind != "NONE" or name in TASKMESH_WRITE_TOOLS):
            raise WorkspaceError("ASSET_TOOL_DENIED", 403, "仅允许已绑定的受信只读工具")
        return dict(server=server, name=name, local=mapping.local_name, binding=binding["revision"],
                    endpoint=digest(config.endpoint), deployment=deployment,
                    schema=descriptor.input_schema_digest, description=digest(descriptor.description),
                    policy=digest([mapping.side_effect_kind, mapping.idempotency, list(mapping.risk_facts)]))

    async def list(self, principal, space_id):
        async with self.database.session() as session:
            access = await WorkspaceService.require_access_in_session(
                session, principal, space_id
            )
            bindings = access.space.mcp_bindings or {}
            data = []
            for config in self.configs.values():
                granted = self._tools(principal, space_id, config)
                binding = bindings.get(config.server_id, {})
                if not granted and not binding:
                    continue
                discovered = (
                    self.snapshot.result_for(config.server_id)
                    if self.snapshot
                    else None
                )
                schemas = self._schemas(config, granted, discovered)
                available = config.enabled and bool(granted)
                data.append(
                    {
                        "id": config.server_id,
                        "available": available,
                        "enabled": available and binding.get("enabled", False),
                        "bound": bool(binding),
                        "tools": [
                            {
                                "name": name,
                                "local_name": mapping.local_name,
                                "enabled": name in binding.get("tools", ()),
                                "approval_required": True,
                                "side_effect": name in TASKMESH_WRITE_TOOLS
                                and bool(config.taskmesh_version),
                                "schema": schemas.get(name),
                            }
                            for name, mapping in granted.items()
                        ],
                        "status": (
                            discovered.status.value if discovered else "UNAVAILABLE"
                        ),
                    }
                )
            for server_id in sorted(bindings.keys() - self.configs.keys()):
                data.append(
                    {
                        "id": server_id,
                        "available": False,
                        "enabled": False,
                        "bound": True,
                        "tools": [],
                        "status": "UNAVAILABLE",
                    }
                )
            return {"can_manage": access.role in {"OWNER", "ADMIN"}, "servers": data}

    async def update(self, principal, space_id, server_id, binding=None):
        async with self.database.transaction() as session:
            access = await WorkspaceService.require_write_access_in_session(
                session, principal, space_id, manage=True
            )
            bindings = dict(access.space.mcp_bindings or {})
            if binding is None:
                bindings.pop(server_id, None)
            else:
                config, granted = self._target(principal, space_id, server_id)
                if not binding.tools.issubset(granted):
                    raise AuthError(AUTHORIZATION_FORBIDDEN, 403)
                if binding.enabled and not binding.tools:
                    raise WorkspaceError(
                        "WORKSPACE_MCP_NO_TOOLS", 422, "启用服务前请至少选择一个工具。"
                    )
                desired = {"enabled": binding.enabled, "tools": sorted(binding.tools)}
                result = self.snapshot.result_for(server_id) if self.snapshot else None
                if config.deployment_id and result:
                    desired["deployment"] = config.asset_deployment(result.server_info_name, result.server_info_version)
                previous = bindings.get(server_id, {})
                if any(previous.get(key) != value for key, value in desired.items()):
                    bindings[server_id] = {**desired, "revision": uuid4().hex}
            access.space.mcp_bindings = bindings

    async def check(self, principal, space_id, server_id):
        async with self.database.session() as session:
            await WorkspaceService.require_access_in_session(
                session, principal, space_id
            )
            config, granted = self._target(principal, space_id, server_id)
        try:
            async with asyncio.timeout(8), self.check_slots:
                outcome = await discover_server(
                    config, connect_timeout_seconds=3, request_timeout_seconds=3
                )
                try:
                    current = outcome.result
                    if (
                        config.taskmesh_version
                        and outcome.client
                        and (
                            current.server_info_name != "taskmesh"
                            or current.server_info_version != config.taskmesh_version
                        )
                    ):
                        return {
                            "ok": False,
                            "code": "TASKMESH_VERSION_CHANGED",
                            "schemas": {},
                        }
                    return {
                        "ok": outcome.client is not None,
                        "code": current.safe_error_code,
                        "schemas": self._schemas(config, granted, current),
                    }
                finally:
                    if outcome.client:
                        await outcome.client.close()
        except TimeoutError:
            return {"ok": False, "code": "MCP_CONNECTION_TIMEOUT", "schemas": {}}
