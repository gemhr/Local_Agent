"""从 BasebandLab 只读事件创建有归属的调查任务，并关联工作区真实运行。"""

import asyncio
import json
import os
import uuid
from hashlib import sha256

from core.persistence.models import RunControlRow, RuntimeEventJournalRow
from core.runtime.event_journal_store import journal_record_from_row
from core.workspace.contracts import AgentConfig, AgentTask
from core.workspace.observations import run_result
from core.workspace.service import WorkspaceService
from mcp.client import StdioMcpClient
from mcp.config import McpServerConfig

from .baseband_report import assess
from .baseband_roles import ROLES, specialist_input
from .service import Stage8NotFoundError


async def install(state, actor, space):
    config = state.workspace_configuration
    existing = {x["name"]: x for x in await config.agents(actor, space)}
    base = state.agent_application_service.workspace_text_agent()
    agents = {}
    for role, (name, instructions) in ROLES.items():
        spec = AgentConfig(
            name=name,
            instructions=instructions,
            base_agent_id=base.agent_id,
            base_agent_version=base.agent_version,
        )
        row = existing.get(name)
        if row is None:
            row = await config.save_agent(actor, space, spec)
        if any(
            row[k] != v for k, v in spec.model_dump(exclude_none=True).items()
        ) or row.get("personal_runtime"):
            raise ValueError("专业 Agent 配置已变更")
        agents[role] = row
    return agents


async def evidence(client, item):
    answer = await client.call_tool("get_event", {"id": item["id"]}, 6)
    if answer.is_error or json.loads(answer.text_parts[0]) != item:
        raise ValueError("事件与 MCP 证据不一致")
    build = await client.call_tool("get_build", {"id": item["build"]}, 6)
    if build.is_error or json.loads(build.text_parts[0])["id"] != item["build"]:
        raise ValueError("缺少构建依据")


async def execute(state, actor, space, item, agents, mid):
    service = state.stage8_mission_service
    try:
        mission = await service.get_mission(mid)
        await state.authorization_service.require_owner(actor, "MISSION", mid)
    except Stage8NotFoundError:
        mission = await service.create_mission(
            item["case_id"],
            title=f"回归调查 Job {item['job']}",
            summary=item["id"],
            mission_id=mid,
            owner_user_id=actor.user_id,
            tenant_id=actor.tenant_id,
        )
    if mission.status == "CREATED":
        mission = await service.transition_mission(
            mid, "CONTEXT_READY", mission.version
        )
    refs = {r.run_purpose: r.run_id for r in await service.list_run_references(mid)}
    slots = asyncio.Semaphore(2)

    async def run(role, row):
        async with slots:
            db = state.workspace_service.database
            suffix = os.environ.get("BASEBAND_PILOT_PURPOSE_SUFFIX", "") if os.environ.get("BASEBAND_PILOT_EXPERIMENT") else ""
            root = role + suffix
            purposes = (root, root + ":planner-retry", root + ":planner-retry2")
            for purpose in purposes:
                rid = refs.get(purpose)
                if not rid:
                    payload = AgentTask(
                        kind="AGENT",
                        request_id=uuid.uuid5(uuid.UUID(mid), purpose),
                        config_id=row["id"],
                        expected_revision=row["revision"],
                        runtime_kind="NATIVE",
                        timeout_seconds=120,
                        input=(
                            "规划与执行分离。规划阶段只生成 schema_version 为数字1的 DIRECT_ANSWER 决策，agent_id 为 core_router，reason_code 为 DIRECT；不生成业务文本。执行阶段只输出中文专业结论，省略所有规划字段。"
                            if purpose != role
                            else ""
                        )
                        + specialist_input(item)
                        + ("\n本任务为证据不足分诊，最终回答只允许JSON对象mechanism和summary，不得返回schema_version、decision、agent_id或reason_code等规划字段。" if os.environ.get("BASEBAND_PILOT_EXPERIMENT") and set(agents) == {"triage"} and item.get("kind") == "INSUFFICIENT_EVIDENCE" else ""),
                    )
                    receipt = await state.workspace_tasks.launch_agent(
                        actor, space, payload
                    )
                    rid = receipt["run_id"]
                    await service.attach_run_reference(mid, rid, purpose)
                await state.authorization_service.require_owner(actor, "RUN", rid)
                async with asyncio.timeout(128):
                    while True:
                        result = await run_result(
                            db, state.agent_application_service, rid, kind="NATIVE"
                        )
                        if result["availability"] == "CONFIRMED":
                            async with db.session() as session:
                                first_event = await session.get(
                                    RuntimeEventJournalRow, (rid, 1)
                                )
                                return {
                                    "role": role,
                                    "run_id": rid,
                                    "trace_id": first_event.trace_id,
                                    "output": result["output"],
                                }
                        async with db.session() as session:
                            control = await session.get(RunControlRow, rid)
                            if control and control.state == "CLOSED":
                                if (
                                    purpose != purposes[-1]
                                    and control.terminal_sequence
                                ):
                                    terminal = await session.get(
                                        RuntimeEventJournalRow,
                                        (rid, control.terminal_sequence),
                                    )
                                    if (
                                        terminal
                                        and journal_record_from_row(
                                            terminal
                                        ).safe_payload.get("safe_error_code")
                                        in ({"PLANNER_SCHEMA_INVALID", "PLANNING_MODEL_FAILED"} if os.environ.get("BASEBAND_PILOT_EXPERIMENT") else {"PLANNER_SCHEMA_INVALID"})
                                    ):
                                        break
                                raise RuntimeError(f"{role} 未产生可核实的终态输出")
                        await asyncio.sleep(1)

    first = await run("triage", agents["triage"])
    results = [
        first,
        *await asyncio.gather(
            *(run(k, v) for k, v in agents.items() if k != "triage"),
            return_exceptions=True,
        ),
    ]
    for value in results:
        if isinstance(value, BaseException):
            raise value
    if mission.status == "CONTEXT_READY":
        mission = await service.transition_mission(
            mid, "AWAITING_REVIEW", mission.version
        )
    return {"id": mid, "status": mission.status, "runs": results}


async def investigate(state, actor, space, http, python, server, directory):
    async with state.workspace_service.database.session() as session:
        access = await WorkspaceService.require_access_in_session(session, actor, space)
        if access.role != "OWNER":
            raise PermissionError("仅工作区所有者可调度")
    agents = await install(state, actor, space)
    cfg = McpServerConfig(
        server_id="basebandlab",
        command=str(python),
        arguments=("-I", str(server)),
        environment=(("LAB_SESSION", http.cookies["lab"]),),
    )
    client = StdioMcpClient(
        server_config=cfg, connect_timeout_seconds=8, request_timeout_seconds=8
    )
    try:
        await client.initialize()
        if {x.remote_name for x in await client.list_tools()} != {
            "get_event",
            "get_build",
            "get_defect",
        }:
            raise ValueError("工具授权清单不匹配")
        after = 0
        while True:
            page = (
                http.get("business/events", params={"after": after})
                .raise_for_status()
                .json()
            )
            for item in page["items"]:
                trace = item["id"]
                mid = uuid.uuid5(space, trace).hex
                path = directory / (mid + ".json")
                if path.exists():
                    prior = json.loads(path.read_bytes())
                    if prior["event"] != item or prior["space"] != str(space):
                        raise ValueError("同一事件内容或工作区已变化")
                    continue
                await evidence(client, item)
                record = {"event": item, "trace_id": trace, "space": str(space)}
                if item["outcome"] == "FAIL":
                    record["mission"] = await execute(
                        state, actor, space, item, agents, mid
                    )
                    record["report"] = assess(record)
                temp = path.with_suffix(".tmp")
                temp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf8")
                temp.replace(path)
            if page["next"] == after:
                break
            after = page["next"]
    finally:
        await client.close()


async def investigate_selected(state, actor, space, http, python, server, directory, experiment, unit_ids):
    if len(unit_ids) < 1 or len(unit_ids) > 2 or len(set(unit_ids)) != len(unit_ids):
        raise ValueError("每次内测消费必须显式选择 1 到 2 个不同调查单元")
    if any(len(value) != 32 or any(c not in "0123456789abcdef" for c in value) for value in unit_ids):
        raise ValueError("调查单元编号无效")
    async with state.workspace_service.database.session() as session:
        access = await WorkspaceService.require_access_in_session(session, actor, space)
        if access.role != "OWNER":
            raise PermissionError("仅工作区所有者可调度")
    agents = await install(state, actor, space)
    cfg = McpServerConfig(
        server_id="basebandlab",
        command=str(python),
        arguments=("-I", str(server)),
        environment=(("LAB_SESSION", http.cookies["lab"]),),
    )
    client = StdioMcpClient(server_config=cfg, connect_timeout_seconds=8, request_timeout_seconds=8)
    try:
        await client.initialize()
        if {x.remote_name for x in await client.list_tools()} != {"get_event", "get_build", "get_defect"}:
            raise ValueError("工具授权清单不匹配")
        for position, unit_id in enumerate(unit_ids):
            item = http.get(f"pilot/{experiment}/units/{unit_id}").raise_for_status().json()
            mid = uuid.uuid5(space, f"{experiment}:{unit_id}").hex
            path = directory / (mid + ".json")
            if path.exists():
                prior = json.loads(path.read_bytes())
                if prior["space"] != str(space) or prior["input_digest"] != sha256(json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest():
                    raise ValueError("同一调查单元的内容或工作区已变化")
                continue
            answer = await client.call_tool("get_build", {"id": item["build"]}, 6) if item.get("build") else None
            if answer is not None and (answer.is_error or json.loads(answer.text_parts[0])["id"] != item["build"]):
                raise ValueError("缺少构建依据")
            unit_digest = sha256(json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
            entries = item.get("entries") or []
            item["case_id"] = str(entries[0]["case_id"]) if entries else "UNSETTLED"
            item["case_scope_count"] = len({str(e["case_id"]) for e in entries})
            item["outcome"] = "FAIL" if item["kind"] == "FAILURE_GROUP" else "UNKNOWN"
            item["job"] = entries[0]["job"] if entries else None
            record = {
                "event": item,
                "trace_id": unit_id,
                "space": str(space),
                "input_digest": unit_digest,
                "prefetch": {"tool": "get_build", "build": item.get("build")},
            }
            full = position == 0 and item["kind"] == "FAILURE_GROUP"
            if full:
                record["mission"] = await execute(state, actor, space, item, agents, mid)
                record["report"] = assess(record)
            else:
                triage = await execute(state, actor, space, item, {"triage": agents["triage"]}, mid)
                record["mission"] = triage
                try:
                    record["report"] = assess(record, allow_triage_only=True)
                except ValueError:
                    record["format_failure"] = {"reason": "TRIAGE_OUTPUT_SCHEMA_INVALID", "mission": triage}
                    suffix = os.environ.get("BASEBAND_PILOT_PURPOSE_SUFFIX", "")
                    os.environ["BASEBAND_PILOT_PURPOSE_SUFFIX"] = suffix + "-format1"
                    try:
                        triage = await execute(state, actor, space, item, {"triage": agents["triage"]}, mid)
                    finally:
                        os.environ["BASEBAND_PILOT_PURPOSE_SUFFIX"] = suffix
                    record["mission"] = triage
                    record["report"] = assess(record, allow_triage_only=True)
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf8")
            temp.replace(path)
    finally:
        await client.close()
