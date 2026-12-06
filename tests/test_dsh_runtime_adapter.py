import asyncio
from contextlib import aclosing
from dataclasses import replace
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.agent_platform.application import AgentApplicationError, ExecutionRequest
from core.agent_platform.contracts import AgentDefinition, AgentRegistration
from core.agent_platform.dsh_host.host import Turn
from core.agent_platform.dsh_runtime_adapter import DshRuntimeAdapter
from core.agent_platform.registry import AgentRegistrationBundle, compile_agent_catalog
from core.auth import AuthError
from core.persistence.repositories.external_runs import ExternalRunConflict, ExternalRunRepository
from core.runtime.client_event_feed import PostgresClientEventFeed
from core.runtime.memory_scope import MemoryAccessContext
from core.runtime.run_registry import RunRegistry
from core.runtime.state import RunStatus
from core.settings import Settings, SettingsValidationError, _env_dsh_instance
from tests.test_opencode_runtime_adapter import _application


BODY = '{"case_id":"DSH-DEMO-001","total_cents":2175}'


class ScriptedHost:
    def __init__(self, behavior):
        self.behavior = behavior
        self.stdin = self
        self.stdout = asyncio.StreamReader()
        self.done = asyncio.Event()
        self.returncode = None
        self.session = None
        self.message_id = str(uuid4())
        self.prompts = []

    def frame(self, kind, **fields):
        self.stdout.feed_data(json.dumps({"kind": kind, **fields}).encode() + b"\n")

    def write(self, data):
        value = json.loads(data)
        if self.session is None:
            self.session = value["session_id"]
            if self.behavior == "unavailable":
                self.frame("unavailable")
                self.close()
            else:
                self.frame("ready", session_id=self.session, sdk="0.2.2rc2", runtime="0.2.2rc2")
            return
        self.prompts.append(value["text"])
        if self.behavior == "lost_receipt":
            self.close()
            return
        self.frame("accepted", session_id=self.session, message_id=self.message_id)
        self.frame("tool", name="read", phase="call", seq=15)
        self.frame("tool", name="read", phase="completed", seq=16)
        if self.behavior == "hold":
            return
        if self.behavior != "missing_terminal":
            reference = {
                "session_id": self.session if self.behavior != "wrong_session" else "other",
                "message_id": self.message_id, "turn": 1, "input_seq": 8, "assistant_seq": 19,
                "terminal_seq": 21, "model_steps": 2, "retry_events": 0,
            }
            body = {"missing_body": None, "invalid_business": "{}"}.get(self.behavior, BODY)
            self.frame("confirmed", evidence=reference, body=body)
        self.close()

    async def drain(self):
        pass

    def close(self):
        if self.returncode is None:
            self.returncode = 0
            self.stdout.feed_eof()
            self.done.set()

    async def wait(self):
        await self.done.wait()
        return self.returncode


@pytest.fixture
def dsh_case(clean_database, monkeypatch):
    owner = uuid4()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-test-only")
    monkeypatch.setenv("LOCAL_AGENT_DSH_INSTANCE", json.dumps({
        "instance_id": "dsh-probe", "image_id": "sha256:" + "a" * 64, "workspace_volume": "localagent-dsh-fixture",
        "credential_env": "DEEPSEEK_API_KEY", "allowed_principals": [{"tenant_id": "test", "user_id": str(owner)}],
    }))
    instance = _env_dsh_instance()
    context = MemoryAccessContext("test", str(owner), "core_router", "fixture")
    feed = PostgresClientEventFeed(clean_database)
    runs = ExternalRunRepository(clean_database, feed)
    registry = RunRegistry()
    adapter = DshRuntimeAdapter(instance, runs=runs, run_registry=registry)
    application = _application((instance.instance_id, adapter), external_runs=runs)

    def host(behavior):
        process = ScriptedHost(behavior)

        async def start(*_):
            return process

        monkeypatch.setattr(adapter, "_start", start)
        return process

    request = ExecutionRequest("core_router", "test prompt", "fixture", str(uuid4()), runtime_instance_id=instance.instance_id)
    return application, request, context, runs, feed, registry, host


@pytest.mark.asyncio
async def test_dsh_stream_commits_bound_result_and_feed_once(dsh_case):
    app, request, context, runs, feed, registry, host = dsh_case
    process = host("completed")
    events = [event async for event in app.stream(request, memory_access_context=context)]
    assert app.runtime_kind(request.runtime_instance_id) == "DSH"
    assert [(event.kind, event.control_delta or event.output_delta) for event in events] == [
        ("started", None), ("control_delta", "tool.read.call"), ("control_delta", "tool.read.completed"),
        ("output_delta", BODY), ("terminal", None),
    ]
    assert events[-1].status is RunStatus.SUCCEEDED and process.done.is_set()
    row = await runs.get(request.run_id)
    assert (row.runtime_kind, row.external_session_id, row.user_message_id, row.terminal_status) == (
        "DSH", process.session, process.message_id, "SUCCEEDED",
    )
    assert row.dsh_confirmed_result["body"] == BODY
    assert row.dsh_confirmed_result["sha256"] == sha256(BODY.encode()).hexdigest()
    assert row.dsh_confirmed_result["terminal_seq"] == 21
    persisted = await feed.read_after(request.run_id, 0)
    assert [event.event_type for event in persisted][-2:] == ["output.delta", "run.completed"]
    with pytest.raises(ExternalRunConflict):
        await runs.dispatch(request.run_id)
    with pytest.raises(AgentApplicationError, match="RUN_ALREADY_ACCEPTED"):
        await app.execute(request, memory_access_context=context)
    assert process.prompts == [request.input] and registry.get(request.run_id) is None


@pytest.mark.asyncio
async def test_dsh_execute_confirms_only_schema_valid_output(dsh_case):
    app, request, context, runs, feed, _, host = dsh_case
    definition = AgentDefinition(
        agent_id="core_router", agent_version="v1", display_name="DSH fixture",
        role="处理合成任务", instructions="输出 JSON。",
        output_schema={"type": "object", "required": ["case_id", "total_cents"]},
    )
    app._registry = compile_agent_catalog(AgentRegistrationBundle(
        registrations=(AgentRegistration(definition),),
    )).agent_registry
    host("completed")
    result = await app.execute(request, memory_access_context=context)
    assert result.business_output_valid is True and result.output == BODY
    assert (await runs.get(request.run_id)).dsh_confirmed_result["output_disposition"] == "ACCEPTED"

    request = replace(request, run_id=str(uuid4()))
    host("invalid_business")
    result = await app.execute(request, memory_access_context=context)
    assert result.status is RunStatus.FAILED and result.error_code == "BUSINESS_OUTPUT_INVALID"
    row = await runs.get(request.run_id)
    assert row.terminal_status == "FAILED" and row.dsh_confirmed_result is None
    events = [item.event_type for item in await feed.read_after(request.run_id, 0)]
    assert events[0] == "run.started" and events[-1] == "run.failed"
    assert set(events[1:-1]) == {"run.progress"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("behavior", "error", "state", "has_receipt"),
    [
        ("unavailable", "DSH_INSTALLATION_UNAVAILABLE", "TERMINAL", False),
        ("lost_receipt", "DSH_RESULT_UNKNOWN", "UNKNOWN", False),
        ("wrong_session", "DSH_RESULT_UNKNOWN", "UNKNOWN", True),
        ("missing_terminal", "DSH_RESULT_UNKNOWN", "UNKNOWN", True),
        ("missing_body", "DSH_RESULT_UNKNOWN", "UNKNOWN", True),
        ("hold", "DSH_RESULT_UNKNOWN", "UNKNOWN", True),
    ],
)
async def test_dsh_missing_confirmation_stays_bound_without_retry(dsh_case, behavior, error, state, has_receipt):
    app, request, context, runs, _, registry, host = dsh_case
    process = host(behavior)
    if behavior == "hold":
        request = replace(request, timeout_seconds=1)
    with pytest.raises(AgentApplicationError, match=error):
        await app.execute(request, memory_access_context=context)
    row = await runs.get(request.run_id)
    assert row.observation_state == state and row.error_code == error and row.dsh_confirmed_result is None
    assert (row.user_message_id == process.message_id) is has_receipt
    assert row.terminal_status == ("FAILED" if state == "TERMINAL" else None)
    assert process.prompts == ([] if behavior == "unavailable" else [request.input])
    assert process.done.is_set() and registry.get(request.run_id) is None


@pytest.mark.asyncio
async def test_dsh_closing_stream_after_dispatch_releases_handle_and_marks_unknown(dsh_case):
    app, request, context, runs, _, registry, host = dsh_case
    process = host("hold")
    async with aclosing(app.stream(request, memory_access_context=context)) as stream:
        assert (await anext(stream)).kind == "started"
        assert (await anext(stream)).control_delta == "tool.read.call"
    assert process.done.is_set() and registry.get(request.run_id) is None
    row = await runs.get(request.run_id)
    assert row.observation_state == "UNKNOWN" and row.user_message_id == process.message_id


@pytest.mark.asyncio
async def test_dsh_rejects_untrusted_configuration_principal_and_native_agent(dsh_case, monkeypatch):
    app, request, context, runs, _, _, host = dsh_case
    process = host("completed")
    grant = replace(context, user_id=str(uuid4()))
    with pytest.raises(AgentApplicationError, match="AUTHORIZATION_FORBIDDEN"):
        await app.execute(request, memory_access_context=grant)
    native = AgentDefinition(
        agent_id="ci_execution_status", agent_version="v1", display_name="Native fixture",
        role="确定性状态查询", instructions="查询 CI 状态。",
    )
    app._registry = compile_agent_catalog(AgentRegistrationBundle(
        registrations=(AgentRegistration(native),),
    )).agent_registry
    with pytest.raises(AgentApplicationError, match="RUNTIME_INSTANCE_UNAVAILABLE"):
        await app.execute(replace(request, agent_id="ci_execution_status"), memory_access_context=context)
    assert await runs.get(request.run_id) is None and not process.prompts
    monkeypatch.setenv("LOCAL_AGENT_DSH_INSTANCE", json.dumps({"image_id": "latest", "workspace_volume": "C:/"}))
    with pytest.raises(SettingsValidationError, match="INVALID_TRUSTED_TARGET"):
        _env_dsh_instance()


@pytest.mark.asyncio
async def test_dsh_volume_is_bound_to_one_configured_tenant(clean_database, monkeypatch):
    users = [uuid4(), uuid4()]
    config = {
        "instance_id": "dsh-fixture", "image_id": "sha256:" + "a" * 64,
        "workspace_volume": "localagent-dsh-fixture", "credential_env": "DEEPSEEK_API_KEY",
    }

    def set_grants(grants):
        monkeypatch.setenv("LOCAL_AGENT_DSH_INSTANCE", json.dumps({**config, "allowed_principals": [
            {"tenant_id": tenant, "user_id": str(user)} for tenant, user in grants
        ]}))

    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-test-only")
    runs = ExternalRunRepository(clean_database, PostgresClientEventFeed(clean_database))
    registry = RunRegistry()
    set_grants([("tenant-a", users[0])])
    single = DshRuntimeAdapter(Settings.load().dsh_instance, runs=runs, run_registry=registry)
    set_grants([("tenant-a", user) for user in users])
    instance = Settings.load().dsh_instance
    adapter = DshRuntimeAdapter(instance, runs=runs, run_registry=registry)
    assert instance.tenant_id == "tenant-a" and adapter.target_digest == single.target_digest
    app = _application((instance.instance_id, adapter), external_runs=runs)
    hosts = []

    async def start(*_):
        host = ScriptedHost("completed")
        hosts.append(host)
        return host

    monkeypatch.setattr(adapter, "_start", start)
    query = ExecutionRequest("core_router", "synthetic", "fixture", runtime_instance_id=instance.instance_id)
    for tenant, user in (("tenant-b", users[0]), ("tenant-a", uuid4())):
        with pytest.raises(AuthError) as denied:
            adapter.require_workflow_access(SimpleNamespace(tenant_id=tenant, user_id=user))
        assert denied.value.status_code == 403 and denied.value.code == "AUTHORIZATION_FORBIDDEN"
        request = replace(query, run_id=str(uuid4()))
        with pytest.raises(AgentApplicationError, match="AUTHORIZATION_FORBIDDEN"):
            await app.execute(request, memory_access_context=MemoryAccessContext(tenant, str(user), "core_router", "fixture"))
        assert await runs.get(request.run_id) is None
    assert hosts == []

    for user in users:
        adapter.require_workflow_access(SimpleNamespace(tenant_id="tenant-a", user_id=user))
        request = replace(query, run_id=str(uuid4()))
        result = await app.execute(
            request, memory_access_context=MemoryAccessContext("tenant-a", str(user), "core_router", "fixture"),
        )
        assert result.status is RunStatus.SUCCEEDED
    assert [host.prompts for host in hosts] == [[query.input], [query.input]]

    set_grants([("tenant-a", users[0]), ("tenant-b", users[1])])
    with pytest.raises(SettingsValidationError, match="MULTIPLE_WORKSPACE_TENANTS"):
        Settings.load()
    set_grants([])
    with pytest.raises(SettingsValidationError, match="INVALID_TRUSTED_TARGET"):
        Settings.load()
    set_grants([("tenant-b", users[0])])
    different_owner = DshRuntimeAdapter(Settings.load().dsh_instance, runs=runs, run_registry=registry)
    assert different_owner.target_digest != adapter.target_digest


def test_sdk_turn_rejects_foreign_session_or_turn():
    session = f"session-{uuid4()}"
    message = str(uuid4())
    turn = Turn(session)
    turn.bind(message)

    def event(kind, seq, data, owner=session):
        return SimpleNamespace(method="session.event", payload={
            "sessionId": owner, "event": {"type": kind, "seq": seq, "data": data},
        })

    with pytest.raises(ValueError, match="unexpected SDK Session"):
        turn.observe(event("turn/start", 0, {"turn": 1}, owner=f"session-{uuid4()}"))
    turn.observe(event("agent/inbox/spliced", 0, {"inserted": [{"id": message}]}))
    turn.observe(event("turn/start", 1, {"turn": 1}))
    turn.observe(event("user/message", 2, {"id": message, "source": {"kind": "user"}}))
    with pytest.raises(ValueError, match="event outside the bound Turn"):
        turn.observe(event("turn/end", 3, {"turn": 2, "reason": {"kind": "completed"}}))
