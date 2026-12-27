"""已提交的团队运行观察。事务内保留待投递副本，外呼与正常运行完全分离。"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid5

import httpx
from sqlalchemy import select, case, exists
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from core.persistence.models import (WorkspaceAgentSubmissionRow as Run, RunControlRow as Control,
    RuntimeLoopIterationRow as Iteration, RuntimeEventJournalRow as Event, RuntimeModelInvocationRow as Model, WorkspaceQualityDeliveryRow as Delivery)
from core.runtime.event_journal_store import journal_record_from_row
from core.workspace.assets import Version, digest, require
from core.workspace.observations import run_result
from core.workspace.release_evaluation import binding_for
from core.workspace.service import WorkspaceService, WorkspaceError

PROJECTION = "workspace-run.v1"


def ordinary(team):
    return (Run.space_id == team, ~Run.configuration.has_key("evaluation"),
            Run.configuration["asset"]["role"].astext.in_(("STABLE", "CANARY")))


async def loaded_skills(s, run, pin):
    loaded = set()
    for it in await s.scalars(select(Iteration).filter_by(run_id=run, state="OBSERVED")):
        if digest(it.observation) != it.observation_digest:
            continue
        for call, result in zip(it.assistant_record["tool_calls"], it.observation["results"]):
            if call["function"]["name"] != "load_skill" or result["result"]["outcome"] != "SUCCEEDED":
                continue
            item = json.loads(result["result"]["content"])
            ref = pin["skills"].get(item["name"])
            if ref and item["frame_id"] == it.frame_id and ref["files"].get(item["relative_path"]) == item["sha256"]:
                loaded.add(ref["id"])
    return sorted(loaded)


def signals(events, status):
    """按 Run 去重，保留工具失败的逐调用计数。"""
    codes = set()
    timeout = approval = False
    for event in events:
        payload = journal_record_from_row(event).safe_payload
        codes.add(payload.get("safe_error_code"))
        timeout |= event.event_type == "TIMEOUT"
        if event.event_type == "TOOL_APPROVAL_DECIDED":
            approval |= payload.get("decision_status") == "REJECTED"
            timeout |= payload.get("decision_status") == "INVALIDATED_TIMEOUT"
    timeout |= bool(codes & {"TIMEOUT", "DEADLINE_EXCEEDED", "REQUEST_DEADLINE_EXCEEDED",
        "RUN_DEADLINE_EXCEEDED", "TOOL_DEADLINE_EXCEEDED", "TOOL_TIMEOUT", "TOOL_RESOURCE_WAIT_TIMEOUT",
        "PROVIDER_TIMEOUT", "PROVIDER_TIMEOUT_AFTER_SIDE_EFFECT_BOUNDARY", "PLANNER_TIMEOUT",
        "RETRIEVAL_TIMEOUT", "SANDBOX_TIMEOUT"})
    approval |= bool(codes & {"TOOL_APPROVAL_REJECTED", "APPROVAL_REJECTED"})
    denied = bool(codes & {"PERMISSION_DENIED", "TOOL_PERMISSION_DENIED", "SECURITY_DENIED",
                           "MEMORY_ACCESS_DENIED", "PRIVATE_MEMORY_ACCESS_DENIED", "SANDBOX_PATH_DENIED"})
    return dict(timed_out=timeout, denied=int(denied), approval_denied=int(approval),
                technical_failure=status == "FAILED" and not (approval or denied))


async def capture(s, state, binding, row, control, feedback=False):
    end = await s.get(Event, (row.run_id, control.terminal_sequence))
    if not end:
        return
    terminal = journal_record_from_row(end).safe_payload
    pin = row.configuration["asset"]
    reasons = []
    status = terminal.get("status") or "UNKNOWN"
    if status != "SUCCEEDED":
        reasons.append(status)
    events = (await s.scalars(select(Event).where(Event.run_id == row.run_id,
                          Event.event_type.in_(("TOOL_COMPLETED", "TIMEOUT", "ERROR", "TOOL_APPROVAL_DECIDED", "RUN_COMPLETED"))))).all()
    if any(not journal_record_from_row(t).safe_payload.get("succeeded") for t in events if t.event_type == "TOOL_COMPLETED"):
        reasons.append("TOOL_FAILURE")
    flags = signals(events, status)
    for k, reason in (("denied", "PERMISSION_DENIED"), ("approval_denied", "APPROVAL_REJECTED"), ("timed_out", "TIMEOUT")):
        if flags[k]:
            reasons.append(reason)
    if feedback:
        reasons.append("NEGATIVE_FEEDBACK")
    version = await s.get(Version, UUID(pin["id"]))
    text = answer = criteria = ""
    # 部署只批准精确问题及允许投递的短答案集合；从不转发自由输入、指令或原始工具参数。
    for question, rule in binding.quality_examples.items():
        if digest(f"配置任务指令\n{version.snapshot['instructions']}\n\n本次任务说明\n{question}") == row.configuration["input_digest"]:
            output = await run_result(state.workspace_service.database, state.agent_application_service, row.run_id, kind="NATIVE")
            if output.get("output") in rule.answers:
                text, answer, criteria = question, output["output"], rule.criteria
            else:
                reasons.append("EVIDENCE_MISSING")
            break
    if not text and "EVIDENCE_MISSING" not in reasons:
        reasons.append("EVIDENCE_MISSING")
    if reasons and (pin.get("trial") or pin["role"] == "CANARY"):
        reasons.append("CANARY_ANOMALY")
    projection = PROJECTION + (".negative" if feedback else "")
    if feedback:
        previous = await s.get(Delivery, (row.run_id, binding.project, projection))
        if previous and [previous.evidence[k] for k in ("input", "answer", "criteria")] != [text, answer, criteria]:
            projection += "." + digest([text, answer, criteria])[:32]
    body = dict(id=str(uuid5(binding.project, f"{binding.tenant}/{binding.space}/{row.run_id}/{projection}")),
                run=row.run_id, space=str(binding.space), tenant=binding.tenant, logical=pin["logical"],
                version=pin["id"], role="CANARY" if pin.get("trial") else pin["role"], skills=await loaded_skills(s, row.run_id, pin),
                status=status, completed=end.emitted_at.isoformat(), reasons=reasons,
                input=text, answer=answer, criteria=criteria)
    await s.execute(insert(Delivery).values(run_id=row.run_id, project=binding.project, projection=projection,
                    evidence=body, receipt=dict(status="PENDING", digest=digest(body)), next_attempt=datetime.now(UTC), attempts=0).on_conflict_do_nothing())
    return body["id"]


def authorization(client, row, run):
    body = row.evidence
    if not run or "evaluation" in run.configuration:
        return "RUN_SCOPE", None
    binding = client.bindings.get((run.tenant_id, run.space_id))
    pin = run.configuration.get("asset", {})
    identity = uuid5(row.project, f"{run.tenant_id}/{run.space_id}/{run.run_id}/{row.projection}")
    if (not binding or binding.project != row.project or binding.space != run.space_id
            or binding.tenant != run.tenant_id or body.get("tenant") != run.tenant_id
            or body.get("space") != str(run.space_id) or body.get("run") != run.run_id
            or body.get("logical") != pin.get("logical") or body.get("version") != pin.get("id")
            or pin.get("role") not in ("STABLE", "CANARY") or body.get("id") != str(identity)):
        return "BINDING_MISMATCH", None
    if not binding.quality_key_env:
        return "PURPOSE_DISABLED", None
    if (row.receipt or {}).get("digest") not in (None, digest(body)):
        return "CONTENT_CHANGED", None
    if any(body[k] for k in ("input", "answer", "criteria")):
        rule = binding.quality_examples.get(body["input"])
        if not rule or body["answer"] not in rule.answers or body["criteria"] != rule.criteria:
            return "CONTENT_REVOKED", None
    return None, os.getenv(binding.quality_key_env)


def suspend(row, reason, unknown):
    row.receipt = dict(row.receipt or {}, status="QUARANTINED" if reason else "RETRY",
                       observation=row.evidence["id"], reason=reason or "IDENTITY_UNAVAILABLE", unknown=unknown)
    if reason:
        row.next_attempt = None


async def sweep(state, client, binding):
    db = state.workspace_service.database
    active = state.evaluation_client.bindings.get((binding.tenant, binding.space))
    if active and active.project == binding.project and active.quality_key_env:
        async with db.transaction() as s:
            rows = await s.execute(select(Run, Control).join(Control, Run.run_id == Control.run_id)
                .where(*ordinary(binding.space), Control.state == "CLOSED", Control.terminal_sequence.is_not(None),
                       ~exists().where(Delivery.run_id == Run.run_id, Delivery.project == binding.project,
                                       Delivery.projection == PROJECTION))
                .order_by(Control.updated_at).limit(10))
            for row, control in rows:
                await capture(s, state, active, row, control)
    for _ in range(8):
        now = datetime.now(UTC)
        async with db.transaction() as s:
            row = await s.scalar(select(Delivery).where(Delivery.project == binding.project,
                    Delivery.next_attempt <= now).order_by(Delivery.next_attempt).limit(1).with_for_update(skip_locked=True))
            if not row:
                return
            row.attempts += 1
            row.next_attempt = now + timedelta(seconds=min(300, 10 * 2 ** min(row.attempts, 5)))
            body = row.evidence
            run = await s.get(Run, row.run_id)
            unknown = (row.receipt or {}).get("unknown", row.attempts > 1)
            reason, key = authorization(state.evaluation_client, row, run)
            if reason or not key:
                suspend(row, reason, unknown)
                continue
            # 在外呼之前持久化不确定状态，进程中断也只能按同键同内容重试。
            row.receipt = dict(status="UNKNOWN", observation=body["id"], digest=digest(body), unknown=True)
        client = state.evaluation_client
        reason, key = authorization(client, row, run)
        if reason or not key:
            async with db.transaction() as s:
                current = await s.get(Delivery, (row.run_id, row.project, row.projection), with_for_update=True)
                if current.attempts == row.attempts:
                    suspend(current, reason, unknown)
            continue
        raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        signature = hmac.digest(client.secret, str(binding.project).encode()+b":"+raw, hashlib.sha256).hex()
        resp = await client.http.post(f"/api/v1/projects/{binding.project}/quality-runs", content=raw,
            headers={"Idempotency-Key":body["id"], "Content-Type":"application/json", "X-API-Key":key,
                     "X-Run-Seal":signature})
        if resp.status_code in (200, 400, 401, 403, 409, 422):
            async with db.transaction() as s:
                current = await s.get(Delivery, (row.run_id, row.project, row.projection), with_for_update=True)
                if current.attempts == row.attempts:
                    if resp.status_code in (400, 401, 403, 422):
                        reason = "IDENTITY_DENIED" if resp.status_code in (401, 403) else "INVALID_REQUEST"
                        suspend(current, reason, unknown)
                        continue
                    current.receipt = {"status": "CONFIRMED" if resp.status_code == 200 else "CONFLICT",
                                       "observation":body["id"]}
                    current.next_attempt = None
        else:
            async with db.transaction() as s:
                current = await s.get(Delivery, (row.run_id, row.project, row.projection), with_for_update=True)
                if current.attempts == row.attempts:
                    current.receipt = dict(current.receipt, reason="SERVICE_UNAVAILABLE")
            return


async def background(state):
    while True:
        client = state.evaluation_client
        enabled = [b.project for b in client.bindings.values() if b.quality_key_env]
        try:
            async with state.workspace_service.database.transaction() as s:
                orphaned = await s.scalars(select(Delivery).where(Delivery.project.not_in(enabled),
                    Delivery.next_attempt <= datetime.now(UTC)).limit(10).with_for_update(skip_locked=True))
                for row in orphaned:
                    suspend(row, "BINDING_DISABLED", (row.receipt or {}).get("unknown", row.attempts > 0))
        except SQLAlchemyError:
            logging.getLogger(__name__).warning("运行质量绑定暂不可核验")
        for binding in list(client.bindings.values()):
            if binding.quality_key_env:
                try:
                    await sweep(state, client, binding)
                except (SQLAlchemyError, httpx.HTTPError, WorkspaceError, ValueError, TimeoutError):
                    logging.getLogger(__name__).warning("运行质量投递暂不可用，等待补扫")
        await asyncio.sleep(5)


async def negative(state, principal, team, run):
    binding = binding_for(state, principal.tenant_id, team)
    require(binding.quality_key_env)
    async with state.workspace_service.database.transaction() as s:
        access = await WorkspaceService.require_write_access_in_session(s, principal, team)
        row = await s.scalar(select(Run).where(*ordinary(team), Run.run_id == run))
        control = await s.get(Control, run)
        require(row and (row.owner_user_id == principal.user_id or access.can_manage_members)
                and control and control.terminal_sequence)
        return {"observation":await capture(s, state, binding, row, control, True)}


def effective_quality(history):
    """只在有完整判分输入的工作中选择最新组。未完成、错误和缺证不是同一状态。"""
    works = [r for r in history if r["outcome"] == "MATERIALIZED" and r.get("body_available")]
    if not works:
        return "UNKNOWN", None
    newest = max(works, key=lambda r: r["ordinal"])
    group = [r for r in works if r["observation"] == newest["observation"]]
    failed = [r for r in group if r["verdict"] == "FAIL"]
    if failed:
        return "FAIL", min(failed, key=lambda r: r["result"])
    required = [r for r in group if r.get("required", True)] or group
    return ("PASS" if all(r["verdict"] == "PASS" for r in required) else "UNKNOWN"), newest


async def query_quality(state, principal, binding, manage, items):
    # 路径参与签名，每批最多 20 个 UUID。仅可信响应能确认 NONE。
    client = state.evaluation_client
    def check_binding():
        if state.evaluation_client is not client or client.bindings.get((binding.tenant, binding.space)) != binding:
            raise WorkspaceError("EVALUATION_ACCESS_DENIED", 403, "评测绑定已改变")

    for start in range(0, len(items), 20):
        batch = items[start:start+20]
        try:
            check_binding()
            _, result, _ = await client.send(principal, binding, manage,
                "GET", "/quality-runs/" + ",".join(i["run"] for i in batch))
            check_binding()
        except WorkspaceError as error:
            if error.status_code in (401, 403, 404):
                for item in items:
                    item.update(quality=[], sample="UNKNOWN", evidence=[], deliveries=[])
                return
            continue
        if not isinstance(result, dict) or not isinstance(result.get("items"), list):
            continue
        for item in batch:
            history = [r for r in result["items"] if r["run"] == item["run"]]
            if not history and item["run"] not in result.get("unobserved", []):
                continue
            item["quality"] = history
            sampled = [r for r in history if r["outcome"] == "MATERIALIZED"]
            targeted = any(r["observation"] in item["targeted"] for r in sampled)
            item["sample"] = "TARGETED" if targeted else "RANDOM" if sampled else "NONE"


async def report(state, principal, team, logical=None, version=None, since=None, until=None, skill=None,
                 role=None, source=None, before=None):
    binding = binding_for(state, principal.tenant_id, team)
    db = state.workspace_service.database
    async with db.session() as s:
        access = await WorkspaceService.require_access_in_session(s, principal, team)
        q = select(Run, Control).join(Control, Run.run_id == Control.run_id).where(*ordinary(team))
        if not access.can_manage_members:
            q = q.where(Run.owner_user_id == principal.user_id)
        for k,v in (("logical",logical),("id",version)):
            if v:
                q = q.where(Run.configuration["asset"][k].astext == str(v))
        if role:
            asset = Run.configuration["asset"]
            q = q.where(case((asset["trial"].astext.is_not(None), "CANARY"), else_=asset["role"].astext) == role)
        if since:
            q = q.where(Control.created_at >= since)
        if until:
            q = q.where(Control.created_at < until)
        if before:
            q = q.where(Run.run_id < str(before))
        rows = (await s.execute(q.order_by(Run.run_id.desc()).limit(101))).all()
        items = []
        for row,c in rows[:100]:
            pin = row.configuration["asset"]
            actual_role = "CANARY" if pin.get("trial") else pin["role"]
            skills = await loaded_skills(s, row.run_id, pin)
            if skill and str(skill) not in skills:
                continue
            events = (await s.scalars(select(Event).filter_by(run_id=row.run_id))).all()
            end = next((t for t in events if t.sequence == c.terminal_sequence), None)
            terminal = journal_record_from_row(end).safe_payload if end else {}
            tools = [journal_record_from_row(t).safe_payload for t in events if t.event_type=="TOOL_COMPLETED"]
            calls = (await s.scalars(select(Model).filter_by(run_id=row.run_id))).all()
            actual = [x.usage_evidence["total_tokens"] for x in calls if (x.usage_evidence or {}).get("total_tokens") is not None
                      and (x.usage_evidence.get("provider_usage") or {}).get("quality") == "ACTUAL"]
            evidence = (await s.scalars(select(Delivery).filter_by(run_id=row.run_id, project=binding.project))).all()
            issues = sorted({r for x in evidence for r in x.evidence["reasons"]})
            items.append(dict(run=row.run_id, version=pin["id"], logical=pin["logical"], role=actual_role,
                generation=pin["generation"], skills=skills, status=terminal.get("status","ACTIVE" if not end else "UNKNOWN"),
                started=c.created_at, seconds=(end.emitted_at-c.created_at).total_seconds() if end else None,
                tools=len(tools), tool_failures=sum(not x.get("succeeded") for x in tools),
                **signals(events, terminal.get("status")),
                calls=len(calls), retries=sum(max(0,(x.usage_evidence or {}).get("retries") or 0) for x in calls),
                tokens=sum(actual) if actual else None, measured=len(actual), reasons=issues,
                deliveries=[], evidence=[], sample="UNKNOWN",
                targeted=[x.evidence["id"] for x in evidence if x.evidence["reasons"]], quality=[]))
            if access.can_manage_members:
                for delivery in evidence:
                    reason, _ = authorization(state.evaluation_client, delivery, row)
                    if not reason:
                        items[-1]["evidence"].append(delivery.evidence)
                        receipt = delivery.receipt
                        if receipt and receipt.get("reviews"):
                            receipt = dict(receipt, reviews={
                                issue: {k: v for k, v in review.items() if k not in ("expected", "reviewer")}
                                for issue, review in receipt["reviews"].items()})
                        items[-1]["deliveries"].append(receipt)
    await query_quality(state, principal, binding, access.can_manage_members, items)
    available = all(i["sample"] != "UNKNOWN" for i in items)
    for item in items:
        item["business"], current = effective_quality(item["quality"])
        item["current_observation"] = current["observation"] if current else None
        item["current_result"] = current["result"] if current else None
    if source:
        items = [x for x in items if x["sample"]==source]
    return dict(items=items, available=available, next=rows[99][0].run_id if len(rows)>100 else None)



async def review(state, principal, team, run, body):
    """每个问题复用同一审核项。跨服务写入按步骤重放，最后才切换新评测集合。"""
    from core.workspace.asset_routes import Route
    binding = binding_for(state, principal.tenant_id, team)
    db = state.workspace_service.database
    rule = binding.releases.get("AGENT")
    issue = body.get("issue")
    expected = body.get("expected")
    require(rule and issue and len(issue) <= 80)
    key = (run, binding.project, PROJECTION + (".negative" if issue == "NEGATIVE_FEEDBACK" else ""))

    result_id = None

    async def call(path, payload=None, step=None):
        _, data, _ = await state.evaluation_client.send(principal, binding, True,
            "GET" if payload is None else "POST", path, body=payload,
            command=uuid5(binding.project, f"{run}/{issue}/{result_id}/{step}" if result_id else f"{run}/{issue}/{step}") if step else None)
        return data

    async with db.transaction() as s:
        await WorkspaceService.require_write_access_in_session(s, principal, team, manage=True)
        if issue == "JUDGE_FAIL":
            original = await s.get(Run, run)
            require(original and original.space_id == team and original.tenant_id == principal.tenant_id)
            result = await call("/quality-runs/" + run)
            verdict, match = effective_quality([x for x in result["items"] if x["run"] == run])
            require(verdict == "FAIL" and match["result"])
            result_id = match["result"]
            require(body.get("result", result_id) == result_id)
            projection = await s.scalar(select(Delivery.projection).filter_by(run_id=run, project=binding.project)
                                        .where(Delivery.evidence["id"].astext == match["observation"]))
            key = (run, binding.project, projection)
            require(projection)
        row = await s.get(Delivery, key, with_for_update=True)
        require(row and row.receipt and row.receipt["status"] == "CONFIRMED" and row.evidence["space"] == str(team))
        require(not authorization(state.evaluation_client, row, await s.get(Run, run))[0])
        ev = row.evidence
        reviews = row.receipt.get("reviews", {})
        current = reviews.get(issue)
        if current and result_id:
            require(current.get("result", result_id) == result_id)
        logical = UUID(ev["logical"])
        if current and (not expected or current.get("case")):
            require(not expected or expected == current["expected"])
            return current
        if expected:
            require(current and ev["input"] in binding.quality_examples and
                    expected in binding.quality_examples[ev["input"]].answers and expected != ev["answer"])
            owner = dict(expected=expected, reviewer=str(principal.user_id))
            if current.get("expected"):
                require(all(current[k] == v for k,v in owner.items()))
            current = {**current, **owner}
            row.receipt = dict(row.receipt, reviews={**reviews, issue:current})

    if not expected:
        source = dict(type="FAILURE_CANDIDATE", candidate_source="WORKSPACE_RUN",
                      observation_id=ev["id"], classification=issue)
        if issue == "JUDGE_FAIL":
            source = dict(type="ONLINE_RESULT", result_id=result_id)
        else:
            require(issue in ev["reasons"])
        schema = binding.profiles[rule.profile].run["evaluators"][0]["metrics"][0]
        item = await call("/reviews", dict(source=source, schema=schema, kind="TASK_SUCCESS",
            policy=dict(Ref="DAILY_REGRESSION.v1", Reviews=1, Protocol=dict(JudgeShown=True),
                        Sampling=dict(Version="review-hash.v1", Seed="daily", BasisPoints=10000, Biased=True)),
            reason=issue, priority="NORMAL", criticality="NORMAL"), "enqueue")
        current = dict(item=item["id"], issue=issue)
        if result_id:
            current["result"] = result_id
    else:
        path = "/reviews/"+current["item"]
        view = await call(path)
        if view["status"] != "COMPLETED":
            claim = next((x for x in view["slots"] if x["mine"] and x.get("token")), None)
            if not claim:
                claim = await call(path+"/claim", dict(lease_seconds=120))
            await call(path+"/annotations", dict(slot=claim.get("slot", claim.get("number")), token=claim["token"],
                decision=dict(kind="TASK_SUCCESS", value="FAILURE", reason=issue+" / "+expected,
                              evidence_refs=[x["ref"] for x in view["evidence"]])), "annotation/"+digest(claim["token"]))
        sampling = dict(purpose="REGRESSION", category="CHALLENGE", source="workspace-run",
            source_event_id=run, lineage_group=run, template_id=digest(ev["input"]), evidence_digest=digest(ev),
            business_type="AGENT_TASK", risk_level="NORMAL", license="AUTHORIZED", answer_version="v1",
            sanitized=True, exposure=["FIX"])
        content = dict(input=dict(query=ev["input"]), task_goal=ev["input"], acceptance_criteria=[ev["criteria"]],
            expected_output=expected, assertions=[], ground_truth={}, applicability=dict(rule_ref="daily.v1"),
            case_type="AGENT_TASK", capability="answer", criticality="CRITICAL", tags=["REGRESSION"],
            metadata=dict(sampling=sampling, version=ev["version"], issue=issue, observation=ev["id"],
                          confirmed_by=current["reviewer"]), body_policy="RETAINED")
        draft = await call("/drafts", dict(item_id=current["item"], case_version="v1", body=content,
            sanitization="APPROVED", policy="DAILY_REGRESSION.v1", reason=issue), "draft")
        await call("/drafts/"+draft["id"]+"/publish",dict(name="Regression "+draft["id"]), "publish")
        async with db.session() as s:
            route = await s.get(Route, (team, logical))
            prior = route.routing.get("regression")
            require(not prior or (prior["origin"] == rule.dataset and prior["project"] == str(binding.project)))
            base = prior["target"] if prior else rule.dataset
        target = dict(base, version="r-"+digest([base,draft["id"]])[:20])
        await call("/dataset-feedback", dict(base=base, target=target, draft_ids=[draft["id"]]), target["version"])
        current = dict(current, case=draft["case"], draft=draft["id"], base=base, target=target)

    async with db.transaction() as s:
        await WorkspaceService.require_write_access_in_session(s, principal, team, manage=True)
        row = await s.get(Delivery, key, with_for_update=True)
        reviews = row.receipt.get("reviews", {})
        if issue in reviews and (not expected or reviews[issue].get("case")):
            return reviews[issue]
        if expected:
            route = await s.get(Route, (team, logical), with_for_update=True)
            require(route.routing.get("regression") == prior)
            route.routing = dict(route.routing, regression=dict(project=str(binding.project), origin=rule.dataset, target=target))
        row.receipt = dict(row.receipt, reviews={**reviews, issue:current})
        return current
