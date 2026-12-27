"""业务 Agent 的唯一执行入口及其稳定请求/结果值。"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from contextlib import aclosing
import math
import json
from collections.abc import AsyncIterator, Mapping
from types import MappingProxyType
from typing import Any, TYPE_CHECKING

from core.runtime.memory_scope import MemoryAccessContext
from core.runtime.state import RunStatus, StopReason
from core.agent_platform.runtime_adapter import (
    DshTurnEvidence,
    ExecutionResult,
    NativeRuntimeAdapter,
    RuntimeAdapter,
    RuntimeAdapterError,
    RuntimeRequest,
)
from core.runtime.business_output_schema import schema_matches as _schema_matches
from core.auth import AUTHORIZATION_FORBIDDEN, AuthError
from core.persistence.repositories.external_runs import ExternalRunConflict

if TYPE_CHECKING:
    from core.agent_platform.dsh_runtime_adapter import DshRuntimeAdapter
    from core.agent_platform.opencode_runtime_adapter import OpenCodeRuntimeAdapter
    from core.persistence.repositories.external_runs import ExternalRunRepository


class AgentApplicationError(RuntimeError):
    """不泄露内部 Runtime 对象的业务入口拒绝。"""

    def __init__(self, error_code: str, safe_message: str) -> None:
        self.error_code = error_code
        self.safe_message = safe_message
        super().__init__(f"{safe_message} (error_code={error_code})")


@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    agent_id: str
    input: str
    session_id: str | None = None
    run_id: str | None = None
    timeout_seconds: float | None = None
    expected_agent_version: str | None = None
    expected_workflow_version: str | None = None
    options: Any = None
    runtime_instance_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.agent_id, str) or not self.agent_id.strip():
            raise ValueError("agent_id 不能为空")
        if not isinstance(self.input, str):
            raise ValueError("input 必须是字符串")
        if self.session_id is not None and (not isinstance(self.session_id, str) or not self.session_id.strip()):
            raise ValueError("session_id 必须是非空字符串")
        if self.run_id is not None and (not isinstance(self.run_id, str) or not self.run_id.strip()):
            raise ValueError("run_id 必须是非空字符串")
        if self.timeout_seconds is not None and (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(float(self.timeout_seconds))
            or self.timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds 必须是正有限数")
        for name in ("expected_agent_version", "expected_workflow_version", "runtime_instance_id"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"{name} 必须是非空字符串")
        if self.options is not None and not isinstance(self.options, dict):
            raise ValueError("options 必须是业务选项对象")
        if self.options is not None:
            try:
                json.dumps(self.options, ensure_ascii=False, allow_nan=False)
            except (TypeError, ValueError):
                raise ValueError("options 必须只包含有限 JSON 值") from None
            object.__setattr__(self, "options", MappingProxyType(dict(self.options)))


@dataclass(frozen=True, slots=True)
class ExecutionEvent:
    kind: str
    run_id: str | None
    trace_id: str | None
    session_id: str | None
    agent_id: str
    agent_version: str
    workflow_id: str | None
    workflow_version: str | None
    output_delta: str | None = None
    control_delta: str | None = None
    status: RunStatus | None = None
    stop_reason: StopReason | None = None
    error_code: str | None = None
    safe_message: str = ""
    business_output_valid: bool | None = None
    business_error_code: str | None = None
    output_disposition: str = "NOT_EVALUATED"


class AgentApplicationService:
    """解析冻结注册、执行 Runtime 并投影其真实 terminal outcome。"""

    def __init__(
        self, chat_service, registry, *,
        runtime_adapter: RuntimeAdapter | None = None,
        runtime_instances: Mapping[str, OpenCodeRuntimeAdapter | DshRuntimeAdapter] | None = None,
        external_runs: ExternalRunRepository | None = None,
    ) -> None:
        self._chat_service = chat_service
        self._registry = registry
        self._native_adapter = (
            runtime_adapter if isinstance(runtime_adapter, NativeRuntimeAdapter)
            else NativeRuntimeAdapter(chat_service)
        )
        self._runtime_adapter = runtime_adapter if runtime_adapter is not None else self._native_adapter
        self._runtime_instances = dict(runtime_instances or {})
        self._external_runs = external_runs

    def _select_runtime(self, request: ExecutionRequest) -> RuntimeAdapter:
        if request.runtime_instance_id is None:
            return self._runtime_adapter
        adapter = self._runtime_instances.get(request.runtime_instance_id)
        # WP2 只开放普通文本入口，避免绕过业务 Agent 的工具及执行策略。
        if adapter is None or request.agent_id != "core_router":
            raise AgentApplicationError("RUNTIME_INSTANCE_UNAVAILABLE", "Runtime 实例未启用或不可用于此 Agent")
        return adapter

    @staticmethod
    def _validate_dsh_capabilities(adapter, registration, definition) -> None:
        if getattr(adapter, "kind", None) != "DSH":
            return
        required = definition.capabilities | getattr(registration, "capabilities", frozenset())
        if not required.issubset(adapter.capabilities):
            raise AgentApplicationError("DSH_CAPABILITY_UNAVAILABLE", "DSH 实例不具备此 Agent 所需的能力")

    def runtime_kind(self, instance_id: str | None) -> str | None:
        if instance_id is None:
            return "NATIVE"
        adapter = self._runtime_instances.get(instance_id)
        return getattr(adapter, "kind", "OPENCODE") if adapter is not None else None

    def is_company_runtime(self, instance_id: str) -> bool:
        from core.agent_platform.opencode_runtime_adapter import OpenCodeRuntimeAdapter

        adapter = self._runtime_instances.get(instance_id)
        return bool(isinstance(adapter, OpenCodeRuntimeAdapter) and adapter.company_cloud)

    def validate_workflow_step(self, request: ExecutionRequest, principal) -> str | None:
        """复用业务输入、Agent 版本和实例限制，返回外部派发配置的摘要。"""
        self._resolve_request(request)
        self._select_runtime(request)
        if request.runtime_instance_id is not None:
            return self.require_workflow_instance_access(request.runtime_instance_id, principal)
        return None

    def workspace_text_agent(self, agent_id: str = "core_router", version: str | None = None):
        if agent_id != "core_router":
            raise AgentApplicationError("WORKSPACE_AGENT_UNAVAILABLE", "Agent 未获准用于工作台文本任务")
        _, definition, _, _, _ = self._resolve_request(ExecutionRequest(agent_id, "", expected_agent_version=version))
        if definition.input_schema is not None or definition.output_schema is not None:
            raise AgentApplicationError("WORKSPACE_AGENT_UNAVAILABLE", "Agent 不再提供受信文本入口")
        return definition

    def workspace_targets(self, principal, space_id) -> dict:
        targets = {}
        for instance_id, adapter in self._runtime_instances.items():
            if not getattr(adapter, "allows_workspace", lambda _: False)(space_id) or "AGENT_TEXT" not in adapter.workspace_purposes():
                continue
            try:
                adapter.require_workflow_access(principal)
                registration, definition, *_ = self._resolve_request(ExecutionRequest("core_router", ""))
                self._validate_dsh_capabilities(adapter, registration, definition)
            except (AuthError, AgentApplicationError):
                continue
            targets[instance_id] = adapter
        return targets

    def require_workspace_instance(self, instance_id: str, principal, purpose: str, *, space_id=None) -> str:
        target = self.require_workflow_instance_access(instance_id, principal)
        adapter = self._runtime_instances[instance_id]
        if purpose not in adapter.workspace_purposes():
            raise AgentApplicationError("RUNTIME_INSTANCE_PURPOSE_DENIED", "实例未获准用于此任务用途")
        if space_id is not None and not adapter.allows_fixed_workspace(space_id):
            raise AuthError(AUTHORIZATION_FORBIDDEN, 403)
        return target

    def workspace_runtime_instances(self, principal, space_id) -> list[dict]:
        instances = [{
            "id": "native", "name": "Native", "kind": "NATIVE", "deployment": None,
            "purposes": ["AGENT_TEXT"], "agent_ids": ["core_router"], "status": "CONFIGURED",
        }]
        for instance_id, adapter in sorted(self._runtime_instances.items()):
            if getattr(adapter, "kind", None) == "DSH":
                continue
            try:
                adapter.require_workflow_access(principal)
            except AuthError:
                continue
            purposes = adapter.workspace_purposes()
            if not adapter.allows_fixed_workspace(space_id):
                purposes = tuple(purpose for purpose in purposes if purpose != "AGENT_TEXT")
            if purposes:
                instances.append({
                    "id": instance_id, "name": instance_id, "kind": "OPENCODE",
                    "deployment": adapter.deployment, "purposes": purposes,
                    "agent_ids": ["core_router"], "status": "CONFIGURED",
                })
        return instances

    def require_workflow_instance_access(self, instance_id: str, principal) -> str:
        adapter = self._runtime_instances.get(instance_id)
        if adapter is None:
            raise AgentApplicationError("RUNTIME_INSTANCE_UNAVAILABLE", "Runtime 实例未启用")
        adapter.require_workflow_access(principal)
        return adapter.workflow_target_digest

    def workflow_artifact_workspace(self, instance_id: str, principal, expected_target: str) -> str:
        if self.require_workflow_instance_access(instance_id, principal) != expected_target:
            raise AgentApplicationError("WORKFLOW_DEFINITION_DRIFT", "实例执行配置与冻结内容不一致")
        try:
            return self._runtime_instances[instance_id].workflow_artifact_workspace()
        except RuntimeAdapterError as exc:
            raise AgentApplicationError(exc.error_code, exc.safe_message) from None

    def workflow_repair_repository(self, instance_id: str, principal, expected_target: str) -> str:
        if self.require_workspace_instance(instance_id, principal, "WORKFLOW_CI_REPAIR") != expected_target:
            raise AgentApplicationError("WORKFLOW_DEFINITION_DRIFT", "修复仓库与冻结实例不一致")
        return self._runtime_instances[instance_id].workflow_repair_repository()

    def _registered_agent(self, agent_id: str, expected_version: str | None):
        try:
            registration = self._registry.require_entry(agent_id)
        except Exception:
            raise AgentApplicationError("UNKNOWN_AGENT", "Agent 未注册或不可作为入口") from None
        definition = getattr(registration, "definition", None)
        if definition is None:
            raise AgentApplicationError("AGENT_DEFINITION_UNAVAILABLE", "Agent 业务定义不可用")
        if expected_version is not None and expected_version != definition.agent_version:
            raise AgentApplicationError("AGENT_VERSION_MISMATCH", "Agent 版本与请求断言不一致")
        return registration, definition

    def validate_agent_version(self, agent_id: str, expected_version: str) -> None:
        self._registered_agent(agent_id, expected_version)

    def _resolve_request(self, request: ExecutionRequest):
        if not isinstance(request, ExecutionRequest):
            raise TypeError("request 必须是 ExecutionRequest")
        registration, definition = self._registered_agent(request.agent_id, request.expected_agent_version)
        workflow = getattr(registration, "workflow", None)
        workflow_id = workflow.workflow_id if workflow is not None else None
        workflow_version = workflow.workflow_version if workflow is not None else None
        if request.expected_workflow_version is not None and request.expected_workflow_version != workflow_version:
            raise AgentApplicationError("WORKFLOW_VERSION_MISMATCH", "Workflow 版本与请求断言不一致")
        options = request.options or {}
        if request.agent_id == "ci_execution_status" and options:
            raise AgentApplicationError("BUSINESS_OPTION_UNKNOWN", "状态查询不接受客户端策略选项")
        if set(options) - set(definition.business_options):
            raise AgentApplicationError("BUSINESS_OPTION_UNKNOWN", "请求包含未声明的业务选项")
        if "text" not in definition.accepted_input_types:
            raise AgentApplicationError("INPUT_TYPE_UNSUPPORTED", "Agent 不接受文本输入")
        if definition.input_schema is not None:
            try:
                input_value = json.loads(request.input)
            except (ValueError, TypeError):
                raise AgentApplicationError("BUSINESS_INPUT_INVALID", "业务输入不是有效 JSON") from None
            if not _schema_matches(definition.input_schema, input_value):
                raise AgentApplicationError("BUSINESS_INPUT_INVALID", "业务输入不符合 Agent 声明的 Schema")
        effective_input = request.input
        if options:
            effective_input = json.dumps(
                {"input": request.input, "options": dict(options)},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        return registration, definition, workflow_id, workflow_version, effective_input

    async def stream(
        self,
        request: ExecutionRequest,
        *,
        retrieval_cache_authz_domain: str | None = None,
        memory_access_context: MemoryAccessContext | None = None,
        require_new_run: bool = False,
        before_dispatch=None,
        workspace_volume_generation: str | None = None,
        ordinary_chat: bool = False,
        asset_task: bool = False,
        evaluation_read_only: bool = False,
        sandbox_task: bool = False,
        chat_model_profile: str | None = None,
        chat_use_knowledge: bool = False,
    ) -> AsyncIterator[ExecutionEvent]:
        """单次执行并只投影安全 identity、输出 delta 和 terminal。"""
        registration, definition, workflow_id, workflow_version, effective_input = self._resolve_request(request)
        adapter = self._select_runtime(request)
        external_runs = self._external_runs if request.runtime_instance_id is not None else None
        dsh = getattr(adapter, "kind", None) == "DSH"
        self._validate_dsh_capabilities(adapter, registration, definition)
        runtime_request = RuntimeRequest(
            agent_id=request.agent_id, input=effective_input, agent_version=definition.agent_version,
            workflow_id=workflow_id, workflow_version=workflow_version,
            run_id=request.run_id, session_id=request.session_id, timeout_seconds=request.timeout_seconds,
            retrieval_cache_authz_domain=retrieval_cache_authz_domain, memory_access_context=memory_access_context,
            runtime_instance_id=request.runtime_instance_id,
            require_new_run=require_new_run,
            before_dispatch=before_dispatch, workspace_volume_generation=workspace_volume_generation,
            ordinary_chat=ordinary_chat,
            asset_task=asset_task, evaluation_read_only=evaluation_read_only,
            sandbox_task=sandbox_task,
            chat_model_profile=chat_model_profile,
            chat_use_knowledge=chat_use_knowledge,
        )
        result = None
        deferred_deltas: list[str] = []
        try:
            async with aclosing(adapter.stream(runtime_request)) as events:
                async for event in events:
                    if isinstance(event, ExecutionResult):
                        result = event
                        if external_runs is not None:
                            result = self._validate_output(result, definition)
                            if dsh:
                                result = await self._finish_dsh(result)
                            elif result.business_output_valid and result.output is not None:
                                await external_runs.append_update(result.run_id, "output.delta", {"text": result.output})
                            if not dsh:
                                await external_runs.finish(result)
                        break
                    if dsh and event.kind == "output_delta":
                        continue
                    if event.kind == "output_delta" and definition.output_schema is not None:
                        deferred_deltas.append(event.text or "")
                        continue
                    if external_runs is not None:
                        if event.kind == "output_delta":
                            await external_runs.append_update(event.run_id, "output.delta", {"text": event.text})
                        elif event.kind == "control_delta":
                            await external_runs.append_update(event.run_id, "run.progress", {"phase": event.text})
                    yield ExecutionEvent(
                        kind=event.kind, run_id=event.run_id,
                        trace_id=event.trace_id if event.kind == "started" else None,
                        session_id=request.session_id or "default", agent_id=definition.agent_id,
                        agent_version=definition.agent_version, workflow_id=workflow_id,
                        workflow_version=workflow_version,
                        output_delta=event.text if event.kind == "output_delta" else None,
                        control_delta=event.text if event.kind == "control_delta" else None,
                    )
        except RuntimeAdapterError as exc:
            raise AgentApplicationError(exc.error_code, exc.safe_message) from None
        if result is None:
            raise AgentApplicationError("RUNTIME_RESULT_MISSING", "Runtime 未返回结构化结果")
        if request.runtime_instance_id is None:
            result = self._apply_registration(result, registration)
        if external_runs is None:
            result = self._validate_output(result, definition)
        if (dsh and result.output is not None) or (definition.output_schema is not None and result.business_output_valid):
            approved_deltas = [result.output] if request.runtime_instance_id is not None else deferred_deltas
            for delta in approved_deltas:
                yield ExecutionEvent(
                    kind="output_delta", run_id=result.run_id, trace_id=result.trace_id,
                    session_id=result.session_id, agent_id=result.agent_id,
                    agent_version=result.agent_version or definition.agent_version,
                    workflow_id=result.workflow_id, workflow_version=result.workflow_version,
                    output_delta=delta,
                )
        yield ExecutionEvent(
            kind="terminal", run_id=result.run_id, trace_id=result.trace_id,
            session_id=result.session_id, agent_id=result.agent_id,
            agent_version=result.agent_version or definition.agent_version,
            workflow_id=result.workflow_id, workflow_version=result.workflow_version,
            status=result.status, stop_reason=result.stop_reason,
            error_code=result.error_code, safe_message=result.safe_message,
            business_output_valid=result.business_output_valid,
            business_error_code=result.business_error_code,
            output_disposition=result.output_disposition,
        )

    @staticmethod
    def _validate_output(result: ExecutionResult, definition) -> ExecutionResult:
        if result.status is not RunStatus.SUCCEEDED:
            return replace(result, output_disposition="NOT_EVALUATED")
        if definition.output_schema is None:
            return replace(result, output_disposition="NOT_REQUIRED")
        try:
            value = json.loads(result.output or "")
        except (ValueError, TypeError):
            value = object()
        if not _schema_matches(definition.output_schema, value):
            return replace(
                result,
                error_code="BUSINESS_OUTPUT_INVALID",
                safe_message="Agent 输出不符合声明的业务 Schema",
                output=None,
                business_output_valid=False,
                business_error_code="BUSINESS_OUTPUT_INVALID",
                output_disposition="REJECTED",
                rejected_output=result.output,
            )
        return replace(result, business_output_valid=True, output_disposition="ACCEPTED")

    @staticmethod
    def _apply_registration(result: ExecutionResult, registration) -> ExecutionResult:
        definition = registration.definition
        return replace(
            result,
            toolset_identity=getattr(registration, "toolset_identity", None),
            resolved_model_profile_id=getattr(definition, "model_profile_id", None),
            resolved_retrieval_profile_id=getattr(definition, "retrieval_profile_id", None) or "NONE",
            resolved_memory_profile_id=getattr(definition, "memory_profile_id", None) or "NONE",
        )

    async def _finish_dsh(self, result: ExecutionResult) -> ExecutionResult:
        if result.output_disposition == "REJECTED":
            result = replace(result, status=RunStatus.FAILED, stop_reason=StopReason.UNHANDLED_ERROR)
        try:
            row = await self._external_runs.finish(result)
        except ExternalRunConflict:
            await self._external_runs.observe_unknown(result.run_id)
            raise AgentApplicationError("DSH_RESULT_UNKNOWN", "无法确认原 DSH 执行的最终结果") from None
        confirmed = row.dsh_confirmed_result
        evidence = DshTurnEvidence(**{field.name: confirmed[field.name] for field in fields(DshTurnEvidence)}) if confirmed else None
        if (
            row.terminal_status == result.status.value and row.stop_reason == result.stop_reason.value
            and row.error_code == result.error_code and row.trace_id == result.trace_id
            and (confirmed["body"] if confirmed else None) == result.output
            and (confirmed is None or (
                confirmed["output_disposition"] == result.output_disposition and evidence == result.dsh_turn
            ))
        ):
            return result
        rejected = row.error_code == "BUSINESS_OUTPUT_INVALID"
        disposition = confirmed["output_disposition"] if confirmed else ("REJECTED" if rejected else "NOT_EVALUATED")
        return replace(
            result, trace_id=row.trace_id, status=RunStatus(row.terminal_status), stop_reason=StopReason(row.stop_reason),
            error_code=row.error_code, safe_message="返回已保存的 DSH 执行终态",
            output=confirmed["body"] if confirmed else None, dsh_turn=evidence, rejected_output=None,
            business_output_valid={"ACCEPTED": True, "REJECTED": False}.get(disposition),
            business_error_code=row.error_code if rejected else None,
            output_disposition=disposition,
        )

    async def execute(
        self,
        request: ExecutionRequest,
        *,
        retrieval_cache_authz_domain: str | None = None,
        memory_access_context: MemoryAccessContext | None = None,
        adaptive_route: dict | None = None,
        require_new_run: bool = False,
        workflow_dispatch_token: str | None = None,
        before_dispatch=None,
        workspace_volume_generation: str | None = None,
    ) -> ExecutionResult:
        registration, definition, workflow_id, workflow_version, effective_input = self._resolve_request(request)
        adapter = self._select_runtime(request)
        self._validate_dsh_capabilities(adapter, registration, definition)
        runtime_request = RuntimeRequest(
            agent_id=request.agent_id, input=effective_input, agent_version=definition.agent_version,
            workflow_id=workflow_id, workflow_version=workflow_version,
            run_id=request.run_id, session_id=request.session_id, timeout_seconds=request.timeout_seconds,
            retrieval_cache_authz_domain=retrieval_cache_authz_domain, memory_access_context=memory_access_context,
            runtime_instance_id=request.runtime_instance_id,
            require_new_run=require_new_run,
            workflow_dispatch_token=workflow_dispatch_token,
            before_dispatch=before_dispatch, workspace_volume_generation=workspace_volume_generation,
        )
        single_call = definition.business_options.get("stage13_single_call") is True
        if request.runtime_instance_id is not None:
            if adaptive_route is not None or single_call:
                raise AgentApplicationError("RUNTIME_INSTANCE_UNAVAILABLE", "Runtime 实例未启用或不可用于此 Agent")
            try:
                if getattr(adapter, "kind", None) == "DSH" and self._external_runs is not None:
                    # 先提交再释放活动句柄，让取消端看见原运行或已经提交的终态。
                    async with aclosing(adapter.stream(runtime_request)) as events:
                        async for event in events:
                            if isinstance(event, ExecutionResult):
                                return await self._finish_dsh(self._validate_output(event, definition))
                            if event.kind == "control_delta":
                                await self._external_runs.append_update(event.run_id, "run.progress", {"phase": event.text})
                    raise AgentApplicationError("RUNTIME_RESULT_MISSING", "Runtime 未返回结构化结果")
                result = await adapter.execute(runtime_request)
            except RuntimeAdapterError as exc:
                raise AgentApplicationError(exc.error_code, exc.safe_message) from None
            result = self._validate_output(result, definition)
            if self._external_runs is not None:
                if result.output is not None:
                    await self._external_runs.append_update(result.run_id, "output.delta", {"text": result.output})
                await self._external_runs.finish(result)
            return result

        route = None
        if adaptive_route is not None:
            from core.agent_platform.ci_status import validate_route
            route = validate_route(adaptive_route, agent_id=request.agent_id)
            if route["query"] != json.loads(request.input):
                raise AgentApplicationError("CI_STATUS_INPUT_INVALID", "查询与可信绑定不一致")
        if route is not None or single_call:
            result = await self._native_adapter.execute_trusted(
                runtime_request, adaptive_route=route, single_call=single_call,
            )
        else:
            result = await adapter.execute(runtime_request)
        return self._validate_output(self._apply_registration(result, registration), definition)

    async def read_external_result(self, run_id: str, *, mark_unknown: bool = True) -> dict | None:
        """按已授权 Run 的绑定重读正文，必要时收敛未知状态。"""
        if self._external_runs is None:
            return None
        row = await self._external_runs.get(run_id)
        if row is None:
            return None
        output = None
        read_error = None
        personal = None
        if row.instance_id.startswith("prd:"):
            personal = await self._external_runs.personal_observation(run_id)
            if personal is not None:
                if row.terminal_status == RunStatus.SUCCEEDED.value:
                    output = row.dsh_confirmed_result["body"] if row.dsh_confirmed_result else personal.result_text
                read_error = row.error_code if row.observation_state == "UNKNOWN" else None
        elif row.runtime_kind == "DSH":
            if row.dsh_confirmed_result is not None:
                output = row.dsh_confirmed_result["body"]
            elif row.observation_state == "UNKNOWN":
                read_error = row.error_code
        elif row.terminal_status in (None, RunStatus.SUCCEEDED.value):
            adapter = self._runtime_instances.get(row.instance_id)
            try:
                if adapter is None:
                    raise RuntimeAdapterError("OPENCODE_RESULT_UNKNOWN", "外部执行实例不可用")
                definition = self._registry.require_entry(row.agent_id).definition
                if definition is None or definition.agent_version != row.agent_version:
                    raise RuntimeAdapterError("OPENCODE_RESULT_UNKNOWN", "Agent 业务定义版本不可用")
                result = await adapter.reread(row)
                if result is not None:
                    result = self._validate_output(result, definition)
                    if row.terminal_status is not None and (
                        result.status.value != row.terminal_status or result.external_assistant_id != row.assistant_message_id
                    ):
                        raise RuntimeAdapterError("OPENCODE_RESULT_UNKNOWN", "外部结果与已确认状态不一致")
                    row = await self._external_runs.finish(result)
                    if (
                        result.status.value == row.terminal_status
                        and result.external_assistant_id == row.assistant_message_id
                    ):
                        output = result.output
            except (LookupError, RuntimeAdapterError):
                if row.terminal_status is None and mark_unknown:
                    await self._external_runs.observe_unknown(run_id)
                    row = await self._external_runs.get(run_id)
                read_error = "OPENCODE_RESULT_UNKNOWN"
        response = {
            "run_id": row.run_id,
            "runtime_instance_id": row.instance_id,
            "observation_state": row.observation_state,
            "status": row.terminal_status,
            "stop_reason": row.stop_reason,
            "error_code": row.error_code,
            "read_error_code": read_error,
            "output": output,
            "external_session_id": row.external_session_id,
            "user_message_id": row.user_message_id,
            "assistant_message_id": row.assistant_message_id,
        }
        if row.runtime_kind == "DSH":
            resource = row.dsh_resource
            response["cancel_reason"] = row.cancel_reason
            response["resource"] = {
                "state": resource["state"], "observed": resource.get("observed"),
                "sdk_shutdown_ack": resource.get("shutdown_ack"),
            } if resource else None
        if personal is not None:
            response["cancel_reason"] = row.cancel_reason
            response["cancel_state"] = personal.cancel_state
            response["personal_runtime"] = {
                "device_id": personal.device_id, "binding_revision": personal.binding_revision,
                "operation_id": str(personal.id), "deadline": personal.deadline_at.isoformat(),
            }
        return response

    async def cancel_detached_external(self, run_id: str) -> None:
        """已绑定会话失去本地句柄时，仍只对原实例尝试取消。"""
        if self._external_runs is None:
            return
        row = await self._external_runs.get(run_id)
        if row is None:
            return
        if row.instance_id.startswith("prd:"):
            return
        if row.runtime_kind == "DSH":
            adapter = next((item for item in self._runtime_instances.values() if getattr(item, "kind", None) == "DSH"), None)
            if adapter is not None and row.observation_state in {"ACTIVE", "UNKNOWN"}:
                await adapter.cancel_detached(row)
            return
        if row.observation_state not in {"ACTIVE", "UNKNOWN"}:
            return
        adapter = self._runtime_instances.get(row.instance_id)
        try:
            if adapter is None:
                raise RuntimeAdapterError("OPENCODE_RESULT_UNKNOWN", "外部执行实例不可用")
            result = await adapter.cancel_detached(row)
        except RuntimeAdapterError:
            await self._external_runs.observe_unknown(run_id)
            return
        if result is not None:
            await self._external_runs.finish(result)

    async def execute_evaluation(
        self,
        request: ExecutionRequest,
        *,
        budget=None,
        persist: bool = True,
        fault_controller=None,
        episodic_evaluation_observer=None,
        evaluation_plan_resolver=None,
        project_identity=None,
        project_grants=(),
        execution_policy=None,
        loop_policy=None,
        loop_correlation=None,
        adaptive_stop_enabled=None,
        memory_access_context: MemoryAccessContext | None = None,
    ) -> ExecutionResult:
        """受信任评测入口；控制 seam 不属于 PUBLIC ExecutionRequest。"""
        if request.runtime_instance_id is not None:
            raise AgentApplicationError("RUNTIME_INSTANCE_UNAVAILABLE", "评测入口未启用外部 Runtime 实例")
        registration, definition, workflow_id, workflow_version, effective_input = self._resolve_request(request)
        output, runtime_result = await self._chat_service.run_coordinated_agent_evaluation(
            request.agent_id,
            effective_input,
            run_id=request.run_id,
            timeout_seconds=request.timeout_seconds,
            budget=budget,
            persist=persist,
            fault_controller=fault_controller,
            episodic_evaluation_observer=episodic_evaluation_observer,
            evaluation_plan_resolver=evaluation_plan_resolver,
            project_identity=project_identity,
            project_grants=tuple(project_grants),
            execution_policy=execution_policy,
            loop_policy=loop_policy,
            loop_correlation=loop_correlation,
            adaptive_stop_enabled=adaptive_stop_enabled,
            memory_access_context=memory_access_context,
            session_id=request.session_id,
            agent_version=definition.agent_version,
            workflow_id=workflow_id,
            workflow_version=workflow_version,
        )
        result = self._native_adapter.project_result(runtime_result, output)
        return self._validate_output(self._apply_registration(result, registration), definition)

    async def execute_agent_loop(self, request: ExecutionRequest, *, loop_correlation: dict) -> ExecutionResult:
        """受信 Loop 评测入口：policy 来自注册定义而非请求正文。"""
        from core.runtime.agent_loop.contracts import LOOP_POLICY
        _, definition, _, _, _ = self._resolve_request(request)
        if definition.business_options.get("execution_policy") != LOOP_POLICY:
            raise AgentApplicationError("LOOP_POLICY_REQUIRED", "Agent 未启用 durable Loop 策略")
        return await self.execute_evaluation(request, execution_policy=LOOP_POLICY,
                                             loop_correlation=loop_correlation)


__all__ = ["AgentApplicationError", "AgentApplicationService", "ExecutionEvent", "ExecutionRequest", "ExecutionResult"]
