"""远程执行授权从持久 Run 和当前空间成员关系派生。"""

import json
import os
import re

from sqlalchemy import and_, or_, select

from core.persistence.models import (
    SpaceMemberRow,
    SpaceRow,
    UserRow,
    WorkspaceAgentSubmissionRow,
    WorkspaceChatSessionRow,
    WorkspaceChatTurnRow,
)
from mcp.errors import McpProtocolError

_REF = re.compile(r"LOCAL_AGENT_MCP_SECRET_[A-Z0-9_]{1,64}")


async def execution_credentials(run_context, config, remote_name) -> tuple[str, str]:
    repository = run_context.durable_execution_repository
    if repository is None:
        raise McpProtocolError("remote_run_scope_unknown")
    _, refs = await execution_grant(
        repository.database, run_context.data.identifiers.run_id, config, remote_name
    )
    return refs


async def execution_grant(database, run_id, config, remote_name, *, write=False):
    if not config.enabled or config.tool_mapping_for(remote_name) is None:
        raise McpProtocolError("remote_tool_forbidden")
    submission = WorkspaceAgentSubmissionRow
    chat_session = WorkspaceChatSessionRow
    chat_turn = WorkspaceChatTurnRow
    from core.persistence.models import WorkflowTaskEventRow as Event, WorkflowRunRow as Graph
    source = (
        select(submission.owner_user_id, submission.space_id, submission.tenant_id)
        .where(submission.run_id == run_id)
        .union(
            select(Graph.owner_user_id, Graph.space_id, Graph.tenant_id)
            .join(Event, Event.task_id == Graph.workflow_run_id)
            .where(Event.platform_run_id == run_id, Event.kind == "RESERVED", Graph.mode == "graph",
                   Graph.status == "RUNNING", ~Graph.cancel_requested, not write,
                   Graph.checkpoint["pending"]["run_id"].astext == run_id,
                   Event.facts["asset"]["allowed"].contains([config.tool_mapping_for(remote_name).local_name]),
                   Event.facts["asset"]["tools"][config.tool_mapping_for(remote_name).local_name]["server"].astext == config.server_id),
            select(chat_session.owner_user_id, chat_session.space_id, chat_session.tenant_id)
            .join(chat_turn, chat_turn.session_id == chat_session.id)
            .where(chat_turn.run_id == run_id, chat_turn.rejected.is_(False))
        )
        .subquery()
    )
    owner = source.c
    async with database.session() as session:
        result = await session.execute(
            select(
                owner.owner_user_id,
                owner.space_id,
                owner.tenant_id,
                SpaceRow.mcp_bindings,
            )
            .join(
                UserRow,
                and_(
                    UserRow.id == owner.owner_user_id,
                    UserRow.tenant_id == owner.tenant_id,
                ),
            )
            .join(
                SpaceRow,
                and_(
                    SpaceRow.id == owner.space_id,
                    SpaceRow.tenant_id == owner.tenant_id,
                ),
            )
            .outerjoin(
                SpaceMemberRow,
                and_(
                    SpaceMemberRow.space_id == owner.space_id,
                    SpaceMemberRow.user_id == owner.owner_user_id,
                    SpaceMemberRow.tenant_id == owner.tenant_id,
                ),
            )
            .where(
                UserRow.disabled_at.is_(None),
                UserRow.principal_kind == "HUMAN",
                or_(
                    SpaceRow.owner_user_id == owner.owner_user_id,
                    SpaceMemberRow.user_id.is_not(None),
                ),
            )
        )
        scope = result.one_or_none()
    if scope is None:
        raise McpProtocolError("remote_run_scope_unknown")
    identity = {
        "user_id": str(scope.owner_user_id),
        "tenant_id": str(scope.tenant_id),
        "space_id": str(scope.space_id),
    }
    if config.workspace_managed:
        binding = (scope.mcp_bindings or {}).get(config.server_id)
        if not binding or not binding["enabled"] or remote_name not in binding["tools"]:
            raise McpProtocolError("remote_workspace_binding_required")
        identity["binding_revision"] = binding["revision"]
    return identity, credential_refs(
        config,
        scope.tenant_id,
        scope.space_id,
        scope.owner_user_id,
        remote_name,
        write=write,
    )


def credential_refs(config, tenant_id, space_id, user_id, remote_name, *, write=False):
    grant_env = (
        "LOCAL_AGENT_MCP_WRITE_GRANTS" if write else "LOCAL_AGENT_MCP_READ_GRANTS"
    )
    raw = os.environ.get(grant_env, "{}")
    if len(raw) > 65536:
        raise McpProtocolError("remote_grants_invalid")
    try:
        grants = json.loads(raw)
    except (ValueError, RecursionError):
        raise McpProtocolError("remote_grants_invalid") from None
    lookup = "/".join(
        map(str, (config.server_id, tenant_id, space_id, user_id, remote_name))
    )
    refs = grants.get(lookup) if isinstance(grants, dict) else None
    if (
        not isinstance(refs, list)
        or len(refs) != 2
        or refs[0] == refs[1]
        or any(not isinstance(x, str) or not _REF.fullmatch(x) for x in refs)
        or config.discovery_credential_env is not None
        and refs[1] == config.discovery_credential_env[1]
    ):
        raise McpProtocolError("remote_tool_forbidden")
    if config.discovery_credential_env and os.environ.get(refs[1]) == os.environ.get(
        config.discovery_credential_env[1]
    ):
        raise McpProtocolError("remote_tool_forbidden")
    return refs[0], refs[1]
