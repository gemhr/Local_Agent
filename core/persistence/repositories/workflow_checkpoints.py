"""新版 Workflow 的串行访问与预算事务。外部调用不持有父行锁。"""
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import func, select

from core.persistence.models import WorkflowRunRow, WorkflowTaskEventRow


TOKEN_KEYS = ("input_tokens", "output_tokens", "total_tokens")


def token_envelope(text, asset=False):
    if asset:
        return dict(input_tokens=49152, output_tokens=8192, total_tokens=57344)
    # 包含工具结果的完整源文已在派发输入内，另留消息模板和协议空间。最终请求仍须再次核对。
    import json
    bound = len(json.dumps(text, ensure_ascii=False).encode("utf-8")) + 2048
    return dict(input_tokens=bound, output_tokens=2048, total_tokens=bound+2048)


async def claim_task(session, task_id, owner):
    row = await session.scalar(select(WorkflowRunRow).where(
        WorkflowRunRow.workflow_run_id == task_id, WorkflowRunRow.mode != "legacy",
        WorkflowRunRow.status.in_(("PENDING", "RUNNING")), ~WorkflowRunRow.cancel_requested,
    ).with_for_update(skip_locked=True))
    if row is None:
        return None
    now = await session.scalar(select(func.clock_timestamp()))
    if now >= row.deadline or (row.lease_until and row.lease_until > now):
        return None
    row.lease_owner = owner
    row.lease_until = min(now + timedelta(seconds=30), row.deadline)
    row.fence += 1
    await session.flush()
    return row.fence, row.revision


async def lock_checkpoint(session, task_id, owner, fence, revision):
    row = await session.get(WorkflowRunRow, task_id, with_for_update=True, populate_existing=True)
    now = await session.scalar(select(func.clock_timestamp()))
    if (row is None or row.mode == "legacy" or row.cancel_requested or row.status not in ("PENDING", "RUNNING")
            or (row.lease_owner, row.fence, row.revision) != (owner, fence, revision)
            or row.lease_until is None or now >= min(row.lease_until, row.deadline)):
        raise ValueError("TASK_STALE_CHECKPOINT")
    return row


def append_event(session, row, kind, transition, facts, run_id=None):
    row.revision += 1
    row.updated_at = func.clock_timestamp()
    session.add(WorkflowTaskEventRow(task_id=row.workflow_run_id, sequence=row.revision,
        transition=transition, kind=kind, facts=facts, platform_run_id=run_id))


def reserve_visit(session, row, step, inputs_digest, envelope, *, asset=None):
    state = row.checkpoint
    if state.get("pending"):
        raise ValueError("TASK_RECONCILIATION_REQUIRED")
    expected = {"models", "tools"} | set(TOKEN_KEYS)
    if set(envelope) != expected or any(type(n) is not int or n < 0 for n in envelope.values()):
        raise ValueError("TASK_INVALID_ENVELOPE")
    remaining = dict(state["remaining"])
    for key, amount in dict(envelope, visits=1, runs=1).items():
        if amount > remaining[key]:
            raise ValueError("TASK_BUDGET_EXHAUSTED")
        remaining[key] -= amount
    intent = str(uuid4())
    run_id = str(uuid4())
    visit = state["visit"] + 1
    pending = dict(intent=intent, run_id=run_id, version=state["version"], visit=visit,
                   step=step, inputs_digest=inputs_digest, attempt=1, reserved=envelope)
    if asset:
        pending["asset"] = asset
    row.checkpoint = dict(state, visit=visit, remaining=remaining, pending=pending)
    row.status = "RUNNING"
    append_event(session, row, "RESERVED", intent, pending, run_id)
    return pending


def settle_visit(session, row, intent, usage, evidence_refs, *, source="CONSERVATIVE", outcome="SUCCEEDED"):
    """调用方已核实原 Run 终态与用量。未知操作保留预约，不进入此路径。"""
    state = row.checkpoint
    pending = state.get("pending")
    if not pending or pending["intent"] != intent:
        raise ValueError("TASK_INTENT_MISMATCH")
    remaining = dict(state["remaining"])
    reserved = pending["reserved"]
    if set(usage) != set(reserved):
        raise ValueError("TASK_USAGE_INCOMPLETE")
    for key, amount in usage.items():
        if type(amount) is not int or not 0 <= amount <= reserved[key]:
            raise ValueError("TASK_USAGE_INVALID")
        remaining[key] += reserved[key] - amount
    if source == "UNSENT":
        remaining["runs"] += 1
    row.checkpoint = dict(state, remaining=remaining, pending=None, dispatch_input=None)
    append_event(session, row, "SETTLED", "settle:" + intent,
                 dict(intent=intent, visit=pending["visit"], usage=usage, token_source=source, outcome=outcome, evidence_refs=evidence_refs))


async def current_catalog(session, row, mcp=None):
    from uuid import UUID
    from core.persistence.models import WorkspaceAgentRow, UserRow, SpaceRow
    from core.persistence.repositories.spaces import SpaceRepository

    user = await session.get(UserRow, row.owner_user_id)
    visible = (await session.execute(SpaceRepository.visible_to(row.tenant_id, row.owner_user_id)
                                     .where(SpaceRow.id == row.space_id))).one_or_none()
    if (not user or user.disabled_at or user.principal_kind != "HUMAN" or user.tenant_id != row.tenant_id
            or visible is None or (row.checkpoint.get("requires_manager") and visible.space_role not in {"OWNER", "ADMIN"})):
        return False
    for alias, target in row.checkpoint["catalog"].items():
        if target.get("version_id"):
            from core.workspace.assets import resolve, WorkspaceError, step_pin
            from core.auth import AuthError
            from types import SimpleNamespace
            try:
                version = await resolve(session, await session.get(SpaceRow, row.space_id),
                                        UUID(target["version_id"]), "AGENT")
                space = await session.get(SpaceRow, row.space_id)
                actor = SimpleNamespace(tenant_id=user.tenant_id, user_id=user.id)
                for ref in version.snapshot["skills"].values():
                    skill = await resolve(session, space, UUID(ref["id"]), "SKILL")
                    if skill.digest != ref["digest"]:
                        return False
                for ref in version.snapshot["tools"].values():
                    binding = (space.mcp_bindings or {}).get(ref["server"], {})
                    if (not binding.get("enabled") or binding.get("revision") != ref["binding"]
                            or binding.get("deployment") != ref["deployment"] or not ref["deployment"]
                            or ref["name"] not in binding.get("tools", [])
                            or mcp and mcp.asset_tool(actor, space, ref["server"], ref["name"]) != ref):
                        return False
                for node in (row.checkpoint.get("graph") or {}).get("nodes", []) if row.checkpoint["version"] else ():
                    if node.get("agent") == alias:
                        pin = row.checkpoint.get("step_assets", {}).get(node["key"])
                        if pin and pin != step_pin(version, node.get("tools")):
                            return False
                        if not pin and (version.snapshot["skills"] or version.snapshot["tools"]):
                            return False
            except (WorkspaceError, AuthError):
                return False
            data = version.snapshot
            if (str(version.asset_id) != target["config_id"] or version.number != target["revision"]
                    or data["target"] != str(row.space_id) or data["runtime"] != "NATIVE"
                    or row.mode != "graph" or data["base_agent_id"] != "core_router"
                    or target.get("instructions", data["instructions"]) != data["instructions"]
                    or data["base_agent_version"] != row.checkpoint["agent_version"]):
                return False
            continue
        agent = await session.get(WorkspaceAgentRow, UUID(target["config_id"]), with_for_update=True)
        if (not agent or agent.personal_runtime is not None or agent.space_id != row.space_id
                or agent.tenant_id != row.tenant_id or agent.revision != target["revision"]
                or agent.base_agent_id != "core_router" or agent.base_agent_version != row.checkpoint["agent_version"]):
            return False
    return True


async def accept_native(session, task_id, run_id, request):
    from core.runtime.execution_aggregate import canonical_payload_digest
    from core.persistence.repositories.spaces import SpaceRepository

    # Run advisory lock 已由调用方持有。按 Mission → Checkpoint 串行化接纳和控制命令。
    delegated = ":mission:" in (request.workflow_dispatch_token or "")
    if delegated:
        from core.persistence.models import WorkspaceMissionRow, WorkspaceMissionCycleRow
        parent = await session.scalar(select(WorkspaceMissionRow).join(WorkspaceMissionCycleRow).where(
            WorkspaceMissionCycleRow.child_task_id == task_id).with_for_update(of=WorkspaceMissionRow))
        if not parent:
            return False
    row = await session.get(WorkflowRunRow, task_id, with_for_update=True)
    pending = row.checkpoint.get("pending")
    access = request.memory_access_context
    if not pending or any(pending["reserved"].get(k) != v for k, v in token_envelope(request.input, pending.get("asset")).items()):
        return False
    if bool(row.checkpoint.get("mission_cycle")) != delegated:
        return False
    marker = ""
    if pending.get("asset"):
        if (delegated or pending["reserved"]["models"] != 5 or pending["reserved"]["tools"] != 5
                or row.checkpoint.get("step_assets", {}).get(pending["step"]) != pending["asset"]
                or pending["step"] != row.checkpoint["cursor"]):
            return False
        marker = "asset:"
    if delegated:
        from core.agent_platform.mission_execution import guard_child
        from core.workspace.service import WorkspaceError
        try:
            await guard_child(session, row)
        except WorkspaceError:
            return False
        marker = "mission:"
    if (pending["run_id"] != run_id or row.cancel_requested or row.status != "RUNNING"
            or request.workflow_dispatch_token != f"task:{pending['intent']}:{row.fence}:{row.revision}:{marker}{pending['reserved']['tools']}"
            or request.run_id != run_id or request.agent_id != "core_router"
            or request.agent_version != row.checkpoint["agent_version"]
            or canonical_payload_digest(request.input) != pending["inputs_digest"]
            or not access or access.principal_kind != "HUMAN" or access.tenant_id != row.tenant_id
            or access.user_id != str(row.owner_user_id) or access.agent_id != request.agent_id
            or access.session_id != request.session_id or request.session_id != run_id
            or not await SpaceRepository.lock_space(session, row.space_id, row.tenant_id)
            or not await current_catalog(session, row)):
        return False
    now = await session.scalar(select(func.clock_timestamp()))
    return (row.lease_until is not None and access.session_expires_at is not None
            and now < min(row.deadline, row.lease_until, access.session_expires_at))
