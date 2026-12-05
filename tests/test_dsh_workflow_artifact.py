"""DSH 审批后 Native 接纳只读取准确绑定的本地冻结文件。"""

from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.agent_platform import dsh_workflow_artifact as source
from core.agent_platform import workflow_artifacts as artifacts
from core.agent_platform.runtime_adapter import RuntimeAdapterError
from core.persistence.models import ExternalRunRow, WorkflowVersionRow
from core.runtime.run_control import WorkflowArtifactAdmissionRejected


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "daemon", "owner"])
async def test_dsh_export_retains_source_authority(monkeypatch, change):
    run = SimpleNamespace(workflow_run_id=str(uuid4()))
    step = SimpleNamespace(workflow_run_id=run.workflow_run_id, position=0, runtime_kind="DSH",
                           runtime_instance_id="trusted", runtime_target_digest="revision", platform_run_id="run")
    pin = {"runtime_target_id": "trusted", "runtime_revision": "revision", "runtime_execution_digest": "digest",
           "runtime_environment": {"volume_generation": "generation"}}
    commands = []

    async def docker(*args, **kwargs):
        commands.append(args)
        return b'{"synthetic":true}\n' if args[0] == "run" else b""

    async def daemon(_):
        return "different" if change == "daemon" else "original"

    async def check_owner(_):
        if change == "owner" and commands:
            raise RuntimeAdapterError("DSH_OWNER_UNAVAILABLE", "lost")

    async def environment(**kwargs):
        return {"volume_generation": "generation"}

    adapter = SimpleNamespace(
        workspace_environment=environment, owns_workflow_volume=lambda _: True,
        check_workflow_volume_owner=check_owner, workflow_volume_target=lambda: ("image", "volume", "original"),
        workspace_revision="revision", target_digest="digest",
    )
    monkeypatch.setattr(source.dsh_container, "_docker", docker)
    monkeypatch.setattr(source.dsh_container, "daemon_identity", daemon)
    if change == "daemon":
        with pytest.raises(artifacts.WorkflowArtifactError, match="WORKFLOW_ARTIFACT_BINDING_INVALID"):
            await source.read_volume(adapter, run, step, pin)
    elif change == "owner":
        with pytest.raises(RuntimeAdapterError, match="DSH_OWNER_UNAVAILABLE"):
            await source.read_volume(adapter, run, step, pin)
    else:
        assert await source.read_volume(adapter, run, step, pin) == b'{"synthetic":true}\n'
        assert commands[1] == ("container", "rm", "--force", commands[0][commands[0].index("--name") + 1])
    assert len(commands) == (2 if change == "none" else 1)


@pytest.mark.asyncio
async def test_dsh_native_admission_rechecks_frozen_file_and_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_AGENT_DSH_WORKFLOW_ARTIFACT_ROOT", str(tmp_path))
    run = SimpleNamespace(
        workflow_run_id=str(uuid4()), workflow_id="dsh_ci_artifact_review", workflow_version="1",
        definition_digest="frozen", tenant_id="tenant", owner_user_id=uuid4(), space_id=uuid4(),
        handoff_input=artifacts.initial_query(str(uuid4()), str(uuid4())),
    )
    producer = SimpleNamespace(
        platform_run_id=str(uuid4()), runtime_kind="DSH", status="SUCCEEDED", runtime_status="SUCCEEDED",
        agent_id="core_router", agent_version="builtin-1", step_id="external", attempt=1,
        runtime_instance_id="trusted", runtime_target_digest="revision",
    )
    output = json.dumps({
        "schema_version": "ci-handoff.v1", "incident_id": run.handoff_input["incident_id"],
        "artifact_path": source.source_path(run.workflow_run_id),
    })
    raw = json.dumps({"schema_version": "ci-execution-ref.v1", "execution_id": run.handoff_input["execution_id"]}).encode() + b"\n"
    with pytest.raises(artifacts.WorkflowArtifactError, match="WORKFLOW_ARTIFACT_JSON_INVALID"):
        source.freeze(run, b"{}", output, source.source_path(run.workflow_run_id))
    with pytest.raises(artifacts.WorkflowArtifactError, match="WORKFLOW_ARTIFACT_PATH_INVALID"):
        source.freeze(run, raw, output.replace(source.source_path(run.workflow_run_id), "../ci.json"),
                      source.source_path(run.workflow_run_id))
    producer.artifact_directory = source.freeze(run, raw, output, source.source_path(run.workflow_run_id))
    artifact, query = artifacts.validate_output(tmp_path, run, producer, output,
                                                expected_output_path=source.source_path(run.workflow_run_id))
    producer.artifact_ref = {
        **artifact, "source_daemon": "daemon", "source_volume_generation": "generation",
        "space_id": str(run.space_id), "binding_id": "binding", "runtime_revision": "revision",
        "source_path": source.source_path(run.workflow_run_id),
    }
    frozen = tmp_path / artifacts.artifact_path(run.workflow_run_id)
    assert frozen.read_bytes() == raw and artifact["sha256"] == sha256(raw).hexdigest()
    proof = {"version": 1, "session_id": "sdk", "message_id": "receipt", "turn": 1,
             "input_seq": 8, "assistant_seq": 12, "terminal_seq": 13,
             "body": output, "sha256": sha256(output.encode()).hexdigest()}
    external = SimpleNamespace(
        runtime_kind="DSH", terminal_status="SUCCEEDED", error_code=None, instance_id="trusted",
        agent_id=producer.agent_id, agent_version=producer.agent_version, tenant_id=run.tenant_id,
        user_id=str(run.owner_user_id), session_id=f"{run.workflow_run_id}:external", external_session_id="sdk",
        user_message_id="receipt", run_id=producer.platform_run_id, trace_id="trace", target_digest="digest",
        dsh_confirmed_result=proof, dsh_resource={"daemon_id": "daemon"},
    )
    producer.result_ref = artifacts.dsh_turn_ref(external)
    version = SimpleNamespace(definition_digest=run.definition_digest, definition_snapshot={"dsh_binding": {
        "runtime_instance_id": "binding", "runtime_target_id": "trusted", "runtime_revision": "revision",
        "runtime_execution_digest": "digest", "runtime_environment": {"volume_generation": "generation"},
    }})

    class Session:
        async def scalar(self, _):
            return producer

        async def get(self, model, key):
            if model is ExternalRunRow:
                assert key == producer.platform_run_id
                return external
            assert model is WorkflowVersionRow
            return version

    step = SimpleNamespace(workflow_run_id=run.workflow_run_id)
    request = artifacts.freeze_native_input(query)
    await artifacts.verify_native_admission(Session(), run, step, request, runtime_instances={})
    external.terminal_status = None
    assert artifacts.dsh_turn_ref(external) is None
    with pytest.raises(WorkflowArtifactAdmissionRejected, match="WORKFLOW_ARTIFACT_BINDING_INVALID"):
        await artifacts.verify_native_admission(Session(), run, step, request, runtime_instances={})
    external.terminal_status = "SUCCEEDED"
    frozen.write_bytes(b"{}")
    with pytest.raises(WorkflowArtifactAdmissionRejected, match="WORKFLOW_ARTIFACT_CHANGED"):
        await artifacts.verify_native_admission(Session(), run, step, request, runtime_instances={})
