"""只按独立有效结果结算，模型结论不能补全证据。"""
from uuid import uuid4

import pytest
from pydantic import ValidationError

from core.agent_platform.missions import SignalWait
from core.agent_platform.signal_ci import verdict
from core.workspace.contracts import EvidenceTask


def test_regression_requires_exact_complete_result():
    scope = dict(job=1, build="b"*64, case="rx/gain/1", resource=1)
    item = dict(Unit=8, Attempt=6, Report="a"*64, Case=scope["case"], Resource=1, Ordinal=0,
                Settled=True, Outcome="PASS", Build=scope["build"], Version="fix@"+scope["build"])
    page = dict(Planned=1, Unknown=0, Revision="c"*64, Status="COMPLETED", Job=2, Next=0, Items=[item])
    assert verdict(scope, 2, page) == "VERIFIED"
    assert verdict(scope, 1, dict(page, Job=1)) == "INCOMPLETE"
    for change in (dict(Items=[]), dict(Unknown=1), dict(Next=1), dict(Job=3), dict(Planned=2)):
        assert verdict(scope, 2, dict(page, **change)) == "INCOMPLETE"
    for change in (dict(Version="other"), dict(Build="a"*64), dict(Resource=2),
                   dict(Attempt=0), dict(Case="tx/gain/1"), dict(Report="")):
        assert verdict(scope, 2, dict(page, Items=[dict(item, **change)])) == "MISMATCH"
    for state, expected in (("SKIPPED", "INCOMPLETE"), ("FAIL", "FAILED")):
        assert verdict(scope, 2, dict(page, Items=[dict(item, Outcome=state)], model="PASS")) == expected
    assert verdict(scope, 2, dict(page, Items=[dict(item, Settled=False)])) == "UNSETTLED"


def test_no_unattended_connector_or_dynamic_write():
    for contract, field in ((SignalWait, "connector"), (EvidenceTask, "tools")):
        with pytest.raises(ValidationError) as exc:
            contract.model_validate({"request_id": uuid4(), field: ["submit_job"]})
        assert any(e["loc"] == (field,) and e["type"] == "extra_forbidden" for e in exc.value.errors())


@pytest.mark.asyncio
async def test_signal_due_without_hint(clean_database, monkeypatch):
    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from core.agent_platform import mission_scheduler as scheduler, missions as ms, signal_ci
    from core.workspace.service import WorkspaceService, WorkspaceError
    from tests.test_stage6_wp2_ownership import _create_user, _principal

    db = clean_database
    owner = _principal(await _create_user(db, ("USER",)), "USER")
    space = (await WorkspaceService(db).list_spaces(owner))[0].space.id
    until = datetime.now(UTC)+timedelta(hours=48)
    body = SignalWait(request_id=uuid4(), investigation=uuid4(), resource=1, case="rx/gain/1",
                      build="b"*64, interval_seconds=5, deadline_at=until, grant_until=until, consent=True)
    scope = dict(instance_id=str(body.investigation), server="ci", build=body.build, resource=1, case=body.case)
    monkeypatch.setattr(signal_ci, "scope_for", AsyncMock(return_value=scope))
    monkeypatch.setattr(signal_ci, "source", AsyncMock())
    monkeypatch.setattr(signal_ci, "released", AsyncMock(side_effect=[False, True, True]))
    service = SimpleNamespace(workspace_mcp=SimpleNamespace(configs={"ci": object()}))
    async with db.transaction() as s:
        key = (await ms.create(s, owner, space, body)).mission_id
        with pytest.raises(WorkspaceError, match="CI_MISSION_EXISTS"):
            await ms.create(s, owner, space, body.model_copy(update={"request_id": uuid4()}))
    ticket, = await scheduler.claim(db, "timer")
    await scheduler.advance(db, service, ticket)
    assert not await scheduler.claim(db, "early")
    await asyncio.sleep(5.1)
    due, = await scheduler.claim(db, "timer")
    with pytest.raises(scheduler.StaleClaim):
        await scheduler.advance(db, service, ticket)
    await scheduler.advance(db, service, due)
    async with db.session() as s:
        m = await s.get(ms.Mission, key)
        assert m.current_cycle_no == 1 and m.reason_code == "PENDING_APPROVAL"
    from core.workspace.mission_http import ReleaseHint
    async with db.transaction() as s:
        m = await s.get(ms.Mission, key)
        event = ReleaseHint(event_id=uuid4(), build=body.build)
        assert not (await signal_ci.hint(s, m, event))["duplicate"]
        assert (await signal_ci.hint(s, m, event))["duplicate"]
    wake, = await scheduler.claim(db, "hint")
    await scheduler.advance(db, service, wake)
    async with db.session() as s:
        m = await s.get(ms.Mission, key)
        assert m.current_cycle_no == 1 and m.reason_code == "PENDING_APPROVAL"


@pytest.mark.asyncio
async def test_signal_asset_guard_precedes_transport(monkeypatch):
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock
    from core.runtime.execution_aggregate import canonical_payload_digest as digest
    from mcp import streamable_http as http, taskmesh_operations as ops
    from mcp.config import McpServerConfig

    config = McpServerConfig("ci", "", endpoint="http://127.0.0.1:8612/mcp",
                             deployment_id="lab", taskmesh_version="1.0.0")
    name = "get_ci_evidence"
    tool = dict(server="ci", name=name, local="ci_read", schema="original", description=digest("read"),
                deployment=config.asset_deployment("taskmesh", "1.0.0"), endpoint=digest(config.endpoint))
    client = http.StreamableHttpDiscoveryClient(server_config=config, connect_timeout_seconds=1,
                                                request_timeout_seconds=1)
    import asyncio
    client._slots = asyncio.Semaphore(config.max_in_flight)
    description = NS(remote_name=name, input_schema_digest="changed", description="read")
    peer = NS(initialize=AsyncMock(return_value=NS(server_name="taskmesh", server_version="1.0.0")),
              list_tools=AsyncMock(return_value=[description]), call_tool=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(http, "_AuthorizedCallClient", lambda **_: peer)
    scope = dict(tenant_id="tenant", space_id="team", user_id="user")
    payload = dict(tool=name, scope=scope, arguments=dict(job_id=1), deployment_id="lab")
    monkeypatch.setattr(ops, "_binding", AsyncMock(return_value=(payload, ("CLIENT", "USER"))))
    active = {"ci_read"}

    async def guard(local):
        if local not in active:
            raise PermissionError(local)

    run = NS(asset_guard=guard, asset_mcp={"ci_read":tool}, durable_lease=object(),
             durable_execution_repository=NS(database=object()), run_id="run")
    async def invoke():
        await ops.execute(client, None, NS(run_context=run), name, "original", 2, 1024)
    with pytest.raises(http.McpProtocolError, match="remote_tool_schema_changed"):
        await invoke()
    description.input_schema_digest = "original"
    tool["deployment"]["id"] = "other"
    with pytest.raises(http.McpProtocolError, match="remote_deployment_changed"):
        await invoke()
    tool["deployment"]["id"] = "lab"

    async def revoke():
        active.clear()
        return [description]

    peer.list_tools.side_effect = revoke
    with pytest.raises(PermissionError):
        await invoke()
    peer.call_tool.assert_not_awaited()
    await client.close()
