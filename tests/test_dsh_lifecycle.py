"""DSH 控制及资源事实的定向回归，使用真实外部 Run 仓储。"""

import asyncio
from dataclasses import replace
import json
from uuid import uuid4

import pytest

from core.agent_platform import dsh_container
from core.agent_platform.application import AgentApplicationError
from core.agent_platform.contracts import AgentDefinition, AgentRegistration
from core.agent_platform.dsh_container import DshContainer
from core.agent_platform.registry import AgentRegistrationBundle, compile_agent_catalog
from core.agent_platform.runtime_adapter import DshTurnEvidence, ExecutionResult
from core.persistence.models import ExternalRunRow
from core.runtime.cancellation import CancellationReason, CancellationSource
from core.runtime.state import RunStatus, StopReason
from tests.test_dsh_runtime_adapter import dsh_case


@pytest.mark.asyncio
@pytest.mark.parametrize("deadline", [False, True])
async def test_dsh_stop_during_container_creation_stays_before_dispatch(dsh_case, monkeypatch, deadline):
    app, request, context, runs, feed, registry, _ = dsh_case
    adapter = app._runtime_instances[request.runtime_instance_id]
    creating = asyncio.Event()
    stopped = []

    async def start(ref, _):
        ref.daemon_id = "test-daemon"
        await runs.bind_dsh_resource(ref.run_id, ref.name, "daemon_id", ref.daemon_id)
        creating.set()
        await asyncio.Future()

    async def remove(ref, *, check_owner):
        stopped.append(ref)
        return "ABSENT"

    monkeypatch.setattr(adapter, "_start", start)
    monkeypatch.setattr("core.agent_platform.dsh_runtime_adapter.remove_container", remove)
    if deadline:
        request = replace(request, timeout_seconds=.3)
    job = asyncio.create_task(app.execute(request, memory_access_context=context))
    await asyncio.wait_for(creating.wait(), 3)
    if not deadline:
        assert await runs.request_dsh_cancel(request.run_id)
        assert registry.cancel(request.run_id, CancellationReason.REQUEST_CANCELLED)
    result = await asyncio.wait_for(job, 5)
    row = await runs.get(request.run_id)
    assert row.user_message_id is None and row.dsh_resource["observed"] == "ABSENT"
    assert len(stopped) == 1 and registry.get(request.run_id) is None
    events = [event.event_type for event in await feed.read_after(request.run_id, 0)]
    if deadline:
        assert result.status is RunStatus.FAILED and result.stop_reason is StopReason.DEADLINE_EXCEEDED
        assert row.cancel_reason is None and events == ["run.started", "run.failed"]
    else:
        assert result.status is RunStatus.CANCELLED and row.cancel_reason == "REQUEST_CANCELLED"
        assert events == ["run.started", "run.progress", "run.cancelled"]


@pytest.mark.asyncio
async def test_unconfirmed_dsh_cleanup_limits_new_runs_and_preserves_unknown(dsh_case, monkeypatch):
    app, request, context, runs, feed, registry, host = dsh_case
    adapter = app._runtime_instances[request.runtime_instance_id]
    process = host("hold")

    async def start(ref, _):
        ref.daemon_id = "test-daemon"
        await runs.bind_dsh_resource(ref.run_id, ref.name, "daemon_id", ref.daemon_id)
        return process

    cleanup = "UNCONFIRMED"

    async def remove(_, *, check_owner):
        return cleanup

    monkeypatch.setattr(adapter, "_start", start)
    monkeypatch.setattr("core.agent_platform.dsh_runtime_adapter.remove_container", remove)
    with pytest.raises(AgentApplicationError, match="DSH_RESULT_UNKNOWN"):
        await app.execute(replace(request, timeout_seconds=.5), memory_access_context=context)
    row = await runs.get(request.run_id)
    assert row.observation_state == "UNKNOWN" and row.user_message_id == process.message_id
    assert row.dsh_resource["state"] == "UNCONFIRMED" and registry.get(request.run_id) is None
    failure = (await feed.read_after(request.run_id, 0))[-1]
    assert failure.event_type == "run.observation_lost" and failure.payload["reason"] == "REQUEST_DEADLINE_EXCEEDED"
    late = ExecutionResult(
        row.run_id, row.trace_id, row.session_id, request.agent_id, None, None, None,
        RunStatus.SUCCEEDED, StopReason.COMPLETED, None, "", "late result",
        output_disposition="NOT_REQUIRED",
        dsh_turn=DshTurnEvidence(row.external_session_id, row.user_message_id, 1, 1, 2, 3, 1, 0),
    )
    with pytest.raises(AgentApplicationError, match="DSH_RESULT_UNKNOWN"):
        await app._finish_dsh(late)
    assert (await runs.get(request.run_id)).dsh_confirmed_result is None
    assert (await feed.read_after(request.run_id, 0))[-1].cursor == failure.cursor
    with pytest.raises(AgentApplicationError, match="DSH_RESOURCE_CLEANUP_PENDING"):
        await app.execute(replace(request, run_id=str(uuid4())), memory_access_context=context)
    cleanup = "ABSENT"
    await adapter.cancel_detached(row)
    row = await runs.get(request.run_id)
    assert row.observation_state == "UNKNOWN" and row.dsh_resource["state"] == "REMOVED"
    with pytest.raises(AgentApplicationError, match="RUN_ALREADY_ACCEPTED"):
        await app.execute(request, memory_access_context=context)
    assert process.prompts == [request.input]


@pytest.mark.asyncio
async def test_verified_dsh_completion_wins_without_conflicting_terminal(dsh_case, monkeypatch):
    app, request, context, runs, feed, registry, host = dsh_case
    adapter = app._runtime_instances[request.runtime_instance_id]
    host("completed")
    wait_commit = asyncio.Event()
    outcome_ready = asyncio.Event()
    original_close = adapter._close

    async def close(*args):
        await original_close(*args)
        outcome_ready.set()
        await wait_commit.wait()

    monkeypatch.setattr(adapter, "_close", close)
    job = asyncio.create_task(app.execute(request, memory_access_context=context))
    try:
        await asyncio.wait_for(outcome_ready.wait(), 3)
        assert await runs.request_dsh_cancel(request.run_id)
        assert registry.cancel(request.run_id, CancellationReason.REQUEST_CANCELLED)
        assert await runs.request_dsh_cancel(request.run_id)
    finally:
        wait_commit.set()
    result = await asyncio.wait_for(job, 5)
    assert result.status is RunStatus.SUCCEEDED
    assert not await runs.request_dsh_cancel(request.run_id)
    late = replace(result, status=RunStatus.FAILED, stop_reason=StopReason.DEADLINE_EXCEEDED, output=None)
    projected = await app._finish_dsh(late)
    assert projected.status is RunStatus.SUCCEEDED and projected.output == result.output
    assert projected.dsh_turn == result.dsh_turn
    events = [event.event_type for event in await feed.read_after(request.run_id, 0)]
    assert events.count("run.completed") == 1 and "run.failed" not in events


@pytest.mark.asyncio
async def test_dsh_rejects_required_native_capability_before_admission(dsh_case):
    app, request, context, runs, _, _, host = dsh_case
    definition = AgentDefinition(
        "core_router", "v1", "测试", "测试", "测试",
        capabilities=frozenset({"native_token_budget"}),
    )
    app._registry = compile_agent_catalog(AgentRegistrationBundle(
        registrations=(AgentRegistration(definition),),
    )).agent_registry
    process = host("completed")
    with pytest.raises(AgentApplicationError, match="DSH_CAPABILITY_UNAVAILABLE"):
        await app.execute(request, memory_access_context=context)
    assert not process.prompts and await runs.get(request.run_id) is None


@pytest.mark.asyncio
async def test_docker_cleanup_requires_daemon_and_container_identity(monkeypatch):
    ref = DshContainer("run", "localagent-dsh-run-" + "1" * 32, "sha256:" + "a" * 64, "b" * 64, "test-daemon")
    steps = []
    daemon = b"wrong-daemon"

    async def docker(*args, until):
        steps.append(args[:2])
        if args[0] == "info":
            return daemon
        if args[1] == "ls":
            return b"b" * 64
        assert args[1] == "inspect"
        return json.dumps({
            "Id": ref.container_id, "Name": "/" + ref.name, "Image": ref.image,
            "State": {"Status": "running"},
            "Config": {"Labels": {"localagent.dsh.run": "different", "localagent.dsh.resource": ref.name}},
        }).encode()

    monkeypatch.setattr(dsh_container, "_docker", docker)
    assert await dsh_container.remove_container(ref) == "UNCONFIRMED"
    assert len(steps) == 1
    daemon = b"test-daemon"
    assert await dsh_container.remove_container(ref) == "UNCONFIRMED"
    assert ("container", "rm") not in steps


@pytest.mark.asyncio
async def test_expired_dsh_write_is_rejected_synchronously(dsh_case, monkeypatch):
    app, request, _, _, _, _, host = dsh_case
    adapter = app._runtime_instances[request.runtime_instance_id]
    process = host("completed")
    write_started = []

    async def check_owner(**kwargs):
        pytest.fail("expired Run must stop before the ownership check")

    monkeypatch.setattr(adapter, "_check_owner", check_owner)
    with pytest.raises(TimeoutError):
        await adapter._send(
            process, {"text": "expired"}, asyncio.get_running_loop().time() - 1,
            CancellationSource(), on_write=lambda: write_started.append(True),
        )
    assert process.session is None and process.prompts == [] and write_started == []


@pytest.mark.asyncio
async def test_dsh_owner_check_survives_cancelled_waiter_and_drains_before_close(dsh_case):
    app, request, _, _, _, _, _ = dsh_case
    adapter = app._runtime_instances[request.runtime_instance_id]
    entered = asyncio.Event()
    release = asyncio.Event()
    order = []

    class OwnerConnection:
        async def scalar(self, statement):
            entered.set()
            await release.wait()
            order.append("checked")
            return 42

        async def close(self):
            order.append("closed")

    adapter._owner_connection = OwnerConnection()
    adapter._owner_pid = 42
    waiter = asyncio.create_task(adapter._check_owner())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert adapter._owner_check_task is not None and not adapter._owner_check_task.done()
    finally:
        closing = asyncio.create_task(adapter.close())
        try:
            await asyncio.sleep(0)
            assert not closing.done() and not order
        finally:
            release.set()
            await asyncio.wait_for(closing, 3)
    assert order == ["checked", "closed"]
    assert adapter._owner_check_task is None and not adapter._owner_lost


@pytest.mark.asyncio
async def test_legacy_empty_resource_observation_requires_new_evidence(dsh_case, clean_database, monkeypatch):
    app, request, context, runs, _, _, host = dsh_case
    adapter = app._runtime_instances[request.runtime_instance_id]
    host("completed")
    confirmed = await app.execute(request, memory_access_context=context)
    async with clean_database.transaction() as session:
        row = await session.get(ExternalRunRow, request.run_id)
        # 0054 旧记录只保存了空查询结果，没有创建证据或容器 ID。
        resource = {key: value for key, value in row.dsh_resource.items() if key != "create_started"}
        row.dsh_resource = {**resource, "daemon_id": "test-daemon", "state": "REMOVED", "observed": "ABSENT"}

    async def empty_docker(*args, until):
        if args[0] == "info":
            return b"test-daemon"
        assert args[:2] == ("container", "ls")
        return b""

    monkeypatch.setattr(dsh_container, "_docker", empty_docker)
    row, = await runs.recoverable_dsh_runs()
    await adapter._recover(row)
    after = await runs.get(row.run_id)
    assert after.dsh_resource["state"] == "UNCONFIRMED"
    assert after.terminal_status == "SUCCEEDED" and after.dsh_confirmed_result["body"] == confirmed.output
    with pytest.raises(AgentApplicationError, match="DSH_RESOURCE_CLEANUP_PENDING"):
        await app.execute(replace(request, run_id=str(uuid4())), memory_access_context=context)
