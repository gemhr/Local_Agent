"""真实 PostgreSQL 中的个人 Connector 执行、重连和取消事务。"""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from core.auth import AuthError
from core.persistence.models import PersonalRuntimeDeliveryRow, PersonalRuntimeOperationRow
from core.persistence.repositories.external_runs import ExternalRunRepository
from core.runtime.client_event_feed import PostgresClientEventFeed
from core.runtime.execution_aggregate import canonical_payload_digest
from core.workspace.configuration import WorkspaceConfiguration
from core.workspace.contracts import AgentConfig, AgentTask
from core.workspace.personal_runtime_devices import PersonalRuntimeDevices
from core.workspace.personal_runtime_dispatch import PersonalRuntimeDispatch
from core.workspace.personal_runtime_protocol import CancelObserved, DshProfile, Identity, OpenCodeProfile, Receipt, Result
from core.workspace.service import WorkspaceError
from core.workspace.tasks import WorkspaceTasks
from tests.test_personal_runtime_devices import _account


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["OPENCODE", "DSH"])
@pytest.mark.parametrize("reenable", [False, True])
async def test_personal_dispatch_grant_restart_result_and_cancel(clean_database, harness, monkeypatch, reenable):
    database = clean_database
    owner, space = await _account(database, "USER")
    approval = "sha256:" + "a" * 64 if harness == "DSH" else None
    devices = PersonalRuntimeDevices(database, dsh_allowed_image=approval)
    pairing = await devices.create(owner, space, "device", harness)
    device_id = pairing["device"]["id"]
    paired = await devices.pair("Bearer " + pairing["pairing_code"], harness)
    auth = "Bearer " + paired["credential"]
    enabled = await devices.manage(owner, space, device_id, "enable")
    application = SimpleNamespace(
        workspace_text_agent=lambda *_: SimpleNamespace(agent_id="core_router", agent_version="v1"),
        runtime_kind=lambda _: "NATIVE",
    )
    config = WorkspaceConfiguration(database, application, None, {})
    agent = await config.save_agent(owner, space, AgentConfig(
        name="personal", instructions="owner", base_agent_id="core_router", base_agent_version="v1",
        personal_runtime={"device_id": device_id, "harness": harness, "revision": enabled["revision"]},
    ))
    feed = PostgresClientEventFeed(database)
    runs = ExternalRunRepository(database, feed)
    dispatch = PersonalRuntimeDispatch(database, devices, runs, dsh_allowed_image=approval)
    tasks = WorkspaceTasks(database, application, None, None, None, SimpleNamespace(accepts_new_runs=True),
                           personal_dispatch=dispatch)
    task = AgentTask(kind="AGENT", request_id=uuid4(), config_id=agent["id"], expected_revision=agent["revision"],
                     runtime_kind=harness, timeout_seconds=60, input="hello")
    with pytest.raises(WorkspaceError, match="PERSONAL_RUNTIME_OFFLINE"):
        await tasks.launch_agent(owner, space, task)

    if harness == "DSH":
        profile = DshProfile(harness="DSH", version="0.2.2rc2", image=approval, workspace_generation="a" * 64)
        wrong = profile.model_copy(update={"image": "sha256:" + "f" * 64})
        with pytest.raises(AuthError, match="PERSONAL_RUNTIME_INVALID_PROFILE"):
            await devices.connect(auth, profile=wrong)
    else:
        profile = OpenCodeProfile(harness="OPENCODE", version="1.18.26", provider="deepseek", model="deepseek-flash")
    presence = await devices.connect(auth, profile=profile)
    generation = presence["generation"]
    first = await tasks.launch_agent(owner, space, task)
    assert first == await tasks.launch_agent(owner, space, task)
    with pytest.raises(WorkspaceError, match="PERSONAL_RUNTIME_BUSY"):
        await tasks.launch_agent(owner, space, task.model_copy(update={"request_id": uuid4()}))
    if harness == "OPENCODE":
        monkeypatch.setattr("core.workspace.personal_runtime_dispatch.MAX_ACTIVE_OPERATIONS", 1)
        other, other_space = await _account(database, "ADMIN")
        other_pairing = await devices.create(other, other_space, "other", harness)
        other_id = other_pairing["device"]["id"]
        other_key = await devices.pair("Bearer " + other_pairing["pairing_code"], harness)
        other_device = await devices.manage(other, other_space, other_id, "enable")
        await devices.connect("Bearer " + other_key["credential"], profile=profile)
        other_agent = await config.save_agent(other, other_space, AgentConfig(
            name="other", instructions="other", base_agent_id="core_router", base_agent_version="v1",
            personal_runtime={"device_id": other_id, "harness": harness, "revision": other_device["revision"]},
        ))
        with pytest.raises(WorkspaceError, match="PERSONAL_RUNTIME_QUEUE_FULL"):
            await tasks.launch_agent(other, other_space, task.model_copy(update={
                "request_id": uuid4(), "config_id": other_agent["id"], "expected_revision": other_agent["revision"],
            }))

    async def no_limits(_):
        pass

    delivery = await dispatch.poll(auth, generation, no_limits)
    assert delivery.kind == "START" and str(delivery.run_id) == first["run_id"]
    assert delivery == await dispatch.poll(auth, generation, no_limits)
    assert delivery.digest == canonical_payload_digest(delivery.request)
    receipt = Receipt(delivery_id=delivery.id, digest=delivery.digest, generation=generation)
    with pytest.raises(WorkspaceError, match="PERSONAL_RUNTIME_COMMAND_CONFLICT"):
        await dispatch.receive(auth, receipt, "grant", no_limits)
    await dispatch.receive(auth, receipt, "ack", no_limits)
    await dispatch.receive(auth, receipt, "grant", no_limits)
    with pytest.raises(WorkspaceError, match="PERSONAL_RUNTIME_COMMAND_CONFLICT"):
        await dispatch.receive(auth, receipt, "grant", no_limits)
    identity = ({"session_id": f"session-{uuid4()}", "user_message_id": str(uuid4())}
                if harness == "DSH" else {"session_id": "ses_original", "user_message_id": "msg_input"})
    await dispatch.receive(auth, Identity(**receipt.model_dump(), **identity), "bound", no_limits)

    dispatch = PersonalRuntimeDispatch(database, devices, runs, dsh_allowed_image=approval)
    if reenable:
        await devices.manage(owner, space, device_id, "disable")
        await dispatch.reconcile()
        with pytest.raises(AuthError):
            await dispatch._next(auth, generation)
        await devices.manage(owner, space, device_id, "enable")
        drift = {"model": "other"} if harness == "OPENCODE" else {"workspace_generation": "b" * 64}
        wrong = await devices.connect(auth, profile=profile.model_copy(update=drift))
        assert await dispatch._next(auth, wrong["generation"]) is None
        monkeypatch.setattr("core.workspace.personal_runtime_dispatch.MAX_DELIVERIES", 2)
        for _ in range(6):
            epoch = (await devices.connect(auth, profile=profile))["generation"]
            control = await dispatch._next(auth, epoch)
            assert control.kind == "QUERY" and control.request is None
            assert control == await dispatch._next(auth, epoch)
            assert (control.operation_id, control.run_id, control.digest) == (
                delivery.operation_id, delivery.run_id, delivery.digest,
            )
    newer = (await devices.connect(auth, profile=profile))["generation"]
    with pytest.raises(WorkspaceError, match="PERSONAL_RUNTIME_STALE_GENERATION"):
        await dispatch.receive(auth, receipt, "unknown", no_limits)
    query = await dispatch.poll(auth, newer, no_limits)
    assert query.kind == "QUERY" and query.operation_id == delivery.operation_id and query.id != delivery.id
    assert query.request is None
    query_receipt = Receipt(delivery_id=query.id, digest=query.digest, generation=newer)
    await dispatch.receive(auth, query_receipt, "ack", no_limits)
    await dispatch.receive(auth, query_receipt, "unknown", no_limits)
    assert (await runs.get(first["run_id"])).observation_state == "UNKNOWN"

    if reenable:
        with pytest.raises(WorkspaceError, match="COMMAND_CONFLICT"):
            await dispatch.receive(auth, query_receipt, "grant", no_limits)
        with pytest.raises(WorkspaceError, match="COMMAND_CONFLICT"):
            await dispatch.receive(auth, query_receipt.model_copy(update={"digest": "0" * 64}), "ack", no_limits)
        if harness == "OPENCODE":
            other_auth = "Bearer " + other_key["credential"]
            other_epoch = (await devices.connect(other_auth, profile=profile))["generation"]
            with pytest.raises(WorkspaceError, match="COMMAND_CONFLICT"):
                await dispatch.receive(other_auth, query_receipt.model_copy(update={"generation": other_epoch}), "ack", no_limits)
            race, connected, cancelled = await asyncio.gather(
                dispatch._next(auth, newer), devices.connect(auth, profile=profile),
                dispatch.cancel(first["run_id"]), return_exceptions=True,
            )
            assert cancelled is True
            if isinstance(race, WorkspaceError):
                assert race.code == "PERSONAL_RUNTIME_STALE_GENERATION"
            else:
                assert race.kind in ("QUERY", "CANCEL") and race.request is None
        else:
            await devices.manage(owner, space, device_id, "disable")
            assert await dispatch.cancel(first["run_id"])
            await devices.manage(owner, space, device_id, "enable")
            connected = await devices.connect(auth, profile=profile)
        newer = connected["generation"]
        with pytest.raises(WorkspaceError, match="STALE_GENERATION"):
            await dispatch.receive(auth, query_receipt, "ack", no_limits)
    else:
        assert await dispatch.cancel(first["run_id"])
    cancel = await dispatch.poll(auth, newer, no_limits)
    assert cancel.kind == "CANCEL" and cancel.request is None
    assert cancel == await dispatch._next(auth, newer)
    cancel_receipt = Receipt(delivery_id=cancel.id, digest=cancel.digest, generation=newer)
    await dispatch.receive(auth, cancel_receipt, "ack", no_limits)
    await dispatch.receive(auth, CancelObserved(**cancel_receipt.model_dump(), status="ACCEPTED"), "cancel_observed", no_limits)
    assert (await runs.get(first["run_id"])).terminal_status is None
    facts = {**identity, "assistant_message_id": "msg_output" if harness == "OPENCODE" else None,
             "status": "ABORTED", "text": None}
    if harness == "DSH":
        facts["dsh_turn"] = {
            "session_id": identity["session_id"], "message_id": identity["user_message_id"],
            "turn": 1, "input_seq": 0, "assistant_seq": None, "terminal_seq": 2, "model_steps": 1, "retry_events": 0,
        }
    result = Result(**cancel_receipt.model_dump(), **facts,
                    result_digest=canonical_payload_digest({"digest": cancel.digest, **facts}))
    assert await dispatch.receive(auth, result, "result", no_limits) == {"settled": True}
    assert await dispatch.receive(auth, result, "result", no_limits) == {"settled": True}
    assert (await runs.get(first["run_id"])).terminal_status == "CANCELLED"
    events = await feed.read_after(first["run_id"], 0, 50)
    assert sum(item.event_type == "run.cancelled" for item in events) == 1

    if reenable:
        async with database.session() as session:
            op = await session.get(PersonalRuntimeOperationRow, delivery.operation_id)
            assert op.binding_revision == delivery.revision < cancel.revision
            assert op.request == delivery.request and op.digest == delivery.digest and op.released_at
            rows = await session.scalars(select(PersonalRuntimeDeliveryRow).where(
                PersonalRuntimeDeliveryRow.operation_id == op.id,
            ))
            assert sorted((r.kind, r.id) for r in rows) == [("CANCEL", cancel.id), ("START", delivery.id)]
        await devices.manage(owner, space, device_id, "revoke")
        with pytest.raises(AuthError):
            await dispatch.receive(auth, result, "result", no_limits)
        with pytest.raises(WorkspaceError, match="REVOKED"):
            await devices.manage(owner, space, device_id, "enable")
        return

    second = await tasks.launch_agent(owner, space, task.model_copy(update={"request_id": uuid4()}))
    ungranted = await dispatch.poll(auth, newer, no_limits)
    ungranted_receipt = Receipt(delivery_id=ungranted.id, digest=ungranted.digest, generation=newer)
    await dispatch.receive(auth, ungranted_receipt, "ack", no_limits)
    await dispatch.cancel(second["run_id"])
    assert (await runs.get(second["run_id"])).terminal_status == "CANCELLED"
    with pytest.raises(WorkspaceError, match="PERSONAL_RUNTIME_COMMAND_CONFLICT"):
        await dispatch.receive(auth, ungranted_receipt, "grant", no_limits)
    if harness == "OPENCODE":
        expires = await tasks.launch_agent(owner, space, task.model_copy(update={"request_id": uuid4(), "timeout_seconds": 1}))
        await asyncio.sleep(1.05)
        await dispatch.reconcile()
        expired = await runs.get(expires["run_id"])
        assert expired.terminal_status == "FAILED" and expired.error_code == "DEADLINE_EXCEEDED"
        waiter = asyncio.create_task(dispatch.poll(auth, newer, no_limits))
        try:
            async with asyncio.timeout(2):
                while device_id not in dispatch._polls:
                    await asyncio.sleep(.01)
            with pytest.raises(WorkspaceError, match="PERSONAL_RUNTIME_POLL_ACTIVE"):
                await dispatch.poll(auth, newer, no_limits)
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
    await devices.manage(owner, space, device_id, "revoke")
    with pytest.raises(AuthError, match="PERSONAL_RUNTIME_INVALID_CREDENTIAL"):
        await dispatch.poll(auth, newer, no_limits)
