"""冻结评测目标，并由受限后台调用复用 Workspace 正常接纳。"""

import hashlib
import json
import hmac
import time
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import Field, ValidationError

from core.agent_platform.application import AgentApplicationError
from core.auth import AuthError, Principal
from core.persistence.models import (
    RunControlRow, RuntimeEventJournalRow, RuntimeModelInvocationRow, UserRow, WorkspaceAgentSubmissionRow,
)
from core.runtime.event_journal_store import journal_record_from_row
from core.runtime.execution_aggregate import canonical_payload_digest
from core.workspace.configuration import WorkspaceConfiguration
from core.workspace.contracts import AgentTask, Identifier, Instruction, WorkspaceInput
from core.workspace.observations import run_result
from sqlalchemy import select
from core.workspace.service import WorkspaceError, WorkspaceService

router = APIRouter(tags=["workspace evaluation worker"])
TARGET = "workspace-agentcore-http"
VERSION = "workspace-agentcore.v1"
SERVICE_PATH = "/internal/workspace-evaluation/v1"


class ExecutionSelection(WorkspaceInput):
    kind: Literal["AGENT", "WORKFLOW"]
    id: Identifier
    version: Identifier
    runtime: Literal["NATIVE", "WORKFLOW_TEXT"] = "NATIVE"


class WorkerCommand(WorkspaceInput):
    config: dict
    run: UUID
    attempt: UUID
    project: UUID
    case: UUID
    case_version: Annotated[str, Field(min_length=1, max_length=255)]
    query: Instruction | None = None
    timeout_seconds: Annotated[int, Field(strict=True, ge=1, le=120)]


def runtime_revision(settings):
    return canonical_payload_digest({
        "runtime": "NATIVE", "harness": "direct-system-status.v1", "backend": settings.llm_backend,
        "provider": settings.remote_provider_kind, "model": settings.remote_model_name,
        "deployment_revision": settings.workspace_evaluation_runtime_revision,
    })


async def available_targets(state, principal, space):
    catalog = await state.workspace_configuration.get_catalog(principal, space)
    agents = [dict(id=agent["id"], version=agent["version"], kind="AGENT", name=agent["name"],
                   runtime="NATIVE", online=True) for agent in catalog["agents"]]
    agents.extend(dict(id=str(agent["id"]), version=str(agent["revision"]), kind="AGENT",
                       name=agent["name"], runtime="NATIVE", online=True)
                  for agent in await state.workspace_configuration.agents(principal, space))
    runtimes = {item["id"] for item in await state.workspace_configuration.get_runtimes(principal, space)}
    workflows = []
    for workflow in await state.workspace_configuration.workflows(principal, space):
        for release in workflow["versions"]:
            allowed = (workflow["template_id"] == "runtime_handoff" and not release["approval_phase"]
                       and release["runtime_instance_id"] in runtimes)
            workflows.append(dict(id=str(workflow["id"]), version=release["version"], kind="WORKFLOW",
                name=release["name"], runtime="WORKFLOW_TEXT", online=allowed,
                reason=None if allowed else "当前 Workflow 或 Runtime 绑定不支持在线评测"))
    return agents + workflows


async def freeze_target(state, client, binding, principal, selection, payload):
    if len(state.workspace_evaluation_settings.workspace_evaluation_worker_key.encode()) < 32:
        raise WorkspaceError("EVALUATION_TARGET_UNAVAILABLE", 503, "后台执行服务未配置")
    runtime_binding = None
    if selection.kind == "WORKFLOW" and selection.runtime == "WORKFLOW_TEXT":
        workflow = state.workflow_service
        if workflow is None:
            raise WorkspaceError("EVALUATION_TARGET_UNAVAILABLE", 503, "Workflow 执行服务未配置")
        definition, definition_digest, targets = await workflow._resolve_published(principal, binding.space, selection.id, selection.version)
        if (definition.result_binding is not None or definition.approval_phase is not None
                or tuple(step.runtime_kind for step in definition.tasks) != ("OPENCODE", "NATIVE")):
            raise WorkspaceError("EVALUATION_TARGET_UNSUPPORTED", 422, "仅支持固定输入的已发布文本 Workflow")
        args = {"workflow_id": selection.id, "workflow_version": selection.version}
        runtime_binding = canonical_payload_digest(targets)
    elif selection.kind == "AGENT" and selection.runtime == "NATIVE":
        definition_digest, args = await _freeze_agent(state, binding, principal, selection)
    else:
        raise WorkspaceError("EVALUATION_TARGET_UNSUPPORTED", 422, "目标和 Runtime 不匹配")
    frozen = {
        "version": VERSION, "tenant": binding.tenant, "space": str(binding.space), "project": str(binding.project),
        "user": str(principal.user_id), "roles": sorted(principal.roles), "command": str(payload.request_id),
        "definition_digest": definition_digest, "target": args,
        "dataset": payload.dataset.model_dump(mode="json"), "profile": payload.profile,
        "runtime_revision": runtime_revision(state.workspace_evaluation_settings),
        **({"runtime_binding": runtime_binding} if runtime_binding is not None else {}),
    }
    frozen["seal"] = hmac.digest(client.secret, ("workspace-execution:" + canonical_payload_digest(frozen)).encode(), "sha256").hex()
    return frozen


async def _freeze_agent(state, binding, principal, selection):
    try:
        config_id = UUID(selection.id)
    except ValueError:
        try:
            definition = state.agent_application_service.workspace_text_agent(selection.id, selection.version)
        except AgentApplicationError as exc:
            raise WorkspaceError("EVALUATION_TARGET_UNAVAILABLE", 422, exc.safe_message) from None
        args = {"agent_id": definition.agent_id, "agent_version": definition.agent_version}
        return canonical_payload_digest(args), args
    async with state.workspace_service.database.session() as session:
        config = await WorkspaceConfiguration.agent_in_space(session, principal, binding.space, config_id)
        if config.personal_runtime:
            raise WorkspaceError("EVALUATION_TARGET_UNAVAILABLE", 422, "评测不允许使用个人设备")
        if str(config.revision) != selection.version:
            raise WorkspaceError("EVALUATION_TARGET_DRIFT", 409, "已冻结的 Agent 修订不可执行")
        snapshot = {**WorkspaceConfiguration.agent_view(config), "id": str(config.id),
                    "space_id": str(config.space_id), "owner_user_id": str(config.owner_user_id)}
    return canonical_payload_digest(snapshot), {"config_id": str(config_id), "expected_revision": int(selection.version)}


def _verify_worker(wire, stamp, signature, key):
    if len(key) < 32 or not stamp.isdecimal() or len(stamp) != 10 or abs(int(time.time()) - int(stamp)) > 30:
        raise AuthError("WORKSPACE_EVALUATION_WORKER_UNAUTHENTICATED")
    expected = hmac.digest(key, stamp.encode() + b"." + wire, "sha256").hex()
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        raise AuthError("WORKSPACE_EVALUATION_WORKER_UNAUTHENTICATED")


async def _principal(state, command):
    row = command.config
    client = getattr(state, "evaluation_client", None)
    if client is None:
        raise AuthError("WORKSPACE_EVALUATION_GRANT_DENIED", 403)
    unsigned = {key: val for key, val in row.items() if key != "seal"}
    expected = hmac.digest(client.secret, ("workspace-execution:" + canonical_payload_digest(unsigned)).encode(), "sha256").hex()
    if row.get("version") != VERSION or not hmac.compare_digest(expected.encode(), str(row.get("seal", "")).encode()):
        raise AuthError("WORKSPACE_EVALUATION_GRANT_DENIED", 403)
    space, user_id = UUID(row["space"]), UUID(row["user"])
    binding = client.bindings.get((row["tenant"], space))
    if binding is None or binding.project != command.project or str(command.project) != row["project"]:
        raise AuthError("WORKSPACE_EVALUATION_GRANT_DENIED", 403)
    database = state.workspace_service.database
    async with database.session() as session:
        user = await session.get(UserRow, user_id)
        if user is None:
            raise AuthError("WORKSPACE_EVALUATION_GRANT_DENIED", 403)
        now = datetime.now(UTC)
        principal = Principal(user.id, user.subject, frozenset(row["roles"]), str(command.attempt), now,
                              now + timedelta(seconds=command.timeout_seconds + 30), tenant_id=row["tenant"])
        await WorkspaceService.require_write_access_in_session(session, principal, space, manage=True)
    return principal, space


@router.post(SERVICE_PATH)
async def worker_execution(request: Request):
    body = bytearray()
    async for part in request.stream():
        body.extend(part)
        if len(body) > 16_384:
            raise WorkspaceError("EVALUATION_INVALID_REQUEST", 413, "后台执行请求过大")
    state = request.app.state
    settings = getattr(state, "workspace_evaluation_settings", None)
    _verify_worker(body, request.headers.get("X-Worker-Time", ""), request.headers.get("X-Worker-Signature", ""),
                   settings.workspace_evaluation_worker_key.encode() if settings is not None else b"")
    try:
        command = WorkerCommand.model_validate_json(body)
    except ValidationError:
        raise WorkspaceError("EVALUATION_INVALID_REQUEST", 422, "后台执行请求无效") from None
    principal, space = await _principal(state, command)
    attempt = str(command.attempt)
    if "workflow_id" in command.config["target"]:
        return await _workflow_execution(state, principal, space, command)
    link = {"definition_digest": command.config["definition_digest"], "grant": command.config["seal"],
            "evaluation_run": str(command.run), "attempt": attempt, "case": str(command.case),
            "case_version": command.case_version, "project": str(command.project)}
    db = state.workspace_service.database
    if "asset" in command.config:
        from core.workspace.release_evaluation import identity, require
        from core.persistence.models import SpaceRow
        async with db.session() as s:
            actual = await identity(s, state, await s.get(SpaceRow, space), UUID(command.config["target"]["asset_version"]))
            require(actual == command.config["asset"] and canonical_payload_digest(actual) == link["definition_digest"])
            link.update(asset=actual, command=command.config["command"])
    async with db.session() as session:
        submission = await session.get(WorkspaceAgentSubmissionRow, attempt)
        if submission is not None:
            if submission.space_id != space or submission.owner_user_id != principal.user_id or submission.configuration.get("evaluation") != link:
                raise AuthError("WORKSPACE_EVALUATION_GRANT_DENIED", 403)
            if command.query is not None:
                replay = AgentTask(kind="AGENT", request_id=command.attempt, runtime_kind="NATIVE",
                                   input=command.query, timeout_seconds=command.timeout_seconds, **command.config["target"])
                expected = canonical_payload_digest({
                    "space_id": str(space), **replay.model_dump(mode="json"), "evaluation": link,
                })
                if submission.request_digest != expected:
                    raise WorkspaceError("WORKSPACE_REQUEST_CONFLICT", 409, "原评测身份已绑定不同输入")
            if not await state.workspace_tasks._admitted(session, submission):
                return {"status": "UNKNOWN", "run_id": attempt}
    if submission is None:
        if command.query is None:
            return {"status": "NOT_FOUND", "run_id": attempt}
        if command.config["runtime_revision"] != runtime_revision(state.workspace_evaluation_settings):
            raise WorkspaceError("EVALUATION_TARGET_DRIFT", 409, "Native 配置已改变")
        payload = AgentTask(kind="AGENT", request_id=command.attempt, runtime_kind="NATIVE",
                            input=command.query, timeout_seconds=command.timeout_seconds, **command.config["target"])
        try:
            await state.workspace_tasks.launch_agent(principal, space, payload, evaluation=link)
        except WorkspaceError as exc:
            if exc.code == "WORKSPACE_REVISION_CONFLICT":
                raise WorkspaceError("EVALUATION_TARGET_DRIFT", 409, "已冻结的 Agent 修订不可执行") from None
            raise
        return {"status": "PENDING", "run_id": attempt}
    return await _execution_result(state, attempt, attempt)


async def _workflow_execution(state, principal, space, command):
    attempt = str(command.attempt)
    service = state.workflow_service
    if service is None:
        raise WorkspaceError("EVALUATION_TARGET_UNAVAILABLE", 503, "Workflow 执行服务未配置")
    if command.query not in (None, "WORKFLOW_FIXED_INPUT"):
        raise WorkspaceError("WORKSPACE_REQUEST_CONFLICT", 409, "已发布工作流只允许固定输入")
    target = command.config["target"]
    evaluation_link = canonical_payload_digest({
        "grant": command.config["seal"], "project": str(command.project),
        "run": str(command.run), "attempt": attempt,
        "case": str(command.case), "case_version": command.case_version,
    })
    prior = await service._repository.find_request(principal, attempt)
    if prior is None:
        if command.query is None:
            return {"status": "NOT_FOUND", "run_id": attempt}
        if command.query != "WORKFLOW_FIXED_INPUT" or command.config["runtime_revision"] != runtime_revision(state.workspace_evaluation_settings):
            raise WorkspaceError("EVALUATION_TARGET_DRIFT", 422, "固定输入或 Workflow 配置不可用")
        result = await service.create(principal, target["workflow_id"], command.attempt, target["workflow_version"],
                                      space_id=space, evaluation_digest=command.config["definition_digest"],
                                      evaluation_link=evaluation_link)
    else:
        if (prior.space_id != space or prior.workflow_id != target["workflow_id"] or prior.workflow_version != target["workflow_version"]
                or prior.definition_digest != command.config["definition_digest"]
                or prior.evaluation_link != evaluation_link):
            raise AuthError("WORKSPACE_EVALUATION_GRANT_DENIED", 403)
        result = await service.get(principal, prior.workflow_run_id)
    status = result["status"]
    if status in {"FAILED", "CANCELLED", "UNKNOWN"}:
        return {"status": status, "run_id": attempt}
    if status == "SUCCEEDED":
        return {**await _execution_result(state, attempt, result["steps"][-1]["platform_run_id"]),
                "workflow_run_id": result["workflow_run_id"]}
    return {"status": "PENDING", "run_id": attempt}


async def _execution_result(state, attempt, platform_run):
    db = state.workspace_service.database
    async with db.session() as session:
        control = await session.get(RunControlRow, platform_run) if platform_run else None
        actual = {}
        submission = await session.get(WorkspaceAgentSubmissionRow, platform_run)
        pin = (submission.configuration.get("asset") or {}) if submission else {}
        if pin.get("release") and control and control.state == "CLOSED":
            from core.persistence.models import RuntimeLoopFrameRow as Frame, RuntimeLoopIterationRow as Iteration
            frame = await session.scalar(select(Frame).filter_by(run_id=platform_run, frame_role="ROOT"))
            if not frame or frame.execution_policy != "durable-agent-loop.v2" or frame.pinned_config.get("skills", {}) != pin["skills"]:
                return {"status":"UNKNOWN","run_id":attempt}
            loads = []
            for iteration in await session.scalars(select(Iteration).filter_by(frame_id=frame.frame_id, state="OBSERVED")):
                if canonical_payload_digest(iteration.observation) != iteration.observation_digest:
                    return {"status":"UNKNOWN","run_id":attempt}
                for call, result in zip(iteration.assistant_record["tool_calls"], iteration.observation["results"], strict=True):
                    tool = call["function"]["name"]
                    if tool not in ("load_skill", "read_skill_resource") or result["result"]["outcome"] != "SUCCEEDED":
                        continue
                    item = json.loads(result["result"]["content"])
                    reference = frame.pinned_config["skills"][item["name"]]
                    if (call["id"] != result["call_id"] or item["frame_id"] != frame.frame_id
                            or item["sha256"] != reference["files"][item["relative_path"]]
                            or item["sha256"] != hashlib.sha256(item["content"].encode()).hexdigest()):
                        return {"status":"UNKNOWN","run_id":attempt}
                    loads.append(dict(tool=tool, id=reference["id"], digest=reference["digest"],
                                      resource=item["sha256"], frame=frame.frame_id))
            actual = dict(asset=pin["release"], frame=frame.frame_id, loads=loads)
        if control is None:
            return {"status": "UNKNOWN", "run_id": attempt}
        if control.state != "CLOSED":
            return {"status": "PENDING", "run_id": attempt}
        terminal = await session.get(RuntimeEventJournalRow, (platform_run, control.terminal_sequence)) if control.terminal_sequence else None
        if terminal is None:
            return {"status": "UNKNOWN", "run_id": attempt}
        status = journal_record_from_row(terminal).safe_payload.get("status")
        trace_id = terminal.trace_id
        events = (await session.scalars(select(RuntimeEventJournalRow).where(
            RuntimeEventJournalRow.run_id == platform_run, RuntimeEventJournalRow.event_type == "TOOL_COMPLETED",
        ).order_by(RuntimeEventJournalRow.sequence))).all()
        tools = []
        for event in events:
            payload = journal_record_from_row(event).safe_payload
            tools.append({"tool_alias": payload.get("tool_name"), "frame_ref": event.step_id,
                          "ordinal": event.sequence, "read_only": payload.get("tool_name") in ("get_system_status", "load_skill", "read_skill_resource"),
                          "state": "COMMITTED" if payload.get("succeeded") else "FAILED"})
        models = (await session.execute(select(RuntimeModelInvocationRow.provider_kind,
             RuntimeModelInvocationRow.profile_identity, RuntimeModelInvocationRow.usage_evidence,
             RuntimeModelInvocationRow.started_at, RuntimeModelInvocationRow.completed_at).where(
                 RuntimeModelInvocationRow.run_id == platform_run, RuntimeModelInvocationRow.purpose == "DECISION"))).all()
    if status != "SUCCEEDED":
        return {"status": status if status in {"FAILED", "CANCELLED"} else "UNKNOWN",
                "run_id": attempt, "trace_id": trace_id}
    result = await run_result(db, state.agent_application_service, platform_run, kind="NATIVE")
    output = result.get("output")
    if not isinstance(output, str) or len(output.encode()) > 65536:
        return {"status": "UNKNOWN", "run_id": attempt, "trace_id": trace_id}
    digest = hashlib.sha256(output.encode()).hexdigest()
    return {"status": "SUCCEEDED", "run_id": attempt, "trace_id": trace_id,
            "platform_run_id": platform_run, **actual,
            "artifact_digest": digest, "answer": output, "tools": tools,
            "models": [{
                "provider": provider, "model_id": model,
                "elapsed_ms": int((end - start).total_seconds() * 1000) if start and end else None,
                "usage": {key: (usage or {}).get(key) for key in (
                    "input_tokens", "output_tokens", "total_tokens", "model_calls", "tool_calls", "retries", "cost_units",
                )} if ((usage or {}).get("provider_usage") or {}).get("quality") == "ACTUAL" else None,
            } for provider, model, usage, start, end in models]}

