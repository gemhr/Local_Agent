"""正式 Native 沙箱的脚本参数和 Artifact 合同。"""

from types import SimpleNamespace

import pytest

from core.runtime.sandbox_execution import ToolExecutionBackendResolver
from core.runtime.tool_adapters import ToolAdapterInvocationError
from core.sandbox.artifacts import artifact_files
from core.sandbox.native import SandboxTool
from core.sandbox.worker.workspace_bundle import WorkspaceInvalid, pack, validate
from core.workspace.contracts import AgentTask


def test_sandbox_tool_schema_and_backend_deny_untrusted_execution_settings():
    adapter = SandboxTool(None, "python")
    invocation = adapter.build_invocation('{"script":"print(42)"}')
    assert invocation.arguments == {"script": "print(42)", "timeout_ms": 15_000}
    with pytest.raises(ToolAdapterInvocationError, match="未接纳"):
        adapter.build_invocation('{"script":"print(42)","image":"other"}')
    with pytest.raises(ToolAdapterInvocationError) as denied:
        ToolExecutionBackendResolver().resolve(adapter.spec_for(invocation))
    assert denied.value.safe_error_code == "SANDBOX_BACKEND_UNAVAILABLE"
    product = SimpleNamespace()
    assert ToolExecutionBackendResolver(checkpointed_backend=product).resolve(adapter.spec) is product


def test_artifacts_use_only_canonical_validated_workspace_files():
    files, _ = validate(pack({"inputs/source.txt": b"input", "artifacts/out.csv": b"a,n\n1,2\n", "temp.txt": b"temp"}))
    assert artifact_files(files) == {"artifacts/out.csv": (b"a,n\n1,2\n", "text/csv")}
    with pytest.raises(WorkspaceInvalid, match="SANDBOX_ARTIFACT_INVALID"):
        artifact_files({"artifacts/out.csv": b"bad\x00"})
    with pytest.raises(WorkspaceInvalid, match="SANDBOX_ARTIFACT_INVALID"):
        artifact_files({"artifacts/active.html": b"<html>"})


def test_legacy_task_digest_keeps_existing_shape():
    from uuid import uuid4

    data = {"kind": "AGENT", "request_id": uuid4(), "agent_id": "core_router", "agent_version": "builtin-1",
            "runtime_kind": "NATIVE", "input": "演示"}
    original = AgentTask(**data).model_dump(mode="json")
    assert "sandbox" not in original and "sandbox_files" not in original
    with pytest.raises(ValueError, match="Sandbox"):
        AgentTask(**data, sandbox_files={"note.txt": "input"})
