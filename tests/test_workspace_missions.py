from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from core.agent_platform import missions as ms
from core.incidents.service import IncidentService
from core.workspace.configuration import WorkspaceConfiguration
from core.workspace.contracts import AgentConfig, GraphPublication
from core.workspace.service import WorkspaceService, WorkspaceError
from tests.test_stage6_wp2_ownership import _create_user, _principal


async def prepare(db, **options):
    owner = _principal(await _create_user(db, ("USER",)), "USER")
    space = (await WorkspaceService(db).list_spaces(owner))[0].space.id
    ci = IncidentService(db)
    instance, _ = await ci.create_scenario(owner, "stale_case_input", str(uuid4()))
    app = SimpleNamespace(workspace_text_agent=lambda *args: SimpleNamespace(
        agent_id="core_router", agent_version="builtin-1", allowed_tools=["task_evidence_line"]))
    config = WorkspaceConfiguration(db, app, None, {})
    agent = await config.save_agent(owner, space, AgentConfig(name="CI", instructions="提取证据",
        base_agent_id="core_router", base_agent_version="builtin-1"))
    graph = GraphPublication(kind="GRAPH", name="CI", workflow_id=uuid4(), goal="核验 CI 失败",
        targets=[dict(config_id=agent["id"], revision=1, contains=k) for k in ("FAIL","CASE")],
        graph=dict(visits=2, nodes=[dict(key="failure", kind="agent", agent="a1", default=dict(target="context")),
            dict(key="context", kind="agent", agent="a2", default=dict(target="SUCCESS"))]))
    publication = await config.publish_graph(owner, space, graph)
    until = datetime.now(UTC)+timedelta(hours=1)
    body = ms.CreateMission(request_id=uuid4(), instance_id=instance.instance_id, workflow_id=graph.workflow_id,
        version=publication["version"], deadline_at=until, grant_until=until, consent=True, **options)
    async with db.transaction() as s:
        m = await ms.create(s, owner, space, body)
    return owner, space, body, m.mission_id


@pytest.mark.asyncio
async def test_lifecycle(clean_database):
    db = clean_database
    owner, space, body, key = await prepare(db)
    outsider = _principal(await _create_user(db, ("USER",)), "USER")
    async with db.transaction() as s:
        m = await ms.create(s, owner, space, body)
        assert m.mission_id == key
        assert (await ms.authority(s, m)).user_id == owner.user_id
        with pytest.raises(WorkspaceError, match="MISSION_CONFLICT"):
            await ms.create(s, owner, space, body.model_copy(update={"interval_seconds": 6}))
        with pytest.raises(WorkspaceError):
            await ms.owned(s, outsider, space, key)
        with pytest.raises(WorkspaceError):
            await ms.owned(s, owner, uuid4(), key)
        m.definition_version = 2
        with pytest.raises(WorkspaceError, match="UNKNOWN_DEFINITION"):
            await ms.authority(s, m)
        m.definition_version = 1
    for rev, action in enumerate(["pause","resume","revoke","cancel"], 1):
        async with db.transaction() as s:
            await ms.manage(s, owner, space, key, action, rev)
    async with db.transaction() as s:
        with pytest.raises(WorkspaceError, match="MISSION_STALE"):
            await ms.manage(s, owner, space, key, "resume", 5)
        assert len(list(await s.scalars(select(ms.Event)))) == 5


async def native(db, tmp_path, monkeypatch):
    import tests.test_runtime_adapter as fixture
    from dataclasses import replace
    from core.agent_platform.evidence_tool import EvidenceLineTool
    from core.agent_platform.workflow import WorkflowService
    from core.persistence.repositories.workflows import WorkflowRepository
    from tests.test_workspace_execution import AuthorizationService, ModelAdapterResponse, server

    original = fixture.assembly

    async def assembly(*args, **kwargs):
        return await original(*args, tools=[EvidenceLineTool()], **kwargs)

    monkeypatch.setattr(fixture, "assembly", assembly)
    texts = ["FAIL TLV_INPUT_REVISION_STALE", "CASE case-tlv-report env-report"]
    app, _, factory, model, _ = await fixture._native_application(db, tmp_path, [
        ModelAdapterResponse(t, finish_reason="stop", tool_call_count=0) for t in texts])
    factory._router.model_profiles = tuple(replace(p, request_counting_mode="BOUNDED_ESTIMATE",
        request_counting_version="utf8-byte-upper-bound.v1", request_framing_bound=64,
        request_message_framing_bound=16, output_accounting_contract="bounded-visible-output.v1")
        for p in factory._router.model_profiles)
    svc = factory.services
    return WorkflowService(WorkflowRepository(db), {}, app, AuthorizationService(db),
        server.RunExecutionSupervisor(), svc.run_registry, svc.admission_gate), model


@pytest.mark.asyncio
async def test_atomic_handoff(clean_database, tmp_path, monkeypatch):
    from core.agent_platform import mission_execution as ex, task_loop
    db = clean_database
    owner, space, body, key = await prepare(db)
    service, model = await native(db, tmp_path, monkeypatch)
    try:
        async with db.transaction() as s:
            m = await ms.owned(s, owner, space, key, True)
            c = await ex.reserve(s, m, dict(incident="synthetic", digest="a"*64, error="TLV_INPUT_REVISION_STALE"), "event")
        with pytest.raises(RuntimeError, match="ROLLBACK"):
            async with db.transaction() as s:
                m = await ms.owned(s, owner, space, key, True)
                await ex.attach(s, service, m, await ex.active(s, m))
                raise RuntimeError("ROLLBACK")
        async with db.transaction() as s:
            assert not await s.scalar(select(ex.WorkflowRunRow))
            m = await ms.owned(s, owner, space, key, True)
            c = await ex.active(s, m)
            task = await ex.attach(s, service, m, c)
            assert (await ex.attach(s, service, m, c)).workflow_run_id == task.workflow_run_id
            p = await ms.authority(s, m)
        with pytest.raises(WorkspaceError, match="MISSION_TASK_BOUND"):
            await task_loop.launch(service, owner, space, ex.request(m, c))
        await service._start(task.workflow_run_id, p, task_loop=True)
        await service._workers[task.workflow_run_id]
        async with db.transaction() as s:
            m = await ms.owned(s, owner, space, key, True)
            c = await ex.active(s, m)
            task = await s.get(ex.WorkflowRunRow, c.child_task_id)
            assert task.status == "SUCCEEDED", (task.reason, len(model.requests))
            assert await ex.settle(s, m, c, task)
            assert not await ex.settle(s, m, c, task)
            assert m.spent["models"] == m.spent["tools"] == len(model.requests) == 2
            assert m.spent["total_tokens"] and not any(m.reserved.values())
    finally:
        await service.close()
        await service._supervisor.close()


@pytest.mark.asyncio
async def test_delegation_budget_and_revocation(clean_database, tmp_path, monkeypatch):
    from core.agent_platform import mission_execution as ex, task_loop
    from core.workspace.contracts import TaskCommand
    db = clean_database
    service, model = await native(db, tmp_path, monkeypatch)
    try:
        for models in (1, 2):
            owner, space, body, key = await prepare(db, limits={"models": models, "output_tokens": 4096})
            async with db.transaction() as s:
                m = await ms.owned(s, owner, space, key, True)
                c = await ex.reserve(s, m, dict(incident="x", digest="a"*64, error="STALE"), "event")
                if models == 1:
                    assert c is None and m.reason_code == "MISSION_BUDGET"
                    continue
                task = await ex.attach(s, service, m, c)
                assert task.checkpoint["totals"]["output_tokens"] == 4096
                revision = m.revision
            with pytest.raises(WorkspaceError, match="MISSION_TASK_BOUND"):
                await task_loop.command(service, owner, space, task.workflow_run_id, "resume",
                    TaskCommand(request_id=uuid4(), revision=task.revision, visit=0, digest=task.definition_digest))
            async with db.transaction() as s:
                await ms.manage(s, owner, space, key, "revoke", revision)
            async with db.transaction() as s:
                with pytest.raises(WorkspaceError):
                    await ex.guard_child(s, task)
            assert not model.requests
    finally:
        await service.close()
        await service._supervisor.close()


@pytest.mark.asyncio
async def test_schedule_and_retest(clean_database, tmp_path, monkeypatch):
    import asyncio
    from core.agent_platform import mission_scheduler as schedule
    from core.incidents import operations, verification
    from core.incidents.contracts import ConfirmAction, VerificationIntent
    from tests.test_ci_incident_resolution import action_body
    db = clean_database
    owner, space, body, key = await prepare(db)
    ci = IncidentService(db)
    service, model = await native(db, tmp_path, monkeypatch)
    worker = schedule.MissionScheduler(db, service)

    async def status():
        async with db.session() as s:
            return (await s.get(ms.Mission, key)).status

    try:
        tickets = await asyncio.gather(schedule.claim(db, "a"), schedule.claim(db, "b"))
        ticket, = tickets[0]+tickets[1]
        await schedule.advance(db, service, ticket)
        assert await status() == "WAITING"
        with pytest.raises(schedule.StaleClaim):
            await schedule.advance(db, service, ticket)
        execution, incident, _ = await ci.execute(owner, str(body.instance_id), str(uuid4()))
        assert execution.outcome == "FAIL"
        assert await worker.tick() == 1
        assert await status() == "RUNNING"
        await worker.tick()
        await asyncio.gather(*list(service._workers.values()))
        await asyncio.sleep(3.1)
        await worker.tick()
        await worker.tick()
        assert await status() == "WAITING" and len(model.requests) == 2
        assert not service._workers and not service._supervisor._tasks
        draft = await operations.create_action(ci, owner, incident.incident_id, action_body("REFRESH_CASE_INPUT"))
        await operations.confirm_action(ci, owner, incident.incident_id, draft["action_id"],
            ConfirmAction(confirmed=True, preview_digest=draft["preview_digest"]))
        await ci.execute(owner, str(body.instance_id), str(uuid4()))
        await worker.tick()
        assert await status() == "WAITING"
        await verification.create_verification(ci, owner, incident.incident_id,
            VerificationIntent(request_id=uuid4(), mode="SINGLE", case_ids=[execution.case_id], expected_state_revision=2))
        await worker.tick()
        assert await status() == "COMPLETED" and not await worker.tick()
        async with db.session() as s:
            assert len(list(await s.scalars(select(ms.Inbox)))) == 4
            assert len(list(await s.scalars(select(ms.Cycle)))) == 1
    finally:
        await service.close()
        await service._supervisor.close()


@pytest.mark.asyncio
async def test_inbox_reconciliation_and_control(clean_database):
    from core.agent_platform import mission_scheduler as schedule, mission_ci
    from core.ci_simulation.models import ScenarioInstanceRow
    db = clean_database
    owner, space, body, key = await prepare(db)
    ci = IncidentService(db)
    await ci.execute(owner, str(body.instance_id), str(uuid4()))
    async with db.transaction() as s:
        second = await ms.create(s, owner, space, body.model_copy(update={"request_id": uuid4()}))
        instance = await s.get(ScenarioInstanceRow, str(body.instance_id))
        args = (s, instance, "EXECUTION", "id", datetime.now(UTC))
        assert await mission_ci.record(*args, {})
        assert not await mission_ci.record(*args, {})
        assert await mission_ci.record(*args, {}, source="second")
        with pytest.raises(WorkspaceError, match="EVENT_CONFLICT"):
            await mission_ci.record(*args, {"different": True})
    tickets = await schedule.claim(db, "first")
    assert len(tickets) == 2
    for ticket in tickets:
        await schedule.advance(db, None, ticket)
    async with db.transaction() as s:
        cycles = list(await s.scalars(select(ms.Cycle)))
        assert len(cycles) == 2 and len({c.action_key for c in cycles}) == 1
        assert len(list(await s.scalars(select(ms.Event).where(ms.Event.source_event_pk.is_not(None))))) == 6
    tickets = await schedule.claim(db, "stale")
    for ticket in tickets:
        async with db.transaction() as s:
            m = await s.get(ms.Mission, ticket[0])
            await ms.manage(s, owner, space, m.mission_id, "cancel" if ticket[0] == second.mission_id else "pause", m.revision)
        with pytest.raises(schedule.StaleClaim):
            await schedule.advance(db, None, ticket)
    for ticket in await schedule.claim(db, "cleanup"):
        await schedule.advance(db, None, ticket)
    async with db.session() as s:
        assert all(not any(m.reserved.values()) for m in await s.scalars(select(ms.Mission)))


@pytest.mark.asyncio
async def test_deadline_and_missing_delivery(clean_database, monkeypatch):
    import asyncio
    from core.agent_platform import mission_scheduler as schedule, mission_ci
    db = clean_database
    owner, space, body, key = await prepare(db, interval_seconds=5)
    ci = IncidentService(db)
    async with db.transaction() as s:
        until = datetime.now(UTC)+timedelta(seconds=1)
        short = await ms.create(s, owner, space, body.model_copy(update={
            "request_id":uuid4(), "deadline_at":until, "grant_until":until}))
    worker = schedule.MissionScheduler(db, None)
    await worker.tick()

    async def missed(*args):
        pass

    with monkeypatch.context() as patch:
        patch.setattr(mission_ci, "record", missed)
        await ci.execute(owner, str(body.instance_id), str(uuid4()))
    await asyncio.sleep(5.1)
    restarted = schedule.MissionScheduler(db, None)
    await restarted.tick()
    async with db.transaction() as s:
        assert not await s.scalar(select(ms.Inbox))
        assert (await s.get(ms.Mission, short.mission_id)).status == "EXPIRED"
        m = await s.get(ms.Mission, key)
        assert m.status == "RUNNING" and m.spent["checks"] == 1
        assert m.reserved["children"] == 1


@pytest.mark.asyncio
async def test_cancel_during_native_claim(clean_database, tmp_path, monkeypatch):
    import asyncio
    from core.agent_platform import mission_scheduler as schedule, mission_execution as ex
    from core.runtime.run_control import DurableRunControlService
    db = clean_database
    owner, space, body, key = await prepare(db)
    await IncidentService(db).execute(owner, str(body.instance_id), str(uuid4()))
    service, model = await native(db, tmp_path, monkeypatch)
    worker = schedule.MissionScheduler(db, service)
    admitted, proceed = asyncio.Event(), asyncio.Event()
    original = DurableRunControlService.claim

    async def hold(*args, **kwargs):
        result = await original(*args, **kwargs)
        admitted.set()
        await proceed.wait()
        return result

    monkeypatch.setattr(DurableRunControlService, "claim", hold)
    try:
        await worker.tick()
        await worker.tick()
        await asyncio.wait_for(admitted.wait(), 8)
        async with db.transaction() as s:
            m = await ms.owned(s, owner, space, key, True)
            c = await ex.active(s, m)
            await ms.manage(s, owner, space, key, "cancel", m.revision)
        await worker.tick()
        async with db.session() as s:
            m = await s.get(ms.Mission, key)
            task = await s.get(ex.WorkflowRunRow, c.child_task_id)
            assert m.status == "CANCELLED" and task.status == "CANCELLING"
            assert m.reserved == {**dict.fromkeys(m.limits, 0), **c.budget_reservation}
            with pytest.raises(WorkspaceError):
                await ex.operation_guard(db, task.checkpoint["pending"]["run_id"])()
        proceed.set()
        await asyncio.gather(*list(service._workers.values()), return_exceptions=True)
        assert not model.requests
    finally:
        proceed.set()
        await service.close()
        await service._supervisor.close()


@pytest.mark.asyncio
async def test_late_commit_and_pending_event(clean_database):
    from core.agent_platform import mission_scheduler as schedule, mission_ci
    from core.ci_simulation.models import ScenarioInstanceRow
    from core.persistence.errors import PersistenceError
    db = clean_database
    owner, space, body, key = await prepare(db)
    worker = schedule.MissionScheduler(db, None)
    async with db.transaction() as delayed:
        instance = await delayed.get(ScenarioInstanceRow, str(body.instance_id))
        old = await mission_ci.record(delayed, instance, "EXECUTION", "early", instance.created_at, {})
        async with db.transaction() as other:
            await mission_ci.record(other, instance, "EXECUTION", "new", datetime.now(UTC), {})
        await worker.tick()
        async with db.session() as s:
            m = await s.get(ms.Mission, key)
            assert m.status == "WAITING" and m.spent["wakes"] == 1
    assert await worker.tick() == 1
    async with db.session() as s:
        assert (await s.get(ms.Mission, key)).spent["wakes"] == 1
        assert await s.scalar(select(ms.Event).filter_by(source_event_pk=old))
    ci = IncidentService(db)
    await ci.execute(owner, str(body.instance_id), str(uuid4()))
    await worker.tick()
    await ci.execute(owner, str(body.instance_id), str(uuid4()))
    async with db.session() as s:
        m = await s.get(ms.Mission, key)
        assert m.status == "RUNNING" and await s.scalar(mission_ci.unmatched(m))
    with pytest.raises(PersistenceError, match="INTEGRITY"):
        async with db.transaction() as s:
            m = await s.get(ms.Mission, key)
            m.reserved = dict(m.reserved, children=m.limits["children"]+1)
    with pytest.raises(PersistenceError, match="INTEGRITY"):
        async with db.transaction() as s:
            c = await s.scalar(select(ms.Cycle))
            s.add(ms.Cycle(cycle_id=uuid4(), mission_id=key, cycle_no=2, action_key="distinct",
                wake_key="new", request_id=uuid4(), action_kind=c.action_kind, intent_status="INTENT",
                child_kind=c.child_kind, control_epoch=1, grant_version=1, request_fingerprint=c.request_fingerprint,
                budget_reservation=c.budget_reservation, settlement_status="RESERVED", evidence_ref=c.evidence_ref))


@pytest.mark.asyncio
async def test_user_and_config_drift(clean_database):
    from core.agent_platform import mission_scheduler as schedule
    from core.workspace.contracts import AgentUpdate
    db = clean_database
    worker = schedule.MissionScheduler(db, None)
    for change in ("user", "binding"):
        owner, space, body, key = await prepare(db)
        if change == "user":
            async with db.transaction() as s:
                user = await s.get(ms.UserRow, owner.user_id)
                user.disabled_at = datetime.now(UTC)
        else:
            app = SimpleNamespace(workspace_text_agent=lambda *args: None)
            config = WorkspaceConfiguration(db, app, None, {})
            async with db.session() as s:
                agent = await s.scalar(select(ms.WorkspaceAgentRow).filter_by(space_id=space))
            await config.save_agent(owner, space, AgentUpdate(name="CI", instructions="已变更",
                base_agent_id="core_router", base_agent_version="builtin-1", expected_revision=1), agent.id)
        await worker.tick()
        async with db.session() as s:
            m = await s.get(ms.Mission, key)
            assert m.status == "BLOCKED" and m.reason_code in ("OWNER_REVOKED","MISSION_AGENT_DENIED")
            assert m.current_cycle_no == 0


@pytest.mark.asyncio
async def test_retest_progress_with_saturated_active_cycles(clean_database, tmp_path, monkeypatch):
    from core.agent_platform import mission_scheduler as schedule, mission_ci
    from core.incidents import operations, verification
    from core.incidents.contracts import ConfirmAction, VerificationIntent
    from tests.test_ci_incident_resolution import action_body
    from tests.test_workspace_execution import server

    db = clean_database
    ci = IncidentService(db)
    owner, space, body, _ = await prepare(db)
    await ci.execute(owner, str(body.instance_id), str(uuid4()))
    async with db.transaction() as s:
        for _ in range(31):
            await ms.create(s, owner, space, body.model_copy(update={"request_id": uuid4()}))
    service, model = await native(db, tmp_path, monkeypatch)
    service._supervisor = server.RunExecutionSupervisor(max_active_runs=1)
    slot = await service._supervisor.try_acquire_slot()
    try:
        tickets = await schedule.claim(db, "a") + await schedule.claim(db, "b")
        assert len(tickets) == 32
        for ticket in tickets:
            await schedule.advance(db, service, ticket)
        owner, _, body, key = await prepare(db)
        execution, incident, _ = await ci.execute(owner, str(body.instance_id), str(uuid4()))
        draft = await operations.create_action(ci, owner, incident.incident_id, action_body("REFRESH_CASE_INPUT"))
        await operations.confirm_action(ci, owner, incident.incident_id, draft["action_id"],
            ConfirmAction(confirmed=True, preview_digest=draft["preview_digest"]))
        await verification.create_verification(ci, owner, incident.incident_id,
            VerificationIntent(request_id=uuid4(), mode="SINGLE", case_ids=[execution.case_id], expected_state_revision=2))
        assert await schedule.MissionScheduler(db, service).tick() == 16
        async with db.session() as s:
            target = await s.get(ms.Mission, key)
            assert target.status == "COMPLETED" and not await s.scalar(mission_ci.unmatched(target))
            assert len(list(await s.scalars(select(ms.Cycle).where(ms.Cycle.child_task_id.is_not(None))))) == 15
        assert not model.requests
    finally:
        service._supervisor.release_slot(slot)
        await service.close()
        await service._supervisor.close()
