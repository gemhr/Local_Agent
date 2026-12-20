"""真实 PostgreSQL 与生产 HTTP、发布解析和接纳路径的定向测试。"""

import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

import server
from core.agent_platform.dsh_runtime_adapter import DshRuntimeAdapter
from core.agent_platform.registrations import BUSINESS_REGISTRATION_BUNDLE
from core.agent_platform.workflow import WorkflowError
from core.auth import AuthError, AuthorizationService
from core.persistence.models import ExternalRunRow, ObjectOwnershipRow, WorkspaceAgentSubmissionRow, WorkflowVersionRow
from core.runtime.execution_aggregate import canonical_payload_digest
from core.runtime.model_invocation import ModelAdapterResponse
from core.settings import Settings
from core.workspace.configuration import WorkspaceConfiguration
from core.workspace.contracts import AgentTask, WorkflowCopy, WorkflowEdit
from core.workspace.evaluation_execution import ExecutionSelection, WorkerCommand, _workflow_execution, freeze_target
from core.workspace.evaluation_http import EvaluationCreate
from core.workspace.service import WorkspaceService
from core.workspace.tasks import WorkspaceTasks
from tests.test_dsh_runtime_adapter import ScriptedHost
from tests.test_opencode_runtime_adapter import _assistant
from tests.test_runtime_adapter import _native_application
from tests.test_stage6_wp2_ownership import _create_user, _principal
from tests.test_workflow_approval import REVIEW, _http
from tests.test_workflow_artifacts import _setup as setup_ci
from tests.test_workflow_execution import _setup as setup_text, _when


TEMPLATES = {item.workflow_id: item for item in BUSINESS_REGISTRATION_BUNDLE.workflows}


@pytest.mark.asyncio
async def test_evaluation_frozen_workflow_replays_the_same_published_run(clean_database, tmp_path, monkeypatch):
    calls = []

    async def upstream(request):
        if request.url.path == "/session":
            return httpx.Response(200, json={"id": "ses_workspace", "directory": instance.workspace})
        body = json.loads(request.content)
        calls.append(body["parts"][0]["text"])
        return httpx.Response(200, json=_assistant("ses_workspace", body["messageID"], "external done"))

    owner, app, services, _, adapter, instance, _, build, _, supervisor, authz = await setup_text(
        clean_database, tmp_path, upstream, capacity=1,
    )
    adapter._instance = replace(instance, deployment="MANAGED", base_url="https://company-runtime.example", company_cloud=True)
    workflow = build()
    config = WorkspaceConfiguration(clean_database, app, workflow, TEMPLATES)
    spaces = WorkspaceService(clean_database)
    space = (await spaces.create_team(owner, "Evaluation workflow")).space.id
    draft = await config.copy_workflow(owner, space, WorkflowCopy(template_id="runtime_handoff", template_version="1", name="Text"))
    await config.save_workflow(owner, space, draft["id"], WorkflowEdit(
        expected_revision=1, name="Published", runtime_instance_id=instance.instance_id,
        external_instruction="frozen external text", native_instruction="frozen native text",
    ))
    release = await config.publish(owner, space, draft["id"], 2)
    monkeypatch.setenv("LOCAL_AGENT_WORKSPACE_EVALUATION_WORKER_KEY", "x" * 32)
    state = SimpleNamespace(workflow_service=workflow, workspace_service=spaces, agent_application_service=app,
                            workspace_evaluation_settings=Settings.load())
    binding = SimpleNamespace(space=space, project=uuid4(), tenant=owner.tenant_id)
    selected = ExecutionSelection(kind="WORKFLOW", id=draft["id"], version="1", runtime="WORKFLOW_TEXT")
    evaluation = EvaluationCreate(request_id=uuid4(), dataset={"entity_id": uuid4(), "version": "v1"},
                                  profile="test", execution=selected)
    frozen = await freeze_target(state, SimpleNamespace(secret=b"x" * 32), binding, owner, selected, evaluation)
    assert frozen["definition_digest"] == release["versions"][0]["definition_digest"]
    command = WorkerCommand(config=frozen, run=uuid4(), attempt=uuid4(), project=binding.project,
                            case=uuid4(), case_version="v1", timeout_seconds=45, query="WORKFLOW_FIXED_INPUT")
    try:
        assert (await _workflow_execution(state, owner, space, command))["status"] == "PENDING"
        async with asyncio.timeout(10):
            while (result := await _workflow_execution(state, owner, space, command))["status"] == "PENDING":
                await asyncio.sleep(.05)
        assert result["status"] == "SUCCEEDED" and result["answer"] == "native result"
        assert result["workflow_run_id"] and result["platform_run_id"] != str(command.attempt)
        assert calls == ["frozen external text"]
        for changed in ({"run": uuid4()}, {"case": uuid4()}, {"case_version": "v2"}):
            with pytest.raises(AuthError, match="WORKSPACE_EVALUATION_GRANT_DENIED"):
                await _workflow_execution(state, owner, space, command.model_copy(update=changed))
        with pytest.raises(WorkflowError, match="WORKFLOW_REQUEST_CONFLICT"):
            await workflow.create(owner, draft["id"], command.attempt, "1", space_id=space)
        ordinary_attempt = uuid4()
        await workflow.create(owner, draft["id"], ordinary_attempt, "1", space_id=space)
        with pytest.raises(AuthError, match="WORKSPACE_EVALUATION_GRANT_DENIED"):
            await _workflow_execution(state, owner, space, command.model_copy(update={"attempt": ordinary_attempt}))
    finally:
        await workflow.close()
        await supervisor.close()
        await adapter.close()


def mount(monkeypatch, database, authz, app, supervisor, gate, workflow):
    config = WorkspaceConfiguration(database, app, workflow, TEMPLATES)
    for name, value in {
        "workspace_service": WorkspaceService(database),
        "workspace_configuration": config,
        "workspace_tasks": WorkspaceTasks(database, app, workflow, authz, supervisor, gate),
        "agent_application_service": app,
        "run_execution_supervisor": supervisor,
    }.items():
        monkeypatch.setattr(server.app.state, name, value, raising=False)
    return config


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["volume", "revision"])
async def test_workspace_runtime_binding_freezes_dispatch_and_preserves_history(clean_database, tmp_path, monkeypatch, drift):
    owner, app, services, runs, _, _, _, _, chat, supervisor, authz = await setup_text(
        clean_database, tmp_path, lambda _: httpx.Response(500), capacity=1,
    )
    workspace = WorkspaceService(clean_database)
    space = (await workspace.list_spaces(owner))[0].space.id
    shared = (await workspace.create_team(owner, "Shared")).space.id
    blocked = (await workspace.create_team(owner, "Unapproved")).space.id
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic")
    monkeypatch.setenv("LOCAL_AGENT_DSH_INSTANCE", json.dumps({
        "instance_id": "dsh-workspace", "image_id": "sha256:" + "a" * 64,
        "workspace_volume": "localagent-dsh-workspace", "credential_env": "DEEPSEEK_API_KEY",
        "allowed_principals": [{"tenant_id": owner.tenant_id, "user_id": str(owner.user_id)}],
        "workspace": {"spaces": [str(space), str(shared)], "daemon_id": "trusted",
                      "volume_identity": str(uuid4())},
    }))
    adapter = DshRuntimeAdapter(Settings.load().dsh_instance, runs=runs, run_registry=services.run_registry)
    app._runtime_instances["dsh-workspace"] = adapter
    host = ScriptedHost("completed")
    parked, proceed = asyncio.Event(), asyncio.Event()
    generation = "original"

    async def environment(**kwargs):
        return {"volume_generation": generation, "version": "0.2.2rc2"}

    async def start(*args, **kwargs):
        parked.set()
        await proceed.wait()
        return host

    monkeypatch.setattr(adapter, "workspace_environment", environment)
    monkeypatch.setattr(adapter, "_start", start)
    mount(monkeypatch, clean_database, authz, app, supervisor, services.admission_gate, None)
    monkeypatch.setattr(server.app.state, "chat_service", chat, raising=False)
    client, headers = _http(clean_database, authz, None, monkeypatch)
    prefix = f"/api/v1/spaces/{space}"
    token = headers(owner)
    binding = {"target_id": "dsh-workspace", "name": "Approved DSH"}

    async def terminal(run_id):
        async with asyncio.timeout(6):
            while True:
                row = await runs.get(run_id)
                if row.terminal_status:
                    return row
                await asyncio.sleep(.01)

    try:
        async with client:
            for space_id, expected in ((blocked, 409), (shared, 409)):
                response = await client.post(f"/api/v1/spaces/{space_id}/runtime-bindings", headers=token, json=binding)
                assert response.status_code == expected
                assert response.json()["error"]["code"] == "WORKSPACE_RUNTIME_LEGACY_TARGET"
            created = await client.post(prefix + "/runtime-bindings", headers=token, json=binding)
            assert created.status_code == 201, created.text
            binding_id = created.json()["id"]
            url = prefix + "/runtime-bindings/" + binding_id
            assert (await client.post(url + "/check", headers=token)).json()["environment"]["passed"]
            edit = {"name": binding["name"], "enabled": True}
            assert (await client.put(url, headers=token, json=edit)).status_code == 200
            task = {
                "kind": "AGENT", "request_id": str(uuid4()), "agent_id": "core_router", "agent_version": "builtin-1",
                "runtime_kind": "DSH", "runtime_instance_id": binding_id, "input": "synthetic",
            }
            accepted = await client.post(prefix + "/tasks", headers=token, json=task)
            assert accepted.status_code == 202, accepted.text
            await asyncio.wait_for(parked.wait(), 3)
            if drift == "volume":
                generation = "replacement"
            else:
                adapter._instance = replace(adapter._instance, workspace_volume_identity=str(uuid4()))
            proceed.set()
            failed = await terminal(accepted.json()["run_id"])
            assert failed.error_code == "WORKSPACE_RUNTIME_DRIFT" and host.prompts == []
            generation = "original"
            adapter._instance = replace(adapter._instance, workspace_volume_identity=str(uuid4()))
            task["request_id"] = str(uuid4())
            rejected = await client.post(prefix + "/tasks", headers=token, json=task)
            assert (rejected.status_code, rejected.json()["error"]["code"]) == (409, "WORKSPACE_RUNTIME_DRIFT")
            assert host.prompts == []
            assert (await client.delete(url, headers=token)).status_code == 204
            assert (await runs.get(failed.run_id)).error_code == failed.error_code
    finally:
        proceed.set()
        await supervisor.close()


@pytest.mark.asyncio
async def test_workspace_checks_trusted_runtime_kind_before_admission_and_on_retry(clean_database, tmp_path, monkeypatch):
    opencode_prompts = []

    async def upstream(request):
        if request.url.path == "/global/health":
            return httpx.Response(200, json={"healthy": True, "version": "test-version"})
        if request.url.path == "/session":
            return httpx.Response(200, json={"id": "ses_workspace", "directory": opencode.workspace})
        data = json.loads(request.content)
        opencode_prompts.append(data["parts"][0]["text"])
        return httpx.Response(200, json=_assistant("ses_workspace", data["messageID"], "done"))

    owner, app, services, runs, adapter, opencode, _, _, chat, supervisor, authz = await setup_text(
        clean_database, tmp_path, upstream, capacity=1,
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-test-only")
    monkeypatch.setenv("LOCAL_AGENT_DSH_INSTANCE", json.dumps({
        "instance_id": "dsh-fixture", "image_id": "sha256:" + "a" * 64,
        "workspace_volume": "localagent-dsh-fixture", "credential_env": "DEEPSEEK_API_KEY",
        "allowed_principals": [{"tenant_id": owner.tenant_id, "user_id": str(owner.user_id)}],
    }))
    dsh = DshRuntimeAdapter(Settings.load().dsh_instance, runs=runs, run_registry=services.run_registry)
    app._runtime_instances["dsh-fixture"] = dsh
    dsh.require_workflow_access(owner)
    host = ScriptedHost("completed")
    dsh_starts = slot_attempts = 0
    reserve = supervisor.try_acquire_slot

    async def start(*_):
        nonlocal dsh_starts
        dsh_starts += 1
        return host

    async def track_slot():
        nonlocal slot_attempts
        slot_attempts += 1
        return await reserve()

    monkeypatch.setattr(dsh, "_start", start)
    monkeypatch.setattr(supervisor, "try_acquire_slot", track_slot)
    mount(monkeypatch, clean_database, authz, app, supervisor, services.admission_gate, None)
    monkeypatch.setattr(server.app.state, "chat_service", chat, raising=False)
    space = (await WorkspaceService(clean_database).create_team(owner, "Runtime kind checks")).space
    client, headers = _http(clean_database, authz, None, monkeypatch)
    task = {
        "kind": "AGENT", "request_id": str(uuid4()), "agent_id": "core_router", "agent_version": "builtin-1",
        "runtime_kind": "OPENCODE", "runtime_instance_id": "dsh-fixture", "input": "synthetic task",
    }
    path = f"/api/v1/spaces/{space.id}/tasks"
    try:
        async with client:
            for payload, code in (
                (task, "RUNTIME_INSTANCE_UNAVAILABLE"),
                ({**task, "runtime_kind": "DSH"}, "RUNTIME_INSTANCE_UNAVAILABLE"),
            ):
                denied = await client.post(path, headers=headers(owner), json=payload)
                assert (denied.status_code, denied.json()["error"]["code"]) == (422, code)
            async with clean_database.session() as session:
                assert await session.scalar(select(func.count()).select_from(WorkspaceAgentSubmissionRow)) == 0
                assert await session.scalar(select(func.count()).select_from(ExternalRunRow)) == 0
            assert slot_attempts == dsh_starts == len(host.prompts) == 0

            run_id = str(uuid4())
            direct = await client.post("/api/runtime/execute", headers=headers(owner), json={
                "agent_id": task["agent_id"], "query": task["input"], "run_id": run_id, "session_id": run_id,
                "runtime_instance_id": "dsh-fixture", "timeout_seconds": 30,
            })
            assert direct.status_code == 200 and direct.json()["status"] == "SUCCEEDED", direct.text
            assert (await runs.get(run_id)).runtime_kind == "DSH"
            assert dsh_starts == 1 and host.prompts == [task["input"]]

            # 模拟修复前的持久提交。外部执行行由上面的真实 Adapter 生成。
            parsed = AgentTask.model_validate(task)
            async with clean_database.transaction() as session:
                session.add(WorkspaceAgentSubmissionRow(
                    run_id=run_id, request_id=parsed.request_id, space_id=space.id,
                    tenant_id=owner.tenant_id, owner_user_id=owner.user_id,
                    request_digest=canonical_payload_digest({
                        "space_id": str(space.id), **parsed.model_dump(mode="json"),
                    }),
                    configuration={
                        "runtime_kind": "OPENCODE", "runtime_instance_id": "dsh-fixture",
                        "agent_id": task["agent_id"], "agent_version": task["agent_version"],
                        "runtime_target_digest": dsh.workflow_target_digest,
                        "input_digest": canonical_payload_digest(task["input"]),
                    },
                ))
            retry = await client.post(path, headers=headers(owner), json=task)
            assert (retry.status_code, retry.json()["error"]["code"]) == (409, "WORKSPACE_ADMISSION_UNCONFIRMED")
            assert slot_attempts == 0 and dsh_starts == 1 and host.prompts == [task["input"]]

            valid = {**task, "request_id": str(uuid4()), "runtime_instance_id": opencode.instance_id}
            legacy = await client.post(path, headers=headers(owner), json=valid)
            assert (legacy.status_code, legacy.json()["error"]["code"]) == (409, "WORKSPACE_RUNTIME_LEGACY_TARGET")
            assert opencode_prompts == []
            opencode = replace(opencode, deployment="MANAGED", base_url="https://company-runtime.example", company_cloud=True)
            monkeypatch.setattr(adapter, "_instance", opencode)
            accepted = await client.post(path, headers=headers(owner), json=valid)
            assert accepted.status_code == 202, accepted.text
            accepted_id = accepted.json()["run_id"]
            repeated = await client.post(path, headers=headers(owner), json=valid)
            assert repeated.status_code == 202 and repeated.json()["run_id"] == accepted_id
            async with asyncio.timeout(5):
                while not (await runs.get(accepted_id)).terminal_status:
                    await asyncio.sleep(.01)
            assert opencode_prompts == [task["input"]] and slot_attempts == 1
            async with clean_database.session() as session:
                saved = await session.get(WorkspaceAgentSubmissionRow, accepted_id)
                external = await session.get(ExternalRunRow, accepted_id)
                assert saved.configuration["runtime_kind"] == external.runtime_kind == "OPENCODE"
                assert saved.configuration["runtime_instance_id"] == external.instance_id == opencode.instance_id
                assert saved.configuration["runtime_target_digest"] == adapter.workflow_target_digest

            approved = (await WorkspaceService(clean_database).create_team(owner, "OpenCode approved Space")).space
            monkeypatch.setattr(adapter, "_instance", replace(opencode, workspace_spaces=frozenset({approved.id})))
            denied = await client.post(path, headers=headers(owner), json={**valid, "request_id": str(uuid4())})
            assert denied.status_code == 403, denied.text
            assert denied.json()["error"]["code"] == "AUTHORIZATION_FORBIDDEN"
            for area, expected in ((space, False), (approved, True)):
                directory = await client.get(f"/api/v1/spaces/{area.id}/runtime-instances", headers=headers(owner))
                assert directory.status_code == 200, directory.text
                item = next(item for item in directory.json() if item["id"] == opencode.instance_id)
                assert ("AGENT_TEXT" in item["purposes"]) is expected
                assert "WORKFLOW_TEXT" in item["purposes"]
            assert opencode_prompts == [task["input"]] and slot_attempts == 1
            binding_path = f"/api/v1/spaces/{approved.id}/runtime-bindings"
            binding = await client.post(binding_path, headers=headers(owner), json={
                "target_id": opencode.instance_id, "name": "Approved OpenCode",
            })
            assert binding.status_code == 201, binding.text
            binding_id = binding.json()["id"]
            binding_url = f"{binding_path}/{binding_id}"
            checked = await client.post(binding_url + "/check", headers=headers(owner))
            assert checked.json()["environment"]["version"] == "test-version", checked.text
            assert (await client.put(binding_url, headers=headers(owner), json={
                "enabled": True, "name": "Approved OpenCode",
            })).status_code == 200
            bound_task = {**valid, "request_id": str(uuid4()), "runtime_instance_id": binding_id}
            assert (await client.post(path, headers=headers(owner), json=bound_task)).status_code == 404
            bound_run_id = str(uuid4())
            direct = await client.post("/api/runtime/execute", headers=headers(owner), json={
                "agent_id": task["agent_id"], "query": task["input"], "run_id": bound_run_id,
                "session_id": bound_run_id, "runtime_instance_id": binding_id, "timeout_seconds": 30,
            })
            assert direct.status_code == 422, direct.text
            assert await runs.get(bound_run_id) is None
            accepted = await client.post(f"/api/v1/spaces/{approved.id}/tasks", headers=headers(owner), json=bound_task)
            assert accepted.status_code == 202, accepted.text
            async with asyncio.timeout(5):
                while not (bound := await runs.get(accepted.json()["run_id"])).terminal_status:
                    await asyncio.sleep(.01)
            assert bound.terminal_status == "SUCCEEDED" and bound.instance_id == opencode.instance_id
            assert opencode_prompts == [task["input"], task["input"]] and slot_attempts == 2
    finally:
        await supervisor.close()
        await adapter.close()


@pytest.mark.asyncio
async def test_workspace_agent_configuration_drives_native_and_retry_reuses_run(clean_database, tmp_path, monkeypatch):
    app, chat, factory, model, _ = await _native_application(
        clean_database, tmp_path, [ModelAdapterResponse("done", finish_reason="stop", tool_call_count=0)],
    )
    authz = AuthorizationService(clean_database)
    supervisor = server.RunExecutionSupervisor()
    mount(monkeypatch, clean_database, authz, app, supervisor, factory.services.admission_gate, None)
    monkeypatch.setattr(server.app.state, "chat_service", chat, raising=False)
    owner = _principal(await _create_user(clean_database, ("USER",)), "USER")
    member = _principal(await _create_user(clean_database, ("USER",)), "USER")
    admin = _principal(await _create_user(clean_database, ("ADMIN",)), "ADMIN")
    outsider = _principal(await _create_user(clean_database, ("USER",), tenant_id="other-tenant"), "USER", tenant_id="other-tenant")
    spaces = WorkspaceService(clean_database)
    space = (await spaces.create_team(owner, "Agent Team")).space
    await spaces.put_member(owner, space.id, member.user_id, "MEMBER")
    client, headers = _http(clean_database, authz, None, monkeypatch)
    path = f"/api/v1/spaces/{space.id}"
    cfg = {"name": "saved", "base_agent_id": "core_router", "base_agent_version": "builtin-1",
           "instructions": "workspace-configuration-original"}
    try:
        async with client:
            catalog = await client.get(f"{path}/execution-catalog", headers=headers(member))
            assert catalog.status_code == 200 and catalog.json()["agents"][0]["id"] == "core_router"
            for actor in (admin, outsider):
                assert (await client.get(f"{path}/agents", headers=headers(actor))).status_code == 404
            created = await client.post(f"{path}/agents", headers=headers(owner), json=cfg)
            assert created.status_code == 201, created.text
            agent = created.json()
            agent_path = f"{path}/agents/{agent['id']}"
            assert (await client.get(agent_path, headers=headers(member))).json() == agent
            update = {**cfg, "instructions": "workspace-configuration-edited", "expected_revision": 1}
            assert (await client.put(agent_path, headers=headers(member), json=update)).status_code == 403
            assert (await client.put(agent_path, headers=headers(owner), json={**update, "base_agent_id": "ci_execution_status"})).status_code == 422
            task = {"kind": "AGENT", "request_id": str(uuid4()), "config_id": agent["id"], "expected_revision": 1,
                    "runtime_kind": "NATIVE", "input": "workspace-task-input"}
            accepted = await client.post(f"{path}/tasks", headers=headers(member), json=task)
            assert accepted.status_code == 202, accepted.text
            run_id = accepted.json()["run_id"]
            changed = await client.put(agent_path, headers=headers(owner), json=update)
            assert changed.status_code == 200 and changed.json()["revision"] == 2
            retry = await client.post(f"{path}/tasks", headers=headers(member), json=task)
            assert retry.status_code == 202 and retry.json()["run_id"] == run_id
            assert (await client.post(f"{path}/tasks", headers=headers(member), json={**task, "input": "changed"})).status_code == 409
            assert (await client.post("/api/v1/chat", headers=headers(member),
                                      json={"agent_id": "core_router", "query": "duplicate", "run_id": run_id})).status_code == 404
            assert (await client.get(f"/api/v1/runs/{run_id}/result", headers=headers(admin))).status_code == 404
            async with asyncio.timeout(5):
                while not model.requests:
                    await asyncio.sleep(.01)
            assert "workspace-configuration-original" in repr(model.requests)
            assert "workspace-task-input" in repr(model.requests)
            assert "workspace-configuration-edited" not in repr(model.requests)
            assert len(model.requests) == 1
            async with clean_database.session() as session:
                submission = await session.get(WorkspaceAgentSubmissionRow, run_id)
                ownership = await session.get(ObjectOwnershipRow, ("RUN", run_id))
                assert submission.configuration["agent_config"]["revision"] == 1
                assert ownership.owner_user_id == member.user_id and ownership.space_id == space.id
            await spaces.remove_member(owner, space.id, member.user_id)
            assert (await client.post(f"{path}/tasks", headers=headers(member), json=task)).status_code == 404
            assert (await client.get(f"/api/v1/runs/{run_id}/result", headers=headers(member))).status_code == 404
    finally:
        await supervisor.close()


@pytest.mark.asyncio
async def test_published_text_workflow_resolves_original_instructions_after_new_release(clean_database, tmp_path, monkeypatch):
    sent = []

    async def upstream(request):
        if request.url.path == "/session":
            return httpx.Response(200, json={"id": "ses_workspace", "directory": instance.workspace})
        body = json.loads(request.content)
        sent.append(body["parts"][0]["text"])
        return httpx.Response(200, json=_assistant("ses_workspace", body["messageID"], "external done"))

    owner, app, services, _, adapter, instance, model, build, _, supervisor, authz = await setup_text(
        clean_database, tmp_path, upstream, capacity=1,
    )
    adapter._instance = replace(instance, deployment="MANAGED", base_url="https://company-runtime.example", company_cloud=True)
    service, restarted = build(), build()
    mount(monkeypatch, clean_database, authz, app, supervisor, services.admission_gate, service)
    space = (await WorkspaceService(clean_database).create_team(owner, "Workflow Team")).space
    client, headers = _http(clean_database, authz, service, monkeypatch)
    path = f"/api/v1/spaces/{space.id}"
    slot = await supervisor.acquire_slot()
    try:
        async with client:
            copied = await client.post(f"{path}/workflows", headers=headers(owner),
                                       json={"template_id": "runtime_handoff", "template_version": "1", "name": "original"})
            assert copied.status_code == 201, copied.text
            workflow_id = copied.json()["id"]
            draft_path = f"{path}/workflows/{workflow_id}"
            task = {"kind": "WORKFLOW", "request_id": str(uuid4()), "workflow_id": workflow_id, "version": "1"}
            assert (await client.post(f"{path}/tasks", headers=headers(owner), json=task)).status_code == 404
            edit = {"name": "original", "expected_revision": 1, "runtime_instance_id": instance.instance_id,
                    "external_instruction": "pinned external instruction", "native_instruction": "pinned native instruction"}
            assert (await client.put(draft_path, headers=headers(owner), json={**edit, "steps": ["NATIVE", "OPENCODE"]})).status_code == 422
            assert (await client.put(draft_path, headers=headers(owner), json=edit)).status_code == 200
            assert (await client.get(draft_path, headers=headers(owner))).json()["draft"]["native_instruction"] == edit["native_instruction"]
            published = await client.post(f"{draft_path}/publish", headers=headers(owner), json={"expected_revision": 2})
            assert published.status_code == 200, published.text
            assert published.json()["versions"][0]["version"] == "1"
            direct = await client.post(f"/api/v1/workflows/{workflow_id}/runs", headers=headers(owner),
                                       json={"request_id": str(uuid4()), "expected_workflow_version": "1"})
            assert direct.status_code == 404
            launch = await client.post(f"{path}/tasks", headers=headers(owner), json=task)
            assert launch.status_code == 202, launch.text
            run_id = launch.json()["workflow_run_id"]
            assert launch.json()["status"] == "PENDING"
            assert (await client.post(f"{path}/tasks", headers=headers(owner), json=task)).json()["workflow_run_id"] == run_id
            assert (await client.put(draft_path, headers=headers(owner), json={
                **edit, "name": "second", "external_instruction": "v2 external",
                "native_instruction": "v2 native", "expected_revision": 2,
            })).status_code == 200
            v2 = await client.post(f"{draft_path}/publish", headers=headers(owner), json={"expected_revision": 3})
            assert [version["version"] for version in v2.json()["versions"]] == ["2", "1"]
            approved_instance = adapter._instance
            monkeypatch.setattr(adapter, "_instance", replace(approved_instance, company_cloud=False))
            historical = await client.get(draft_path, headers=headers(owner))
            assert historical.status_code == 200 and historical.json()["versions"][0]["legacy_target"]
            denied = await client.post(f"{path}/tasks", headers=headers(owner), json={**task, "request_id": str(uuid4())})
            assert (denied.status_code, denied.json()["error"]["code"]) == (409, "WORKSPACE_RUNTIME_LEGACY_TARGET")
        await service.close()
        supervisor.release_slot(slot)
        slot = None
        await restarted.resume(owner, run_id)
        legacy_paused = await _when(restarted, owner, run_id, lambda view: view["status"] == "PAUSED")
        assert legacy_paused["reason"] == "WORKSPACE_RUNTIME_LEGACY_TARGET" and not sent
        if worker := restarted._workers.get(run_id):
            await worker
        monkeypatch.setattr(adapter, "_instance", approved_instance)
        original_target = adapter.workflow_target_digest
        monkeypatch.setattr(adapter, "workflow_target_digest", "0" * 64)
        await restarted.resume(owner, run_id)
        paused = await _when(restarted, owner, run_id, lambda view: view["reason"] == "WORKFLOW_DEFINITION_DRIFT")
        assert paused["reason"] == "WORKFLOW_DEFINITION_DRIFT" and not sent
        if worker := restarted._workers.get(run_id):
            await worker
        monkeypatch.setattr(adapter, "workflow_target_digest", original_target)
        resumed = await restarted.resume(owner, run_id)
        if worker := restarted._workers.get(run_id):
            try:
                await asyncio.wait_for(asyncio.shield(worker), timeout=8)
            except TimeoutError:
                pytest.fail(f"Workflow {run_id} 恢复 Worker 未按时结束，Resume 响应：{resumed}")
        final = await restarted.get(owner, run_id)
        assert final["status"] == "SUCCEEDED", final
        assert sent == ["pinned external instruction"] and "pinned native instruction" in repr(model.requests)
        async with clean_database.session() as session:
            old = await session.get(WorkflowVersionRow, (workflow_id, "1"))
            assert old.definition_snapshot["definition"]["tasks"][0]["instruction"] == sent[0]
            assert old.definition_digest == published.json()["versions"][0]["definition_digest"]
            for step in final["steps"]:
                owner_row = await session.get(ObjectOwnershipRow, ("RUN", step["platform_run_id"]))
                assert owner_row.space_id == space.id and owner_row.owner_user_id == owner.user_id
    finally:
        if slot is not None:
            supervisor.release_slot(slot)
        await service.close()
        await restarted.close()
        await adapter.close()


@pytest.mark.asyncio
async def test_ci_artifact_instance_purpose_and_published_approval_resume(clean_database, tmp_path, monkeypatch):
    q, _, calls, adapter, build = await setup_ci(clean_database, tmp_path, definition=REVIEW)
    service, restarted = build(), build()
    app = service._application
    # 此场景验证既有 CI 受控产物与团队审批。公司目标准入单独在 Runtime 场景验证。
    monkeypatch.setattr(app, "is_company_runtime", lambda instance_id: instance_id == adapter._instance.instance_id)
    monkeypatch.setattr(server.app.state, "chat_service", app._chat_service, raising=False)
    config = mount(monkeypatch, clean_database, q.authorization, app, service._supervisor, service._admission_gate, service)
    owner = q.principal
    spaces = WorkspaceService(clean_database)
    space = (await spaces.create_team(owner, "CI Team")).space
    reviewer = _principal(
        await _create_user(clean_database, ("USER",), tenant_id=owner.tenant_id), "USER", tenant_id=owner.tenant_id,
    )
    await spaces.put_member(owner, space.id, reviewer.user_id, "MEMBER")
    client, headers = _http(clean_database, q.authorization, service, monkeypatch)
    path = f"/api/v1/spaces/{space.id}"
    try:
        async with client:
            runtime = await client.get(f"{path}/runtime-instances", headers=headers(owner))
            assert runtime.status_code == 200
            native, external = runtime.json()
            assert native["kind"] == "NATIVE"
            assert external["purposes"] == ["WORKFLOW_CI_ARTIFACT"] and external["deployment"] == "LOCAL"
            assert "workspace" not in external and "base_url" not in external
            blocked = await client.post(f"{path}/tasks", headers=headers(owner), json={
                "kind": "AGENT", "request_id": str(uuid4()), "agent_id": "core_router", "agent_version": "builtin-1",
                "runtime_kind": "OPENCODE", "runtime_instance_id": external["id"], "input": "ordinary",
            })
            assert blocked.status_code == 422 and blocked.json()["error"]["code"] == "RUNTIME_INSTANCE_PURPOSE_DENIED"
            for route in ("/api/v1/chat", "/api/runtime/execute"):
                response = await client.post(route, headers=headers(owner), json={
                    "agent_id": "core_router", "query": "ordinary", "run_id": str(uuid4()),
                    "runtime_instance_id": external["id"], "timeout_seconds": 30,
                })
                envelope = response.json()
                assert response.status_code == 422 and (
                    envelope.get("error", {}).get("code") or envelope.get("detail")
                ) == "RUNTIME_INSTANCE_PURPOSE_DENIED", response.text
            assert calls == []
            draft = await config.copy_workflow(owner, space.id, WorkflowCopy(
                template_id=REVIEW.workflow_id, template_version=REVIEW.workflow_version, name="Review",
            ))
            workflow_id = draft["id"]
            bad = await client.put(f"{path}/workflows/{workflow_id}", headers=headers(owner), json={
                "name": "Review", "expected_revision": 1, "runtime_instance_id": external["id"], "native_instruction": "override",
            })
            assert bad.status_code == 422
            await config.save_workflow(owner, space.id, workflow_id, WorkflowEdit(
                name="Review", expected_revision=1, runtime_instance_id=external["id"],
            ))
            await config.publish(owner, space.id, workflow_id, 2)
            sent = await client.post(f"{path}/tasks", headers=headers(owner), json={
                "kind": "WORKFLOW", "request_id": str(uuid4()), "workflow_id": workflow_id, "version": "1",
                "incident_id": q.incident.incident_id, "execution_id": q.execution.execution_id,
            })
            assert sent.status_code == 202, sent.text
            run_id = sent.json()["workflow_run_id"]
            waiting = await _when(service, owner, run_id, lambda view: view["status"] in {"WAITING_APPROVAL", "FAILED", "PAUSED"})
            assert waiting["status"] == "WAITING_APPROVAL", waiting
            await service.close()
            await config.save_workflow(owner, space.id, workflow_id, WorkflowEdit(
                name="New release", expected_revision=2, runtime_instance_id=external["id"],
            ))
            await config.publish(owner, space.id, workflow_id, 3)
            approval = waiting["approval"]
            with pytest.raises(AuthError) as denied:
                await restarted.decide_approval(reviewer, run_id, approval["approval_id"], "APPROVE")
            assert denied.value.status_code == 403
            await spaces.put_member(owner, space.id, reviewer.user_id, "ADMIN")
            await restarted.decide_approval(reviewer, run_id, approval["approval_id"], "APPROVE", binding_digest=approval["binding_digest"])
            with pytest.raises(AuthError) as denied:
                await restarted.resume(reviewer, run_id)
            assert denied.value.status_code == 404
            await restarted.resume(owner, run_id)
            final = await _when(restarted, owner, run_id, lambda view: view["status"] in {"SUCCEEDED", "FAILED", "PAUSED"})
            assert final["status"] == "SUCCEEDED" and final["workflow_version"] == "1", final
            assert final["approval"]["consumed_at"] is not None and not q.model.requests
            assert calls.count(("POST", "/session/ses_handoff/message")) == 1
            with pytest.raises(WorkflowError, match="WORKFLOW_DEFINITION_UNAVAILABLE"):
                await restarted.create(owner, workflow_id, uuid4())
    finally:
        await service.close()
        await restarted.close()
        await adapter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["review", "approval", "straight", "conflict", "alternate", "no_progress",
                                  "input_limit", "output_limit", "partial", "back", "missing", "unbounded", "shared"])
async def test_evidence_task_replan_or_approved_graph(clean_database, tmp_path, monkeypatch, case):
    from core.agent_platform.workflow import WorkflowService
    from core.persistence.models import WorkflowRunRow
    from core.persistence.repositories.workflows import WorkflowRepository

    def plan(aliases):
        return json.dumps({"steps": [dict(key=k, agent=k, evidence=k, acceptance=k, goal="核对", depends=[])
                                     for k in aliases]})

    names = ("ERROR", "PASS")
    source = "ERROR disk\nPASS retry"
    first = plan(["a1", "a2"])
    responses = [first, "ERROR disk", "PASS retry"]
    limits = {}
    reason = None
    if case == "shared":
        responses = ["{}", first.replace('"agent": "a2"', '"agent": "a1"'), "ERROR disk", "PASS retry"]
    elif case == "review":
        source = "ERROR disk\nERROR timeout\nPASS retry"
        responses.insert(2, plan(["a2"]))
    elif case == "conflict":
        names += ("INFO", "REVISED")
        source = "ERROR disk\nERROR REVISED\nPASS retry\nINFO data"
        responses = [plan(["a1","a2","a3","a4"]), "ERROR disk", "PASS retry", "INFO data",
                     "ERROR REVISED", first, "ERROR REVISED", "PASS retry"]
    elif case in ("alternate", "no_progress"):
        limits = dict(no_progress=2)
        responses = [first, "ERROR disk", "wrong", plan(["a2"])]
        if case == "no_progress":
            responses.append("wrong")
            reason = "NO_PROGRESS"
        else:
            responses.append("PASS retry")
    elif case == "missing":
        source = "ERROR disk"
        reason = "INCOMPLETE"
    elif case in ("input_limit", "output_limit", "partial"):
        limits = {"input_limit": dict(input_tokens=3000), "output_limit": dict(output_tokens=2047),
                  "partial": dict(output_tokens=4096)}[case]
        if case == "input_limit":
            source += "材"*3000
        responses = responses[:2] if case == "partial" else []
        reason = "BUDGET_EXHAUSTED"
    elif case == "unbounded":
        responses, reason = [], "TOKEN_BOUND_UNAVAILABLE"
    elif case == "approval":
        responses = responses[1:]
    elif case == "back":
        responses, reason, limits = ["ERROR disk"]*3, "NO_PROGRESS", dict(no_progress=2)
    app, _, factory, model, _ = await _native_application(clean_database, tmp_path, [
        ModelAdapterResponse(t, finish_reason="stop", tool_call_count=0) for t in responses])
    from dataclasses import replace
    if case != "unbounded":
        factory._router.model_profiles = tuple(replace(p, request_counting_mode="BOUNDED_ESTIMATE",
            request_counting_version="utf8-byte-upper-bound.v1", request_framing_bound=64,
            request_message_framing_bound=16, output_accounting_contract="bounded-visible-output.v1")
            for p in factory._router.model_profiles)
    authz = AuthorizationService(clean_database)
    supervisor = server.RunExecutionSupervisor()
    services = factory.services
    workflow = WorkflowService(WorkflowRepository(clean_database), {}, app, authz, supervisor,
                               services.run_registry, services.admission_gate)
    mount(monkeypatch, clean_database, authz, app, supervisor, services.admission_gate, workflow)
    owner = _principal(await _create_user(clean_database, ("USER",)), "USER")
    space = (await WorkspaceService(clean_database).create_team(owner, "CI")).space
    client, headers = _http(clean_database, authz, workflow, monkeypatch)
    path = f"/api/v1/spaces/{space.id}"
    try:
        async with client:
            targets = []
            for name in names:
                result = await client.post(path+"/agents", headers=headers(owner), json=dict(
                    name=name, base_agent_id="core_router", base_agent_version="builtin-1", instructions=name))
                targets.append(dict(config_id=result.json()["id"], revision=1, contains=name))
            if case == "shared":
                targets[1].update(config_id=targets[0]["config_id"], after="a1")
            if case == "conflict":
                targets[1]["after"] = "a1"
            payload = dict(kind="DYNAMIC", goal="核验", source=source, targets=targets,
                           limits=limits, request_id=str(uuid4()))
            if case == "shared":
                for forbidden in ({"sandbox": True}, {"personal_runtime": "device"}):
                    rejected = await client.post(path+"/tasks", headers=headers(owner), json={**payload, **forbidden})
                    assert rejected.status_code == 422 and not model.requests
            if case == "input_limit":
                payload.update(kind="GRAPH")
            if case == "back":
                payload.update(kind="GRAPH", graph=dict(visits=6, nodes=[
                    dict(key="one", kind="agent", agent="a1", fact="a1", default=dict(target="two"),
                         cases=[dict(value=1, edge=dict(target="one", back_limit=4))]),
                    dict(key="two", kind="agent", agent="a2", default=dict(target="SUCCESS"))]))
            if case == "approval":
                payload.update(kind="GRAPH", graph=dict(visits=3, nodes=[
                    dict(key="check", kind="verify", fact="a1", default=dict(target="INCOMPLETE"),
                         cases=[dict(value=1, edge=dict(target="first"))]),
                    dict(key="first", kind="agent", agent="a1", approval=True, default=dict(target="last")),
                    dict(key="last", kind="agent", agent="a2", default=dict(target="SUCCESS"))]))
                publish = dict(kind="GRAPH", name="CI", workflow_id=str(uuid4()), goal=payload["goal"],
                               graph=payload["graph"], targets=targets)
                release = await client.post(path+"/workflow-graphs/publish", headers=headers(owner), json=publish)
                assert release.status_code == 201, release.text
                assert (await client.get(path+"/workflow-graphs", headers=headers(owner))).json() == [release.json()]
                payload = dict(kind="PUBLISHED_GRAPH", workflow_id=publish["workflow_id"],
                               version=release.json()["version"], source=payload["source"], request_id=payload["request_id"])
            response = await client.post(path+"/tasks", headers=headers(owner), json=payload)
            assert response.status_code == 202, response.text
            key = response.json()["workflow_run_id"]
            await asyncio.wait_for(workflow._workers[key], 15)
            if case == "approval":
                waiting = (await client.get(response.json()["detail_url"], headers=headers(owner))).json()
                assert waiting["status"] == "WAITING_APPROVAL" and not model.requests
                command = {k: waiting["loop"][k] for k in ("visit","revision","digest","binding")}
                command.update(request_id=str(uuid4()))
                approve = path+f"/task-loops/{key}/approve"
                assert (await client.post(approve, headers=headers(owner), json=command)).status_code == 200
                await asyncio.wait_for(workflow._workers[key], 15)
                assert (await client.post(approve, headers=headers(owner), json=command)).status_code == 200
            async with clean_database.session() as s:
                row = await s.get(WorkflowRunRow, key)
                state = row.checkpoint
                assert row.reason == reason, (row.status, row.reason, state["visit"])
                assert row.status == ("FAILED" if case == "unbounded" else "PAUSED" if reason else "SUCCEEDED")
                assert not state.get("pending")
                if case == "review":
                    assert state["plans"][1]["retained"]["a1"] == state["completed"]["a1"]
                    assert state["completed"]["a2"]["reviewed_positions"] == [0, 1]
                if case == "conflict":
                    change = state["plans"][1]
                    assert set(change["invalidated"]) == {"a1", "a2"}
                    assert set(change["retained"]) == {"a3", "a4"}
                    assert state["completed"]["a1"]["line"] == 1
                if case == "shared":
                    assert state["remaining"]["retries"] == 0
                    assert state["plans"][0]["reviews"][0]["after"] == "a1"
                    assert state["completed"]["a2"]["step"]["agent"] == "a1"
                if case == "straight":
                    assert state["version"] == 1 and state["remaining"]["replans"] == 1
                if case in ("alternate","no_progress"):
                    assert state["plans"][1]["reason"] == "ALTERNATE_SOURCE"
                if reason == "NO_PROGRESS":
                    assert state["no_progress"] == 2
                if case in ("partial","missing","no_progress","back"):
                    assert set(state["completed"]) == {"a1"}
            assert len(model.requests) == len(responses)
            detail = await client.get(response.json()["detail_url"], headers=headers(owner))
            loop = detail.json()["loop"]
            assert loop["goal"] == "核验"
            settled = [e["settlement"] for e in loop["events"] if e["settlement"]]
            for dimension in ("input_tokens", "output_tokens", "total_tokens"):
                assert loop["totals"][dimension] - loop["remaining"][dimension] == sum(
                    event["usage"][dimension] for event in settled)
            if reason is None:
                assert len(loop["completed"]) == len(names)
            stream = response.json()["detail_url"] + "/events"
            replay = await client.get(stream, params={"after_cursor": loop["revision"]-1}, headers=headers(owner))
            assert replay.text.count("id: ") == 1
            if case == "straight":
                reader = _principal(await _create_user(clean_database, ("USER",), tenant_id=owner.tenant_id),
                                    "USER", tenant_id=owner.tenant_id)
                spaces = WorkspaceService(clean_database)
                await spaces.put_member(owner, space.id, reader.user_id, "MEMBER")
                assert (await client.get(stream, headers=headers(reader))).status_code == 200
                await spaces.remove_member(owner, space.id, reader.user_id)
                assert (await client.get(stream, headers=headers(reader))).status_code in (403, 404)
            assert (await client.get(stream, params={"after_cursor": 999}, headers=headers(owner))).status_code == 409
            assert (await client.get("/api/v1/workflow-runs/"+key, headers=headers(owner))).status_code == 409
            duplicate = await client.post(path+"/tasks", headers=headers(owner), json=payload)
            assert duplicate.json()["workflow_run_id"] == key
    finally:
        await workflow.close()
        await supervisor.close()
