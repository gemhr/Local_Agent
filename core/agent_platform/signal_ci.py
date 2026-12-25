"""信号测试的只读取证、有限等待与定向回归结算。"""
import asyncio
from datetime import timedelta
import json
from uuid import UUID, uuid4, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from core.agent_platform import missions as ms, mission_ci
from core.persistence.models import WorkflowRunRow as Run, DurableToolInvocationRow as Tool
from core.runtime.tool_contract import canonical_json_digest
from core.workspace import assets
from core.workspace.service import WorkspaceService
from mcp.errors import McpBoundaryError
from mcp.remote_authorization import credential_refs
from mcp.streamable_http import StreamableHttpDiscoveryClient

KIND = "SIGNAL_RELEASE_WAIT"


def investigation(config, tools):
    """从已提交的完整分页提取失败成员。忽略模型给出的业务结论。"""
    ci = config["ci"]
    pages = {}
    for item in tools:
        binding = config["asset"]["tools"].get(item.tool_name)
        value = item.committed_result or {}
        if (not binding or binding["name"] != "get_ci_evidence" or item.state != "COMMITTED"
                or value.get("status") != "SUCCEEDED" or value.get("invocation_id") != item.invocation_id
                or canonical_json_digest(value) != item.committed_result_digest):
            continue
        try:
            result = json.loads(value["output"]["content"])
            page = result["data"]
            if (result["state"] != "OK" or value["output"]["truncated"] or page["Job"] != ci["job_id"]
                    or page["Clusters"][ci["cluster"]]["Revision"] != ci["revision"]):
                continue
            offset = (page["Next"] or page["Planned"]) - len(page["Items"])
            pages[offset] = page
        except (KeyError, TypeError, ValueError):
            continue
    if not pages or 0 not in pages:
        return None
    first = pages[0]
    items = []
    for offset in sorted(pages):
        page = pages[offset]
        if (page["Revision"] != first["Revision"] or offset != len(items)
                or not page["Items"] or page["Status"] != "COMPLETED"):
            return None
        items.extend(page["Items"])
    if page["Next"] or len(items) != first["Planned"] or len({(x["Unit"], x["Ordinal"]) for x in items}) != len(items):
        return None
    failed = [x for x in items if x["Cluster"] == ci["cluster"] and x["Outcome"] == "FAIL"
              and x["Settled"] and x["Build"] and x["Report"]]
    if not failed or len(failed) != first["Clusters"][ci["cluster"]]["Failures"]:
        return None
    return dict(**ci, evidence=first["Revision"], planned=len(items), unknown=first["Unknown"], failures=failed)


async def source(s, p, run_id):
    row = await s.get(Run, run_id)
    if (not row or row.owner_user_id != p.user_id or row.tenant_id != p.tenant_id
            or row.status != "SUCCEEDED" or not row.checkpoint.get("ci_evidence")):
        ms.deny("CI_SOURCE_DENIED")
    space = (await WorkspaceService.require_access_in_session(s, p, row.space_id)).space
    asset, = row.checkpoint["step_assets"].values()
    version = await assets.resolve(s, space, UUID(asset["id"]), "AGENT")
    if version.digest != asset["digest"]:
        ms.deny("CI_ASSET_CHANGED")
    for ref in asset["skills"].values():
        await assets.resolve(s, space, UUID(ref["id"]), "SKILL")
    tool, = asset["tools"].values()
    return row, space, tool


async def scope_for(s, p, body):
    from core.agent_platform.task_loop import original_result
    run = str(body.investigation)
    row, space, tool = await source(s, p, run)
    child = row.checkpoint["completed"]["a1"]
    status, output = await original_result(s, dict(run_id=child["run_id"], reserved=dict(tools=0)))
    facts = row.checkpoint["ci_evidence"]
    if status != "SUCCEEDED" or child["digest"] != ms.digest(output):
        ms.deny("CI_EVIDENCE_INCOMPLETE")
    targets = [x for x in facts["failures"] if x["Resource"] == body.resource and x["Case"] == body.case]
    if len(targets) != 1 or targets[0]["Build"] == body.build:
        ms.deny("CI_TARGET_INVALID")
    target = targets[0]
    return dict(instance_id=run, investigation=child["run_id"], team=str(space.id), server=tool["server"], deployment=tool["deployment"]["id"],
                job=facts["job_id"], cluster=facts["cluster"], revision=facts["revision"], evidence=facts["evidence"],
                original=target["Build"], version=target["Version"], resource=body.resource, case=body.case,
                build=body.build, operations=["READ_CI", "PROPOSE_REGRESSION"])


def arguments(scope):
    return dict(resource_id=scope["resource"], capability="ci-signal", version="fix@" + scope["build"],
                cases=[scope["case"]])


async def read(s, p, scope, config, job, operation=None):
    row, space, tool = await source(s, p, scope["instance_id"])
    name = "get_ci_evidence"
    def credentials():
        return credential_refs(config, p.tenant_id, space.id, p.user_id, name)
    async def check():
        await s.refresh(space)
        binding = (space.mcp_bindings or {}).get(tool["server"]) or {}
        mapping = config.tool_mapping_for(name)
        if (not mapping or mapping.local_name != tool["local"] or mapping.side_effect_kind != "NONE"
                or ms.digest([mapping.side_effect_kind, mapping.idempotency, list(mapping.risk_facts)]) != tool["policy"]
                or not binding.get("enabled") or name not in binding.get("tools", [])
                or binding["revision"] != tool["binding"] or config.server_id != tool["server"]
                or credentials() != refs):
            ms.deny("CI_SOURCE_CHANGED")
        await source(s, p, row.workflow_run_id)
    params = dict(job_id=job, deployment=scope["deployment"], tenant_id=str(p.tenant_id),
                  space_id=str(space.id), user_id=str(p.user_id))
    if operation:
        params["submission_operation_id"] = operation
    client = StreamableHttpDiscoveryClient(server_config=config, connect_timeout_seconds=3, request_timeout_seconds=4)
    try:
        refs = credentials()
        await check()
        async with asyncio.timeout(6):
            await client.initialize()
            result = await client._call_authorized(name, tool["schema"], params, refs, 4,
                                                   before_call=check, expected=tool)
        if result.is_error or result.has_unsupported_content or len(result.text_parts) != 1:
            ms.deny("CI_SOURCE_UNAVAILABLE")
        reply = json.loads(result.text_parts[0])
        if reply["state"] != "OK" or reply["data"]["Job"] != job:
            ms.deny("CI_SOURCE_MISMATCH")
        return reply["data"]
    except (McpBoundaryError, KeyError, ValueError, TypeError, TimeoutError):
        ms.deny("CI_SOURCE_UNAVAILABLE")
    finally:
        await client.close()


async def released(s, p, scope, config):
    page = await read(s, p, scope, config, scope["job"])
    if (page["Revision"] != scope["evidence"] or page["Status"] != "COMPLETED"
            or page["Clusters"].get(scope["cluster"], {}).get("Revision") != scope["revision"]):
        ms.deny("CI_SOURCE_CHANGED")
    return page.get("Release") == dict(Deployment=scope["deployment"], Job=scope["job"],
        Cluster=scope["cluster"], Revision=scope["revision"], Original=scope["original"],
        Build=scope["build"], Resource=scope["resource"], Case=scope["case"], Artifact="artifacts/signal.json")


def verdict(scope, job, page):
    if (job == scope["job"] or page.get("Job") != job or page.get("Next") != 0 or page.get("Unknown") != 0
            or page.get("Planned") != 1 or len(page.get("Items", [])) != 1 or not page.get("Revision")):
        return "INCOMPLETE"
    x = page["Items"][0]
    if (x.get("Build") != scope["build"] or x.get("Version") != "fix@" + scope["build"]
            or x.get("Case") != scope["case"] or x.get("Resource") != scope["resource"]
            or not x.get("Attempt") or not x.get("Unit") or x.get("Ordinal") != 0 or not x.get("Report")):
        return "MISMATCH"
    if page.get("Status") != "COMPLETED" or x.get("Settled") is not True:
        return "UNSETTLED"
    return {"PASS": "VERIFIED", "FAIL": "FAILED"}.get(x.get("Outcome"), "INCOMPLETE")


async def hint(s, m, body):
    if m.mission_kind != KIND or m.status not in ("READY", "WAITING") or body.build != m.definition_json["scope"]["build"]:
        ms.deny("CI_EVENT_MISMATCH", 409)
    key = dict(tenant_id=m.tenant_id, source="signal/"+str(m.mission_id), source_event_id=str(body.event_id))
    signature = ms.digest(body.model_dump(mode="json"))
    pk = await s.scalar(insert(ms.Inbox).values(**key, event_pk=uuid4(), event_type="RELEASE_HINT",
        subject_type=KIND, subject_id=str(m.mission_id), source_version="1", occurred_at=ms.func.clock_timestamp(),
        evidence_ref={"build":body.build}, payload_digest=signature, safe_summary={})
        .on_conflict_do_nothing(index_elements=list(key)).returning(ms.Inbox.event_pk))
    if not pk and await s.scalar(select(ms.Inbox.payload_digest).filter_by(**key)) != signature:
        ms.deny("MISSION_EVENT_CONFLICT", 409)
    return {"duplicate": not pk}


async def advance(s, m, now, service):
    scope = m.definition_json["scope"]
    p = await ms.authority(s, m)
    config = service.workspace_mcp.configs.get(scope["server"])
    if not config:
        ms.deny("CI_SOURCE_CHANGED")
    events = list(await s.scalars(mission_ci.unmatched(m).order_by(ms.Inbox.received_at).limit(32)))
    for e in events:
        ms.transition(s, m, "CONSUMED", m.status, m.reason_code, source=e.event_pk)
    if any(m.spent[k] >= m.limits[k] for k in ("checks","wakes")):
        ms.transition(s, m, "BLOCKED", "BLOCKED", "CHECK_LIMIT")
        return
    m.spent = dict(m.spent, checks=m.spent["checks"]+1, wakes=m.spent["wakes"]+1)
    grant = await s.get(ms.Grant, (m.mission_id, 1))
    m.next_check_at = min(now+timedelta(seconds=m.definition_json["interval"]), m.deadline_at, grant.expires_at)
    m.wait_spec = dict(subject=m.subject_id, build=scope["build"], generation=1)
    if not await released(s, p, scope, config):
        ms.transition(s, m, "WAIT", "WAITING", "AWAIT_RELEASE")
        return
    if not m.current_cycle_no:
        action = ms.digest([m.tenant_id, str(m.owner_user_id), scope])
        cycle = ms.Cycle(mission_id=m.mission_id, cycle_id=uuid4(), request_id=uuid5(m.mission_id, action),
            cycle_no=1, action_key=action, action_kind="PROPOSE_REGRESSION", wake_key="release/"+scope["build"],
            control_epoch=m.control_epoch, grant_version=1, intent_status="PENDING_APPROVAL",
            request_fingerprint=ms.digest(arguments(scope)), child_kind="NATIVE", settlement_status="SETTLED",
            budget_reservation={}, result_ref={"intent":action}, evidence_ref={"build":scope["build"]}, settled_at=now)
        s.add(cycle)
        await s.flush()
        m.current_cycle_no = 1
        m.facts = dict(intent=action, build=scope["build"])
        ms.transition(s, m, "PROPOSED", "WAITING", "PENDING_APPROVAL", cycle=cycle.cycle_id)
        return
    op = await s.scalar(select(Tool).where(Tool.remote_operation["mission"].astext == str(m.mission_id)))
    if not op:
        if m.reason_code != "PENDING_APPROVAL":
            ms.transition(s, m, "WAIT", "WAITING", "PENDING_APPROVAL")
        return
    remote = op.remote_operation
    if (remote.get("source") != scope or remote.get("intent") != m.facts["intent"]
            or remote.get("arguments") != arguments(scope) or remote.get("deployment_id") != scope["deployment"]):
        ms.deny("CI_OPERATION_MISMATCH")
    facts = dict(m.facts, operation=remote["operation_id"], approval=op.approval_id, state=op.state)
    m.facts = facts
    job = remote.get("external_job_id")
    if op.state == "NOT_COMMITTED":
        ms.transition(s, m, "RESULT", "FAILED", "OPERATION_REJECTED")
        return
    if op.state != "COMMITTED" or not job:
        ms.transition(s, m, "WAIT", "WAITING", "OPERATION_UNCONFIRMED")
        return
    page = await read(s, p, scope, config, job, remote["operation_id"])
    outcome = verdict(scope, job, page)
    m.facts = dict(facts, job=str(job), result=outcome, evidence=page.get("Revision"), case=scope["case"])
    ms.transition(s, m, "RESULT", {"VERIFIED":"COMPLETED", "FAILED":"FAILED"}.get(outcome, "WAITING"), outcome)
