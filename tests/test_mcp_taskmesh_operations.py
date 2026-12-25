"""通过真实 PostgreSQL 和 Runtime 审批路径验证 TaskMesh 操作。"""

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
from socket import AF_INET, SOCK_STREAM, socket
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from core.persistence.database import Database, DatabaseConfig
from core.persistence.models import (
    DurableApprovalRow,
    DurableToolInvocationRow,
    WorkspaceAgentSubmissionRow,
)
from core.persistence.repositories.execution import DurableExecutionRepository
from core.persistence.repositories.memory_lifecycle import MemoryLifecycleRepository
from core.runtime import StepStatus
from core.runtime.agent_registry import AgentRegistry, DEFAULT_AGENT_REGISTRY
from core.runtime.approval import ApprovalDecisionValue, ToolApprovalRejectedError
from core.runtime.execution_aggregate import ExecutionRootInput
from core.runtime.planning import TaskCapabilityRequirements, create_single_step_plan
from core.runtime.run_control import DurableRunControlService
from core.runtime.tool_discovery import create_tool_snapshot
from core.runtime.tool_adapters import ToolAdapterInvocationError
from core.runtime.tool_execution import ToolExecutionFailed
from core.runtime.tool_governance import ToolGovernanceService, ToolPolicyCatalog
from core.runtime.tool_idempotency import DurableToolInvocationService
from core.runtime.tool_registry import ToolRegistry
from core.workspace.service import WorkspaceService
from mcp.config import McpServerConfig, McpToolPolicyMapping
from mcp.models import (
    McpDiscoverySnapshot,
    McpServerDiscoveryResult,
    McpServerDiscoveryStatus,
)
from mcp.registration import build_mcp_registrations
from mcp.streamable_http import StreamableHttpDiscoveryClient
from mcp.taskmesh_operations import operation_id
from mcp.workspace import WorkspaceMcp
from tests._pg_fixtures import test_database_url as _test_database_url
from tests.test_stage6_wp2_ownership import _create_user, _principal
from tests.test_stage7_wp2_durable_hitl import _ProductionApprovalHarness, _wait_for
from tests.test_tool_approval_router_integration import _make_router


async def _registry(url, monkeypatch):
    refs = ("LOCAL_AGENT_MCP_SECRET_CLIENT", "LOCAL_AGENT_MCP_SECRET_DISCOVERY")
    monkeypatch.setenv("LOCAL_AGENT_MCP_ALLOWED_ENDPOINTS", url)
    config = McpServerConfig(
        "taskmesh",
        "",
        endpoint=url,
        taskmesh_version="1.0.0",
        max_in_flight=2,
        discovery_credential_env=refs,
        tools=tuple(
            McpToolPolicyMapping(
                name,
                "taskmesh_" + name,
                "LOCAL_STATE_MUTATION" if write else "NONE",
                "NON_IDEMPOTENT" if write else "READ_ONLY",
                ("EXTERNAL_NETWORK", "DATA_EGRESS"),
            )
            for name, write in (
                ("submit_job", True),
                ("stop_job", True),
                ("get_job_status", False),
                ("get_case_results", False),
            )
        ),
    )
    client = StreamableHttpDiscoveryClient(
        server_config=config,
        connect_timeout_seconds=3,
        request_timeout_seconds=3,
    )
    await client.initialize()
    tools = await client.list_tools()
    discovered = McpServerDiscoveryResult(
        config.server_id, McpServerDiscoveryStatus.AVAILABLE, tools=tools
    )
    snapshot = McpDiscoverySnapshot((discovered,))
    (built,) = build_mcp_registrations(
        snapshot=snapshot,
        configs=(config,),
        session_resolver_factory=lambda _: lambda: client,
        existing_tool_names=frozenset(),
        request_timeout_seconds=10,
    )
    registry = ToolRegistry()
    for item in built.registrations:
        registry.register(item)
    registry.freeze()
    router = DEFAULT_AGENT_REGISTRY.resolve("core_router")
    agents = AgentRegistry(
        (
            replace(
                router,
                actual_allowed_tools=frozenset(
                    item.descriptor.name for item in built.registrations
                ),
            ),
        )
    )
    catalog = ToolPolicyCatalog(tool_registry=registry, agent_registry=agents)
    for policy in built.policies:
        catalog.register(replace(policy, allowed_agent_ids=frozenset({"core_router"})))
    catalog.freeze()
    return client, registry, ToolGovernanceService(catalog, agents)


async def _invoke(
    database,
    principal,
    space,
    registry,
    governance,
    service,
    name,
    args,
    *,
    decision=None,
    expected_error=None,
    before_decision=None,
):
    control = DurableRunControlService(database)
    lease = await control.claim(uuid4().hex, "wp2-first-agentcore")
    await MemoryLifecycleRepository(database).bind_run(lease, None, [], [])
    repository = DurableExecutionRepository(database, control)
    await repository.initialize(
        ExecutionRootInput(
            run_id=lease.run_id,
            resume_input={
                "agent_loop": {
                    "context_seed": {"messages": []},
                    "pinned_config": {"model": "deterministic"},
                    "loop_policy": {"max_iterations": 3},
                }
            },
            plan=create_single_step_plan("core_router", TaskCapabilityRequirements()),
            absolute_deadline=None,
            budget_totals={"max_model_calls": 3},
            budget_reserved={},
            budget_consumed={},
            execution_policy="durable-agent-loop.v2",
        ),
        lease=lease,
    )
    async with database.transaction() as session:
        session.add(
            WorkspaceAgentSubmissionRow(
                run_id=lease.run_id,
                request_id=uuid4(),
                space_id=space.id,
                tenant_id=space.tenant_id,
                owner_user_id=principal.user_id,
                request_digest="9" * 64,
                configuration={"runtime_kind": "NATIVE"},
            )
        )
    harness = _ProductionApprovalHarness(database, lease)
    harness.context.attach_durable_lease(lease)
    harness.context.attach_durable_execution_repository(repository)
    local_name = "taskmesh_" + name
    tool_args = json.dumps(args)
    harness.context.attach_tool_resolution_snapshot(
        create_tool_snapshot(
            lease.run_id, (registry.require(local_name),), selection_query="test"
        )
    )
    router = _make_router(registry, governance, local_name, tool_args)
    router.tool_execution_service.attach_durable_invocation_service(service)
    outcomes = []
    task = asyncio.create_task(
        asyncio.to_thread(
            router._prepare_answer_messages,
            "core_router",
            "query",
            run_context=harness.context,
            event_emitter=harness.step_emitter,
            approval_controller=harness.controller,
            tool_call=(local_name, tool_args),
            tool_outcome_out=outcomes,
        )
    )
    try:
        if decision is not None:
            assert await _wait_for(
                lambda: harness.state.steps["step"].status
                is StepStatus.WAITING_FOR_APPROVAL
                or task.done()
            )
            if task.done():
                task.result()
            async with database.session() as session:
                request = await session.scalar(
                    select(DurableApprovalRow).where(
                        DurableApprovalRow.run_id == lease.run_id
                    )
                )
                assert (
                    request is not None
                    and request.state == "PENDING"
                    and request.risk_level == "HIGH"
                )
                assert (
                    await session.scalar(
                        select(DurableToolInvocationRow).where(
                            DurableToolInvocationRow.run_id == lease.run_id
                        )
                    )
                    is None
                )
            if before_decision is not None:
                before_decision()
            result = await harness.service.decide(
                run_id=lease.run_id,
                approval_id=request.approval_id,
                invocation_binding_digest=request.invocation_binding_digest,
                decision=decision,
                actor_id=str(principal.user_id),
            )
            assert result.ok
        if expected_error is None:
            await asyncio.wait_for(asyncio.shield(task), 25)
        else:
            with pytest.raises(expected_error) as failure:
                await asyncio.wait_for(asyncio.shield(task), 25)
            outcomes.append(failure.value)
        return lease, outcomes
    finally:
        await harness.close()
        await asyncio.gather(task, return_exceptions=True)
        await control.release(lease)


def _configure_grants(monkeypatch, prefix):
    monkeypatch.setenv("LOCAL_AGENT_MCP_SECRET_CLIENT", os.environ["WP2_MCP_CLIENT"])
    monkeypatch.setenv(
        "LOCAL_AGENT_MCP_SECRET_DISCOVERY", os.environ["WP2_MCP_DISCOVERY"]
    )
    monkeypatch.setenv(
        "LOCAL_AGENT_MCP_SECRET_EXECUTION", os.environ["WP2_MCP_SUBJECT"]
    )
    for grant, names in (
        ("READ", ("get_job_status", "get_case_results")),
        ("WRITE", ("submit_job", "stop_job")),
    ):
        monkeypatch.setenv(
            f"LOCAL_AGENT_MCP_{grant}_GRANTS",
            json.dumps(
                {
                    f"{prefix}/{name}": [
                        "LOCAL_AGENT_MCP_SECRET_CLIENT",
                        "LOCAL_AGENT_MCP_SECRET_EXECUTION",
                    ]
                    for name in names
                }
            ),
        )


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("WP2_MCP_URL"), reason="需真实 TaskMesh MCP endpoint"
)
async def test_taskmesh_write_and_links(clean_database, monkeypatch):
    endpoint = os.environ["WP2_MCP_URL"]
    database = clean_database
    principal = _principal(await _create_user(database, ("USER",)), "USER")
    space = (await WorkspaceService(database).create_team(principal, "WP2")).space
    _configure_grants(
        monkeypatch, f"taskmesh/{space.tenant_id}/{space.id}/{principal.user_id}"
    )
    client, registry, governance = await _registry(endpoint, monkeypatch)
    service = DurableToolInvocationService(database)
    try:
        args = {
            "resource_id": 1,
            "capability": "mcp-fixture",
            "version": "rev-1",
            "cases": ["smoke"],
        }
        if os.environ.get("WP2_MCP_PHASE") == "loss":
            lease, errors = await _invoke(
                database,
                principal,
                space,
                registry,
                governance,
                service,
                "submit_job",
                args,
                decision=ApprovalDecisionValue.APPROVE,
                expected_error=ToolExecutionFailed,
            )
            assert errors[0].error.side_effect_state.value == "UNKNOWN"
            async with database.session() as session:
                row = await session.scalar(
                    select(DurableToolInvocationRow).where(
                        DurableToolInvocationRow.run_id == lease.run_id
                    )
                )
                assert (
                    row.state == "UNKNOWN" and row.remote_operation["arguments"] == args
                )
                assert row.remote_operation["operation_id"] == operation_id(
                    lease.run_id, row.invocation_id
                )
                assert row.committed_result is None
            # 相同主体换 Run 并重新审批也不能绕过尚未确认的首次提交。
            duplicate, _ = await _invoke(
                database, principal, space, registry, governance, service, "submit_job", args,
                decision=ApprovalDecisionValue.APPROVE, expected_error=ToolExecutionFailed,
            )
            assert duplicate.run_id != lease.run_id
            async with database.session() as session:
                second = await session.scalar(select(DurableToolInvocationRow).filter_by(run_id=duplicate.run_id))
                assert second.remote_operation is None
            return
        await _invoke(
            database,
            principal,
            space,
            registry,
            governance,
            service,
            "submit_job",
            args,
            decision=ApprovalDecisionValue.REJECT,
            expected_error=ToolApprovalRejectedError,
        )
        write_grants = os.environ["LOCAL_AGENT_MCP_WRITE_GRANTS"]
        monkeypatch.setenv(
            "LOCAL_AGENT_MCP_SECRET_ALTERNATE", os.environ["WP2_MCP_SUBJECT"]
        )
        rebound = write_grants.replace(
            "LOCAL_AGENT_MCP_SECRET_EXECUTION", "LOCAL_AGENT_MCP_SECRET_ALTERNATE"
        )
        invalidated, errors = await _invoke(
            database,
            principal,
            space,
            registry,
            governance,
            service,
            "submit_job",
            args,
            decision=ApprovalDecisionValue.APPROVE,
            expected_error=ToolExecutionFailed,
            before_decision=lambda: monkeypatch.setenv(
                "LOCAL_AGENT_MCP_WRITE_GRANTS", rebound
            ),
        )
        monkeypatch.setenv("LOCAL_AGENT_MCP_WRITE_GRANTS", write_grants)
        assert errors[0].error.side_effect_state.value == "NOT_STARTED"
        async with database.session() as session:
            row = await session.scalar(
                select(DurableToolInvocationRow).where(
                    DurableToolInvocationRow.run_id == invalidated.run_id
                )
            )
            assert row.remote_operation is None
        with pytest.raises(ToolAdapterInvocationError, match="输入约束"):
            registry.require("taskmesh_submit_job").adapter.build_invocation(
                json.dumps({**args, "operation_id": "model-forged"})
            )
        _, errors = await _invoke(
            database,
            principal,
            space,
            registry,
            governance,
            service,
            "submit_job",
            {**args, "priority": "HIGH"},
            decision=ApprovalDecisionValue.APPROVE,
            expected_error=ToolExecutionFailed,
        )
        assert errors[0].error.safe_error_code == "TASKMESH_FORBIDDEN"
        lease, results = await _invoke(
            database,
            principal,
            space,
            registry,
            governance,
            service,
            "submit_job",
            args,
            decision=ApprovalDecisionValue.APPROVE,
        )
        output = json.loads(results[0].output.content)
        job_id = output["data"]["job_id"]
        async with database.session() as session:
            record = await session.get(
                DurableToolInvocationRow, results[0].invocation_id
            )
            assert record.state == "COMMITTED"
            assert record.remote_operation["external_job_id"] == job_id
            assert record.remote_operation["operation_id"] == operation_id(
                lease.run_id, record.invocation_id
            )
            assert record.remote_operation["arguments"] == args
        _, status = await _invoke(
            database,
            principal,
            space,
            registry,
            governance,
            service,
            "get_job_status",
            {"job_id": job_id},
            decision=ApprovalDecisionValue.APPROVE,
        )
        assert json.loads(status[0].output.content)["state"] == "OK"
        exchange = os.environ.get("WP2_MCP_EXCHANGE")
        if exchange:
            # 已受理的外部 Job 独立于提交者的 Run。取消不能制造远端停止或安全结算。
            control = DurableRunControlService(database)
            await control.request_cancel(lease.run_id, "USER_CANCELLED")
            assert await control.cancel_intent(lease.run_id)
            work = Path(exchange)
            (work / "agentcore-job.txt").write_text(str(job_id), encoding="ascii")
            ids = work / "agentcore-execution.json"
            assert await _wait_for(ids.exists, timeout=70)
            _, cases = await _invoke(
                database,
                principal,
                space,
                registry,
                governance,
                service,
                "get_case_results",
                {"job_id": job_id, **json.loads(ids.read_text(encoding="utf-8"))},
                decision=ApprovalDecisionValue.APPROVE,
            )
            assert (
                json.loads(cases[0].output.content)["data"]["items"][0]["outcome"]
                == "PASS"
            )
        else:
            _, stop = await _invoke(
                database,
                principal,
                space,
                registry,
                governance,
                service,
                "stop_job",
                {"job_id": job_id, "reason": "WP2"},
                decision=ApprovalDecisionValue.APPROVE,
            )
            assert json.loads(stop[0].output.content)["state"] == "ACCEPTED"
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.environ.get("WP2_MCP_PHASE") != "recover", reason="需前一进程持久化 UNKNOWN"
)
async def test_taskmesh_recover_after_restart(monkeypatch):
    database = Database(DatabaseConfig(url=_test_database_url(), use_null_pool=True))
    control = DurableRunControlService(database)
    repository = DurableExecutionRepository(database, control)
    service = DurableToolInvocationService(database)
    client = None
    try:
        (candidate,) = await repository.reconciliation_candidates()
        scope = candidate.remote_operation["scope"]
        _configure_grants(
            monkeypatch, "taskmesh/{tenant_id}/{space_id}/{user_id}".format(**scope)
        )
        client, registry, _ = await _registry(os.environ["WP2_MCP_URL"], monkeypatch)
        lease = await control.claim(
            candidate.run_id, "wp2-agentcore-restarted", tool_recovery=candidate
        )
        recovered = await service.reconcile_durable_record(
            lease=lease,
            provider=registry.require(candidate.tool_name).adapter,
            invocation_id=candidate.invocation_id,
        )
        assert recovered.state.value == "COMMITTED"
        assert (
            recovered.provider_operation_id
            == candidate.remote_operation["operation_id"]
        )
        job_id = json.loads(recovered.committed_result["output"]["content"])["data"][
            "job_id"
        ]
        assert job_id == int(os.environ["WP2_MCP_JOB_ID"])
        async with database.session() as session:
            row = await session.get(DurableToolInvocationRow, candidate.invocation_id)
            assert row.remote_operation["external_job_id"] == job_id
            assert (
                row.remote_operation["arguments"]
                == candidate.remote_operation["arguments"]
            )
    finally:
        if client:
            await client.close()
        await database.close()


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("WP2_MCP_BROWSER"), reason="需 Chromium 联合夹具"
)
async def test_mcp_workspace_browser(clean_database, monkeypatch, tmp_path):
    import server
    import uvicorn
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from core.auth import AuthService, AuthorizationService
    from core.workspace.configuration import WorkspaceConfiguration
    from tests.test_stage6_wp2_ownership import _disabled_rate_limiter, _token

    owner = _principal(await _create_user(clean_database, ("USER",)), "USER")
    member = _principal(await _create_user(clean_database, ("USER",)), "USER")
    workspace = WorkspaceService(clean_database)
    space = (await workspace.create_team(owner, "MCP 浏览器验收")).space
    await workspace.put_member(owner, space.id, member.user_id, "MEMBER")
    prefix = f"taskmesh/{space.tenant_id}/{space.id}"
    _configure_grants(monkeypatch, f"{prefix}/{owner.user_id}")
    grants = json.loads(os.environ["LOCAL_AGENT_MCP_READ_GRANTS"])
    grants[f"{prefix}/{member.user_id}/get_job_status"] = list(
        next(iter(grants.values()))
    )
    monkeypatch.setenv("LOCAL_AGENT_MCP_READ_GRANTS", json.dumps(grants))
    client, _, _ = await _registry(os.environ["WP2_MCP_URL"], monkeypatch)
    info = client.initialize_info
    tools = await client.list_tools()
    snapshot = McpDiscoverySnapshot(
        (
            McpServerDiscoveryResult(
                "taskmesh",
                McpServerDiscoveryStatus.AVAILABLE,
                server_info_name=info.server_name,
                server_info_version=info.server_version,
                tools=tools,
            ),
        )
    )
    config = replace(client.server_config, workspace_managed=True)
    await client.close()

    private = Ed25519PrivateKey.generate()
    settings = SimpleNamespace(
        jwt_public_key=private.public_key().public_bytes(
            Encoding.PEM, PublicFormat.SubjectPublicKeyInfo
        ),
        jwt_issuer="test-issuer",
        jwt_audience="test-api",
        jwt_allowed_algorithm="EdDSA",
        jwt_clock_skew_seconds=0,
    )
    application = SimpleNamespace(
        workspace_targets=lambda *_: {}, workspace_runtime_instances=lambda *_: []
    )
    for key, value in {
        "workspace_mcp": WorkspaceMcp(clean_database, (config,), snapshot),
        "workspace_service": workspace,
        "workspace_configuration": WorkspaceConfiguration(
            clean_database, application, None, {}
        ),
        "auth_service": AuthService(clean_database, settings),
        "authorization_service": AuthorizationService(clean_database),
        "rate_limiter": _disabled_rate_limiter(),
    }.items():
        monkeypatch.setattr(server.app.state, key, value, raising=False)
    with socket(AF_INET, SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        api = uvicorn.Server(
            uvicorn.Config(server.app, lifespan="off", log_level="warning")
        )
        worker = asyncio.create_task(api.serve(sockets=[listener]))
        try:
            assert await _wait_for(lambda: api.started or worker.done())
            assert api.started
            command = await asyncio.create_subprocess_exec(
                "node",
                os.environ["WP2_MCP_BROWSER"],
                env={
                    **os.environ,
                    "WP2_WEB_URL": address,
                    "WP2_WEB_SPACE": str(space.id),
                    "WP2_WEB_OWNER": _token(private, owner.user_id, ["USER"]),
                    "WP2_WEB_MEMBER": _token(private, member.user_id, ["USER"]),
                    "WP2_WEB_SCREENSHOT": str(tmp_path / "mcp-admin.png"),
                },
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            output, _ = await asyncio.wait_for(command.communicate(), 45)
            assert command.returncode == 0, output.decode("utf-8", errors="replace")
        finally:
            api.should_exit = True
            await asyncio.wait_for(worker, 5)
