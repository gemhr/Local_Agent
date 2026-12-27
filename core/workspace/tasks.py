"""工作台任务接纳，复用现有 Run producer 与 WorkflowService。"""

from dataclasses import replace
from functools import partial
from uuid import UUID, uuid4

from sqlalchemy import select

from core.agent_platform.application import AgentApplicationError, ExecutionRequest
from core.auth import AuthorizationAction, ObjectAuthorizationService
from core.chat_service import ChatRuntimeTransportError
from core.persistence.models import ClientDeliveryEventRow, ExternalRunRow, RunControlRow, WorkspaceAgentSubmissionRow
from core.persistence.repositories.runtime import lock_run_scope
from core.runtime.execution_aggregate import canonical_payload_digest
from core.runtime.memory_scope import MemoryAccessContext
from core.workspace.configuration import WorkspaceConfiguration, _check_revision
from core.workspace.runtime_bindings import WorkspaceRuntimeBindings
from core.workspace.service import WorkspaceError, WorkspaceService
from core.sandbox.worker.workspace_bundle import pack, WorkspaceInvalid


class WorkspaceTasks:
    def __init__(self, database, application, workflow, authorization, supervisor, admission_gate, sandbox_manager=None,
                 personal_dispatch=None):
        self.database = database
        self.application = application
        self.workflow = workflow
        self.authorization = authorization
        self.supervisor = supervisor
        self.admission_gate = admission_gate
        self.runtime_bindings = WorkspaceRuntimeBindings(database, application)
        self.sandbox_manager = sandbox_manager
        self.personal_dispatch = personal_dispatch

    @staticmethod
    def _run_view(row):
        return {
            "kind": "AGENT", "run_id": row.run_id, "status": "ACCEPTED", "space_id": row.space_id,
            "events_url": f"/api/v1/runs/{row.run_id}/events",
        }

    @staticmethod
    async def _admitted(session, row) -> bool:
        configuration = row.configuration
        kind = configuration["runtime_kind"]
        if kind in {"OPENCODE", "DSH"}:
            instance_id = configuration.get("runtime_target_id", configuration["runtime_instance_id"])
            external = await session.get(ExternalRunRow, row.run_id)
            return (
                external is not None and instance_id is not None
                and external.runtime_kind == kind and external.instance_id == instance_id
                and external.tenant_id == row.tenant_id and external.user_id == str(row.owner_user_id)
                and external.session_id == row.run_id
                and external.agent_id == configuration["agent_id"]
                and external.agent_version == configuration["agent_version"]
                and ("runtime_execution_digest" not in configuration
                     or external.target_digest == configuration["runtime_execution_digest"])
                and (kind != "DSH" or "runtime_target_id" in configuration)
            )
        if kind != "NATIVE" or configuration["runtime_instance_id"] is not None:
            return False
        control = await session.get(RunControlRow, row.run_id)
        if control is None or control.fencing_token == 0:
            return False
        # Native 的首次 fence 和 started 早于计划及执行根写入。
        return await session.scalar(select(ClientDeliveryEventRow.cursor).where(
            ClientDeliveryEventRow.run_id == row.run_id, ClientDeliveryEventRow.event_type == "run.started",
        ).limit(1)) is not None

    async def launch_workflow(self, principal, space_id, payload):
        run = await self.workflow.create(
            principal, payload.workflow_id, payload.request_id, payload.version, space_id=space_id,
            incident_id=str(payload.incident_id) if payload.incident_id is not None else None,
            execution_id=str(payload.execution_id) if payload.execution_id is not None else None,
        )
        run_id = run["workflow_run_id"]
        return {
            "kind": "WORKFLOW", "workflow_run_id": run_id, "status": run["status"],
            "space_id": space_id, "detail_url": f"/api/v1/workflow-runs/{run_id}",
        }

    async def launch_agent(self, principal, space_id, payload, *, evaluation=None):
        request_digest = canonical_payload_digest({
            "space_id": str(space_id), **payload.model_dump(mode="json"),
            **({"evaluation": evaluation} if evaluation is not None else {}),
        })
        slot = None
        stream = None
        try:
            async with self.database.transaction() as session:
                await lock_run_scope(session, f"workspace-agent:{principal.tenant_id}:{principal.user_id}:{payload.request_id}")
                await WorkspaceService.require_write_access_in_session(session, principal, space_id, manage=evaluation is not None)
                prior = await session.scalar(select(WorkspaceAgentSubmissionRow).where(
                    WorkspaceAgentSubmissionRow.tenant_id == principal.tenant_id,
                    WorkspaceAgentSubmissionRow.owner_user_id == principal.user_id,
                    WorkspaceAgentSubmissionRow.request_id == payload.request_id,
                ))
                if prior is not None:
                    if prior.request_digest != request_digest:
                        raise WorkspaceError("WORKSPACE_REQUEST_CONFLICT", 409, "This request key is already in use.")
                    if not await self._admitted(session, prior):
                        raise WorkspaceError("WORKSPACE_ADMISSION_UNCONFIRMED", 409, "Execution admission is not confirmed.")
                    return self._run_view(prior)
                if not self.admission_gate.accepts_new_runs:
                    raise WorkspaceError("RUNTIME_SHUTTING_DOWN", 503, "Runtime is shutting down.")
                if payload.sandbox and (evaluation is not None or not self.sandbox_manager or not self.sandbox_manager.formal):
                    raise WorkspaceError("SANDBOX_UNAVAILABLE", 409, "当前任务不可启用 Sandbox")
                try:
                    request, configuration = await self._resolve_agent(session, principal, space_id, payload, evaluation)
                except AgentApplicationError as exc:
                    raise WorkspaceError(exc.error_code, 422, exc.safe_message) from None
                if evaluation is not None:
                    expected = evaluation["definition_digest"]
                    actual = canonical_payload_digest(configuration.get("asset", {}).get("release") or configuration.get("agent_config") or {
                        "agent_id": configuration["agent_id"], "agent_version": configuration["agent_version"],
                    })
                    if expected != actual:
                        raise WorkspaceError("EVALUATION_TARGET_DRIFT", 409, "已冻结的 Agent 修订不可执行")
                    attempt_id = str(payload.request_id)
                    request = replace(request, run_id=attempt_id, session_id=attempt_id)
                    configuration["evaluation"] = evaluation
                personal = (configuration.get("agent_config") or {}).get("personal_runtime")
                if personal and (evaluation is not None or payload.sandbox or self.personal_dispatch is None):
                    raise WorkspaceError("PERSONAL_RUNTIME_DISPATCH_UNAVAILABLE", 409, "当前任务不允许个人设备派发")
                if not personal:
                    slot = await self.supervisor.try_acquire_slot()
                    if slot is None:
                        raise WorkspaceError("WORKSPACE_RUNTIME_BUSY", 503, "Runtime capacity is full. Retry this request.")
                access = MemoryAccessContext.from_principal(principal, request.agent_id, request.session_id)
                row = WorkspaceAgentSubmissionRow(
                    run_id=request.run_id, request_id=payload.request_id, space_id=space_id,
                    tenant_id=principal.tenant_id, owner_user_id=principal.user_id, request_digest=request_digest,
                    configuration=configuration,
                )
                await ObjectAuthorizationService.bind_new_in_transaction(
                    session, principal, "RUN", request.run_id, space_id=space_id,
                )
                await ObjectAuthorizationService.bind_new_in_transaction(
                    session, principal, "CONVERSATION", access.conversation_id, space_id=space_id,
                )
                if personal:
                    await self.personal_dispatch.enqueue(session, principal, space_id, request, configuration, access)
                session.add(row)
                if personal:
                    return self._run_view(row)
            await self.authorization.authorize(principal, "RUN", request.run_id, AuthorizationAction.PROCESS)
            if not self.admission_gate.accepts_new_runs:
                raise WorkspaceError("RUNTIME_SHUTTING_DOWN", 503, "Runtime is shutting down.")
            options = {}
            if configuration.get("sandbox"):
                options["sandbox_task"] = True
            if "asset" in configuration:
                options["asset_task"] = True
            if evaluation is not None or "asset" in configuration or payload.regression:
                options["ordinary_chat"] = True
            if evaluation is not None:
                options["evaluation_read_only"] = True
            if "runtime_target_id" in configuration:
                options["before_dispatch"] = partial(
                    self.runtime_bindings.require_dispatch, principal=principal, space_id=space_id,
                    snapshot=configuration,
                )
                options["workspace_volume_generation"] = configuration["runtime_environment"].get("volume_generation")
            elif configuration["runtime_instance_id"] is not None:
                options["before_dispatch"] = partial(
                    self.runtime_bindings.require_fixed_dispatch, principal=principal, space_id=space_id,
                    instance_id=configuration["runtime_instance_id"],
                )
            stream = self.application.stream(
                request, memory_access_context=access, retrieval_cache_authz_domain=principal.authz_domain_id,
                require_new_run=payload.runtime_kind == "NATIVE", **options,
            )
            event = await anext(stream, None)
            async with self.database.session() as session:
                if (event is None or event.kind != "started" or event.run_id != request.run_id
                        or not await self._admitted(session, row)):
                    raise WorkspaceError("WORKSPACE_ADMISSION_UNCONFIRMED", 409, "Execution admission is not confirmed.")
            self.supervisor.spawn(request.run_id, stream, reserved_slot=slot)
            slot = stream = None
            return self._run_view(row)
        except (AgentApplicationError, ChatRuntimeTransportError) as exc:
            raise WorkspaceError(exc.error_code, 409 if exc.error_code == "RUN_ALREADY_ACCEPTED" else 503,
                                 "Execution admission failed.") from None
        finally:
            if slot is not None:
                self.supervisor.release_slot(slot)
            if stream is not None:
                await stream.aclose()

    async def _resolve_agent(self, session, principal, space_id, payload, evaluation=None):
        config = None
        if payload.config_id is not None:
            config = await WorkspaceConfiguration.agent_in_space(session, principal, space_id, payload.config_id)
            _check_revision(config.revision, payload.expected_revision)
        target_id = payload.runtime_instance_id
        personal = config.personal_runtime if config is not None else None
        kind = personal["harness"] if personal else self.application.runtime_kind(target_id)
        binding = adapter = None
        if kind is None and target_id is not None:
            try:
                binding_id = UUID(target_id)
            except ValueError:
                pass
            else:
                binding, adapter = await self.runtime_bindings.resolve(session, principal, space_id, binding_id)
                kind, target_id = adapter.kind, binding.target_id
        if kind != payload.runtime_kind or (kind == "DSH" and binding is None and not personal):
            raise AgentApplicationError("RUNTIME_INSTANCE_UNAVAILABLE", "Runtime 实例不可用于此工作台任务")
        snapshot = {"runtime_kind": kind, "runtime_instance_id": payload.runtime_instance_id}
        if payload.regression:
            from core.agent_platform import missions as ms, signal_ci
            mission = await session.get(ms.Mission, payload.regression)
            cycle = await session.scalar(select(ms.Cycle).filter_by(mission_id=payload.regression, cycle_no=1))
            if (not mission or not cycle or cycle.request_id != payload.request_id
                    or mission.mission_kind != signal_ci.KIND or mission.owner_user_id != principal.user_id
                    or mission.tenant_id != principal.tenant_id or mission.status != "WAITING"
                    or mission.reason_code != "PENDING_APPROVAL"
                    or mission.definition_json["scope"]["team"] != str(space_id)):
                ms.deny("CI_INTENT_UNAVAILABLE")
            await ms.authority(session, mission)
            snapshot["regression"] = str(mission.mission_id)
        if payload.asset_version or payload.logical_asset:
            from core.workspace import assets
            space = (await WorkspaceService.require_access_in_session(session, principal, space_id)).space
            from core.workspace.asset_routes import admission, chosen
            if evaluation and evaluation.get("asset"):
                from core.workspace.release_evaluation import active_source, composition
                claim = evaluation["asset"]
                grant, source = await active_source(session, space, payload.asset_version)
                version, data, _ = await composition(session, space, source, UUID(claim["host"]))
                assets.require(str(grant.project) == evaluation["project"] and str(source.id) == claim["source"]
                               and source.digest == claim["content"] and version.digest == claim["host_digest"]
                               and assets.digest([data["skills"], data["tools"]]) == claim["dependencies"])
                routing = dict(release=claim, role="EVALUATION")
            else:
                assets.require(not evaluation)
                key = payload.asset_version or await chosen(session, space, principal.user_id, payload.logical_asset)
                version = await assets.resolve(session, space, key, "AGENT")
                routing = await admission(session, space, principal.user_id, version)
                await assets.validate(session, space, principal, version, self, self.workspace_mcp)
                data = version.snapshot
                if payload.skill_trial:
                    from core.workspace.release_evaluation import Candidate, composition
                    trial = await assets.resolve(session, space, payload.skill_trial, "SKILL")
                    hit = await admission(session, space, principal.user_id, trial)
                    assets.require(hit["role"] == "CANARY")
                    grant = await session.get(Candidate, (space.id, trial.source_id))
                    assets.require(grant and grant.evaluation.get("status") == "PASS")
                    claim = grant.evaluation["spec"]["identity"]
                    _, data, _ = await composition(session, space, trial, version.id)
                    assets.require(str(version.id) == claim["host"] and version.digest == claim["host_digest"]
                                   and trial.digest == claim["content"])
                    routing.update(trial=str(trial.id), skill_route=hit)
            agent = self.application.workspace_text_agent(data["base_agent_id"], data["base_agent_version"])
            text = f"配置任务指令\n{data['instructions']}\n\n本次任务说明\n{payload.input}"
            snapshot["asset"] = dict(**routing, id=str(version.id), number=version.number, digest=version.digest,
                                     skills=data["skills"], tools=data["tools"])
        elif config is not None:
            agent = self.application.workspace_text_agent(config.base_agent_id, config.base_agent_version)
            text = f"配置任务指令\n{config.instructions}\n\n本次任务说明\n{payload.input}"
            snapshot["agent_config"] = {
                **WorkspaceConfiguration.agent_view(config), "id": str(config.id),
                "space_id": str(config.space_id), "owner_user_id": str(config.owner_user_id),
            }
        else:
            agent = self.application.workspace_text_agent(payload.agent_id, payload.agent_version)
            text = payload.input
        if payload.sandbox:
            if not {"execute_python", "execute_shell"}.intersection(agent.allowed_tools):
                raise AgentApplicationError("SANDBOX_AGENT_DENIED", "当前 Agent 未获准使用 Sandbox")
            files = payload.sandbox_files
            try:
                if any("/" in name or len(value.encode("utf-8")) > 16384 or "\0" in value
                       for name, value in files.items()):
                    raise WorkspaceInvalid("SANDBOX_INPUT_SIZE_OR_PATH")
                pack({f"inputs/{name}": value.encode("utf-8") for name, value in files.items()})
            except (WorkspaceInvalid, UnicodeError):
                raise AgentApplicationError("SANDBOX_INPUT_INVALID", "Sandbox 输入要求每个 UTF-8 文本文件不超过 16 KiB") from None
            snapshot.update(sandbox=True, sandbox_files=files, sandbox_roles=sorted(principal.roles),
                            sandbox_auth_expires_at=principal.expires_at.isoformat())
            listing = ", ".join("inputs/" + name for name in sorted(files))
            text += ("\n\n此任务可使用 execute_python 或 execute_shell。以工作目录为根读取 inputs 中的数据，"
                     "将用户需要下载的 UTF-8 文件写入 artifacts/。根据工具返回确认执行与发布结果。")
            if listing:
                text += "\n输入文件：" + listing
        if binding is not None:
            snapshot.update(
                runtime_target_id=target_id, runtime_revision=binding.target_revision,
                runtime_target_digest=adapter.workflow_target_digest, runtime_execution_digest=adapter.target_digest,
                runtime_environment={key: binding.environment[key] for key in ("version", "volume_generation")
                                     if key in binding.environment},
                runtime_capabilities=sorted(getattr(adapter, "capabilities", ("text_execution",))),
                runtime_purpose="AGENT_TEXT",
            )
        elif target_id is not None:
            await self.runtime_bindings.require_eligible(session, space_id, target_id)
            snapshot["runtime_target_digest"] = self.application.require_workspace_instance(
                payload.runtime_instance_id, principal, "AGENT_TEXT", space_id=space_id,
            )
        snapshot.update(agent_id=agent.agent_id, agent_version=agent.agent_version, input_digest=canonical_payload_digest(text))
        run_id = str(uuid4())
        return ExecutionRequest(
            agent.agent_id, text, run_id=run_id, session_id=run_id,
            expected_agent_version=agent.agent_version, runtime_instance_id=target_id,
            timeout_seconds=payload.timeout_seconds,
        ), snapshot
