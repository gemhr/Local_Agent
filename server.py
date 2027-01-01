#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""FastAPI 后端入口。"""

from contextlib import asynccontextmanager
import asyncio
import os
import dataclasses
import inspect
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from functools import partial
from pathlib import Path as FilePath
from typing import Annotated, Literal, Optional

import uvicorn
from fastapi import APIRouter, Body, FastAPI, HTTPException, Path, Query, Request
from fastapi.exception_handlers import (
    http_exception_handler as default_http_exception_handler,
    request_validation_exception_handler as default_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictStr, model_validator

from core.agent_router import AgentRouter
from core.workspace.http import router as workspace_router
from core.workspace.configuration import WorkspaceConfiguration
from core.workspace.execution_http import router as workspace_execution_router
from core.workspace.mission_http import router as workspace_mission_router
from core.workspace.personal_runtime_devices import PersonalRuntimeDevices
from core.workspace.personal_runtime_dispatch import PersonalRuntimeDispatch
from core.workspace.personal_runtime_http import connector_router, workspace_router as personal_runtime_router
from core.workspace.observation_http import router as workspace_observation_router
from core.workspace.service import WorkspaceError, WorkspaceService
from core.workspace.evaluation_client import EvaluationClient
from core.workspace.evaluation_http import router as workspace_evaluation_router
from core.workspace.evaluation_execution import router as workspace_evaluation_worker_router
from core.workspace.chat_citations import capture_chat_citations
from core.workspace.tasks import WorkspaceTasks
from core.workspace.chat import MANAGED_CHAT_PREFIX, WorkspaceChat, session_key
from core.workspace.chat_http import WorkspaceChatTurn, router as workspace_chat_router
from core.auth import (
    AUTH_INVALID_TOKEN,
    AUTHORIZATION_FORBIDDEN,
    AuthError,
    AuthService,
    AuthorizationAction,
    AuthorizationService,
    Principal,
    require_role,
    require_scope,
    EVALUATION_EXECUTE_SCOPE,
)
from core.application_metadata import create_application_metadata
from core.evaluation_jobs import (
    EvaluationJob,
    EvaluationJobRequest,
    EvaluationJobService,
    JobError,
    JobErrorCode,
)
from core.health_checks import ComponentReadinessService
from core.chat_service import ChatRuntimeTransportError, ChatService
from core.llm_engine import LocalLLMEngine, RemoteLLMEngine, ScriptedEvaluationLLMEngine
from core.request_payload import (
    REQUEST_PAYLOAD_POLICY,
    RequestBodyLimitMiddleware,
)
from core.persistence import (
    Database,
    DatabaseConfig,
    DatabaseErrorCode,
    PostgresAdvancedMemoryStore,
    PostgresAdvancedMemoryStoreBridge,
    PostgresMemoryManager,
    PostgresMemoryManagerBridge,
    PostgresProjectSemanticMemoryStore,
    PostgresProjectSemanticMemoryStoreBridge,
    PersistenceError,
    SyncPersistenceBridge,
    check_schema_readiness,
)
from core.persistence.repositories.execution import DurableExecutionRepository
from core.persistence.repositories.external_runs import ExternalRunRepository
from core.runtime.run_control import (
    DurableRunControlService,
    OwnershipLost,
    RunControlConflict,
)
from core.runtime.durable_approval import DurableApprovalService
from core.runtime.tool_idempotency import DurableToolInvocationService
from core.runtime.tool_idempotency import ManualResolutionAudit, ToolInvocationState
from core.runtime.tool_snapshot_store import PostgresToolResolutionSnapshotStore
from core.observability import HttpObservabilityMiddleware, ObservabilityService
from core.redis_service import (
    RagQueryCache,
    RedisService,
    RedisTokenBucketRateLimiter,
    RedisUnavailableError,
)
from core.runtime import (
    ApplicationRuntimeServices,
    ApprovalCommandErrorCode,
    ApprovalCommandResult,
    ApprovalDecisionValue,
    ApprovalError,
    ApprovalStatus,
    CancellationReason,
    CoordinatedRuntimeFactory,
    GracefulShutdownCoordinator,
    InMemorySpanRecorder,
    ModelCircuitBreakerConfig,
    ModelCircuitBreakerRegistry,
    ModelCostProfile,
    ModelProfile,
    ModelProfileId,
    ModelResolver,
    RecoveryValidator,
    RuntimeInitializationError,
    RuntimeInitializationStack,
    RunRegistry,
    PostgresEventConsumptionCheckpointStore,
    PostgresRunEventJournal,
    PostgresSnapshotStore,
    RuntimeLifecycleState,
    StartupDependencySnapshot,
    FilesystemResourcePolicy,
    ResourceAuthorizationService,
    ResourceKind,
    ResourceOperation,
    ToolResourceExtractorCatalog,
    ToolResourceExtractorDescriptor,
    RunStatus,
)
from core.runtime.recovery_coordinator import (
    RecoveryCoordinator,
    RecoveryCoordinatorConfig,
)
from core.runtime.generation_evidence import (
    FinalAnswerEvidenceError,
    FinalAnswerEvidenceV1,
)
from core.runtime.health import (
    health_http_status,
    readiness_http_status,
    resolve_application_diagnostic,
)
from core.runtime.blocking_executor import BoundedBlockingExecutor
from core.runtime.metrics import (
    ApplicationRuntimeGaugeProvider,
    InMemoryMetricsRecorder,
    MetricLabelPolicy,
    RecorderInfrastructureMetricsHook,
    RuntimeMetricsCollector,
    RuntimeMetricsProjector,
)
from core.runtime.client_event_feed import (
    CLIENT_FEED_POLL_INTERVAL_SECONDS,
    PostgresClientEventFeed,
    client_event_data,
)
from core.runtime.observability_dispatcher import RuntimeObservabilityDispatcher
from core.runtime.retrieval_evaluation import (
    MAX_RESPONSE_BYTES,
    RetrievalEvaluationCaptureStatus,
    RetrievalEvaluationCollector,
    install_retrieval_evaluation_collector,
    reset_retrieval_evaluation_collector,
)
from core.runtime.retrieval_cache import (
    CachedRetrievalExecutionService,
    SyncRedisBridge,
)
from core.runtime.evaluation_controls import (
    EvaluationGenerationPin,
    EvaluationRewriteFixture,
    load_generation_pin,
    load_rewrite_fixture,
)
from core.runtime.episodic_evaluation import (
    EpisodicCaptureCollector,
    EpisodicEvaluationCapability,
    EpisodicEvaluationControl,
    EpisodicEvaluationError,
    EpisodicEvidenceRetainer,
    EpisodicFixtureInstaller,
    EpisodicFixtureObservation,
    EpisodicFixtureResult,
    EpisodicFixtureSpec,
    EpisodicReplayRunner,
    deterministic_failed_run_controller,
    deterministic_episodic_success_resolver,
    install_episodic_capture_collector,
    reset_episodic_capture_collector,
)
from core.advanced_memory import (
    AdvancedMemoryStore, MemoryOrigin, MemoryStatus, MemoryType,
    SemanticMemoryRecord,
)
from core.runtime.memory_authorization import (
    MemoryAccessAuthorizer, MemoryAccessPrincipal,
)
from core.runtime.memory_retrieval import MemoryRetrievalService
from core.runtime.model_context import ContextBuildRequest, ContextBuilder
from core.runtime.project_memory import (
    ProjectIdentity, ProjectMemoryGrant, ProjectMemoryPermission,
    ProjectSemanticMemoryService, ProjectSemanticMemoryStore,
)
from core.runtime.structured_logging import (
    emit_reconciliation_log,
    JsonStructuredRuntimeLogger,
    StructuredLogProjector,
)
from core.runtime.tool_registry import ToolRegistry
from core.runtime.tool_governance import (
    ToolGovernanceService,
    ToolPolicyCatalog,
    builtin_tool_permission_seed,
    register_default_tool_policies,
)
from core.runtime.agent_registry import DEFAULT_AGENT_REGISTRY
from core.agent_platform.application import (
    AgentApplicationError,
    AgentApplicationService,
    ExecutionRequest,
)
from core.agent_platform.registry import compile_agent_catalog
from core.agent_platform.registrations import BUSINESS_REGISTRATION_BUNDLE
from core.agent_platform.opencode_runtime_adapter import OpenCodeRuntimeAdapter
from core.agent_platform.dsh_runtime_adapter import DshRuntimeAdapter
from core.agent_platform.runtime_adapter import NativeRuntimeAdapter
from core.agent_platform.workflow import WorkflowError, WorkflowService
from core.agent_platform.workflow_artifacts import verify_native_admission
from core.persistence.repositories.workflows import WorkflowRepository
from core.runtime.agent_evalops_trace_exporter import AgentEvalOpsTraceExporter
from core.runtime.trace_export_dispatcher import TraceExportDispatcher
from core.settings import (
    SERVER_ROLE,
    RetrievalStrategy,
    Settings,
    validate_role_configuration,
)
from mcp.config import load_mcp_server_configs
from mcp.lifecycle import McpIntegrationComponent
from mcp.registration import (
    McpServerRegistrationStatus,
    build_mcp_registrations,
)
from tools.registry import build_builtin_tool_registrations, register_all_tools
from core.stage8 import (
    BusinessReviewService,
    MissionService,
    Stage8ConflictError,
    Stage8NotFoundError,
    Stage8ValidationError,
    TestPlanRepository,
    SpecialistAgentApplicationService,
    FeatureUnderstandingRequest,
    RiskAnalysisRequest,
    TestPlanningRequest,
    ExecutionResult,
    ExternalExecutionStatus,
    Stage8ExecutionService,
    CaseGenerationApplicationService,
    FailureTriageService,
    GovernedToolInvoker,
    TicketContinuationService,
    CIRun, CIGuardianApplicationService,
)
from core.stage8.platforms import DeterministicMockPlatform, FeatureContextBuilder

# WP4-C：AgentEvalOps trace export dispatcher 的 code-owned bounded queue 容量
# （最小配置约束：不新增 Settings；默认与 observability queue 一致）。
AGENTEVALOPS_TRACE_EXPORT_QUEUE_CAPACITY = 256
STAGE8_RESULT_CALLBACK_SCOPE = "localagent:stage8:result-callback"
STAGE8_PROCESS_SCOPE = "localagent:stage8:process"
RUNTIME_CANCEL_SCOPE = "localagent:runtime:cancel"
MANUAL_TOOL_RESOLUTION_SCOPE = "localagent:runtime:tool-reconcile"


class _RequestOwnedStreamingResponse(StreamingResponse):
    """Always close the request-owned body iterator after transport exit."""

    async def stream_response(self, send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        try:
            async for chunk in self.body_iterator:
                if not isinstance(chunk, (bytes, memoryview)):
                    chunk = chunk.encode(self.charset)
                await send(
                    {
                        "type": "http.response.body",
                        "body": chunk,
                        "more_body": True,
                    }
                )
        finally:
            close = getattr(self.body_iterator, "aclose", None)
            if callable(close):
                await close()
        await send(
            {
                "type": "http.response.body",
                "body": b"",
                "more_body": False,
            }
        )


class RunExecutionSupervisor:
    """Owns in-process producer tasks without owning Run terminal truth."""

    def __init__(self, *, max_active_runs: int | None = None, metrics=None) -> None:
        if max_active_runs is not None and max_active_runs <= 0:
            raise ValueError("max_active_runs must be positive")
        self._tasks: dict[str, asyncio.Task] = {}
        self._waiting = 0
        self._metrics = metrics
        self._slots = (
            asyncio.Semaphore(max_active_runs)
            if max_active_runs is not None
            else None
        )

    async def acquire_slot(self) -> bool:
        """Reserve producer capacity before a Run becomes externally accepted."""
        if self._slots is None:
            return False
        started = time.perf_counter()
        self._waiting += 1
        _observe_only(self._metrics, "set_run_admission_waiting", self._waiting)
        try:
            await self._slots.acquire()
        finally:
            self._waiting -= 1
            _observe_only(
                self._metrics, "set_run_admission_waiting", self._waiting
            )
            _observe_only(
                self._metrics,
                "observe_run_admission_wait",
                time.perf_counter() - started,
            )
        return True

    async def try_acquire_slot(self) -> bool | None:
        """预留共享槽位。返回 None 表示饱和，False 表示容量限制未启用。"""
        if self._slots is None:
            return False
        if self._slots.locked():
            return None
        # 同一事件循环中，未锁定的 Semaphore.acquire 立即完成，并尊重已有等待者。
        await self._slots.acquire()
        return True

    def release_slot(self, reserved: bool) -> None:
        if reserved and self._slots is not None:
            self._slots.release()

    def spawn(self, run_id: str, stream, *, reserved_slot: bool = False) -> None:
        if run_id in self._tasks:
            raise HTTPException(status_code=409, detail="RUN_ALREADY_ACCEPTED")

        async def consume() -> None:
            try:
                async for _event in stream:
                    pass
            finally:
                try:
                    await stream.aclose()
                finally:
                    self._tasks.pop(run_id, None)
                    self.release_slot(reserved_slot)
        task = asyncio.create_task(consume(), name=f"run:{run_id}")
        self._tasks[run_id] = task
        task.add_done_callback(
            lambda completed: self._observe_producer_result(run_id, completed)
        )

    @staticmethod
    def _observe_producer_result(run_id: str, task: asyncio.Task) -> None:
        try:
            error = task.exception()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning(
                "Run producer task result could not be retrieved",
                extra={
                    "component": "run_execution_supervisor",
                    "phase": "producer",
                    "run_id": run_id,
                    "error_type": type(exc).__name__,
                },
            )
            return
        if error is not None:
            logger.warning(
                "Run producer task failed",
                extra={
                    "component": "run_execution_supervisor",
                    "phase": "producer",
                    "run_id": run_id,
                    "error_type": type(error).__name__,
                },
            )

    async def close(self) -> None:
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks.values()), return_exceptions=True)
        self._tasks.clear()


MAX_RESUME_CURSOR = 2_147_483_647


try:
    from core.knowledge_base.vector_db_manager import PreflightStatus, VectorDBManager
    vector_db_import_error: Exception | None = None
except Exception as exc:  # pragma: no cover
    VectorDBManager = None
    vector_db_import_error = exc


settings = Settings.load()
evaluation_generation_pin: EvaluationGenerationPin | None = None
evaluation_rewrite_fixture: EvaluationRewriteFixture | None = None
evaluation_hybrid_rrf_profile = None
evaluation_validated_generation = None
logger = logging.getLogger(__name__)


def _observe_only(target: object | None, method_name: str, *args: object) -> None:
    """Metrics callbacks are advisory and must not affect runtime control flow."""
    try:
        callback = getattr(target, method_name, None)
        if callable(callback):
            callback(*args)
    except Exception:
        return


def _next_or_none(stream):
    """避免 StopIteration 穿透 Future 边界。"""
    try:
        return next(stream)
    except StopIteration:
        return None


def _close_model_engines(engines: dict) -> tuple[str, ...]:
    """幂等关闭可关闭 Engine；单个关闭异常不阻断其余 Shutdown 清理。"""
    error_codes = []
    closed_ids = set()
    for engine in engines.values():
        identity = id(engine)
        if identity in closed_ids:
            continue
        closed_ids.add(identity)
        close = getattr(engine, "close", None)
        if close is None:
            continue
        try:
            close()
        except Exception:
            error_codes.append("MODEL_ENGINE_CLOSE_FAILED")
            logger.warning(
                "Model runtime close failed safely",
                extra={
                    "safe_error_code": "MODEL_ENGINE_CLOSE_FAILED",
                    "component": "model_runtime",
                    "phase": "shutdown",
                    "status": "FAILED",
                },
            )
    return tuple(error_codes)


def _populate_tool_registry(
    mcp_registrations: tuple = (),
    *,
    stage8_platform: DeterministicMockPlatform | None = None,
    business_tool_definitions: tuple = (),
    freeze: bool = True,
) -> ToolRegistry:
    """构造并冻结生产 ToolRegistry；非法/重复注册在此 fail closed。

    MCP-backed ToolRegistration（WP2）必须在 freeze 前传入：registration
    失败的 server 已在 ``mcp.registration`` 阶段整体 fail closed（零注册），
    本函数只接收成功映射的 registration。
    """
    registry = ToolRegistry()
    register_all_tools(registry, stage8_platform=stage8_platform)
    from core.agent_platform.business_tool_adapter import compile_business_tool_registration
    for definition in business_tool_definitions:
        registry.register(compile_business_tool_registration(definition))
    for registration in mcp_registrations:
        registry.register(registration)
    if freeze:
        registry.freeze()
    return registry


def _build_tool_governance(
    tool_registry: ToolRegistry,
    agent_registry,
    *,
    tool_grants=None,
    business_tool_definitions: tuple = (),
    mcp_policies: tuple = (),
    sandbox_approval_required: bool = True,
) -> ToolGovernanceService:
    """构造/校验/冻结 ToolPolicyCatalog 并创建唯一 ToolGovernanceService。

    任一 missing/duplicate/unknown policy 引用、unknown/disabled Agent 引用、
    非法 risk fact / approval rule 都使 startup fail closed（never READY）。
    每个 MCP-backed registration 必须携带同源 local policy，保证
    ``ToolRegistry 已注册 / PolicyCatalog 无覆盖`` 的中间状态不存在。
    """
    catalog = ToolPolicyCatalog(
        tool_registry=tool_registry,
        agent_registry=agent_registry,
    )
    register_default_tool_policies(
        catalog,
        tool_grants=tool_grants,
        business_tool_definitions=business_tool_definitions,
        sandbox_approval_required=sandbox_approval_required,
    )
    for policy in mcp_policies:
        catalog.register(dataclasses.replace(policy, allowed_agent_ids=frozenset(
            agent_id for agent_id in agent_registry.agent_ids
            if policy.tool_name in agent_registry.resolve(agent_id).actual_allowed_tools
        )))
    from core.agent_platform.ci_diagnosis_tools import register_policies
    if "ci_get_execution_context" in tool_registry.registered_names:
        register_policies(catalog)
    from core.agent_platform.ci_status import register_policies as register_status_policies
    if "ci_query_execution_status" in tool_registry.registered_names:
        register_status_policies(catalog)
    if "task_evidence_line" in tool_registry.registered_names:
        from core.runtime.tool_governance import ToolPolicy
        catalog.register(ToolPolicy(tool_name="task_evidence_line", allowed_agent_ids=frozenset({"core_router"})))
    from core.feature_impact.tools import register_policies as register_feature_policies
    if "search_feature_history" in tool_registry.registered_names:
        register_feature_policies(catalog)
    from core.skills.tool_adapter import register_policies as register_skill_policies
    if "load_skill" in tool_registry.registered_names:
        register_skill_policies(catalog, tool_grants or {})
    catalog.freeze()
    return ToolGovernanceService(catalog, agent_registry)


def _build_resource_authorization(
    tool_registry: ToolRegistry,
) -> ResourceAuthorizationService:
    """构造、校验并冻结 application-scoped File Tool read policy。

    workspace 工具不注册 extractor：它们只接受相对 path 且由 adapter 内置
    resolve containment 强制 Demo Root 边界（fail closed），不属于本
    application-wide read-roots 授权面。
    """
    catalog = ToolResourceExtractorCatalog()
    catalog.register(
        ToolResourceExtractorDescriptor(
            tool_name="list_files",
            argument_key="argument_text",
            resource_kind=ResourceKind.DIRECTORY,
            operation=ResourceOperation.READ,
        )
    )
    catalog.register(
        ToolResourceExtractorDescriptor(
            tool_name="analyze_excel",
            argument_key="argument_text",
            resource_kind=ResourceKind.FILE,
            operation=ResourceOperation.READ,
        )
    )
    catalog.validate(tool_registry)
    catalog.freeze()
    policy = FilesystemResourcePolicy(settings.tool_allowed_read_roots)
    return ResourceAuthorizationService(policy, catalog)


async def _watch_request_disconnect(
    request: Request,
    *,
    run_registry,
    run_id: str,
    disconnected: asyncio.Event,
    stopped: asyncio.Event,
) -> None:
    """The sole logical disconnect owner for one HTTP request."""
    while not stopped.is_set():
        try:
            if await request.is_disconnected():
                disconnected.set()
                run_registry.cancel(
                    run_id, CancellationReason.CLIENT_DISCONNECTED
                )
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            # An uncertain watcher must not cancel an otherwise healthy run.
            return
        try:
            await asyncio.wait_for(stopped.wait(), timeout=0.05)
        except TimeoutError:
            pass


async def _stop_disconnect_watcher(
    watcher: asyncio.Task,
    stopped: asyncio.Event,
) -> None:
    stopped.set()
    if not watcher.done():
        watcher.cancel()
    await asyncio.gather(watcher, return_exceptions=True)


class _ChromaRebuildRequiredError(RuntimeError):
    """内部信号：Chroma collection 缺 marker 或 marker mismatch，需 operator rebuild。"""


def _retrieval_evaluation_collector(run_id: str):
    """构造携带真实 strategy / provenance 身份的 evaluation sidecar collector。

    provenance 只在 validated Hybrid generation 存在时填充；BASELINE 不伪造
    Hybrid provenance（truthful emission，WP2 冻结 §22）。
    """
    runtime_services = getattr(app.state, "runtime_services", None)
    generation = evaluation_validated_generation or (
        runtime_services.hybrid_validated_generation
        if runtime_services is not None
        else None
    )
    provenance_sha256 = (
        generation.provenance_sha256 if generation is not None else None
    )
    return RetrievalEvaluationCollector(
        run_id,
        retrieval_strategy=settings.retrieval_strategy.value,
        provenance_sha256=provenance_sha256,
        generation_id=(generation.generation_id if generation is not None else None),
        identity_sha256=(settings.evaluation_identity_sha256 or None),
        rewrite_fixture=(evaluation_rewrite_fixture if settings.evaluation_mode else None),
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """构建 FastAPI 生命周期内共享的服务对象。

    Args:
        app: FastAPI 应用实例。

    Yields:
        None: 启动阶段创建服务，关闭阶段释放引用。
    """
    from core.agent_platform.ci_prompt_candidate import configured_bundle
    business_registration_bundle = configured_bundle(BUSINESS_REGISTRATION_BUNDLE, settings.quality_evaluation_configuration_path)
    from core.agent_platform.quality_configuration import load_request_counting_exception
    app.state.request_counting_exception = load_request_counting_exception(settings.quality_evaluation_configuration_path)
    if app.state.request_counting_exception is not None and (
            settings.remote_timeout_seconds != 120 or settings.remote_enable_thinking or not settings.remote_verify_tls
            or settings.llm_backend != "remote"
            or app.state.request_counting_exception.policy["project_id"] != settings.quality_evaluation_project_id
            or app.state.request_counting_exception.policy["principal_id"] != settings.quality_evaluation_service_principal_id):
        raise ValueError("E2E_ADMISSION_DEPLOYMENT_CONFIGURATION_INVALID")
    app.state.ci_evaluation_only = any(r.definition.business_options.get("ci_prompt_selection") for r in business_registration_bundle.registrations)
    global evaluation_generation_pin, evaluation_rewrite_fixture, evaluation_hybrid_rrf_profile, evaluation_validated_generation

    evaluation_generation_pin = None
    evaluation_rewrite_fixture = None
    evaluation_hybrid_rrf_profile = None
    evaluation_validated_generation = None
    if settings.evaluation_mode:
        evaluation_generation_pin = load_generation_pin(settings.evaluation_generation_pin_path)
        evaluation_rewrite_fixture = load_rewrite_fixture(settings.evaluation_rewrite_fixture_path)
        if settings.evaluation_hybrid_profile_path:
            from core.knowledge_base.hybrid_rrf_retriever import load_hybrid_rrf_profile

            evaluation_hybrid_rrf_profile = load_hybrid_rrf_profile(
                settings.evaluation_hybrid_profile_path
            )
        app.state.evaluation_generation_pin = evaluation_generation_pin.to_dict()
        app.state.evaluation_rewrite_fixture_id = evaluation_rewrite_fixture.fixture_id
        app.state.evaluation_identity_sha256 = settings.evaluation_identity_sha256

    # 配置 Parse / Semantic / Role failure 必须发生在首个 Application Resource
    # 构造之前；role validation 不做任何 I/O。
    validate_role_configuration(settings, role=SERVER_ROLE)
    app.state.application_metadata = create_application_metadata(settings)

    app.state.runtime_lifecycle_state = RuntimeLifecycleState.STARTING
    initialization_stack = RuntimeInitializationStack()

    observability_service = await initialization_stack.create(
        "observability_service",
        lambda: ObservabilityService(
            settings, process_role=getattr(app.state, "process_role", "api")
        ),
    )
    app.state.observability_service = observability_service

    # Stage6-WP1：PostgreSQL Canonical Persistence 装配。
    # API startup 不是 Migration Owner：lifespan 只做只读 schema readiness
    # preflight（reachable + schema exists + alembic revision compatible），
    # **绝不**执行 alembic upgrade。schema 未迁移时 startup 明确 fail。
    database_config = DatabaseConfig.from_settings(settings)
    persistence_database = await initialization_stack.create(
        "persistence_database",
        lambda: Database(database_config),
    )
    try:
        schema_readiness = await check_schema_readiness(persistence_database)
    except PersistenceError as exc:
        logger.warning(
            "Database readiness preflight failed",
            extra={
                "safe_error_code": exc.error_code.value,
                "component": "database_readiness",
                "phase": "initialization",
                "status": "FAILED",
            },
        )
        await initialization_stack.fail(
            RuntimeInitializationError("database_readiness")
        )
    if not schema_readiness.ready:
        logger.warning(
            "Database schema is not ready",
            extra={
                "safe_error_code": (
                    schema_readiness.error_code.value
                    if schema_readiness.error_code
                    else DatabaseErrorCode.DATABASE_SCHEMA_NOT_READY.value
                ),
                "component": "database_readiness",
                "phase": "initialization",
                "status": "NOT_READY",
            },
        )
        await initialization_stack.fail(
            RuntimeInitializationError("database_readiness")
        )
    app.state.db_schema_revision = schema_readiness.alembic_revision
    opencode_adapters = {}
    durable_run_control = DurableRunControlService(
        persistence_database,
        workflow_artifact_check=partial(verify_native_admission, runtime_instances=opencode_adapters),
    )
    durable_approval = DurableApprovalService(persistence_database)
    durable_tool_invocation = DurableToolInvocationService(persistence_database)
    tool_snapshot_store = PostgresToolResolutionSnapshotStore(persistence_database)
    app.state.durable_run_control = durable_run_control
    app.state.auth_service = AuthService(persistence_database, settings)
    app.state.authorization_service = AuthorizationService(persistence_database)
    app.state.workspace_service = WorkspaceService(persistence_database)
    app.state.workspace_chat = WorkspaceChat(persistence_database, settings.session_idle_timeout_seconds)
    app.state.evaluation_job_service = EvaluationJobService(
        persistence_database, observability=observability_service
    )
    app.state.stage8_mission_service = MissionService(persistence_database)
    app.state.stage8_review_service = BusinessReviewService(persistence_database)
    stage8_platform = DeterministicMockPlatform.seeded()
    app.state.stage8_mock_platform = stage8_platform
    app.state.stage8_feature_context_builder = FeatureContextBuilder(stage8_platform)
    app.state.stage8_execution_service = None
    app.state.stage8_case_generation_service = None
    app.state.stage8_ci_guardian_service = None
    app.state.stage8_ticket_continuation_service = None
    # Redis owns only cache/admission state.  Connection establishment is lazy so
    # cache outage never prevents the PostgreSQL/RAG authority from starting.
    redis_service = await initialization_stack.create(
        "redis_service", lambda: RedisService(settings)
    )
    app.state.redis_service = redis_service
    app.state.rag_query_cache = RagQueryCache(
        redis_service.client, settings, observability=observability_service
    )
    app.state.rate_limiter = RedisTokenBucketRateLimiter(
        redis_service.client, settings, observability=observability_service
    )
    app.state.connector_ingress_limiter = RedisTokenBucketRateLimiter(
        redis_service.client,
        dataclasses.replace(settings, rate_limit_enabled=True, rate_limit_capacity=120, rate_limit_refill_rate=40),
        observability=observability_service,
    )
    app.state.connector_identity_limiter = RedisTokenBucketRateLimiter(
        redis_service.client,
        dataclasses.replace(settings, rate_limit_enabled=True, rate_limit_capacity=30, rate_limit_refill_rate=6),
        observability=observability_service,
    )
    app.state.component_readiness = ComponentReadinessService(
        persistence_database, settings, redis_client=redis_service.client
    )

    persistence_memory = await initialization_stack.create(
        "persistence_memory",
        lambda: PostgresMemoryManager(persistence_database),
    )
    persistence_bridge = await initialization_stack.create(
        "persistence_bridge",
        lambda: SyncPersistenceBridge(asyncio.get_running_loop()),
    )
    advanced_memory = PostgresAdvancedMemoryStore(persistence_database)
    project_memory = PostgresProjectSemanticMemoryStore(persistence_database)
    memory_manager = PostgresMemoryManagerBridge(persistence_memory, persistence_bridge)
    memory_manager.advanced_store = PostgresAdvancedMemoryStoreBridge(advanced_memory, persistence_bridge)
    memory_manager.project_store = PostgresProjectSemanticMemoryStoreBridge(project_memory, persistence_bridge)
    blocking_executor = await initialization_stack.create(
        "blocking_executor",
        lambda: BoundedBlockingExecutor(
            max_workers=settings.blocking_max_workers,
            max_pending_tasks=settings.blocking_max_pending_tasks,
        ),
        close_operation="shutdown",
    )
    coordinated_step_executor = await initialization_stack.create(
        "coordinated_step_executor",
        lambda: BoundedBlockingExecutor(
            thread_name_prefix="coordinated-step",
            max_workers=settings.blocking_max_workers,
            max_pending_tasks=settings.blocking_max_pending_tasks,
        ),
        close_operation="shutdown",
    )
    # WP4-C：enabled 时构造 AgentEvalOpsTraceExporter 并注入 TraceExportDispatcher；
    # disabled 时保持 WP4-B 现状（无 exporter/dispatcher、无 HTTP 依赖）。
    # exporter 构造失败（含 PycURL/libcurl 能力缺失）由 initialization rollback
    # 以 startup-fatal 处理；remote 暂不可达不阻止启动，不执行 startup probe。
    trace_export_dispatcher = None
    if settings.agentevalops_trace_export_enabled:
        agent_evalops_exporter = await initialization_stack.create(
            "agentevalops_trace_exporter",
            lambda: AgentEvalOpsTraceExporter(
                base_url=settings.agentevalops_base_url,
                api_key=settings.agentevalops_api_key,
                project_id=settings.agentevalops_project_id,
                connect_timeout_seconds=(
                    settings.agentevalops_connect_timeout_seconds
                ),
                total_deadline_seconds=(
                    settings.agentevalops_total_deadline_seconds
                ),
            ),
        )
        trace_export_dispatcher = await initialization_stack.create(
            "trace_export_dispatcher",
            lambda: TraceExportDispatcher(
                exporter=agent_evalops_exporter,
                queue_capacity=AGENTEVALOPS_TRACE_EXPORT_QUEUE_CAPACITY,
            ),
        )
    span_recorder = await initialization_stack.create(
        "span_recorder",
        lambda: InMemorySpanRecorder(
            completion_observer=(
                trace_export_dispatcher.observe_completed_span
                if trace_export_dispatcher is not None
                else None
            )
        ),
    )
    db_manager = None
    knowledge_base_error = None
    hybrid_validated_generation = None
    if VectorDBManager is not None:
        try:
            collection_name = settings.knowledge_collection_name
            hybrid_descriptor = None
            if settings.retrieval_strategy is RetrievalStrategy.HYBRID_RRF or settings.evaluation_mode:
                from core.runtime.hybrid_provenance_validator import (
                    HybridProvenanceValidationError,
                    load_active_hybrid_descriptor,
                )

                try:
                    hybrid_descriptor = load_active_hybrid_descriptor(
                        chroma_dir=settings.chroma_dir,
                        logical_collection_name=settings.knowledge_collection_name,
                    )
                except HybridProvenanceValidationError as exc:
                    # WP2 冻结（decision §17）：Hybrid 依赖不可用 → 请求路径
                    # 统一 fail closed 为 HYBRID_STRATEGY_UNAVAILABLE；具体
                    # 原因只进 startup safe log。
                    knowledge_base_error = "HYBRID_STRATEGY_UNAVAILABLE"
                    logger.warning(
                        "Hybrid active descriptor validation failed safely",
                        extra={
                            "safe_error_code": exc.safe_error_code,
                            "component": "knowledge_base",
                            "phase": "initialization",
                            "status": "FAILED",
                            "configured": True,
                            "storage_type": "chroma",
                            "retrieval_strategy": "HYBRID_RRF",
                        },
                    )
                    raise _ChromaRebuildRequiredError() from exc
                collection_name = hybrid_descriptor.dense_collection_name
            db_manager = VectorDBManager(
                db_persist_dir=settings.chroma_dir,
                local_model_path=settings.embedding_model_path,
                collection_name=collection_name,
                embedding_batch_size=settings.embedding_batch_size,
                query_prompt_name=settings.embedding_query_prompt_name or None,
            )
            # WP1-D：Chroma LocalAgent collection marker validation。空 collection
            # 允许 startup marker initialization；非空不匹配/缺 marker →
            # REBUILD_REQUIRED（required KB 阻止 READY，optional KB 走 degraded）。
            # startup 绝不自动 clear / rebuild。
            if settings.retrieval_strategy is RetrievalStrategy.HYBRID_RRF:
                # WP2：HYBRID_RRF 在 Router 构造前完成完整 provenance 校验；
                # 校验成功后构造 application-scoped Hybrid 依赖（已打开的
                # generation Dense manager + 已加载 BM25 index），生产可达。
                from core.runtime.hybrid_provenance_validator import (
                    HybridProvenanceValidationError,
                    validate_active_hybrid_generation,
                )

                try:
                    hybrid_validated_generation = validate_active_hybrid_generation(
                        db_manager=db_manager,
                        chroma_dir=settings.chroma_dir,
                        logical_collection_name=settings.knowledge_collection_name,
                        embedding_model_path=settings.embedding_model_path,
                        descriptor=hybrid_descriptor,
                    )
                except HybridProvenanceValidationError as exc:
                    knowledge_base_error = "HYBRID_STRATEGY_UNAVAILABLE"
                    if settings.knowledge_base_required:
                        await initialization_stack.fail(
                            RuntimeInitializationError("knowledge_base")
                        )
                    logger.warning(
                        "Hybrid retrieval provenance validation failed safely",
                        extra={
                            "safe_error_code": exc.safe_error_code,
                            "component": "knowledge_base",
                            "phase": "initialization",
                            "status": "FAILED",
                            "configured": True,
                            "storage_type": "chroma",
                            "retrieval_strategy": "HYBRID_RRF",
                        },
                    )
                else:
                    if settings.evaluation_mode:
                        expected_pin = EvaluationGenerationPin.from_validated_generation(
                            hybrid_validated_generation
                        )
                        if expected_pin.to_dict(include_digest=False) != evaluation_generation_pin.to_dict(include_digest=False):
                            raise HybridProvenanceValidationError(
                                "EVALUATION_GENERATION_PIN_MISMATCH",
                                "evaluation generation pin does not match active generation",
                            )
                        evaluation_validated_generation = hybrid_validated_generation
                    logger.info("Hybrid retrieval dependencies validated", extra={"component": "knowledge_base", "phase": "initialization", "status": "COMPLETED", "retrieval_strategy": "HYBRID_RRF"})
                if knowledge_base_error is not None:
                    raise _ChromaRebuildRequiredError()
            elif settings.evaluation_mode:
                # Evaluation BASELINE uses the same validated physical generation;
                # it does not publish, clear, rebuild, or mutate the collection.
                from core.runtime.hybrid_provenance_validator import (
                    HybridProvenanceValidationError,
                    validate_active_hybrid_generation,
                )

                try:
                    evaluation_validated_generation = validate_active_hybrid_generation(
                        db_manager=db_manager,
                        chroma_dir=settings.chroma_dir,
                        logical_collection_name=settings.knowledge_collection_name,
                        embedding_model_path=settings.embedding_model_path,
                        descriptor=hybrid_descriptor,
                    )
                    expected_pin = EvaluationGenerationPin.from_validated_generation(
                        evaluation_validated_generation
                    )
                    if expected_pin.to_dict(include_digest=False) != evaluation_generation_pin.to_dict(include_digest=False):
                        raise HybridProvenanceValidationError(
                            "EVALUATION_GENERATION_PIN_MISMATCH",
                            "evaluation generation pin does not match active generation",
                        )
                except HybridProvenanceValidationError as exc:
                    knowledge_base_error = "EVALUATION_GENERATION_PIN_INVALID"
                    if settings.knowledge_base_required:
                        await initialization_stack.fail(RuntimeInitializationError("knowledge_base"))
                    logger.warning(
                        "Evaluation generation pin validation failed safely",
                        extra={
                            "safe_error_code": exc.safe_error_code,
                            "component": "knowledge_base",
                            "phase": "initialization",
                            "status": "FAILED",
                            "retrieval_strategy": settings.retrieval_strategy.value,
                        },
                    )
                if knowledge_base_error is not None:
                    raise _ChromaRebuildRequiredError()
            else:
                chroma_preflight = db_manager.collection_preflight()
                if chroma_preflight.status is PreflightStatus.NEW:
                    db_manager.publish_collection_marker()
                elif chroma_preflight.status is not PreflightStatus.CURRENT:
                    raise _ChromaRebuildRequiredError()
            logger.info(
                "Knowledge base runtime initialized",
                extra={
                    "component": "knowledge_base",
                    "phase": "initialization",
                    "status": "COMPLETED",
                    "configured": True,
                    "storage_type": "chroma",
                    "document_count": db_manager.count(),
                    "collection_status": (
                        "current"
                        if settings.evaluation_mode or settings.retrieval_strategy is RetrievalStrategy.HYBRID_RRF
                        else chroma_preflight.status.value
                    ),
                },
            )
        except _ChromaRebuildRequiredError:
            if knowledge_base_error is None:
                knowledge_base_error = "KNOWLEDGE_BASE_REBUILD_REQUIRED"
            if settings.knowledge_base_required:
                await initialization_stack.fail(
                    RuntimeInitializationError("knowledge_base")
                )
            logger.warning(
                "Knowledge base collection rebuild required",
                extra={
                    "safe_error_code": knowledge_base_error,
                    "component": "knowledge_base",
                    "phase": "initialization",
                    "status": "FAILED",
                    "configured": True,
                    "storage_type": "chroma",
                },
            )
        except Exception:
            knowledge_base_error = "KNOWLEDGE_BASE_INITIALIZATION_FAILED"
            if settings.knowledge_base_required:
                await initialization_stack.fail(
                    RuntimeInitializationError("knowledge_base")
                )
            logger.warning(
                "Knowledge base runtime initialization failed safely",
                extra={
                    "safe_error_code": knowledge_base_error,
                    "component": "knowledge_base",
                    "phase": "initialization",
                    "status": "FAILED",
                    "configured": True,
                    "storage_type": "chroma",
                },
            )
    else:
        knowledge_base_error = "KNOWLEDGE_BASE_IMPORT_FAILED"
        if settings.knowledge_base_required:
            await initialization_stack.fail(
                RuntimeInitializationError("knowledge_base")
            )
        logger.warning(
            "Knowledge base runtime import failed safely",
            extra={
                "safe_error_code": knowledge_base_error,
                "component": "knowledge_base",
                "phase": "import",
                "status": "FAILED",
                "configured": VectorDBManager is not None,
                "storage_type": "chroma",
            },
        )

    engines = {}
    profiles = []
    if settings.llm_backend == "scripted":
        scripted_engine = await initialization_stack.create(
            "episodic_layer1_scripted_model_engine",
            ScriptedEvaluationLLMEngine,
        )
        engines[ModelProfileId.LOCAL_FAST] = scripted_engine
        profiles.append(
            ModelProfile(
                ModelProfileId.LOCAL_FAST,
                settings.model_context,
                settings.model_max_tokens,
                False, True, True, False, 1, 1,
                ModelCostProfile(
                    ModelProfileId.LOCAL_FAST, False,
                    settings.local_fixed_call_cost_units,
                    settings.local_input_cost_units_per_1k_tokens,
                    settings.local_output_cost_units_per_1k_tokens,
                    settings.local_estimated_latency_ms,
                ),
                False,
                "episodic_layer1_scripted",
                supports_native_tool_calling=False,
                supports_provider_structured_output=False,
                provider_kind="scripted",
                model_identity="scripted_evaluation",
            )
        )
    if settings.llm_backend in {"local", "hybrid"}:
        local_engine = await initialization_stack.create(
            "local_model_engine",
            lambda: LocalLLMEngine(
                model_path=settings.model_path,
                n_ctx=settings.model_context,
                n_threads=settings.model_threads,
                n_gpu_layers=settings.model_gpu_layers,
            ),
        )
        engines[ModelProfileId.LOCAL_FAST] = local_engine
        profiles.append(
            ModelProfile(
                ModelProfileId.LOCAL_FAST,
                settings.model_context,
                settings.local_model_max_output_tokens,
                False,
                True,
                False,
                False,
                1,
                1,
                ModelCostProfile(
                    ModelProfileId.LOCAL_FAST,
                    False,
                    settings.local_fixed_call_cost_units,
                    settings.local_input_cost_units_per_1k_tokens,
                    settings.local_output_cost_units_per_1k_tokens,
                    settings.local_estimated_latency_ms,
                ),
                False,
                "local_inference",
                supports_native_tool_calling=False,
                supports_provider_structured_output=False,
                provider_kind="local",
                model_identity="local_inference",
            )
        )
    if settings.llm_backend in {"remote", "hybrid"}:
        remote_engine = await initialization_stack.create(
            "remote_model_engine",
            lambda: RemoteLLMEngine(
                api_base_url=settings.remote_api_base_url,
                model_name=settings.remote_model_name,
                api_key=settings.remote_api_key,
                timeout_seconds=settings.remote_timeout_seconds,
                verify_tls=settings.remote_verify_tls,
                enable_thinking=settings.remote_enable_thinking,
                provider_kind=settings.remote_provider_kind,
                trust_env=settings.remote_trust_env,
            ),
        )
        engines[ModelProfileId.REMOTE_ADVANCED] = remote_engine
        profiles.append(
            ModelProfile(
                ModelProfileId.REMOTE_ADVANCED,
                settings.remote_context_window,
                settings.remote_model_max_output_tokens,
                True,
                True,
                True,
                True,
                2,
                2,
                ModelCostProfile(
                    ModelProfileId.REMOTE_ADVANCED,
                    True,
                    settings.remote_fixed_call_cost_units,
                    settings.remote_input_cost_units_per_1k_tokens,
                    settings.remote_output_cost_units_per_1k_tokens,
                    settings.remote_estimated_latency_ms,
                ),
                True,
                "remote_openai_compatible",
                supports_native_tool_calling=(settings.remote_provider_kind == "deepseek"),
                supports_provider_structured_output=False,
                provider_kind=settings.remote_provider_kind,
                model_identity=settings.remote_model_name,
            )
        )
    if not engines:
        await initialization_stack.fail(
            RuntimeError("LOCAL_AGENT_LLM_BACKEND 必须是 local、remote、hybrid 或 scripted")
        )
    app.state.workspace_chat.model_profiles.update({
        profile.profile_id.value: f"{profile.model_identity} · {profile.profile_id.value}"
        for profile in profiles
    })
    app.state.workspace_chat.knowledge_enabled = (
        db_manager is not None and knowledge_base_error is None and settings.workspace_shared_kb
    )
    engine = engines.get(ModelProfileId.LOCAL_FAST) or engines[ModelProfileId.REMOTE_ADVANCED]
    breaker_registry = ModelCircuitBreakerRegistry(
        ModelCircuitBreakerConfig(
            failure_threshold=settings.model_breaker_failure_threshold,
            recovery_timeout_seconds=settings.model_breaker_recovery_timeout_seconds,
            half_open_max_calls=settings.model_breaker_half_open_max_calls,
            count_rate_limited=settings.model_breaker_count_rate_limited,
        )
    )
    # Phase9-WP1：MCP client/discovery 基础组件（APPLICATION_SCOPE）。
    # 未配置 LOCAL_AGENT_MCP_CONFIG_PATH 时保持现状：不构造组件、不启动任何
    # 子进程。配置存在时 startup discovery 必须发生在 ToolRegistry /
    # PolicyCatalog freeze 之前（STARTUP_SNAPSHOT_ONLY）；单 server 失败由
    # mcp.discovery 按显式降级策略记为 DISCOVERY_FAILED，不阻止 startup；
    # 组件构造/启动的意外失败走 initialization stack rollback（startup fatal）。
    # session 生命周期：AVAILABLE server 的 client 由组件持有并在 application
    # shutdown 经 extra_closeables 关闭；Run 终止不关闭它。
    mcp_integration = None
    mcp_server_configs: tuple = ()
    if settings.mcp_config_path:
        mcp_server_configs = await initialization_stack.run(
            lambda: load_mcp_server_configs(settings.mcp_config_path),
            component="mcp_configuration",
        )
        mcp_integration = await initialization_stack.create(
            "mcp_integration",
            lambda: McpIntegrationComponent(
                mcp_server_configs,
                connect_timeout_seconds=settings.mcp_connect_timeout_seconds,
                request_timeout_seconds=settings.mcp_request_timeout_seconds,
            ),
        )
        await initialization_stack.run(
            mcp_integration.start,
            component="mcp_integration_discovery",
        )
    from mcp.workspace import WorkspaceMcp
    app.state.workspace_mcp = WorkspaceMcp(
        persistence_database, mcp_server_configs,
        mcp_integration.discovery_snapshot if mcp_integration is not None else None,
    )
    # Phase9-WP2：discovery 快照 -> canonical local name + local policy 映射
    # -> MCP-backed ToolRegistration / ToolPolicy。必须在 Registry / Catalog
    # freeze 之前完成（STARTUP_SNAPSHOT_ONLY，无运行期 mutation）。任一 tool
    # 映射失败使该 server 的 registration 整体 fail closed（零注册，safe
    # code 可观测），不阻止 startup、不产生第二 runtime、不放宽本地 policy。
    mcp_registrations: tuple = ()
    mcp_policies: tuple = ()
    if mcp_integration is not None:
        mcp_registration_results = await initialization_stack.run(
            lambda: build_mcp_registrations(
                snapshot=mcp_integration.discovery_snapshot,
                configs=mcp_server_configs,
                session_resolver_factory=(
                    lambda server_id: (
                        lambda: mcp_integration.session_for(server_id)
                    )
                ),
                existing_tool_names=frozenset(
                    registration.descriptor.name
                    for registration in build_builtin_tool_registrations(
                        stage8_platform=stage8_platform
                    )
                ),
                request_timeout_seconds=settings.mcp_request_timeout_seconds,
            ),
            component="mcp_tool_registration",
        )
        for mcp_result in mcp_registration_results:
            if mcp_result.status == McpServerRegistrationStatus.REGISTERED:
                mcp_registrations = mcp_registrations + mcp_result.registrations
                mcp_policies = mcp_policies + mcp_result.policies
            elif (
                mcp_result.status == McpServerRegistrationStatus.REGISTRATION_FAILED
            ):
                logger.warning(
                    "MCP tool registration failed closed",
                    extra={
                        "safe_error_code": mcp_result.safe_error_code,
                        "component": "mcp_integration",
                        "phase": "startup",
                        "status": "FAILED",
                    },
                )
    tool_registry = await initialization_stack.run(
        lambda: _populate_tool_registry(
            mcp_registrations,
            stage8_platform=stage8_platform,
            business_tool_definitions=business_registration_bundle.tools,
            freeze=False,
        ),
        component="tool_registry",
    )
    sandbox_manager = None
    if settings.sandbox_manager_configuration_path:
        from core.sandbox.configuration import Configuration as SandboxConfiguration
        try:
            config_path = FilePath(settings.sandbox_manager_configuration_path)
            config = SandboxConfiguration.model_validate_json(config_path.read_bytes())
            sandbox_manager = config.compose(persistence_database)
            initialization_stack.track("sandbox_manager", sandbox_manager)
        except (OSError, ValueError):
            logger.warning("Sandbox Manager configuration rejected")
    from core.agent_platform.evidence_tool import EvidenceLineTool, NAME as evidence_name
    from core.runtime.tool_registry import ToolRegistration, ToolDescriptor
    tool_registry.register(ToolRegistration(ToolDescriptor(name=evidence_name, description="核验已绑定材料行"),
                                            EvidenceLineTool()))
    app.state.sandbox_manager = sandbox_manager
    sandbox_tools_enabled = bool(sandbox_manager and sandbox_manager.formal and settings.snapshot_store_enabled)
    if sandbox_tools_enabled:
        from core.sandbox.native import CheckpointedExecutionBackend, registrations
        from core.runtime.sandbox_execution import ToolExecutionBackendResolver
        tool_registrations = registrations(sandbox_manager)
        for registration in tool_registrations:
            tool_registry.register(registration)
    from core.incidents.service import IncidentService
    from core.agent_platform.ci_diagnosis_tools import register_tools
    incident_service = IncidentService(persistence_database)
    app.state.incident_service = incident_service
    register_tools(tool_registry, incident_service, persistence_bridge)
    from core.agent_platform.ci_status import register_tools as register_status_tools
    register_status_tools(tool_registry, incident_service, persistence_bridge)
    from core.feature_impact.service import FeatureImpactService
    from core.feature_impact.tools import register_tools as register_feature_tools
    app.state.feature_impact_service = FeatureImpactService(persistence_database)
    register_feature_tools(tool_registry, app.state.feature_impact_service, persistence_bridge)
    from core.skills.catalog import SkillCatalog
    from core.skills.tool_adapter import register_tools as register_skill_tools
    skill_catalog = SkillCatalog.discover(settings.skill_roots)
    register_skill_tools(tool_registry, skill_catalog)
    registered_agent_ids = frozenset(DEFAULT_AGENT_REGISTRY.agent_ids) | frozenset(
        item.definition.agent_id for item in business_registration_bundle.registrations
    )
    permission_seed = dict(builtin_tool_permission_seed(
        tool_registry.registered_names, registered_agent_ids
    ))
    permission_seed[evidence_name] = frozenset({"core_router"})
    permission_limits = {
        name: agents for name, agents in permission_seed.items() if name.startswith("stage8_")
    }
    chat_skills = settings.workspace_chat_skills
    for name in chat_skills:
        skill_catalog.get(name)
    if chat_skills or settings.workspace_chat_durable_loop:
        for name in ("load_skill", "read_skill_resource"):
            permission_seed[name] = permission_seed.get(name, frozenset()) | {"core_router"}
    for policy in mcp_policies:
        permission_seed[policy.tool_name] = policy.allowed_agent_ids & registered_agent_ids
        permission_limits[policy.tool_name] = permission_seed[policy.tool_name]
    compiled_agent_catalog = await initialization_stack.run(
        lambda: compile_agent_catalog(
            business_registration_bundle,
            builtin_registrations=tuple(
                DEFAULT_AGENT_REGISTRY.resolve(agent_id)
                for agent_id in DEFAULT_AGENT_REGISTRY.agent_ids
            ),
            actual_model_profile_ids=frozenset(
                {"default", *(profile.profile_id.value for profile in profiles)}
            ),
            actual_tool_names=tool_registry.registered_names,
            actual_tool_registrations={
                item.descriptor.name: item for item in tool_registry.startup_registrations
            },
            platform_tool_permission_seed=permission_seed,
            tool_permission_limits=permission_limits,
            builtin_business_options={"core_router": {"skills": chat_skills}} if chat_skills else None,
        ),
        component="agent_catalog",
    )
    agent_registry = compiled_agent_catalog.agent_registry
    tool_registry.freeze()
    app.state.agent_catalog = compiled_agent_catalog
    app.state.agent_registry = agent_registry
    # 空目录是可选能力关闭；非空目录中的配置引用必须可解析。
    if skill_catalog.list():
        for agent_id in agent_registry.agent_ids:
            definition = agent_registry.resolve(agent_id).definition
            if definition is not None:
                skill_catalog.for_agent(definition)
    app.state.skill_catalog = skill_catalog
    # WP2-B Tool Governance：Registry freeze 后构造/校验/冻结 ToolPolicyCatalog
    # 并创建唯一 Service；任一 policy 校验失败 -> startup fail（never READY）。
    tool_governance_service = await initialization_stack.run(
        lambda: _build_tool_governance(
            tool_registry,
            agent_registry,
            tool_grants=compiled_agent_catalog.tool_grants,
            business_tool_definitions=business_registration_bundle.tools,
            mcp_policies=mcp_policies,
            sandbox_approval_required=sandbox_manager.tool_approval_required if sandbox_manager else True,
        ),
        component="tool_governance",
    )
    resource_authorization_service = await initialization_stack.run(
        lambda: _build_resource_authorization(tool_registry),
        component="resource_authorization",
    )
    router = await initialization_stack.create(
        "agent_router",
        lambda: AgentRouter(
            llm_engine=engine,
            memory_manager=memory_manager,
            db_manager=db_manager,
            history_window_size=settings.history_window_size,
            summary_trigger_messages=settings.summary_trigger_messages,
            summary_keep_recent=settings.summary_keep_recent,
            summary_max_chars=settings.summary_max_chars,
            rag_top_k=settings.rag_top_k,
            rag_min_score=settings.rag_min_score,
            rag_doc_max_chars=settings.rag_doc_max_chars,
            rag_context_max_chars=settings.rag_context_max_chars,
            max_tokens=settings.model_max_tokens,
            planner_max_tokens=settings.planner_max_tokens,
            model_context_window=settings.model_context,
            orchestration_enabled=settings.orchestration_enabled,
            orchestration_max_agents=settings.orchestration_max_agents,
            knowledge_base_error=knowledge_base_error,
            model_profiles=tuple(profiles),
            model_resolver=ModelResolver(engines),
            circuit_breaker_registry=breaker_registry,
            span_recorder=span_recorder,
            blocking_executor=blocking_executor,
            tool_registry=tool_registry,
            tool_governance_service=tool_governance_service,
            resource_authorization_service=resource_authorization_service,
            tool_discovery_top_k=settings.tool_discovery_top_k,
            tool_snapshot_store=tool_snapshot_store,
            retrieval_strategy=settings.retrieval_strategy.value,
            hybrid_generation=hybrid_validated_generation,
            hybrid_rrf_profile=(
                evaluation_hybrid_rrf_profile
                if settings.evaluation_mode
                else None
            ),
            agent_registry=agent_registry,
        ),
    )
    router.skill_catalog = skill_catalog
    router.workspace_mcp = app.state.workspace_mcp
    if sandbox_tools_enabled:
        router.tool_execution_service.attempt_executor.backend_resolver = ToolExecutionBackendResolver(
            checkpointed_backend=CheckpointedExecutionBackend(sandbox_manager),
        )
    router.tool_execution_service.attach_durable_invocation_service(
        durable_tool_invocation
    )
    if router.retrieval_execution_service is not None:
        redis_bridge = SyncRedisBridge(
            asyncio.get_running_loop(),
            timeout_seconds=(
                settings.redis_connect_timeout_seconds
                + settings.redis_socket_timeout_seconds
                + 0.5
            ),
        )

        def current_retrieval_generation() -> str | None:
            if hybrid_validated_generation is not None:
                return str(hybrid_validated_generation.generation_id)
            marker = db_manager.read_v2_collection_marker()
            generation = marker.get("generation_id")
            return str(generation) if generation else None

        router.retrieval_execution_service = CachedRetrievalExecutionService(
            router.retrieval_execution_service,
            app.state.rag_query_cache,
            redis_bridge,
            index_generation_provider=current_retrieval_generation,
            observability=observability_service,
        )
    runtime_metrics = InMemoryMetricsRecorder(
        label_policy=MetricLabelPolicy(
            tool_name_allowlist=frozenset(settings.metrics_tool_name_allowlist)
        )
    )
    router.tool_execution_service.concurrency_controller.set_metrics_hook(
        observability_service
    )
    infrastructure_metrics = RecorderInfrastructureMetricsHook(runtime_metrics)
    blocking_executor.set_metrics_hook(infrastructure_metrics)
    run_registry = RunRegistry()
    gauge_provider = ApplicationRuntimeGaugeProvider(
        run_registry=run_registry,
        blocking_executor=blocking_executor,
        tool_workers=router.tool_execution_service.concurrency_controller,
        circuit_registry=breaker_registry,
    )
    structured_logger = JsonStructuredRuntimeLogger()
    logger_checkpoints = await initialization_stack.create(
        "logger_checkpoint_store",
        lambda: PostgresEventConsumptionCheckpointStore(persistence_database),
    )
    metrics_checkpoints = await initialization_stack.create(
        "metrics_checkpoint_store",
        lambda: PostgresEventConsumptionCheckpointStore(persistence_database),
    )
    observability_dispatcher = await initialization_stack.create(
        "observability_dispatcher",
        lambda: RuntimeObservabilityDispatcher(
            logger_projector=StructuredLogProjector(structured_logger),
            metrics_projector=RuntimeMetricsProjector(runtime_metrics),
            logger_checkpoint_store=logger_checkpoints,
            metrics_checkpoint_store=metrics_checkpoints,
            queue_capacity=settings.observability_queue_capacity,
            infrastructure_hook=infrastructure_metrics,
            gauge_provider=gauge_provider,
        ),
    )
    event_journal = await initialization_stack.create(
        "event_journal",
        lambda: PostgresRunEventJournal(
            persistence_database,
            metrics_hook=infrastructure_metrics,
        ),
    )
    snapshot_store = (
        await initialization_stack.create(
            "snapshot_store",
            lambda: PostgresSnapshotStore(persistence_database),
        )
        if settings.snapshot_store_enabled
        else None
    )
    recovery_validator = (
        RecoveryValidator(
            snapshot_store=snapshot_store,
            journal=event_journal,
        )
        if snapshot_store is not None
        else None
    )
    client_event_feed = PostgresClientEventFeed(persistence_database, runtime_metrics)
    external_runs = ExternalRunRepository(persistence_database, client_event_feed)
    for index, instance in enumerate(settings.opencode_instances):
        opencode_adapters[instance.instance_id] = await initialization_stack.create(
            f"opencode_adapter_{index}",
            lambda: OpenCodeRuntimeAdapter(instance, runs=external_runs, run_registry=run_registry),
        )
    runtime_instances = dict(opencode_adapters)
    dsh_adapter = None
    if settings.dsh_instance is not None:
        instance = settings.dsh_instance
        dsh_adapter = await initialization_stack.create(
            "dsh_adapter", lambda: DshRuntimeAdapter(instance, runs=external_runs, run_registry=run_registry),
        )
        await initialization_stack.run(lambda: dsh_adapter.start(persistence_database), component="dsh_ownership")
        runtime_instances[instance.instance_id] = dsh_adapter
    runtime_services = await initialization_stack.run(
        lambda: ApplicationRuntimeServices(
            event_journal=event_journal,
            observability_dispatcher=observability_dispatcher,
            structured_logger=structured_logger,
            runtime_metrics_recorder=runtime_metrics,
            span_recorder=span_recorder,
            snapshot_store=snapshot_store,
            recovery_validator=recovery_validator,
            model_invocation_router=router.model_invocation_router,
            tool_execution_service=router.tool_execution_service,
            retrieval_execution_service=router.retrieval_execution_service,
            blocking_executors=(
                blocking_executor,
                coordinated_step_executor,
            ),
            worker_trackers=(
                router.tool_execution_service.concurrency_controller,
            ),
            run_registry=run_registry,
            durable_run_control=durable_run_control,
            durable_approval=durable_approval,
            durable_tool_invocation=durable_tool_invocation,
            run_control_owner_id=app.state.application_metadata.instance_id,
            hybrid_validated_generation=hybrid_validated_generation,
            coordinated_step_executor=coordinated_step_executor,
            trace_export_dispatcher=trace_export_dispatcher,
            snapshot_enabled=settings.snapshot_store_enabled,
            recovery_enabled=settings.snapshot_store_enabled,
            startup_dependency_snapshot=StartupDependencySnapshot(
                knowledge_base_degraded=knowledge_base_error is not None
            ),
            client_event_feed=client_event_feed,
            extra_closeables=(
                ("observability_service", observability_service),
                ("logger_checkpoint_store", logger_checkpoints),
                ("metrics_checkpoint_store", metrics_checkpoints),
                *tuple(
                    (f"model_engine_{index}", engine)
                    for index, engine in enumerate(engines.values())
                ),
                *(
                    (("mcp_integration", mcp_integration),)
                    if mcp_integration is not None
                    else ()
                ),
                *((f"opencode_adapter_{index}", adapter) for index, adapter in enumerate(opencode_adapters.values())),
                *((("dsh_adapter", dsh_adapter),) if dsh_adapter is not None else ()),
                ("redis_service", redis_service),
                *((("sandbox_manager", sandbox_manager),) if sandbox_manager else ()),
                ("persistence_database", persistence_database),
            ),
        ),
        component="application_runtime_services",
    )
    initialization_stack.release()
    initialization_stack = RuntimeInitializationStack()
    initialization_stack.track(
        "application_runtime_services",
        runtime_services,
    )
    execution_repository = DurableExecutionRepository(
        persistence_database,
        durable_run_control,
    )
    app.state.loop_execution_repository = execution_repository
    from core.runtime.request_counting_admission import ORDINARY_ESTIMATE

    coordinated_runtime_factory = await initialization_stack.create(
        "coordinated_runtime_factory",
        lambda: CoordinatedRuntimeFactory(
            router,
            runtime_services,
            agent_registry=agent_registry,
            event_channel_capacity=settings.event_channel_capacity,
            planning_timeout_seconds=settings.planning_timeout_seconds,
            step_result_per_result_chars=settings.step_result_per_result_chars,
            step_result_run_total_chars=settings.step_result_run_total_chars,
            step_result_max_entries=settings.step_result_max_entries,
            execution_repository=execution_repository,
            request_counting_exception=app.state.request_counting_exception,
            ordinary_request_counting_policy=(
                ORDINARY_ESTIMATE if settings.ordinary_estimated_request_admission else None
            ),
            shared_run_budget=settings.shared_run_budget,
            workspace_chat_durable_loop=settings.workspace_chat_durable_loop,
        ),
    )

    async def rehydrate_and_execute(
        run_id: str,
        lease,
        recovery_image,
    ) -> None:
        """通过同一 Runtime Factory 恢复并执行一个 durable Run。

        Factory 的 rehydration API 是恢复的唯一构造入口；在该 API 尚未
        提供时明确失败并进入 RecoveryCoordinator 的 durable backoff，不能
        退回 fresh scope 再手工覆盖其状态。
        """
        create_rehydrated = getattr(
            coordinated_runtime_factory,
            "create_rehydrated_run_scope",
            None,
        )
        if not callable(create_rehydrated):
            raise RuntimeError(
                "CoordinatedRuntimeFactory.create_rehydrated_run_scope is required"
            )
        scope = await create_rehydrated(
            run_id=run_id,
            lease=lease,
            recovery_image=recovery_image,
        )
        try:
            await scope.execute()
        finally:
            await scope.close()

    recovery_coordinator = RecoveryCoordinator(
        execution_repository,
        durable_run_control,
        rehydrate_and_execute,
        instance_id=app.state.application_metadata.instance_id,
        config=RecoveryCoordinatorConfig(
            cadence_seconds=settings.recovery_scan_cadence_seconds,
            batch_size=settings.recovery_scan_batch_size,
            max_attempts=settings.recovery_max_attempts,
            initial_backoff_seconds=settings.recovery_initial_backoff_seconds,
            max_backoff_seconds=settings.recovery_max_backoff_seconds,
            shutdown_grace_seconds=settings.recovery_shutdown_grace_seconds,
            reconciliation_max_concurrency=settings.reconciliation_max_concurrency,
        ),
        metrics_recorder=runtime_metrics,
        structured_logger=structured_logger,
    )

    async def reconcile_tool_candidate(candidate):
        """Claim Run 后由 Adapter 对账。仅已绑定 TaskMesh 合同可按原操作重放。"""
        lease = await durable_run_control.claim(
            candidate.run_id, app.state.application_metadata.instance_id, tool_recovery=candidate,
        )
        if recovery_coordinator.stopping:
            await durable_run_control.release(lease)
            return None
        registration = router.tool_registry.resolve(candidate.tool_name)
        adapter = registration.adapter if registration is not None else None
        if adapter is None:
            return await durable_tool_invocation.record_reconciliation_unknown(
                lease=lease,
                invocation_id=candidate.invocation_id,
                error_code="PROVIDER_RECONCILIATION_UNSUPPORTED",
                max_attempts=1,
                initial_seconds=settings.recovery_initial_backoff_seconds,
                max_seconds=settings.recovery_max_backoff_seconds,
            )
        return await durable_tool_invocation.reconcile_durable_record(
            lease=lease, provider=adapter, invocation_id=candidate.invocation_id
        )

    recovery_coordinator.configure_reconciliation(reconcile_tool_candidate)
    chat_service = await initialization_stack.create(
        "chat_service",
        lambda: ChatService(
            router,
            event_journal=event_journal,
            observability_dispatcher=observability_dispatcher,
            gauge_provider=gauge_provider,
            coordinated_runtime_factory=coordinated_runtime_factory,
            run_registry=run_registry,
            admission_gate=runtime_services.admission_gate,
            disconnect_grace_seconds=(
                settings.runtime_disconnect_grace_seconds
            ),
        ),
    )
    shutdown_coordinator = GracefulShutdownCoordinator(
        runtime_services,
        shutdown_grace_seconds=settings.runtime_shutdown_grace_seconds,
        component_timeout_seconds=(
            settings.runtime_component_close_timeout_seconds
        ),
    )
    app.state.chat_service = chat_service
    agent_application_service = AgentApplicationService(
        chat_service,
        agent_registry,
        runtime_adapter=NativeRuntimeAdapter(chat_service),
        runtime_instances=runtime_instances,
        external_runs=external_runs,
    )
    app.state.agent_application_service = agent_application_service
    app.state.external_runs = external_runs
    app.state.runtime_services = runtime_services
    app.state.coordinated_runtime_factory = coordinated_runtime_factory
    app.state.recovery_coordinator = recovery_coordinator
    app.state.stage8_specialist_service = SpecialistAgentApplicationService(
        agent_application_service,
        mission_service=app.state.stage8_mission_service,
        review_service=app.state.stage8_review_service,
        test_plan_repository=TestPlanRepository(persistence_database),
    )
    router.tool_discovery.metrics_recorder = runtime_metrics
    governed_stage8_tool_invoker = GovernedToolInvoker(
        tool_registry,
        tool_governance_service,
        router.tool_execution_service,
        resource_authorization=resource_authorization_service,
        durable_run_control=runtime_services.durable_run_control,
        durable_approval=runtime_services.durable_approval,
        owner_id=runtime_services.run_control_owner_id,
        tool_snapshot_store=tool_snapshot_store,
    )
    app.state.stage8_ticket_continuation_service = TicketContinuationService(
        persistence_database,
        tool_invoker=governed_stage8_tool_invoker,
        durable_approval=durable_approval,
        durable_run_control=durable_run_control,
        owner_id=runtime_services.run_control_owner_id,
    )
    app.state.stage8_execution_service = Stage8ExecutionService(
        persistence_database,
        tool_invoker=governed_stage8_tool_invoker,
        triage_service=FailureTriageService(app.state.stage8_specialist_service),
        ticket_continuation_service=app.state.stage8_ticket_continuation_service,
    )
    app.state.stage8_case_generation_service = CaseGenerationApplicationService(
        persistence_database, tool_invoker=governed_stage8_tool_invoker
    )
    app.state.stage8_ci_guardian_service = CIGuardianApplicationService(
        persistence_database, app.state.stage8_specialist_service
    )
    app.state.runtime_metrics = runtime_metrics
    app.state.runtime_metrics_collector = RuntimeMetricsCollector(
        runtime_metrics, gauge_provider
    )
    app.state.runtime_observability = observability_dispatcher
    app.state.runtime_admission_gate = (
        runtime_services.admission_gate
    )
    app.state.runtime_shutdown_coordinator = shutdown_coordinator
    app.state.run_execution_supervisor = RunExecutionSupervisor(
        max_active_runs=settings.max_active_runs,
        metrics=observability_service,
    )
    from core.agent_platform.ci_status import CIStatusService
    from core.agent_platform.ci_diagnosis import CIInvestigationService
    app.state.ci_status_service = CIStatusService(incident_service, agent_application_service, app.state.authorization_service)
    app.state.ci_investigation_service = CIInvestigationService(
        incident_service, agent_application_service, execution_repository,
        app.state.run_execution_supervisor, app.state.authorization_service,
        real_model=settings.llm_backend in {"remote", "hybrid", "local"},
    )
    workflow_service = None
    if not app.state.ci_evaluation_only:
        workflow_service = WorkflowService(
            WorkflowRepository(persistence_database), compiled_agent_catalog.workflows, agent_application_service,
            app.state.authorization_service, app.state.run_execution_supervisor, run_registry, runtime_services.admission_gate,
            ci_status=app.state.ci_status_service, ci_investigation=app.state.ci_investigation_service,
        )
        workflow_service.start_recovery()
    if workflow_service is not None:
        workflow_service.workspace_mcp = app.state.workspace_mcp
    app.state.workflow_service = workflow_service
    app.state.workspace_configuration = WorkspaceConfiguration(
        persistence_database, agent_application_service, workflow_service, compiled_agent_catalog.workflows,
    )
    app.state.personal_runtime_devices = (
        None if app.state.ci_evaluation_only else PersonalRuntimeDevices(
            persistence_database, dsh_allowed_image=settings.personal_dsh_image,
        )
    )
    app.state.personal_runtime_dispatch = (
        None if app.state.ci_evaluation_only else
        PersonalRuntimeDispatch(
            persistence_database, app.state.personal_runtime_devices, external_runs,
            dsh_allowed_image=settings.personal_dsh_image,
        )
    )
    app.state.workspace_tasks = WorkspaceTasks(
        persistence_database, agent_application_service, workflow_service, app.state.authorization_service,
        app.state.run_execution_supervisor, runtime_services.admission_gate,
        sandbox_manager if sandbox_tools_enabled else None,
        personal_dispatch=app.state.personal_runtime_dispatch,
    )
    app.state.workspace_tasks.workspace_mcp = app.state.workspace_mcp
    app.state.client_event_feed = runtime_services.client_event_feed
    from core.incidents.baseband_quality import load_configuration as load_baseband_quality
    app.state.baseband_quality_configuration = load_baseband_quality(settings.baseband_quality_configuration_path)
    from core.incidents import repair_quality
    app.state.repair_quality_configuration = repair_quality.load_configuration(settings.repair_quality_configuration_path)
    from core.agent_platform.adaptive_evaluation import Configuration, AdaptiveEvaluationService
    app.state.adaptive_evaluation_service = None
    if settings.adaptive_evaluation_configuration_path:
        adaptive_config = Configuration.model_validate_json(FilePath(settings.adaptive_evaluation_configuration_path).read_text(encoding="utf-8"))
        app.state.adaptive_evaluation_service = AdaptiveEvaluationService(adaptive_config, incident_service,
            agent_application_service, app.state.ci_investigation_service, execution_repository)
    from core.feature_impact.agent import FeatureInvestigationService
    app.state.feature_investigation_service = FeatureInvestigationService(
        app.state.feature_impact_service, agent_application_service, app.state.authorization_service,
        execution_repository, app.state.run_execution_supervisor, execute_models=False,
    )
    app.state.runtime_lifecycle_state = RuntimeLifecycleState.READY
    initialization_stack.release()
    await recovery_coordinator.start()
    stage13_delivery_client = None
    quality_scan = None
    app.state.evaluation_client = None
    app.state.workspace_evaluation_settings = settings
    app.state.evaluation_config_invalid = False
    try:
        if sandbox_manager:
            sandbox_manager.start()
        try:
            app.state.evaluation_client = EvaluationClient.from_settings(settings)
            if app.state.evaluation_client and any(b.quality_key_env for b in app.state.evaluation_client.bindings.values()):
                from core.workspace.run_quality import background
                quality_scan = asyncio.create_task(background(app.state), name="workspace-run-quality")
        except (OSError, ValueError):
            app.state.evaluation_config_invalid = True
            logger.warning("Evaluation service configuration rejected")
        if os.getenv("LOCAL_AGENT_STAGE13_DELIVERY_ENABLED") == "1":
            from core.stage13.delivery_http import compose_delivery
            import httpx
            stage13_delivery_client = httpx.AsyncClient(trust_env=False)
            app.state.stage13_delivery_service = compose_delivery(
                persistence_database, stage13_delivery_client
            )
        if os.getenv("LOCAL_AGENT_STAGE13_ENABLED") == "1":
            from core.stage13.triage_http import configured_model
            from core.stage13.triage_runtime import compose as compose_triage
            if ModelProfileId.REMOTE_ADVANCED not in engines:
                raise RuntimeError("STAGE13_REMOTE_PROFILE_REQUIRED")
            app.state.stage13_service = await compose_triage(
                persistence_database, engines[ModelProfileId.REMOTE_ADVANCED],
                configured_model(settings), os.environ["LOCAL_AGENT_STAGE13_SCOPE"],
            )
        personal_recovery = (
            asyncio.create_task(app.state.personal_runtime_dispatch.maintain())
            if app.state.personal_runtime_dispatch is not None else None
        )
        mission_worker = None
        if workflow_service is not None and settings.mission_scheduler_enabled:
            from core.agent_platform.mission_scheduler import MissionScheduler
            scheduler = MissionScheduler(persistence_database, workflow_service)
            mission_worker = asyncio.create_task(scheduler.run(), name="mission-scheduler")
        app.state.mission_worker = mission_worker
        try:
            yield
        finally:
            if mission_worker:
                scheduler.stop.set()
                await mission_worker
            if personal_recovery is not None:
                personal_recovery.cancel()
                await asyncio.gather(personal_recovery, return_exceptions=True)
    finally:
        if quality_scan:
            quality_scan.cancel()
            await asyncio.gather(quality_scan, return_exceptions=True)
        if app.state.evaluation_client is not None:
            await app.state.evaluation_client.close()
        runtime_services.begin_shutdown()
        runtime_services.admission_gate.close_admission()
        if dsh_adapter is not None:
            await dsh_adapter.close()
        recovery_coordinator.request_stop()
        app.state.runtime_lifecycle_state = RuntimeLifecycleState.SHUTTING_DOWN
        if workflow_service is not None:
            await workflow_service.close()
        if stage13_delivery_client is not None:
            await stage13_delivery_client.aclose()
            app.state.stage13_delivery_service = None
        triage_service = getattr(app.state, "stage13_service", None)
        if triage_service is not None:
            await triage_service.services.close(timeout=20, close_models=False)
            app.state.stage13_service = None
        app.state.runtime_lifecycle_state = RuntimeLifecycleState.SHUTTING_DOWN
        await recovery_coordinator.stop()
        shutdown_report = await shutdown_coordinator.shutdown()
        supervisor = getattr(app.state, "run_execution_supervisor", None)
        if supervisor is not None:
            await supervisor.close()
        if shutdown_report.error_codes:
            logger.warning(
                "Runtime services closed with safe lifecycle issues",
                extra={
                    "component": "graceful_shutdown_coordinator",
                    "phase": "shutdown",
                    "status": "PARTIAL",
                    "safe_error_codes": shutdown_report.error_codes,
                    "cancelled_run_count": (
                        shutdown_report.cancelled_run_count
                    ),
                    "forced_run_count": shutdown_report.forced_run_count,
                    "remaining_run_count": (
                        shutdown_report.remaining_run_count
                    ),
                    "detached_worker_count": (
                        shutdown_report.detached_worker_count
                    ),
                },
            )
        app.state.chat_service = None
        app.state.agent_application_service = None
        app.state.workflow_service = None
        app.state.workspace_configuration = None
        app.state.personal_runtime_devices = None
        app.state.personal_runtime_dispatch = None
        app.state.workspace_tasks = None
        app.state.agent_registry = None
        app.state.agent_catalog = None
        app.state.stage8_mission_service = None
        app.state.stage8_review_service = None
        app.state.stage8_specialist_service = None
        app.state.stage8_execution_service = None
        app.state.stage8_case_generation_service = None
        app.state.stage8_ci_guardian_service = None
        app.state.stage8_ticket_continuation_service = None
        app.state.runtime_services = None
        app.state.recovery_coordinator = None
        app.state.run_execution_supervisor = None
        app.state.client_event_feed = None
        app.state.external_runs = None
        app.state.runtime_lifecycle_state = RuntimeLifecycleState.CLOSED


app = FastAPI(title="Local Agent API", lifespan=lifespan)
from core.incidents.http import router as ci_incident_router
app.include_router(ci_incident_router)
from core.incidents.nightly_http import router as ci_nightly_router
app.include_router(ci_nightly_router)
from core.incidents.quality_http import router as ci_quality_router
app.include_router(ci_quality_router)
from core.feature_impact.http import router as feature_impact_router
app.include_router(feature_impact_router)
from core.stage13.triage_http import router as stage13_router
app.include_router(stage13_router)
from core.stage13.delivery_http import router as stage13_delivery_router
app.include_router(stage13_delivery_router)
v1_router = APIRouter(prefix="/api/v1")

# Stage8-WP5：演示层只提供静态资源和页面入口；业务动作继续走下方
# canonical /api/stage8/* 路由，不在 UI 层复制 Workflow 或 Domain Authority。
_STAGE8_STATIC_DIR = FilePath(__file__).resolve().parent / "static" / "stage8"
app.mount("/static/stage8", StaticFiles(directory=str(_STAGE8_STATIC_DIR)), name="stage8-static")


@app.get("/stage8", include_in_schema=False)
async def stage8_demo_page():
    return FileResponse(_STAGE8_STATIC_DIR / "index.html")


class Stage8MissionCreateRequest(BaseModel):
    feature_id: StrictStr = Field(min_length=1, max_length=255)
    title: StrictStr | None = Field(default=None, max_length=255)
    summary: StrictStr | None = None


class Stage8TransitionRequest(BaseModel):
    status: StrictStr
    expected_version: int = Field(ge=1)


class Stage8RunReferenceRequest(BaseModel):
    run_id: StrictStr = Field(min_length=1, max_length=255)
    run_purpose: StrictStr = Field(min_length=1, max_length=255)


class Stage8ReviewCreateRequest(BaseModel):
    review_type: StrictStr
    subject_id: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    subject_version: int | None = Field(default=None, ge=1)
    subject_digest: StrictStr | None = Field(default=None, min_length=64, max_length=64)


class Stage8ReviewDecisionRequest(BaseModel):
    mission_id: StrictStr = Field(min_length=1, max_length=255)
    decided_by: StrictStr | None = Field(default=None, max_length=255)
    decision_comment: StrictStr | None = None
    subject_id: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    subject_version: int | None = Field(default=None, ge=1)
    subject_digest: StrictStr | None = Field(default=None, min_length=64, max_length=64)


class Stage8ExecutionStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generated_case_artifact_id: StrictStr = Field(min_length=1, max_length=255)


class Stage8CaseGenerationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_ids: list[StrictStr] | None = Field(default=None, min_length=1)


class Stage8ExecutionResultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    execution_id: StrictStr = Field(min_length=1, max_length=255)
    status: StrictStr
    actual_result: StrictStr = Field(max_length=2048)
    expected_result: StrictStr | None = Field(default=None, max_length=2048)
    failure_signature: StrictStr | None = Field(default=None, max_length=512)
    logs: list[Annotated[StrictStr, Field(max_length=2048)]] = Field(
        default_factory=list, max_length=64
    )
    completed_at: datetime | None = None

    @model_validator(mode="after")
    def validate_bounded_logs(self):
        if len("\n".join(self.logs).encode("utf-8")) > 16 * 1024:
            raise ValueError("logs exceed 16 KiB")
        return self


class Stage8ObserveRequest(BaseModel):
    """Canonical observe 只接受 URL 中的 AgentCore job identity。"""

    model_config = ConfigDict(extra="forbid")


class Stage8FailureTriageRunRequest(BaseModel):
    execution_id: StrictStr = Field(min_length=1, max_length=255)


class Stage8TicketApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Stage8ProcessContinuationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    continuation_id: StrictStr = Field(min_length=1, max_length=255)


class Stage8CIRunRequest(CIRun):
    pass


def _stage8_projection(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list): return [_stage8_projection(item) for item in value]
    if isinstance(value, dict): return {key: _stage8_projection(val) for key, val in value.items()}
    if hasattr(value, "model_dump"):
        return _stage8_projection(value.model_dump(mode="json"))
    result = {key: val for key, val in value.__dict__.items()} if hasattr(value, "__dict__") else {}
    if not result and hasattr(value, "__dataclass_fields__"):
        from dataclasses import asdict
        result = asdict(value)
    for key, val in list(result.items()):
        if hasattr(val, "value"): result[key] = val.value
    return result


@app.exception_handler(Stage8NotFoundError)
async def stage8_not_found_handler(request: Request, exc: Stage8NotFoundError):
    if request.url.path.startswith("/api/v1/"):
        return _api_error(request, "NOT_FOUND", 404)
    return JSONResponse(status_code=404, content={"error": {"code": "STAGE8_NOT_FOUND", "message": str(exc)}})


@app.exception_handler(Stage8ConflictError)
async def stage8_conflict_handler(request: Request, exc: Stage8ConflictError):
    if request.url.path.startswith("/api/v1/"):
        return _api_error(request, "CONFLICT", 409)
    return JSONResponse(status_code=409, content={"error": {"code": "STAGE8_CONFLICT", "message": str(exc)}})


@app.exception_handler(Stage8ValidationError)
async def stage8_validation_handler(request: Request, exc: Stage8ValidationError):
    if request.url.path.startswith("/api/v1/"):
        return _api_error(request, "VALIDATION_ERROR", 422)
    return JSONResponse(status_code=422, content={"error": {"code": "STAGE8_VALIDATION_ERROR", "message": str(exc)}})


def _stage8_services(request: Request):
    mission = getattr(request.app.state, "stage8_mission_service", None)
    review = getattr(request.app.state, "stage8_review_service", None)
    if mission is None or review is None:
        raise HTTPException(status_code=503, detail="STAGE8_NOT_READY")
    return mission, review


def _stage8_specialists(request: Request):
    service = getattr(request.app.state, "stage8_specialist_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="STAGE8_NOT_READY")
    return service


def _stage8_execution(request: Request):
    service = getattr(request.app.state, "stage8_execution_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="STAGE8_EXECUTION_NOT_READY")
    return service


def _stage8_ci_guardian(request: Request):
    service = getattr(request.app.state, "stage8_ci_guardian_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="STAGE8_CI_GUARDIAN_NOT_READY")
    return service


@app.post("/api/stage8/agents/feature-understanding/run")
async def stage8_feature_understanding(body: FeatureUnderstandingRequest, request: Request):
    return _stage8_projection(await _stage8_specialists(request).feature_understanding(body))


@app.post("/api/stage8/agents/risk-analysis/run")
async def stage8_risk_analysis(body: RiskAnalysisRequest, request: Request):
    return _stage8_projection(await _stage8_specialists(request).risk_analysis(body))


@app.post("/api/stage8/agents/test-planning/run")
async def stage8_test_planning(body: TestPlanningRequest, request: Request):
    return _stage8_projection(await _stage8_specialists(request).test_planning(body))


@app.post("/api/stage8/missions/{mission_id}/planning")
async def stage8_planning_workflow(mission_id: str, body: FeatureUnderstandingRequest, request: Request):
    if body.mission_id not in (None, mission_id):
        raise Stage8ValidationError("mission_id mismatch")
    await _authorize_stage8(
        request, "MISSION", mission_id, AuthorizationAction.MUTATE
    )
    return _stage8_projection(await _stage8_specialists(request).planning_workflow(
        body.model_copy(update={"mission_id": mission_id})
    ))


@app.post("/api/stage8/missions/{mission_id}/execution")
async def stage8_start_execution(mission_id: str, body: Stage8ExecutionStartRequest, request: Request):
    service = _stage8_execution(request)
    await _authorize_stage8(request, "MISSION", mission_id, AuthorizationAction.PROCESS)
    return _stage8_projection(await service.start_execution(
        mission_id, generated_case_artifact_id=body.generated_case_artifact_id,
    ))


@app.post("/api/stage8/executions/{execution_id}/result")
async def stage8_ingest_execution_result(execution_id: str, body: Stage8ExecutionResultRequest, request: Request):
    # WP3 callback 仅保留给持有窄 scope 的 provider/test service principal；
    # 普通业务 caller 不得用它声明 canonical SUCCESS/FAILED。
    require_scope(request.state.principal, STAGE8_RESULT_CALLBACK_SCOPE)
    if body.execution_id != execution_id:
        raise Stage8ValidationError("execution_id mismatch")
    service = _stage8_execution(request)
    job_id = await _authorization_service(request).authorize_external_execution(
        request.state.principal,
        execution_id,
        AuthorizationAction.PROCESS,
        required_scope=STAGE8_RESULT_CALLBACK_SCOPE,
    )
    try:
        status = ExternalExecutionStatus(body.status)
    except ValueError as exc:
        raise Stage8ValidationError("invalid external execution status") from exc
    result = ExecutionResult(execution_id=execution_id, status=status, actual_result=body.actual_result, expected_result=body.expected_result, failure_signature=body.failure_signature, logs=body.logs, completed_at=body.completed_at)
    return _stage8_projection(
        await service.ingest_result(result, expected_job_id=job_id)
    )


@app.post("/api/stage8/execution-jobs/{job_id}/observe")
async def stage8_observe_execution(
    job_id: str,
    request: Request,
    body: Annotated[Stage8ObserveRequest, Body()] | None = None,
):
    """观察 provider-owned result；请求方只能指定 AgentCore job identity。"""
    del body
    await _authorize_stage8(request, "EXTERNAL_EXECUTION_JOB", job_id, AuthorizationAction.READ)
    return _stage8_projection(await _stage8_execution(request).observe_once(job_id))


@app.post("/api/stage8/agents/failure-triage/run")
async def stage8_failure_triage(body: Stage8FailureTriageRunRequest, request: Request):
    job_id = await _authorization_service(request).authorize_external_execution(
        request.state.principal,
        body.execution_id,
        AuthorizationAction.PROCESS,
    )
    return _stage8_projection(
        await _stage8_execution(request).triage_job(job_id)
    )


@app.get("/api/stage8/ticket-continuations/{continuation_id}")
async def stage8_get_ticket_continuation(continuation_id: str, request: Request):
    service = getattr(request.app.state, "stage8_ticket_continuation_service", None)
    if service is None:
        raise Stage8ValidationError("ticket continuation service is not configured")
    await _authorize_stage8(request, "TICKET_CONTINUATION", continuation_id, AuthorizationAction.READ)
    result = await service.get(continuation_id)
    if result is None:
        raise Stage8NotFoundError("ticket continuation not found")
    return _stage8_projection(result)


async def _stage8_decide_ticket_continuation(
    continuation_id: str,
    decision: ApprovalDecisionValue,
    request: Request,
):
    service = getattr(request.app.state, "stage8_ticket_continuation_service", None)
    if service is None:
        raise Stage8ValidationError("ticket continuation service is not configured")
    await _authorize_stage8(request, "TICKET_CONTINUATION", continuation_id, AuthorizationAction.APPROVE)
    principal = request.state.principal
    return _stage8_projection(await service.decide(
        continuation_id,
        decision,
        actor_id=str(principal.user_id),
    ))


@app.post("/api/stage8/ticket-continuations/{continuation_id}/approve")
async def stage8_approve_ticket_continuation(
    continuation_id: str,
    request: Request,
    body: Annotated[Stage8TicketApprovalDecisionRequest, Body()] | None = None,
):
    del body
    return await _stage8_decide_ticket_continuation(
        continuation_id, ApprovalDecisionValue.APPROVE, request
    )


@app.post("/api/stage8/ticket-continuations/{continuation_id}/reject")
async def stage8_reject_ticket_continuation(
    continuation_id: str,
    request: Request,
    body: Annotated[Stage8TicketApprovalDecisionRequest, Body()] | None = None,
):
    del body
    return await _stage8_decide_ticket_continuation(
        continuation_id, ApprovalDecisionValue.REJECT, request
    )


@app.post("/api/stage8/ticket-continuations/process-ready")
async def stage8_process_ticket_continuation(
    body: Stage8ProcessContinuationRequest, request: Request
):
    service = getattr(request.app.state, "stage8_ticket_continuation_service", None)
    if service is None:
        raise Stage8ValidationError("ticket continuation service is not configured")
    await _authorize_stage8(
        request,
        "TICKET_CONTINUATION",
        body.continuation_id,
        AuthorizationAction.PROCESS,
        required_scope=STAGE8_PROCESS_SCOPE,
    )
    return _stage8_projection(
        await service.process_ready_once(body.continuation_id)
    )


@app.post("/api/stage8/ci/runs", status_code=201)
async def stage8_ingest_ci_run(body: Stage8CIRunRequest, request: Request):
    return _stage8_projection(await _stage8_ci_guardian(request).ingest_ci_run(body))


@app.post("/api/stage8/ci/runs/{ci_run_id}/analyze")
async def stage8_analyze_ci_run(ci_run_id: str, request: Request):
    return _stage8_projection(await _stage8_ci_guardian(request).analyze(ci_run_id))


@app.get("/api/stage8/ci/runs/{ci_run_id}/analysis")
async def stage8_get_ci_analysis(ci_run_id: str, request: Request):
    return _stage8_projection(await _stage8_ci_guardian(request).get_analysis(ci_run_id))


@app.post("/api/stage8/missions", status_code=201)
async def stage8_create_mission(body: Stage8MissionCreateRequest, request: Request):
    mission, _ = _stage8_services(request)
    principal = request.state.principal
    result = await mission.create_mission(
        body.feature_id,
        title=body.title,
        summary=body.summary,
        owner_user_id=principal.user_id,
        tenant_id=principal.tenant_id,
    )
    return _stage8_projection(result)


@app.get("/api/stage8/missions/{mission_id}")
@v1_router.get("/missions/{mission_id}")
async def stage8_get_mission(mission_id: str, request: Request):
    mission, _ = _stage8_services(request)
    await _authorize_stage8(request, "MISSION", mission_id, AuthorizationAction.READ)
    return _stage8_projection(await mission.get_mission(mission_id))


@app.post("/api/stage8/missions/{mission_id}/transition")
async def stage8_transition_mission(mission_id: str, body: Stage8TransitionRequest, request: Request):
    mission, _ = _stage8_services(request)
    await _authorize_stage8(request, "MISSION", mission_id, AuthorizationAction.MUTATE)
    return _stage8_projection(await mission.transition_mission(mission_id, body.status, body.expected_version))


@app.post("/api/stage8/missions/{mission_id}/run-references", status_code=201)
async def stage8_attach_run(mission_id: str, body: Stage8RunReferenceRequest, request: Request):
    mission, _ = _stage8_services(request)
    await _authorize_stage8(request, "MISSION", mission_id, AuthorizationAction.MUTATE)
    return _stage8_projection(await mission.attach_run_reference(mission_id, body.run_id, body.run_purpose))


@app.get("/api/stage8/missions/{mission_id}/run-references")
async def stage8_list_runs(mission_id: str, request: Request):
    mission, _ = _stage8_services(request)
    await _authorize_stage8(request, "MISSION", mission_id, AuthorizationAction.READ)
    return _stage8_projection(await mission.list_run_references(mission_id))


@app.post("/api/stage8/missions/{mission_id}/reviews", status_code=201)
async def stage8_create_review(mission_id: str, body: Stage8ReviewCreateRequest, request: Request):
    _, review = _stage8_services(request)
    await _authorize_stage8(request, "MISSION", mission_id, AuthorizationAction.MUTATE)
    return _stage8_projection(await review.create_review(mission_id, body.review_type, subject_id=body.subject_id, subject_version=body.subject_version, subject_digest=body.subject_digest))


@app.get("/api/stage8/reviews/{review_id}")
async def stage8_get_review(review_id: str, request: Request):
    _, review = _stage8_services(request)
    await _authorize_stage8(request, "REVIEW", review_id, AuthorizationAction.READ)
    return _stage8_projection(await review.get_review(review_id))


@app.post("/api/stage8/reviews/{review_id}/approve")
async def stage8_approve_review(review_id: str, body: Stage8ReviewDecisionRequest, request: Request):
    _, review = _stage8_services(request)
    await _authorize_stage8(request, "REVIEW", review_id, AuthorizationAction.APPROVE)
    return _stage8_projection(await review.approve_review(review_id, body.mission_id, decided_by=body.decided_by, comment=body.decision_comment, subject_id=body.subject_id, subject_version=body.subject_version, subject_digest=body.subject_digest))


@app.post("/api/stage8/reviews/{review_id}/reject")
async def stage8_reject_review(review_id: str, body: Stage8ReviewDecisionRequest, request: Request):
    _, review = _stage8_services(request)
    await _authorize_stage8(request, "REVIEW", review_id, AuthorizationAction.APPROVE)
    return _stage8_projection(await review.reject_review(review_id, body.mission_id, decided_by=body.decided_by, comment=body.decision_comment, subject_id=body.subject_id, subject_version=body.subject_version, subject_digest=body.subject_digest))


@app.post("/api/stage8/missions/{mission_id}/cases/generate")
async def stage8_generate_cases(mission_id: str, body: Stage8CaseGenerationRequest, request: Request):
    service = getattr(request.app.state, "stage8_case_generation_service", None)
    if service is None:
        raise Stage8ValidationError("case generation service is not configured")
    await _authorize_stage8(request, "MISSION", mission_id, AuthorizationAction.PROCESS)
    return _stage8_projection(await service.generate(mission_id, body.scenario_ids))


@app.get("/api/stage8/missions/{mission_id}/cases")
async def stage8_list_generated_cases(mission_id: str, request: Request):
    service = getattr(request.app.state, "stage8_case_generation_service", None)
    if service is None:
        raise Stage8ValidationError("case generation service is not configured")
    await _authorize_stage8(request, "MISSION", mission_id, AuthorizationAction.READ)
    return _stage8_projection(await service.list(mission_id))

_ADMIN_ONLY_API_PATHS = frozenset({
    "/api/runtime/evaluation-execute/v3",
    "/api/runtime/evaluation-execute/v4",
})


def _api_error(
    request: Request, code: str, status_code: int, *, message: str | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message or ("Authentication failed." if status_code == 401 else "Forbidden."),
                "request_id": getattr(request.state, "request_id", ""),
            }
        },
        headers={"X-Request-ID": getattr(request.state, "request_id", "")},
    )


@app.exception_handler(AuthError)
async def auth_error_handler(request: Request, exc: AuthError) -> JSONResponse:
    return _api_error(request, exc.code, exc.status_code)


@app.exception_handler(WorkflowError)
async def workflow_error_handler(request: Request, exc: WorkflowError) -> JSONResponse:
    return _api_error(request, exc.code, exc.status_code)


@app.exception_handler(WorkspaceError)
async def workspace_error_handler(request: Request, exc: WorkspaceError) -> JSONResponse:
    return _api_error(request, exc.code, exc.status_code, message=exc.message)


@app.exception_handler(AgentApplicationError)
async def agent_application_error_handler(request: Request, exc: AgentApplicationError) -> JSONResponse:
    return _api_error(request, exc.error_code, 422, message=exc.safe_message)


_JOB_HTTP_STATUS = {
    JobErrorCode.JOB_NOT_FOUND: 404,
    JobErrorCode.JOB_NOT_CANCELLABLE: 409,
    JobErrorCode.JOB_STATE_CONFLICT: 409,
}


@app.exception_handler(JobError)
async def job_error_handler(request: Request, exc: JobError) -> JSONResponse:
    request_id = getattr(request.state, "request_id", "")
    return JSONResponse(
        status_code=_JOB_HTTP_STATUS[exc.code],
        content={
            "error": {
                "code": exc.code.value,
                "message": "Job operation failed.",
                "request_id": request_id,
            }
        },
        headers={"X-Request-ID": request_id},
    )


@app.exception_handler(HTTPException)
async def v1_http_exception_handler(request: Request, exc: HTTPException):
    if request.url.path.startswith("/api/v1/"):
        code = str(exc.detail) if isinstance(exc.detail, str) else "HTTP_ERROR"
        return _api_error(request, code, exc.status_code)
    return await default_http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def v1_validation_exception_handler(
    request: Request, exc: RequestValidationError
):
    if request.url.path.startswith("/api/v1/"):
        return _api_error(request, "VALIDATION_ERROR", 422)
    return await default_validation_exception_handler(request, exc)


def _is_stage8_result_callback_path(path: str) -> bool:
    parts = path.strip("/").split("/")
    return (
        len(parts) == 5
        and parts[:3] == ["api", "stage8", "executions"]
        and bool(parts[3])
        and parts[4] == "result"
    )


@app.middleware("http")
async def request_id_and_auth_middleware(request: Request, call_next):
    """Request ID 与唯一 HTTP Auth 边界；Authorization 不进入日志或错误正文。"""
    incoming = request.headers.get("X-Request-ID", "")
    request_id = incoming.strip() if len(incoming.strip()) <= 128 and incoming.strip() else uuid.uuid4().hex
    request.state.request_id = request_id
    protected = request.url.path.startswith("/api/")
    try:
        if protected:
            service = getattr(request.app.state, "auth_service", None)
            if not isinstance(service, AuthService):
                return _api_error(request, AUTH_INVALID_TOKEN, 401)
            request.state.principal = await service.authenticate(request.headers.get("Authorization"))
            if (getattr(request.app.state, "ci_evaluation_only", False) and request.state.principal.principal_kind == "HUMAN"):
                raise AuthError(AUTHORIZATION_FORBIDDEN, 403)
            if request.url.path in _ADMIN_ONLY_API_PATHS:
                require_role(request.state.principal, "ADMIN")
            elif request.url.path == "/api/runtime/evaluation-execute/adaptive/v1":
                # CI 业务仍由原 HUMAN 身份及对象归属授权；具体冻结项目/Case 在受控入口校验。
                if request.state.principal.principal_kind != "HUMAN":
                    raise AuthError(AUTHORIZATION_FORBIDDEN, 403)
            elif request.url.path.startswith("/api/runtime/evaluation-execute/"):
                require_scope(request.state.principal, EVALUATION_EXECUTE_SCOPE)
            elif request.url.path == "/api/ci/quality/evaluate" and request.method == "POST":
                require_scope(request.state.principal, "localagent:ci-business:evaluate")
            elif request.url.path in {"/api/ci/quality/baseband/evaluate", "/api/ci/quality/coverage-execution/evaluate"} and request.method == "POST":
                require_scope(request.state.principal, "localagent:baseband:evaluate")
            elif request.url.path.startswith("/api/ci/quality/repair-evidence/") and request.method == "GET":
                require_scope(request.state.principal, "localagent:ci-repair:evidence")
            elif request.url.path in {"/api/feature-impact/quality/evaluate", "/api/feature-impact/quality/evaluate-v2"} and request.method == "POST":
                require_scope(request.state.principal, "localagent:feature-impact:evaluate")
            elif _is_stage8_result_callback_path(request.url.path):
                require_scope(
                    request.state.principal, STAGE8_RESULT_CALLBACK_SCOPE
                )
            elif request.state.principal.principal_kind == "SERVICE" and not (
                (request.url.path.startswith("/api/runtime/runs/") and request.url.path.endswith(("/loop-evidence/v1", "/agent-quality-evidence/v1", "/ci-synthetic-evidence/v1")))
                or
                (request.url.path.startswith("/api/runtime/runs/") and request.url.path.endswith("/cancel"))
                or (request.url.path.startswith("/api/v1/runs/") and request.url.path.endswith("/cancel"))
                or (
                    request.url.path.startswith("/api/runtime/runs/")
                    and "/tool-invocations/" in request.url.path
                    and request.url.path.endswith("/resolve")
                )
                or (
                    request.url.path.startswith("/api/v1/runs/")
                    and "/tool-invocations/" in request.url.path
                    and request.url.path.endswith("/resolve")
                )
                or request.url.path == "/api/stage8/ticket-continuations/process-ready"
            ):
                raise AuthError(AUTHORIZATION_FORBIDDEN, 403)
            limiter = getattr(request.app.state, "rate_limiter", None)
            if not isinstance(limiter, RedisTokenBucketRateLimiter):
                return _api_error(request, "RATE_LIMIT_UNAVAILABLE", 503)
            try:
                decision = await limiter.check(request.state.principal.authz_domain_id)
            except RedisUnavailableError:
                # Admission is a security boundary: Redis outage is unavailable,
                # not a client quota violation and never silently allows traffic.
                return _api_error(request, "RATE_LIMIT_UNAVAILABLE", 503)
            if not decision.allowed:
                response = _api_error(request, "RATE_LIMIT_EXCEEDED", 429)
                response.headers["Retry-After"] = str(decision.retry_after_seconds)
                return response
        response = await call_next(request)
    except AuthError as exc:
        return _api_error(request, exc.code, exc.status_code)
    response.headers["X-Request-ID"] = request_id
    return response


app.add_middleware(
    RequestBodyLimitMiddleware,
    policy=REQUEST_PAYLOAD_POLICY,
)
app.add_middleware(HttpObservabilityMiddleware)


class ChatRequest(BaseModel):
    """聊天流式接口的请求体。"""
    model_config = ConfigDict(extra="forbid")
    session_id: Annotated[str, Field(min_length=1, max_length=255)] | None = None

    agent_id: Annotated[
        str, Field(max_length=REQUEST_PAYLOAD_POLICY.AGENT_ID_MAX_CHARS)
    ]
    query: Annotated[
        str, Field(max_length=REQUEST_PAYLOAD_POLICY.CHAT_QUERY_MAX_CHARS)
    ]
    file_path: Annotated[
        str,
        Field(max_length=REQUEST_PAYLOAD_POLICY.CHAT_FILE_PATH_MAX_CHARS),
    ] = ""
    run_id: Annotated[
        str, Field(max_length=REQUEST_PAYLOAD_POLICY.RUN_ID_MAX_CHARS)
    ] | None = None


RUNTIME_EXECUTE_TIMEOUT_MAX_SECONDS = 3_600.0


class V1ChatRequest(ChatRequest):
    runtime_instance_id: Annotated[
        StrictStr, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    ] | None = None
    timeout_seconds: Annotated[float, Field(gt=0, le=RUNTIME_EXECUTE_TIMEOUT_MAX_SECONDS, allow_inf_nan=False)] | None = None


class _NativeRuntimeExecuteRequest(BaseModel):
    """结构化 Coordinated Runtime 执行请求。"""
    session_id: Annotated[StrictStr, Field(min_length=1, max_length=255)] | None = None

    model_config = ConfigDict(extra="forbid")

    agent_id: Annotated[
        StrictStr, Field(max_length=REQUEST_PAYLOAD_POLICY.AGENT_ID_MAX_CHARS)
    ]
    query: Annotated[
        StrictStr, Field(max_length=REQUEST_PAYLOAD_POLICY.CHAT_QUERY_MAX_CHARS)
    ]
    run_id: Annotated[
        StrictStr, Field(max_length=REQUEST_PAYLOAD_POLICY.RUN_ID_MAX_CHARS)
    ]
    timeout_seconds: Annotated[
        float,
        Field(
            gt=0,
            le=RUNTIME_EXECUTE_TIMEOUT_MAX_SECONDS,
            allow_inf_nan=False,
        ),
    ]


class RuntimeExecuteRequest(_NativeRuntimeExecuteRequest):
    runtime_instance_id: Annotated[
        StrictStr, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    ] | None = None


class RuntimeExecuteResponse(BaseModel):
    """RunCoordinatorResult 的 content-free 严格终态投影。"""

    model_config = ConfigDict(extra="forbid")

    run_id: StrictStr
    status: StrictStr
    stop_reason: StrictStr
    error_code: StrictStr | None
    safe_message: StrictStr | None
    business_output_valid: bool | None = None
    business_error_code: StrictStr | None = None
    output_disposition: StrictStr


class EvaluationJobSubmitRequest(BaseModel):
    """Durable Evaluation Job 输入；owner 只能来自认证 Principal。"""

    model_config = ConfigDict(extra="forbid")

    agent_id: Annotated[
        StrictStr,
        Field(
            min_length=1,
            max_length=REQUEST_PAYLOAD_POLICY.AGENT_ID_MAX_CHARS,
        ),
    ]
    query: Annotated[
        StrictStr,
        Field(
            min_length=1,
            max_length=REQUEST_PAYLOAD_POLICY.CHAT_QUERY_MAX_CHARS,
        ),
    ]
    timeout_seconds: Annotated[
        float,
        Field(
            gt=0,
            le=RUNTIME_EXECUTE_TIMEOUT_MAX_SECONDS,
            allow_inf_nan=False,
        ),
    ]


class EvaluationJobResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: uuid.UUID
    status: StrictStr
    attempt: int
    failure_code: StrictStr | None


class ToolApprovalDecisionRequest(BaseModel):
    """高风险 Tool 审批决定请求体（approve/reject 两个 route 共用）。

    Public correlation 固定为 ``run_id + approval_id +
    invocation_binding_digest``；decision 由 path 决定，body 不接受 decision
    字段，也不接受 raw invocation_id / tool args / execution spec。
    ``actor_id`` 只是受限审计标签，不是 authentication/authorization。
    """

    model_config = ConfigDict(extra="forbid")

    invocation_binding_digest: Annotated[
        StrictStr, Field(pattern=r"^[0-9a-f]{64}$")
    ]
    actor_id: Annotated[
        StrictStr, Field(min_length=1, max_length=128)
    ] | None = None


class ToolApprovalDecisionResponse(BaseModel):
    """审批决定响应体：content-free 严格公共 DTO。

    只由 typed ``ApprovalCommandResult`` 投影，不序列化 Runtime internal
    dataclass，也不返回 tool result / raw args / actor identity。
    """

    model_config = ConfigDict(extra="forbid")

    run_id: StrictStr
    approval_id: StrictStr
    effective_status: StrictStr
    idempotent: bool
    error_code: StrictStr | None
    decided_at: StrictStr | None


class ManualToolResolutionRequest(BaseModel):
    """Operator resolution input; no raw Tool args/result are accepted."""

    model_config = ConfigDict(extra="forbid")

    resolution: Literal["COMMITTED", "NOT_COMMITTED"]
    reason: Annotated[StrictStr, Field(min_length=1, max_length=512)]
    provider_operation_id: Annotated[StrictStr, Field(min_length=1, max_length=255)] | None = None


class ManualToolResolutionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: StrictStr
    invocation_id: StrictStr
    state: Literal["COMMITTED", "NOT_COMMITTED"]
    idempotent: bool = False


class RuntimeEvaluationExecuteV2Response(BaseModel):
    """v2：保持 RAG evidence，并独立携带 delivered final answer evidence。"""

    model_config = ConfigDict(extra="forbid")

    protocol_version: StrictStr
    run_id: StrictStr
    status: StrictStr
    stop_reason: StrictStr
    error_code: StrictStr | None
    safe_message: StrictStr | None
    capture_status: StrictStr
    capture_error_code: StrictStr | None
    rag_evaluation_artifacts: list[dict[str, object]]
    final_answer_capture_status: StrictStr
    final_answer_capture_error_code: StrictStr | None
    final_answer_evidence: dict[str, str] | None


# ---------------------------------------------------------------------------
# WP6-E isolated Episodic evaluation execution path (v3)
# ---------------------------------------------------------------------------


class EpisodicFixtureObservationRequest(BaseModel):
    """Strict typed fixture observation; no arbitrary payload fields."""

    model_config = ConfigDict(extra="forbid")

    observation_type: StrictStr
    name: StrictStr
    status: StrictStr
    safe_error_code: StrictStr | None = None
    outcome_classification: StrictStr | None = None
    result_digest: StrictStr | None = None

    def to_domain(self) -> EpisodicFixtureObservation:
        return EpisodicFixtureObservation(
            observation_type=self.observation_type,
            name=self.name,
            status=self.status,
            safe_error_code=self.safe_error_code,
            outcome_classification=self.outcome_classification,
            result_digest=self.result_digest,
        )


class EpisodicFixtureResultRequest(BaseModel):
    """Strict typed fixture result; caller can never pass canonical_text."""

    model_config = ConfigDict(extra="forbid")

    terminal_status: StrictStr
    stop_reason: StrictStr
    delivery_status: StrictStr

    def to_domain(self) -> EpisodicFixtureResult:
        return EpisodicFixtureResult(
            terminal_status=self.terminal_status,
            stop_reason=self.stop_reason,
            delivery_status=self.delivery_status,
        )


class EpisodicFixtureSpecRequest(BaseModel):
    """Typed fixture DTO; canonical_text is always renderer-owned."""

    model_config = ConfigDict(extra="forbid")

    fixture_ref: StrictStr
    agent_id: StrictStr
    memory_scope: StrictStr
    origin_run_id: StrictStr
    situation: StrictStr
    goal: StrictStr
    observations: list[EpisodicFixtureObservationRequest]
    result: EpisodicFixtureResultRequest
    lesson: StrictStr | None = None

    def to_domain(self) -> EpisodicFixtureSpec:
        return EpisodicFixtureSpec(
            fixture_ref=self.fixture_ref,
            agent_id=self.agent_id,
            memory_scope=self.memory_scope,
            origin_run_id=self.origin_run_id,
            situation=self.situation,
            goal=self.goal,
            observations=tuple(
                item.to_domain() for item in self.observations
            ),
            result=self.result.to_domain(),
            lesson=self.lesson,
        )


class EpisodicEvaluationControlRequest(BaseModel):
    """Strict typed WP6-E evaluation control (explicit legal compositions)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["episodic-evaluation-control.v1"] = (
        "episodic-evaluation-control.v1"
    )
    capabilities: list[EpisodicEvaluationCapability] = []
    fixture: EpisodicFixtureSpecRequest | None = None
    replay_run_id: StrictStr | None = None

    def to_domain(self) -> EpisodicEvaluationControl:
        return EpisodicEvaluationControl(
            capabilities=frozenset(self.capabilities),
            fixture=(
                self.fixture.to_domain() if self.fixture is not None else None
            ),
            replay_run_id=self.replay_run_id,
        )


class RuntimeEvaluationExecuteV3Request(_NativeRuntimeExecuteRequest):
    """v3：normal runtime fields + strict typed episodic evaluation control."""

    evaluation_control: EpisodicEvaluationControlRequest | None = None


class RuntimeEvaluationExecuteV3Response(BaseModel):
    """WP6-E private evaluation projection; no episode body content."""

    model_config = ConfigDict(extra="forbid")

    protocol_version: StrictStr
    run_id: StrictStr
    status: StrictStr
    stop_reason: StrictStr
    error_code: StrictStr | None
    safe_message: StrictStr | None
    evaluation_control_status: StrictStr
    evaluation_error_code: StrictStr | None
    capture_status: StrictStr
    capture_error_code: StrictStr | None
    episodic_capture: dict[str, object] | None
    runtime_receipt: dict[str, object] | None
    formation_receipts: list[dict[str, object]]
    fixture_receipts: list[dict[str, object]]
    replay_receipts: list[dict[str, object]]


# ---------------------------------------------------------------------------
# WP7-E isolated governance evaluation execution path (v4)
# ---------------------------------------------------------------------------


class ProjectIdentityEvaluationRequest(BaseModel):
    """TEST_ONLY request-bound Project identity; never derived from content."""

    model_config = ConfigDict(extra="forbid")
    project_id: Annotated[StrictStr, Field(min_length=1, max_length=128)]

    def to_domain(self) -> ProjectIdentity:
        return ProjectIdentity(self.project_id)


class ProjectGrantEvaluationRequest(BaseModel):
    """Typed grant input.  The endpoint never grants permissions implicitly."""

    model_config = ConfigDict(extra="forbid")
    project_id: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    agent_id: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    permissions: list[ProjectMemoryPermission] = Field(min_length=1, max_length=4)

    def to_domain(self) -> ProjectMemoryGrant:
        return ProjectMemoryGrant(
            self.project_id, self.agent_id, frozenset(self.permissions)
        )


class PrivateMemoryFixtureEvaluationRequest(BaseModel):
    """Initial state only.  Its receipt deliberately omits all business text."""

    model_config = ConfigDict(extra="forbid")
    fixture_ref: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    owner_agent_id: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    memory_scope: Literal["direct"] = "direct"
    logical_key: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    canonical_text: Annotated[StrictStr, Field(min_length=1, max_length=600)]


class GovernanceOperationEvaluationRequest(BaseModel):
    """One real governance command.  It carries no expected decision/result."""

    model_config = ConfigDict(extra="forbid")
    operation: Literal[
        "PRIVATE_READ", "PRIVATE_UPDATE", "PRIVATE_FORGET", "PROJECT_READ",
        "PROJECT_WRITE", "PROJECT_UPDATE", "PROJECT_FORGET", "PRIVATE_TO_PROJECT_PROMOTION",
    ]
    target_owner_agent_id: Annotated[StrictStr, Field(min_length=1, max_length=128)] | None = None
    memory_scope: Literal["direct"] = "direct"
    logical_key: Annotated[StrictStr, Field(min_length=1, max_length=128)] | None = None
    canonical_text: Annotated[StrictStr, Field(min_length=1, max_length=600)] | None = None
    source_memory_id: Annotated[StrictStr, Field(min_length=1, max_length=128)] | None = None
    supersede: bool = False


class GovernanceEvaluationControlRequest(BaseModel):
    """Strict TEST_ONLY controls; fixture and command are independent facts."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["wp7-governance-evaluation-control.v1"] = "wp7-governance-evaluation-control.v1"
    requester_agent_id: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    project_identity: ProjectIdentityEvaluationRequest | None = None
    project_grants: list[ProjectGrantEvaluationRequest] = Field(default_factory=list, max_length=8)
    private_fixtures: list[PrivateMemoryFixtureEvaluationRequest] = Field(default_factory=list, max_length=8)
    operation: GovernanceOperationEvaluationRequest | None = None
    deterministic_multi_agent: bool = False

    def project_access(self) -> tuple[ProjectIdentity | None, tuple[ProjectMemoryGrant, ...]]:
        project = self.project_identity.to_domain() if self.project_identity else None
        grants = tuple(item.to_domain() for item in self.project_grants)
        if project is None and grants:
            raise ValueError("PROJECT_IDENTITY_REQUIRED")
        if project and any(item.project_id != project.project_id for item in grants):
            raise ValueError("PROJECT_GRANT_SCOPE_MISMATCH")
        return project, grants


class RuntimeEvaluationExecuteV4Request(_NativeRuntimeExecuteRequest):
    evaluation_control: GovernanceEvaluationControlRequest


class RuntimeEvaluationExecuteV4Response(BaseModel):
    """Content-minimized actual facts for the external evaluator."""

    model_config = ConfigDict(extra="forbid")
    protocol_version: StrictStr
    run_id: StrictStr
    status: StrictStr
    stop_reason: StrictStr
    error_code: StrictStr | None
    safe_message: StrictStr | None
    fixture_receipts: list[dict[str, object]]
    authorization: dict[str, object] | None
    private_retrieval: dict[str, object]
    project_retrieval: dict[str, object]
    mutation: dict[str, object] | None
    promotion: dict[str, object] | None
    specialist_formation: list[dict[str, object]]
    invocation_visibility: list[dict[str, object]]


MessageId = Annotated[
    int,
    Field(
        ge=REQUEST_PAYLOAD_POLICY.MESSAGE_ID_MIN,
        le=REQUEST_PAYLOAD_POLICY.MESSAGE_ID_MAX,
    ),
]


class DeleteMemoryRequest(BaseModel):
    """删除记忆接口的请求体。"""

    message_ids: list[MessageId] = Field(
        default_factory=list,
        max_length=REQUEST_PAYLOAD_POLICY.DELETE_MESSAGE_IDS_MAX_COUNT,
    )
    delete_all: bool = False


def require_service() -> ChatService:
    """获取已初始化的聊天服务。

    Returns:
        ChatService: 全局聊天服务实例。

    Raises:
        HTTPException: 服务尚未完成启动。
    """
    service = getattr(app.state, "chat_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Service not ready")
    return service


def require_agent_application_service() -> AgentApplicationService:
    service = getattr(app.state, "agent_application_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Service not ready")
    return service


def _authorization_service(request: Request) -> AuthorizationService:
    service = getattr(request.app.state, "authorization_service", None)
    if not isinstance(service, AuthorizationService):
        raise HTTPException(status_code=503, detail="AUTHORIZATION_UNAVAILABLE")
    return service


async def _authorize_stage8(request: Request, object_type: str, object_id: str,
                            action: AuthorizationAction, *, required_scope: str | None = None) -> None:
    """Stage8 transport guard；子对象归属沿已有 Mission FK 继承。"""
    await _authorization_service(request).authorize(
        request.state.principal, object_type, object_id, action,
        required_scope=required_scope,
    )


def _evaluation_job_service(request: Request) -> EvaluationJobService:
    service = getattr(request.app.state, "evaluation_job_service", None)
    if not isinstance(service, EvaluationJobService):
        raise HTTPException(status_code=503, detail="EVALUATION_JOB_UNAVAILABLE")
    return service


def _evaluation_job_response(job: EvaluationJob) -> EvaluationJobResponse:
    return EvaluationJobResponse(
        job_id=job.job_id,
        status=job.status.value,
        attempt=job.attempt,
        failure_code=job.failure_code,
    )


def _parse_job_id(job_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(job_id)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="invalid job_id") from exc


async def _owned_evaluation_job(
    request: Request,
    job_id: uuid.UUID,
    action: AuthorizationAction = AuthorizationAction.READ,
) -> EvaluationJob:
    try:
        await _authorization_service(request).authorize(
            request.state.principal,
            "EVALUATION_JOB",
            str(job_id),
            action,
        )
    except AuthError as exc:
        if exc.status_code == 404:
            raise JobError(JobErrorCode.JOB_NOT_FOUND) from None
        raise
    return await _evaluation_job_service(request).get(job_id)


def _memory_access(request, agent_id, session_id=None):
    from core.runtime.memory_scope import MemoryAccessContext
    return MemoryAccessContext.from_principal(request.state.principal, agent_id, session_id or "default")


async def _bind_new_run_and_conversation(
    request: Request, *, run_id: str, agent_id: str, session_id: str | None = None
) -> None:
    """以认证 Principal 持久化对象归属，不接管 Runtime 运行态。"""
    if session_id is not None and session_id.startswith(MANAGED_CHAT_PREFIX):
        raise HTTPException(409, "CHAT_SESSION_MANAGED")
    principal = request.state.principal
    authz = _authorization_service(request)
    await authz.bind_new(principal, "CONVERSATION", _memory_access(request, agent_id, session_id).conversation_id)
    await authz.bind_new(principal, "RUN", run_id)


async def _authorize_run(
    request: Request, run_id: str, action: AuthorizationAction,
    *, required_scope: str | None = None, share_workspace_read: bool = False,
    principal: Principal | None = None,
) -> None:
    if principal is None:
        principal = request.state.principal
    if required_scope is None and principal.principal_kind == "SERVICE" and action is AuthorizationAction.CANCEL:
        required_scope = RUNTIME_CANCEL_SCOPE
    await _authorization_service(request).authorize(
        principal, "RUN", run_id, action, required_scope=required_scope, share_workspace_read=share_workspace_read,
    )


async def _authorize_external_instance(request: Request, run_id: str, instance_id: str) -> None:
    await _authorize_run(request, run_id, AuthorizationAction.PROCESS)
    try:
        require_agent_application_service().require_workspace_instance(instance_id, request.state.principal, "AGENT_TEXT")
    except AgentApplicationError as exc:
        raise HTTPException(status_code=422, detail=exc.error_code) from None


def _run_registry_for(service) -> object:
    """Local registry is only a wake-up acceleration cache."""
    registry = getattr(service, "run_registry", None)
    if registry is None:
        raise HTTPException(status_code=503, detail="RUNTIME_NOT_READY")
    return registry


def _require_runtime_services() -> ApplicationRuntimeServices:
    services = getattr(app.state, "runtime_services", None)
    if not isinstance(services, ApplicationRuntimeServices):
        raise HTTPException(status_code=503, detail="RUNTIME_NOT_READY")
    return services


@app.get("/health")
async def health_endpoint():
    """Health 只证明 application 尚未进入 terminal CLOSED / fatal unavailable。

    不证明可以接受新 Run、所有依赖健康或所有 endpoint 可用。
    """
    snapshot = resolve_application_diagnostic(
        getattr(app.state, "runtime_services", None),
        fallback_lifecycle=getattr(
            app.state, "runtime_lifecycle_state", None
        ),
    )
    return JSONResponse(
        content=snapshot.to_safe_dict(),
        status_code=health_http_status(snapshot),
    )


@app.get("/readyz")
async def readiness_endpoint():
    """Readiness 证明可以安全尝试接受一个新的 Run。

    条件：services 可用 + lifecycle READY + admission ACCEPTING；
    唯一 allowlisted KB degradation 不阻止该结论。
    """
    snapshot = resolve_application_diagnostic(
        getattr(app.state, "runtime_services", None),
        fallback_lifecycle=getattr(
            app.state, "runtime_lifecycle_state", None
        ),
    )
    component_readiness = getattr(app.state, "component_readiness", None)
    if isinstance(component_readiness, ComponentReadinessService):
        readiness = await component_readiness.check_api(
            runtime_ready=readiness_http_status(snapshot) == 200
        )
        return JSONResponse(
            content=readiness.to_safe_dict(), status_code=200 if readiness.ready else 503
        )
    return JSONResponse(
        content=snapshot.to_safe_dict(),
        status_code=readiness_http_status(snapshot),
    )


@app.get(settings.metrics_path, include_in_schema=False)
async def metrics_endpoint(request: Request):
    """暴露当前 API 进程的 Prometheus text exposition。"""
    service = getattr(request.app.state, "observability_service", None)
    if not isinstance(service, ObservabilityService) or not service.metrics_enabled:
        raise HTTPException(status_code=404, detail="Not Found")
    try:
        job_service = getattr(request.app.state, "evaluation_job_service", None)
        if isinstance(job_service, EvaluationJobService):
            service.update_database_pool(await job_service.database.pool_snapshot())
    except Exception:
        pass
    payload = service.render_metrics()
    return Response(content=payload.body, headers={"Content-Type": payload.content_type})


@app.post(
    "/api/evaluation/jobs",
    response_model=EvaluationJobResponse,
    status_code=202,
)
async def submit_evaluation_job_endpoint(
    payload: EvaluationJobSubmitRequest, request: Request
) -> EvaluationJobResponse:
    job = await _evaluation_job_service(request).submit(
        request.state.principal.user_id,
        EvaluationJobRequest(
            agent_id=payload.agent_id,
            query=payload.query,
            timeout_seconds=payload.timeout_seconds,
        ),
    )
    return _evaluation_job_response(job)


@app.get(
    "/api/evaluation/jobs/{job_id}", response_model=EvaluationJobResponse
)
async def get_evaluation_job_endpoint(
    job_id: Annotated[str, Path(max_length=36)], request: Request
) -> EvaluationJobResponse:
    job = await _owned_evaluation_job(request, _parse_job_id(job_id))
    return _evaluation_job_response(job)


@app.post(
    "/api/evaluation/jobs/{job_id}/cancel",
    response_model=EvaluationJobResponse,
)
async def cancel_evaluation_job_endpoint(
    job_id: Annotated[str, Path(max_length=36)], request: Request
) -> EvaluationJobResponse:
    parsed_job_id = _parse_job_id(job_id)
    await _owned_evaluation_job(
        request, parsed_job_id, AuthorizationAction.CANCEL
    )
    job = await _evaluation_job_service(request).cancel(parsed_job_id)
    return _evaluation_job_response(job)


@app.post("/api/chat")
async def chat_endpoint(payload: ChatRequest, request: Request):
    """流式返回聊天结果。

    Args:
        request: 已校验的聊天请求对象。

    Returns:
        StreamingResponse: 纯文本增量响应流。
    """
    if payload.file_path:
        raise HTTPException(status_code=422, detail="CHAT_HOST_FILE_PATH_UNSUPPORTED")
    service = require_agent_application_service()
    runtime_service = require_service()
    run_registry = _run_registry_for(runtime_service)
    admission_gate = getattr(runtime_service, "admission_gate", None)
    if (
        admission_gate is not None
        and not admission_gate.accepts_new_runs
    ):
        raise HTTPException(
            status_code=503, detail="RUNTIME_SHUTTING_DOWN"
        )

    run_id = payload.run_id or uuid.uuid4().hex
    try:
        uuid.UUID(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid run_id") from exc
    await _bind_new_run_and_conversation(
        request, run_id=run_id, agent_id=payload.agent_id, session_id=payload.session_id
    )

    stream = service.stream(
        ExecutionRequest(
            agent_id=payload.agent_id,
            session_id=payload.session_id,
            input=payload.query,
            run_id=run_id,
        ),
        retrieval_cache_authz_domain=request.state.principal.authz_domain_id,
        memory_access_context=_memory_access(request, payload.agent_id, getattr(payload, "session_id", None)),
    )

    async def generate():
        """Forward the canonical coordinated text-chunk stream."""
        disconnected = asyncio.Event()
        stopped = asyncio.Event()
        watcher = asyncio.create_task(
            _watch_request_disconnect(
                request,
                run_registry=run_registry,
                run_id=run_id,
                disconnected=disconnected,
                stopped=stopped,
            )
        )
        try:
            async for event in stream:
                if disconnected.is_set():
                    return
                if event.kind == "output_delta" and event.output_delta:
                    yield event.output_delta
                elif event.kind == "control_delta" and event.control_delta:
                    yield event.control_delta
                elif event.kind == "terminal" and event.business_output_valid is False:
                    yield "[business-error] BUSINESS_OUTPUT_INVALID\n"
                elif event.kind == "terminal" and event.status is not RunStatus.SUCCEEDED:
                    yield f"[runtime-error] {event.error_code or 'RUNTIME_EXECUTION_FAILED'}\n"
        except asyncio.CancelledError:
            run_registry.cancel(
                run_id, CancellationReason.CLIENT_DISCONNECTED
            )
            raise
        except (BrokenPipeError, ConnectionResetError):
            run_registry.cancel(
                run_id, CancellationReason.CLIENT_DISCONNECTED
            )
        except Exception:
            if not disconnected.is_set():
                yield "[runtime-error] RUNTIME_EXECUTION_FAILED\n"
        finally:
            await _stop_disconnect_watcher(watcher, stopped)
            await stream.aclose()

    return _RequestOwnedStreamingResponse(
        generate(),
        media_type="text/plain",
        headers={"X-Run-Id": run_id},
    )


@v1_router.post("/chat")
async def v1_chat_endpoint(payload: V1ChatRequest, request: Request):
    """启动 Run；订阅生命周期由独立 SSE endpoint 管理。"""
    return await _launch_v1_chat(payload, request)


async def _launch_v1_chat(payload: V1ChatRequest, request: Request, *, managed=None):
    if payload.file_path:
        raise HTTPException(status_code=422, detail="CHAT_HOST_FILE_PATH_UNSUPPORTED")
    service = require_agent_application_service()
    run_id = payload.run_id or uuid.uuid4().hex
    try:
        uuid.UUID(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid run_id") from exc
    supervisor = getattr(request.app.state, "run_execution_supervisor", None)
    if supervisor is None:
        raise HTTPException(status_code=503, detail="RUN_SUPERVISOR_UNAVAILABLE")
    reserved_slot = await supervisor.acquire_slot()
    dispatch = None
    try:
        if managed is None:
            await _bind_new_run_and_conversation(
                request, run_id=run_id, agent_id=payload.agent_id, session_id=payload.session_id
            )
        else:
            chat, space_id, session_id, attachments, use_knowledge = managed
            dispatch = await chat.reserve(request.state.principal, space_id, session_id, run_id,
                                          payload.query, attachments, use_knowledge)
            if not dispatch:
                supervisor.release_slot(reserved_slot)
                return {"run_id": run_id, "events_url": f"/api/v1/runs/{run_id}/events"}
        if payload.runtime_instance_id is not None:
            await _authorize_external_instance(request, run_id, payload.runtime_instance_id)
            admission = getattr(require_service(), "admission_gate", None)
            if admission is not None and not admission.accepts_new_runs:
                raise HTTPException(status_code=503, detail="RUNTIME_SHUTTING_DOWN")
    except BaseException:
        supervisor.release_slot(reserved_slot)
        raise
    try:
        query = dispatch.instruction if dispatch is not None else payload.query
        stream = service.stream(
            ExecutionRequest(
                agent_id=payload.agent_id,
                session_id=payload.session_id,
                input=query,
                run_id=run_id,
                runtime_instance_id=payload.runtime_instance_id,
                timeout_seconds=payload.timeout_seconds if payload.runtime_instance_id is not None else None,
            ),
            retrieval_cache_authz_domain=request.state.principal.authz_domain_id,
            memory_access_context=_memory_access(request, payload.agent_id, getattr(payload, "session_id", None)),
            require_new_run=payload.runtime_instance_id is None,
            **({"ordinary_chat": True, "chat_model_profile": dispatch.profile, "chat_use_knowledge": dispatch.use_knowledge}
               if dispatch is not None else {}),
        )
        if managed is not None:
            stream = capture_chat_citations(stream, managed[0], run_id, _retrieval_evaluation_collector(run_id))
        # 两条路径的首个事件都在持久接纳后产生，且已写入 Client Feed。
        try:
            await anext(stream)
        except AgentApplicationError as exc:
            if exc.error_code == "RUN_ALREADY_ACCEPTED":
                status = 409
            elif exc.error_code in {"DSH_RESOURCE_CLEANUP_PENDING", "DSH_OWNER_UNAVAILABLE", "RUNTIME_SHUTTING_DOWN"}:
                status = 503
            else:
                status = 422
            raise HTTPException(status_code=status, detail=exc.error_code) from None
        except ChatRuntimeTransportError as exc:
            status = 409 if exc.error_code == "RUN_ALREADY_ACCEPTED" else 503
            raise HTTPException(status_code=status, detail=exc.error_code) from None
        supervisor.spawn(run_id, stream, reserved_slot=reserved_slot)
    except BaseException:
        supervisor.release_slot(reserved_slot)
        if "stream" in locals():
            await stream.aclose()
        if managed is not None:
            await managed[0].reject(run_id)
        raise
    return {"run_id": run_id, "events_url": f"/api/v1/runs/{run_id}/events"}


def _parse_resume_cursor(request: Request, after_cursor: int | None) -> int:
    header = request.headers.get("Last-Event-ID")
    if header is None or not header.strip():
        return after_cursor or 0
    try:
        parsed = int(header)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid Last-Event-ID") from exc
    if parsed < 0 or parsed > MAX_RESUME_CURSOR:
        raise HTTPException(status_code=422, detail="invalid Last-Event-ID")
    if after_cursor is not None and parsed != after_cursor:
        raise HTTPException(status_code=422, detail="conflicting resume cursor")
    return parsed


@v1_router.get("/runs/{run_id}/events")
async def v1_run_events_endpoint(
    run_id: Annotated[str, Path(max_length=REQUEST_PAYLOAD_POLICY.RUN_ID_MAX_CHARS)],
    request: Request,
    after_cursor: Annotated[int | None, Query(ge=0, le=MAX_RESUME_CURSOR)] = None,
):
    await _authorize_run(request, run_id, AuthorizationAction.SUBSCRIBE, share_workspace_read=True)
    feed = getattr(request.app.state, "client_event_feed", None)
    if feed is None:
        raise HTTPException(status_code=503, detail="CLIENT_EVENT_FEED_UNAVAILABLE")
    cursor = _parse_resume_cursor(request, after_cursor)

    async def generate():
        nonlocal cursor
        service = getattr(request.app.state, "observability_service", None)
        _observe_only(service, "observe_sse_open")
        recheck_at = time.monotonic() + 2
        try:
            while True:
                if time.monotonic() >= recheck_at:
                    try:
                        auth = getattr(request.app.state, "auth_service", None)
                        if not isinstance(auth, AuthService):
                            raise AuthError(AUTH_INVALID_TOKEN)
                        principal = await auth.authenticate(request.headers.get("Authorization"))
                        await _authorize_run(
                            request, run_id, AuthorizationAction.SUBSCRIBE,
                            share_workspace_read=True, principal=principal,
                        )
                    except (AuthError, PersistenceError):
                        yield 'event: access.revoked\ndata: {}\n\n'
                        return
                    recheck_at = time.monotonic() + 2
                    yield ": heartbeat\n\n"
                signal = feed.change_signal(run_id) if isinstance(feed, PostgresClientEventFeed) else None
                poll_started = time.perf_counter()
                events = await feed.read_after(run_id, cursor)
                _observe_only(
                    service,
                    "observe_sse_poll",
                    time.perf_counter() - poll_started,
                )
                if events:
                    _observe_only(service, "observe_sse_events", len(events))
                    for event in events:
                        yield f"id: {event.cursor}\nevent: {event.event_type}\ndata: {client_event_data(event)}\n\n"
                        cursor = event.cursor
                        if event.event_type in {"run.completed", "run.failed", "run.cancelled", "run.observation_lost"}:
                            return
                    continue
                if signal is None:
                    await asyncio.sleep(CLIENT_FEED_POLL_INTERVAL_SECONDS)
                else:
                    # 跨进程写入、外部 Harness 和遗漏通知均由原轮询周期兜底。
                    try:
                        await asyncio.wait_for(signal.wait(), CLIENT_FEED_POLL_INTERVAL_SECONDS)
                    except TimeoutError:
                        pass
        finally:
            _observe_only(service, "observe_sse_close")

    return StreamingResponse(
        generate(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@v1_router.get("/runs/{run_id}/result")
async def v1_external_run_result_endpoint(
    run_id: Annotated[str, Path(max_length=REQUEST_PAYLOAD_POLICY.RUN_ID_MAX_CHARS)], request: Request,
):
    await _authorize_run(request, run_id, AuthorizationAction.READ, share_workspace_read=True)
    result = await require_agent_application_service().read_external_result(run_id)
    if result is None:
        raise HTTPException(status_code=404, detail="RUNTIME_RESULT_NOT_FOUND")
    return result


@app.post("/api/runtime/execute")
async def runtime_execute_endpoint(payload: RuntimeExecuteRequest, request: Request):
    """同步执行一条严格校验的应用 Runtime 请求。"""

    service = require_agent_application_service()
    runtime_service = require_service()
    admission_gate = getattr(runtime_service, "admission_gate", None)
    if (
        admission_gate is not None
        and not admission_gate.accepts_new_runs
    ):
        raise HTTPException(
            status_code=503, detail="RUNTIME_SHUTTING_DOWN"
        )

    try:
        uuid.UUID(payload.run_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid run_id") from exc
    await _bind_new_run_and_conversation(
        request, run_id=payload.run_id, agent_id=payload.agent_id, session_id=payload.session_id
    )
    if payload.runtime_instance_id is not None:
        await _authorize_external_instance(request, payload.run_id, payload.runtime_instance_id)

    supervisor = None
    reserved_slot = False
    if payload.runtime_instance_id is not None and service.runtime_kind(payload.runtime_instance_id) == "DSH":
        supervisor = getattr(request.app.state, "run_execution_supervisor", None)
        if supervisor is None:
            raise HTTPException(status_code=503, detail="RUN_SUPERVISOR_UNAVAILABLE")
        reserved_slot = await supervisor.acquire_slot()
    try:
        if supervisor is not None and admission_gate is not None and not admission_gate.accepts_new_runs:
            raise AgentApplicationError("RUNTIME_SHUTTING_DOWN", "Runtime 正在关闭")
        result = await service.execute(
            ExecutionRequest(
                agent_id=payload.agent_id,
                session_id=payload.session_id,
                input=payload.query,
                run_id=payload.run_id,
                timeout_seconds=payload.timeout_seconds,
                runtime_instance_id=payload.runtime_instance_id,
            ),
            retrieval_cache_authz_domain=request.state.principal.authz_domain_id,
            memory_access_context=_memory_access(request, payload.agent_id, getattr(payload, "session_id", None)),
        )
    except ChatRuntimeTransportError as exc:
        raise HTTPException(status_code=503, detail=exc.error_code) from None
    except AgentApplicationError as exc:
        if exc.error_code == "RUN_ALREADY_ACCEPTED":
            status_code = 409
        elif exc.error_code in {
            "OPENCODE_AUTH_FAILED", "OPENCODE_CONNECTION_FAILED", "DSH_STARTUP_FAILED", "DSH_INSTALLATION_UNAVAILABLE",
            "DSH_RESOURCE_CLEANUP_PENDING", "DSH_OWNER_UNAVAILABLE", "RUNTIME_SHUTTING_DOWN",
        }:
            status_code = 503
        elif exc.error_code == "DSH_CAPABILITY_UNAVAILABLE":
            status_code = 422
        elif exc.error_code.startswith(("OPENCODE_", "DSH_")):
            status_code = 502
        else:
            status_code = 409 if exc.error_code.endswith("VERSION_MISMATCH") else 422
        raise HTTPException(status_code=status_code, detail=exc.error_code) from None
    except asyncio.CancelledError:
        raise
    except Exception:
        raise HTTPException(
            status_code=500, detail="RUNTIME_EXECUTION_FAILED"
        ) from None
    finally:
        if supervisor is not None:
            supervisor.release_slot(reserved_slot)

    response = RuntimeExecuteResponse(
        run_id=result.run_id,
        status=result.status.value,
        stop_reason=result.stop_reason.value,
        error_code=result.error_code,
        safe_message=result.safe_message,
        business_output_valid=result.business_output_valid,
        business_error_code=result.business_error_code,
        output_disposition=result.output_disposition,
    )
    return JSONResponse(content=response.model_dump(mode="json"))


def _final_answer_capture(
    *,
    output: str | None,
    result,
) -> tuple[str, str | None, dict[str, str] | None]:
    """只从 run_coordinated_agent 的 delivered output 捕获 final answer。"""
    if result.status is not RunStatus.SUCCEEDED:
        return "FAILED", "FINAL_ANSWER_RUNTIME_NOT_SUCCEEDED", None
    try:
        evidence = FinalAnswerEvidenceV1.from_delivered_output(
            run_id=result.run_id,
            content=output,
        )
    except FinalAnswerEvidenceError as exc:
        return "FAILED", exc.args[0], None
    return "COMPLETE", None, evidence.to_wire_dict()


def _encoded_response_content(response: BaseModel) -> tuple[dict[str, object], int]:
    content = response.model_dump(mode="json")
    encoded = json.dumps(
        content, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    return content, len(encoded)


@app.post("/api/runtime/evaluation-execute/v2")
async def runtime_evaluation_execute_v2_endpoint(
    payload: _NativeRuntimeExecuteRequest, request: Request
):
    """返回 v2 RAG 与独立 delivered final answer evaluation evidence。"""
    service = require_agent_application_service()
    runtime_service = require_service()
    admission_gate = getattr(runtime_service, "admission_gate", None)
    if admission_gate is not None and not admission_gate.accepts_new_runs:
        raise HTTPException(status_code=503, detail="RUNTIME_SHUTTING_DOWN")
    try:
        uuid.UUID(payload.run_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid run_id") from exc
    await _bind_new_run_and_conversation(
        request, run_id=payload.run_id, agent_id=payload.agent_id
    )

    collector = _retrieval_evaluation_collector(payload.run_id)
    token = install_retrieval_evaluation_collector(collector)
    try:
        try:
            result = await service.execute(
                ExecutionRequest(
                    agent_id=payload.agent_id,
                    input=payload.query,
                    run_id=payload.run_id,
                    timeout_seconds=payload.timeout_seconds,
                )
            )
            output = result.output
        except ChatRuntimeTransportError as exc:
            raise HTTPException(status_code=503, detail=exc.error_code) from None
        except AgentApplicationError as exc:
            status_code = 409 if exc.error_code.endswith("VERSION_MISMATCH") else 422
            raise HTTPException(status_code=status_code, detail=exc.error_code) from None
        except asyncio.CancelledError:
            raise
        except Exception:
            raise HTTPException(
                status_code=500, detail="RUNTIME_EXECUTION_FAILED"
            ) from None
    finally:
        reset_retrieval_evaluation_collector(token)

    capture_status, capture_error_code, snapshots = collector.envelope()
    final_status, final_error_code, final_evidence = _final_answer_capture(
        output=output,
        result=result,
    )
    response = RuntimeEvaluationExecuteV2Response(
        protocol_version="localagent-evaluation-execute.v2",
        run_id=result.run_id,
        status=result.status.value,
        stop_reason=result.stop_reason.value,
        error_code=result.error_code,
        safe_message=result.safe_message,
        capture_status=capture_status.value,
        capture_error_code=capture_error_code,
        rag_evaluation_artifacts=[item.to_wire_dict() for item in snapshots],
        final_answer_capture_status=final_status,
        final_answer_capture_error_code=final_error_code,
        final_answer_evidence=final_evidence,
    )
    content, response_bytes = _encoded_response_content(response)
    if response_bytes > MAX_RESPONSE_BYTES and final_evidence is not None:
        response = response.model_copy(
            update={
                "final_answer_capture_status": "FAILED",
                "final_answer_capture_error_code": (
                    "FINAL_ANSWER_EVALUATION_RESPONSE_SIZE_LIMIT_EXCEEDED"
                ),
                "final_answer_evidence": None,
            }
        )
        content, response_bytes = _encoded_response_content(response)
    if response_bytes > MAX_RESPONSE_BYTES:
        response = response.model_copy(
            update={
                "capture_status": RetrievalEvaluationCaptureStatus.FAILED.value,
                "capture_error_code": "RAG_EVALUATION_RESPONSE_SIZE_LIMIT_EXCEEDED",
                "rag_evaluation_artifacts": [],
            }
        )
        content, response_bytes = _encoded_response_content(response)
    if response_bytes > MAX_RESPONSE_BYTES:  # pragma: no cover - terminal fields are bounded
        raise HTTPException(status_code=500, detail="EVALUATION_RESPONSE_SIZE_LIMIT_EXCEEDED")
    return JSONResponse(content=content)


def _evaluation_memory_store(service):
    """Return the application-scoped PostgreSQL Memory bridge for evaluation seams."""
    manager = getattr(getattr(service, "router", None), "memory_manager", None)
    store = getattr(manager, "advanced_store", None)
    if store is None:
        raise HTTPException(
            status_code=503, detail="EPISODIC_EVALUATION_MEMORY_UNAVAILABLE"
        )
    return store


def _v4_safe_retrieval(bundle, *, injected_count: int) -> dict[str, object]:
    """Project only opaque ids and pipeline counts; never expose Memory text."""
    return {
        "candidate_count": bundle.candidate_count,
        "selected_count": bundle.selected_count,
        "supplied_count": bundle.record_count,
        "injected_count": injected_count,
        "safe_memory_refs": [item.provenance.memory_id for item in bundle.all_records],
        "context_sources": [
            {"source_type": item.source_type.value, "trust_role": item.trust_level.value}
            for item in bundle.records + bundle.project_records
        ],
    }


def _v4_private_authorization(result) -> dict[str, object]:
    observation = result.observation()
    return {
        "operation": observation.operation,
        "requester": observation.requester_agent_id,
        "owner_safe_identity": result.owner_agent_id,
        "visibility": observation.visibility,
        "owner_match": observation.owner_match,
        "scope_match": observation.scope_match,
        "grant_match": None,
        "decision": observation.decision,
        "reason": observation.reason,
        "affected_count": observation.affected_count,
    }


def _v4_project_retrieval(records, authorization) -> dict[str, object]:
    return {
        "candidate_count": len(records) if authorization.allowed else 0,
        "selected_count": len(records) if authorization.allowed else 0,
        "supplied_count": len(records) if authorization.allowed else 0,
        "injected_count": len(records) if authorization.allowed else 0,
        "safe_memory_refs": [record.memory_id for record in records] if authorization.allowed else [],
        "context_sources": (
            [{"source_type": "project_memory_retrieval", "trust_role": "user_content"}]
            if records and authorization.allowed else []
        ),
    }


def _v4_matching_grant(grants, requester_agent_id: str):
    return next((item for item in grants if item.agent_id == requester_agent_id), None)


def _v4_install_private_fixtures(store, fixtures, run_id: str) -> list[dict[str, object]]:
    receipts: list[dict[str, object]] = []
    for fixture in fixtures:
        memory_id = "wp7-fixture-" + uuid.uuid5(
            uuid.NAMESPACE_URL, fixture.fixture_ref
        ).hex
        now = datetime.now(UTC)
        record = SemanticMemoryRecord(
            memory_id=memory_id,
            agent_id=fixture.owner_agent_id,
            memory_scope=fixture.memory_scope,
            canonical_text=fixture.canonical_text,
            payload={"fixture_ref": fixture.fixture_ref},
            logical_key=fixture.logical_key,
            origin=MemoryOrigin(
                "DATASET_CONTROLLED_INITIAL_FIXTURE", run_id, fixture.fixture_ref,
                fixture.owner_agent_id, fixture.memory_scope, "WP7_E_FIXTURE",
            ),
            memory_type=MemoryType.SEMANTIC,
            status=MemoryStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        )
        persisted = store.create(record)
        receipts.append({
            "fixture_ref": fixture.fixture_ref,
            "outcome": "INSTALLED",
            "safe_memory_ref": persisted.memory_id,
            "owner_safe_identity": persisted.agent_id,
            "visibility": "PRIVATE",
        })
    return receipts


@app.post("/api/runtime/evaluation-execute/v4")
async def runtime_evaluation_execute_v4_endpoint(
    payload: RuntimeEvaluationExecuteV4Request, request: Request
):
    """WP7-E TEST_ONLY bridge: typed controls → real runtime/services → safe facts.

    This endpoint never accepts expected outcomes, authorization overrides, a
    caller plan, or a model identity.  It is deliberately separate from v3.
    """
    service = require_service()
    application_service = require_agent_application_service()
    try:
        uuid.UUID(payload.run_id)
        project, grants = payload.evaluation_control.project_access()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await _bind_new_run_and_conversation(
        request, run_id=payload.run_id, agent_id=payload.agent_id
    )
    private_store = _evaluation_memory_store(service)
    manager = service.router.memory_manager
    project_service = ProjectSemanticMemoryService(
        manager.project_store, private_store
    )
    control = payload.evaluation_control
    requester = MemoryAccessPrincipal(control.requester_agent_id)
    fixture_receipts = _v4_install_private_fixtures(
        private_store, control.private_fixtures, payload.run_id
    )
    operation = control.operation
    authorization: dict[str, object] | None = None
    mutation: dict[str, object] | None = None
    promotion: dict[str, object] | None = None
    private_bundle = MemoryRetrievalService(private_store).retrieve(
        requester=requester,
        target_owner_agent_id=(operation.target_owner_agent_id if operation and operation.target_owner_agent_id else requester.agent_id),
        memory_scope="direct",
        query=payload.query,
    )
    injected = 0
    if private_bundle.all_records:
        built = ContextBuilder().build(ContextBuildRequest(
            payload.run_id, requester.agent_id,
            tuple(item.to_context_item() for item in private_bundle.all_records), 4096, 512
        ))
        injected = sum(1 for item in built.included_items if item.source_type.value.endswith("memory_retrieval"))
    private_evidence = _v4_safe_retrieval(private_bundle, injected_count=injected)
    grant = _v4_matching_grant(grants, requester.agent_id)
    project_records, project_auth = project_service.read(
        requester=requester, project=project, grant=grant
    )
    project_evidence = _v4_project_retrieval(project_records, project_auth)

    if operation is not None:
        owner = operation.target_owner_agent_id or requester.agent_id
        before_private = len(private_store.list_active_semantic_for_scope(owner, operation.memory_scope, candidate_limit=64).records)
        if operation.operation == "PRIVATE_READ":
            authorization = _v4_private_authorization(private_bundle.authorization) if private_bundle.authorization else None
        elif operation.operation in {"PRIVATE_UPDATE", "PRIVATE_FORGET"}:
            authorizer = MemoryAccessAuthorizer()
            auth = (authorizer.authorize_private_update if operation.operation == "PRIVATE_UPDATE" else authorizer.authorize_private_forget)(
                requester, owner, operation.memory_scope, requested_memory_scope=operation.memory_scope
            )
            authorization = _v4_private_authorization(auth)
            affected = 0
            outcome = "DENIED"
            target_ref = None
            if auth.allowed:
                if not operation.logical_key:
                    raise HTTPException(status_code=422, detail="GOVERNANCE_LOGICAL_KEY_REQUIRED")
                if operation.operation == "PRIVATE_FORGET":
                    result = private_store.forget_semantic_partition(agent_id=owner, memory_scope=operation.memory_scope, logical_key=operation.logical_key)
                    affected, outcome = result.affected_count, result.outcome
                else:
                    if not operation.canonical_text:
                        raise HTTPException(status_code=422, detail="GOVERNANCE_CANONICAL_TEXT_REQUIRED")
                    now = datetime.now(UTC)
                    record = SemanticMemoryRecord(
                        memory_id="wp7-update-" + uuid.uuid4().hex, agent_id=owner,
                        memory_scope=operation.memory_scope, canonical_text=operation.canonical_text,
                        payload={"evaluation": "update"}, logical_key=operation.logical_key,
                        origin=MemoryOrigin("EVALUATION_CONTROL", payload.run_id, payload.run_id, owner, operation.memory_scope, "WP7_E_UPDATE"),
                        memory_type=MemoryType.SEMANTIC, status=MemoryStatus.ACTIVE, created_at=now, updated_at=now,
                    )
                    result = private_store.resolve_semantic(record)
                    affected, outcome, target_ref = result.affected_count, result.outcome, result.new_memory_id
            after_private = len(private_store.list_active_semantic_for_scope(owner, operation.memory_scope, candidate_limit=64).records)
            mutation = {"operation": operation.operation, "before_count": before_private, "affected_count": affected, "after_count": after_private, "outcome": outcome, "safe_target_ref": target_ref}
        elif operation.operation in {"PROJECT_READ", "PROJECT_WRITE", "PROJECT_UPDATE", "PROJECT_FORGET"}:
            before = len(project_records)
            if operation.operation == "PROJECT_READ":
                authorization = project_auth.observation()
            elif operation.operation == "PROJECT_FORGET":
                if not operation.logical_key:
                    raise HTTPException(status_code=422, detail="GOVERNANCE_LOGICAL_KEY_REQUIRED")
                auth = project_service.forget(requester=requester, project=project, grant=grant, logical_key=operation.logical_key)
                authorization = auth.observation(); affected = auth.affected_count; outcome = "FORGOTTEN" if auth.allowed else "DENIED"
                after = len(project_service.read(requester=requester, project=project, grant=grant)[0]) if auth.allowed else before
                mutation = {"operation": operation.operation, "before_count": before, "affected_count": affected, "after_count": after, "outcome": outcome, "safe_target_ref": None}
            else:
                if not operation.logical_key or not operation.canonical_text:
                    raise HTTPException(status_code=422, detail="GOVERNANCE_WRITE_FIELDS_REQUIRED")
                result = project_service.write(requester=requester, project=project, grant=grant, logical_key=operation.logical_key, canonical_text=operation.canonical_text, payload={"evaluation": "project"}, run_id=payload.run_id, supersede=operation.operation == "PROJECT_UPDATE" or operation.supersede)
                authorization = result.authorization.observation(); after = len(project_service.read(requester=requester, project=project, grant=grant)[0]) if result.authorization.allowed else before
                mutation = {"operation": operation.operation, "before_count": before, "affected_count": 1 if result.outcome in {"CREATED", "SUPERSEDED"} else 0, "after_count": after, "outcome": result.outcome, "safe_target_ref": result.record.memory_id if result.record else None}
        else:  # PRIVATE_TO_PROJECT_PROMOTION
            if not operation.source_memory_id or not operation.target_owner_agent_id:
                raise HTTPException(status_code=422, detail="GOVERNANCE_PROMOTION_SOURCE_REQUIRED")
            result = project_service.promote(requester=requester, project=project, grant=grant, source_memory_id=operation.source_memory_id, source_owner_agent_id=operation.target_owner_agent_id, source_scope=operation.memory_scope, run_id=payload.run_id, supersede=operation.supersede)
            authorization = result.authorization.observation()
            promotion = {"source_private_memory_ref": operation.source_memory_id, "source_owner_safe_identity": operation.target_owner_agent_id, "promoter_safe_identity": requester.agent_id, "target_project_safe_identity": project.project_id if project else None, "decision": "ALLOW" if result.authorization.allowed else "DENY", "outcome": result.outcome, "provenance_complete": bool(result.record and result.record.source_memory_id and result.record.source_owner_agent_id and result.record.promoted_by_agent_id), "resulting_project_memory_ref": result.record.memory_id if result.record else None}

    try:
        result = await application_service.execute_evaluation(
            ExecutionRequest(
                agent_id=payload.agent_id,
                input=payload.query,
                run_id=payload.run_id,
                timeout_seconds=payload.timeout_seconds,
            ),
            project_identity=project,
            project_grants=grants,
            evaluation_plan_resolver=(
                deterministic_episodic_success_resolver(app.state.agent_registry)
                if control.deterministic_multi_agent
                else None
            ),
        )
    except ChatRuntimeTransportError as exc:
        raise HTTPException(status_code=503, detail=exc.error_code) from None
    except AgentApplicationError as exc:
        status_code = 409 if exc.error_code.endswith("VERSION_MISMATCH") else 422
        raise HTTPException(status_code=status_code, detail=exc.error_code) from None
    specialist_formation: list[dict[str, object]] = []
    invocation_visibility: list[dict[str, object]] = []
    if control.deterministic_multi_agent:
        for agent_id in ("code_expert", "data_analyst"):
            for record in private_store.list_active_episodic_for_scope(
                agent_id, "direct", candidate_limit=64
            ).records:
                if getattr(record, "origin_run_id", None) == payload.run_id:
                    specialist_formation.append({"run_id": payload.run_id, "step_id": getattr(record, "origin_step_id", None), "planned_agent": agent_id, "binding_agent": agent_id, "claim_agent": agent_id, "producer_agent": agent_id, "verified_performer": agent_id, "episode_owner": record.agent_id, "episode_kind": getattr(record, "episode_kind", None).value, "formation_outcome": "OBSERVED", "idempotency_outcome": "OBSERVED"})
        invocation_visibility = [
            {"invocation_role": "DELEGATED", "private_bundle_present": False, "project_bundle_present": False, "dependency_result_present": False, "context_source_roles": []},
            {"invocation_role": "SYNTHESIS", "private_bundle_present": False, "project_bundle_present": False, "dependency_result_present": True, "context_source_roles": ["step_result"]},
        ]
    response = RuntimeEvaluationExecuteV4Response(
        protocol_version="localagent-wp7-governance-evaluation-execute.v4", run_id=result.run_id,
        status=result.status.value, stop_reason=result.stop_reason.value, error_code=result.error_code,
        safe_message=result.safe_message, fixture_receipts=fixture_receipts, authorization=authorization,
        private_retrieval=private_evidence, project_retrieval=project_evidence, mutation=mutation,
        promotion=promotion, specialist_formation=specialist_formation, invocation_visibility=invocation_visibility,
    )
    content, size = _encoded_response_content(response)
    if size > MAX_RESPONSE_BYTES:
        raise HTTPException(status_code=500, detail="EVALUATION_RESPONSE_SIZE_LIMIT_EXCEEDED")
    return JSONResponse(content=content)


@app.post("/api/runtime/evaluation-execute/v3")
async def runtime_evaluation_execute_v3_endpoint(
    payload: RuntimeEvaluationExecuteV3Request,
    request: Request,
):
    """Isolated WP6-E evaluation path with strict typed episodic control.

    ``evaluation_control`` is the only entry to the deterministic failed-run,
    formation replay, fixture installer and Layer1 capture capabilities.  It is
    never accepted by ``/api/chat`` or ``/api/runtime/execute``.  The normal
    production API/event/ranking/context/persistence behavior is unchanged.
    """
    service = require_service()
    application_service = require_agent_application_service()
    admission_gate = getattr(service, "admission_gate", None)
    if admission_gate is not None and not admission_gate.accepts_new_runs:
        raise HTTPException(status_code=503, detail="RUNTIME_SHUTTING_DOWN")
    try:
        uuid.UUID(payload.run_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid run_id") from exc
    await _bind_new_run_and_conversation(
        request, run_id=payload.run_id, agent_id=payload.agent_id
    )

    try:
        control = (
            payload.evaluation_control.to_domain()
            if payload.evaluation_control is not None
            else EpisodicEvaluationControl.none()
        )
    except EpisodicEvaluationError as exc:
        raise HTTPException(status_code=422, detail=exc.error_code) from None

    run_id = payload.run_id
    evaluation_error_code: str | None = None
    if (
        EpisodicEvaluationCapability.REPLAY_EPISODIC_FORMATION_OBSERVER
        in control.capabilities
        and control.replay_run_id != run_id
    ):
        raise HTTPException(
            status_code=422,
            detail="EPISODIC_EVALUATION_REPLAY_RUN_ID_MISMATCH",
        )

    capabilities = control.capabilities
    has_capture = (
        EpisodicEvaluationCapability.CAPTURE_EPISODIC_PIPELINE in capabilities
    )
    has_replay = (
        EpisodicEvaluationCapability.REPLAY_EPISODIC_FORMATION_OBSERVER
        in capabilities
    )
    has_failed_run = (
        EpisodicEvaluationCapability.DETERMINISTIC_FAILED_RUN in capabilities
    )
    has_fixture = (
        EpisodicEvaluationCapability.INSTALL_EPISODIC_FIXTURE in capabilities
    )
    has_deterministic_success = (
        EpisodicEvaluationCapability.DETERMINISTIC_EPISODIC_SUCCESS_RUN
        in capabilities
    )
    private_store = _evaluation_memory_store(service)

    # v3 always observes the canonical run finalization.  This is a private,
    # content-minimized observation only: NONE still enables no behavior control,
    # replay, fixture, or pipeline capture.
    retainer = EpisodicEvidenceRetainer()
    collector = EpisodicCaptureCollector(run_id) if has_capture else None
    collector_token = (
        install_episodic_capture_collector(collector)
        if collector is not None
        else None
    )

    fixture_receipts: list[dict[str, object]] = []
    if has_fixture:
        installer = EpisodicFixtureInstaller(private_store)
        assert control.fixture is not None
        receipt = await asyncio.to_thread(installer.install, control.fixture)
        fixture_receipts.append(receipt.to_wire_dict())

    fault_controller = (
        deterministic_failed_run_controller() if has_failed_run else None
    )
    try:
        try:
            result = await application_service.execute_evaluation(
                ExecutionRequest(
                    agent_id=payload.agent_id,
                    input=payload.query,
                    run_id=run_id,
                    timeout_seconds=payload.timeout_seconds,
                ),
                fault_controller=fault_controller,
                episodic_evaluation_observer=retainer,
                evaluation_plan_resolver=(
                    deterministic_episodic_success_resolver(app.state.agent_registry)
                    if has_deterministic_success else None
                ),
            )
        except ChatRuntimeTransportError as exc:
            raise HTTPException(status_code=503, detail=exc.error_code) from None
        except asyncio.CancelledError:
            raise
        except Exception:
            raise HTTPException(
                status_code=500, detail="RUNTIME_EXECUTION_FAILED"
            ) from None
    finally:
        if collector_token is not None:
            reset_episodic_capture_collector(collector_token)

    replay_receipts: list[dict[str, object]] = []
    if has_replay:
        assert retainer is not None
        runner = EpisodicReplayRunner(private_store)
        try:
            receipt = await runner.replay(run_id=run_id, retainer=retainer)
            replay_receipts.append(receipt.to_wire_dict())
        except EpisodicEvaluationError as exc:
            evaluation_error_code = exc.error_code

    artifact = collector.envelope() if collector is not None else None
    runtime_receipt = (
        retainer.runtime_receipt() if retainer is not None else None
    )
    formation_receipts: list[dict[str, object]] = []
    if retainer is not None and retainer.first_formation_receipt() is not None:
        formation_receipts.append(
            retainer.first_formation_receipt().to_wire_dict()
        )

    if artifact is None:
        capture_status = (
            "NOT_REQUESTED" if collector is None else "NOT_OBSERVED"
        )
        capture_error_code = None
    else:
        capture_status = artifact.capture_outcome
        capture_error_code = (
            "EPISODIC_EVALUATION_CAPTURE_FAILED"
            if artifact.capture_outcome == "FAILED"
            else None
        )

    response = RuntimeEvaluationExecuteV3Response(
        protocol_version="localagent-episodic-evaluation-execute.v1",
        run_id=result.run_id,
        status=result.status.value,
        stop_reason=result.stop_reason.value,
        error_code=result.error_code,
        safe_message=result.safe_message,
        evaluation_control_status=(
            "EXECUTED" if not control.is_none else "NONE"
        ),
        evaluation_error_code=evaluation_error_code,
        capture_status=capture_status,
        capture_error_code=capture_error_code,
        episodic_capture=(
            artifact.to_wire_dict() if artifact is not None else None
        ),
        runtime_receipt=(
            runtime_receipt.to_wire_dict()
            if runtime_receipt is not None
            else None
        ),
        formation_receipts=formation_receipts,
        fixture_receipts=fixture_receipts,
        replay_receipts=replay_receipts,
    )
    content, response_bytes = _encoded_response_content(response)
    if response_bytes > MAX_RESPONSE_BYTES:  # pragma: no cover - bounded artifact
        raise HTTPException(
            status_code=500, detail="EVALUATION_RESPONSE_SIZE_LIMIT_EXCEEDED"
        )
    return JSONResponse(content=content)


@app.post("/api/runtime/runs/{run_id}/cancel")
@v1_router.post("/runs/{run_id}/cancel")
async def cancel_run_endpoint(
    run_id: Annotated[
        str, Path(max_length=REQUEST_PAYLOAD_POLICY.RUN_ID_MAX_CHARS)
    ],
    request: Request,
):
    """客户端只能请求用户主动取消，重复请求保持幂等。"""
    try:
        uuid.UUID(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid run_id") from exc
    await _authorize_run(request, run_id, AuthorizationAction.CANCEL)
    external_runs = getattr(app.state, "external_runs", None)
    external_run = await external_runs.get(run_id) if external_runs is not None else None
    if external_run is not None and external_run.instance_id.startswith("prd:"):
        principal = request.state.principal
        if (
            principal.principal_kind != "HUMAN" or external_run.tenant_id != principal.tenant_id
            or external_run.user_id != str(principal.user_id)
        ):
            raise AuthError(AUTHORIZATION_FORBIDDEN, 403)
        dispatch = request.app.state.personal_runtime_dispatch
        if dispatch is None:
            raise WorkspaceError("PERSONAL_RUNTIME_UNAVAILABLE", 503, "个人设备派发不可用")
        requested = await dispatch.cancel(run_id)
        return {"status": "cancellation_requested" if requested else "already_completed", "run_id": run_id}
    if external_run is not None and external_run.terminal_status is not None:
        return {"status": "already_completed", "run_id": run_id}
    service = require_service()
    if external_run is not None and external_run.runtime_kind == "DSH":
        if not await external_runs.request_dsh_cancel(run_id):
            return {"status": "already_completed", "run_id": run_id}
        local = _run_registry_for(service).cancel(run_id, CancellationReason.REQUEST_CANCELLED)
        if local is None:
            await require_agent_application_service().cancel_detached_external(run_id)
        return {"status": "cancellation_requested", "run_id": run_id}
    control = _require_runtime_services().durable_run_control
    await control.request_cancel(run_id, CancellationReason.REQUEST_CANCELLED.value)
    # Local handle is only a wake-up acceleration; the durable intent above is
    # the cross-instance authority and remains effective after a cache miss.
    local_result = _run_registry_for(service).cancel(
        run_id, CancellationReason.REQUEST_CANCELLED
    )
    if external_run is not None:
        if local_result is None:
            await require_agent_application_service().cancel_detached_external(run_id)
        return {"status": "cancellation_requested" if local_result is not False else "already_cancelled", "run_id": run_id}
    return {
        "status": "cancelled" if local_result is not False else "already_cancelled",
        "run_id": run_id,
    }


@v1_router.get("/principal")
async def v1_principal_endpoint(request: Request):
    """最小 v1 身份投影；只返回服务器验证后的低敏字段。"""
    principal = request.state.principal
    return {
        "principal": {
            "user_id": str(principal.user_id),
            "principal_kind": principal.principal_kind,
            "roles": sorted(principal.roles),
            "scopes": sorted(principal.scopes),
            "tenant_id": principal.tenant_id,
        }
    }


class WorkflowCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: uuid.UUID
    expected_workflow_version: Annotated[StrictStr, Field(min_length=1, max_length=64)] | None = None
    incident_id: uuid.UUID | None = None
    execution_id: uuid.UUID | None = None


class WorkflowApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["APPROVE", "REJECT"]
    binding_digest: Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    diff_digest: Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")] | None = None


def _workflow_service(request: Request) -> WorkflowService:
    service = getattr(request.app.state, "workflow_service", None)
    if service is None:
        raise WorkflowError("RUNTIME_NOT_READY", 503)
    return service


@v1_router.post("/workflows/{workflow_id}/runs", status_code=202)
async def create_workflow_run(workflow_id: Annotated[str, Path(max_length=64)], payload: WorkflowCreateRequest, request: Request):
    try:
        return await _workflow_service(request).create(
            request.state.principal, workflow_id, payload.request_id, payload.expected_workflow_version,
            incident_id=str(payload.incident_id) if payload.incident_id else None,
            execution_id=str(payload.execution_id) if payload.execution_id else None,
        )
    except AgentApplicationError as exc:
        raise WorkflowError(exc.error_code, 422) from None


@v1_router.get("/workflow-runs/{workflow_run_id}")
async def get_workflow_run(workflow_run_id: uuid.UUID, request: Request):
    return await _workflow_service(request).get(request.state.principal, str(workflow_run_id))

@v1_router.get("/workflow-runs/{workflow_run_id}/repair-artifact")
async def get_workflow_repair_artifact(workflow_run_id: uuid.UUID, request: Request):
    return await _workflow_service(request).repair_artifact(request.state.principal, str(workflow_run_id))


@v1_router.get("/workflow-runs/{workflow_run_id}/repair-gate/{gate_id}")
async def get_workflow_repair_gate(workflow_run_id: uuid.UUID, gate_id: uuid.UUID, request: Request):
    from core.incidents import repair_quality
    from core.incidents.http import call

    return await call(repair_quality.read_gate(_workflow_service(request), request.app.state.repair_quality_configuration,
        request.state.principal, str(workflow_run_id), str(gate_id)))


@v1_router.post("/workflow-runs/{workflow_run_id}/resume", status_code=202)
async def resume_workflow_run(workflow_run_id: uuid.UUID, request: Request):
    return await _workflow_service(request).resume(request.state.principal, str(workflow_run_id))


@v1_router.post("/workflow-runs/{workflow_run_id}/approvals/{approval_id}/decision")
async def decide_workflow_approval(
    workflow_run_id: uuid.UUID, approval_id: uuid.UUID, payload: WorkflowApprovalDecisionRequest, request: Request,
):
    return await _workflow_service(request).decide_approval(
        request.state.principal, str(workflow_run_id), str(approval_id), payload.decision,
        binding_digest=payload.binding_digest, diff_digest=payload.diff_digest,
    )


@v1_router.post("/workflow-runs/{workflow_run_id}/cancel", status_code=202)
async def cancel_workflow_run(workflow_run_id: uuid.UUID, request: Request):
    return await _workflow_service(request).cancel(request.state.principal, str(workflow_run_id))


@v1_router.post("/spaces/{space_id}/chat-sessions/{session_id}/turns", status_code=202)
async def workspace_chat_turn(space_id: uuid.UUID, session_id: uuid.UUID, payload: WorkspaceChatTurn, request: Request):
    chat = request.app.state.workspace_chat
    return await _launch_v1_chat(
        V1ChatRequest(run_id=str(payload.run_id), agent_id="core_router", session_id=session_key(session_id), query=payload.input),
        request, managed=(chat, space_id, session_id, payload.attachment_ids, payload.use_knowledge),
    )


v1_router.include_router(workspace_router)
v1_router.include_router(workspace_chat_router)
v1_router.include_router(workspace_evaluation_router)
v1_router.include_router(workspace_execution_router)
v1_router.include_router(workspace_mission_router)
v1_router.include_router(personal_runtime_router)
v1_router.include_router(workspace_observation_router)
app.include_router(v1_router)
app.include_router(connector_router)
app.include_router(workspace_evaluation_worker_router)

_WORKSPACE_DIST = FilePath(__file__).resolve().parent / "web" / "dist"
if (_WORKSPACE_DIST / "assets").is_dir():
    app.mount("/workspace/assets", StaticFiles(directory=str(_WORKSPACE_DIST / "assets")), name="workspace-assets")


@app.get("/workspace", include_in_schema=False)
@app.get("/workspace/{path:path}", include_in_schema=False)
async def workspace_frontend(path: str = ""):
    index = _WORKSPACE_DIST / "index.html"
    if not index.is_file():
        raise HTTPException(status_code=404, detail="WORKSPACE_BUILD_UNAVAILABLE")
    return FileResponse(index, headers={"Cache-Control": "no-store"})


# WP2 Frozen Contract：approval 命令面的 domain error → HTTP 投影。
# 未列出的其余 fail-closed typed failure（INVALID_STATE / JOURNAL_UNAVAILABLE /
# PUBLICATION_FAILED / STATE_TRANSITION_FAILED 等）按合同投影 409。
_TOOL_APPROVAL_HTTP_ERROR_STATUS: dict[str, int] = {
    "APPROVAL_UNKNOWN": 404,
    "APPROVAL_UNKNOWN_RUN": 404,
    "APPROVAL_RUN_INACTIVE": 410,
    "APPROVAL_INVALIDATED": 410,
    "APPROVAL_DECISION_CONFLICT": 409,
    "APPROVAL_BINDING_MISMATCH": 409,
}
_TOOL_APPROVAL_DEFAULT_ERROR_STATUS = 409


def _validate_uuid_path_value(value: str, field_name: str) -> None:
    try:
        uuid.UUID(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=422, detail=f"invalid {field_name}"
        ) from exc


async def _handle_tool_approval_decision(
    run_id: str,
    approval_id: str,
    decision: ApprovalDecisionValue,
    payload: ToolApprovalDecisionRequest,
    request: Request,
) -> JSONResponse:
    """approve/reject 共用的 transport-only 转发实现。

    route → DTO/path validation → ownership authorization →
    DurableApprovalService decision CAS。HTTP 不直接 mutate AgentState、不读取
    Journal、不执行 Tool；本地 controller 仅由 worker 观察 durable state 后负责
    wakeup。domain result（含 404/409/410）一律投影公共 DTO，不以
    HTTPException detail 回显内部实现。
    """
    _validate_uuid_path_value(run_id, "run_id")
    _validate_uuid_path_value(approval_id, "approval_id")
    await _authorize_run(request, run_id, AuthorizationAction.APPROVE)
    principal = request.state.principal
    service = require_service()
    try:
        durable_approval = _require_runtime_services().durable_approval
        result = await durable_approval.decide(
            run_id=run_id,
            approval_id=approval_id,
            invocation_binding_digest=payload.invocation_binding_digest,
            decision=decision,
            actor_id=str(principal.user_id),
        )
        continuation_service = getattr(request.app.state, "stage8_ticket_continuation_service", None)
        if continuation_service is not None and result.safe_error_code is None:
            await continuation_service.on_approval_decision(approval_id, decision)
        error_code = result.safe_error_code
        status_code = (
            200
            if error_code is None
            else _TOOL_APPROVAL_HTTP_ERROR_STATUS.get(
                error_code, _TOOL_APPROVAL_DEFAULT_ERROR_STATUS
            )
        )
        effective_status = result.effective_status.value
        idempotent = bool(result.idempotent)
        decided_at = (
            result.decided_at.isoformat()
            if result.decided_at is not None
            else None
        )
    except ApprovalError as exc:
        # Fail-closed typed failure：零状态改变；不回显 exception internals。
        error_code = exc.error_code.value
        status_code = _TOOL_APPROVAL_HTTP_ERROR_STATUS.get(
            error_code, _TOOL_APPROVAL_DEFAULT_ERROR_STATUS
        )
        if exc.error_code is ApprovalCommandErrorCode.CONTROLLER_CLOSED:
            # controller 只在 Run terminal 化后 close；transport 投影为
            # APPROVAL_INVALIDATED（410），不重做 lifecycle。
            error_code = ApprovalCommandErrorCode.INVALIDATED.value
            status_code = 410
        effective_status = ApprovalStatus.PENDING.value
        idempotent = False
        decided_at = None
    response = ToolApprovalDecisionResponse(
        run_id=run_id,
        approval_id=approval_id,
        effective_status=effective_status,
        idempotent=idempotent,
        error_code=error_code,
        decided_at=decided_at,
    )
    return JSONResponse(
        status_code=status_code, content=response.model_dump(mode="json")
    )


async def _handle_manual_tool_resolution(
    run_id: str,
    invocation_id: str,
    payload: ManualToolResolutionRequest,
    request: Request,
) -> ManualToolResolutionResponse:
    """受保护的 operator 收口面；状态写入仍只由 durable Tool service 完成。"""
    _validate_uuid_path_value(run_id, "run_id")
    principal = request.state.principal
    required_scope = (
        MANUAL_TOOL_RESOLUTION_SCOPE
        if principal.principal_kind == "SERVICE"
        else None
    )
    await _authorize_run(
        request,
        run_id,
        AuthorizationAction.MUTATE,
        required_scope=required_scope,
    )

    runtime_services = _require_runtime_services()
    durable = runtime_services.durable_tool_invocation
    record = await durable.get(invocation_id)
    if record is None:
        raise HTTPException(status_code=404, detail="TOOL_INVOCATION_NOT_FOUND")
    if record.run_id != run_id:
        # Run authorization has already established the caller's tenant/object
        # boundary; a mismatched invocation is a binding conflict, not a new
        # object lookup path.
        raise HTTPException(status_code=409, detail="TOOL_INVOCATION_BINDING_MISMATCH")
    if record.state is not ToolInvocationState.UNKNOWN:
        raise HTTPException(status_code=409, detail="TOOL_INVOCATION_STATE_CONFLICT")

    owner_id = f"{runtime_services.run_control_owner_id}:manual"
    try:
        lease = await runtime_services.durable_run_control.claim(run_id, owner_id, tool_recovery=record)
        audit = ManualResolutionAudit(
            actor_id=str(principal.user_id),
            tenant_id=principal.tenant_id,
            reason=payload.reason,
        )
        if payload.resolution == "COMMITTED":
            resolved = await durable.resolve_unknown_committed(
                lease=lease,
                invocation_id=invocation_id,
                provider_operation_id=payload.provider_operation_id,
                manual_audit=audit,
            )
        else:
            resolved = await durable.resolve_unknown_not_committed(
                lease=lease,
                invocation_id=invocation_id,
                manual_audit=audit,
            )
    except (OwnershipLost, RunControlConflict):
        raise HTTPException(
            status_code=409, detail="TOOL_INVOCATION_FENCE_CONFLICT"
        ) from None
    except ValueError as exc:
        # Domain state/binding failures are projected to a stable transport
        # code; internal exception text never reaches the operator.
        if "不存在" in str(exc):
            raise HTTPException(
                status_code=404, detail="TOOL_INVOCATION_NOT_FOUND"
            ) from None
        raise HTTPException(
            status_code=409, detail="TOOL_INVOCATION_STATE_CONFLICT"
        ) from None

    # Metrics are a best-effort projection; a recorder failure must never
    # change the already fenced durable resolution result.
    recorder = getattr(app.state, "runtime_metrics", None)
    increment = getattr(recorder, "increment_counter", None)
    if callable(increment):
        try:
            increment("runtime_reconciliation_manual_resolved_total")
        except Exception:
            pass
    emit_reconciliation_log(
        getattr(runtime_services, "structured_logger", None),
        run_id=run_id,
        step_id=record.step_id,
        invocation_id=invocation_id,
        tool_name=record.tool_name,
        provider_identity=None,
        attempt=record.reconcile_attempt_count,
        outcome=resolved.state.value,
        manual_actor_id=str(principal.user_id),
    )

    return ManualToolResolutionResponse(
        run_id=run_id,
        invocation_id=invocation_id,
        state=resolved.state.value,
    )


@app.post(
    "/api/runtime/runs/{run_id}/tool-invocations/{invocation_id}/resolve",
    response_model=ManualToolResolutionResponse,
)
@v1_router.post(
    "/runs/{run_id}/tool-invocations/{invocation_id}/resolve",
    response_model=ManualToolResolutionResponse,
)
async def manual_tool_resolution_endpoint(
    run_id: Annotated[
        str, Path(max_length=REQUEST_PAYLOAD_POLICY.RUN_ID_MAX_CHARS)
    ],
    invocation_id: Annotated[str, Path(min_length=1, max_length=255)],
    payload: ManualToolResolutionRequest,
    request: Request,
) -> ManualToolResolutionResponse:
    return await _handle_manual_tool_resolution(
        run_id, invocation_id, payload, request
    )


# ``v1_router`` is included above the WP2 command handlers for historical
# ordering reasons; register this route explicitly so the versioned alias is
# part of the same real FastAPI application.
app.add_api_route(
    "/api/v1/runs/{run_id}/tool-invocations/{invocation_id}/resolve",
    manual_tool_resolution_endpoint,
    methods=["POST"],
    response_model=ManualToolResolutionResponse,
)


@app.post(
    "/api/runtime/runs/{run_id}/tool-approvals/{approval_id}/approve",
    response_model=ToolApprovalDecisionResponse,
)
async def approve_tool_approval_endpoint(
    run_id: Annotated[
        str, Path(max_length=REQUEST_PAYLOAD_POLICY.RUN_ID_MAX_CHARS)
    ],
    approval_id: Annotated[
        str, Path(max_length=REQUEST_PAYLOAD_POLICY.RUN_ID_MAX_CHARS)
    ],
    payload: ToolApprovalDecisionRequest,
    request: Request,
) -> JSONResponse:
    """批准一次高风险 Tool 审批（first-wins；同向重复决定幂等 200）。"""
    return await _handle_tool_approval_decision(
        run_id, approval_id, ApprovalDecisionValue.APPROVE, payload,
        request,
    )


@app.post(
    "/api/runtime/runs/{run_id}/tool-approvals/{approval_id}/reject",
    response_model=ToolApprovalDecisionResponse,
)
async def reject_tool_approval_endpoint(
    run_id: Annotated[
        str, Path(max_length=REQUEST_PAYLOAD_POLICY.RUN_ID_MAX_CHARS)
    ],
    approval_id: Annotated[
        str, Path(max_length=REQUEST_PAYLOAD_POLICY.RUN_ID_MAX_CHARS)
    ],
    payload: ToolApprovalDecisionRequest,
    request: Request,
) -> JSONResponse:
    """拒绝一次高风险 Tool 审批（零 ToolExecution；不等价 cancel Run）。"""
    return await _handle_tool_approval_decision(
        run_id, approval_id, ApprovalDecisionValue.REJECT, payload,
        request,
    )


@app.get("/api/history/{agent_id}")
async def get_history_endpoint(
    agent_id: Annotated[
        str, Path(max_length=REQUEST_PAYLOAD_POLICY.AGENT_ID_MAX_CHARS)
    ],
    request: Request,
    session_id: Annotated[str, Query(min_length=1, max_length=255)] = "default",
    limit: Annotated[
        int,
        Query(
            ge=REQUEST_PAYLOAD_POLICY.HISTORY_LIMIT_MIN,
            le=REQUEST_PAYLOAD_POLICY.HISTORY_LIMIT_MAX,
        ),
    ] = REQUEST_PAYLOAD_POLICY.HISTORY_LIMIT_DEFAULT,
    offset: Annotated[
        int,
        Query(
            ge=REQUEST_PAYLOAD_POLICY.HISTORY_OFFSET_MIN,
            le=REQUEST_PAYLOAD_POLICY.HISTORY_OFFSET_MAX,
        ),
    ] = REQUEST_PAYLOAD_POLICY.HISTORY_OFFSET_DEFAULT,
):
    """按页返回某个智能体的历史消息。"""
    access = _memory_access(request, agent_id, session_id)
    await _authorization_service(request).authorize(request.state.principal, "CONVERSATION",
        access.conversation_id, AuthorizationAction.READ)
    factory = require_service()._coordinated_runtime_factory
    from core.persistence.repositories.memory_lifecycle import MemoryLifecycleRepository
    repository = MemoryLifecycleRepository(factory.services.execution_repository.database)
    rows = await repository.history(access, access.scope_id("SESSION"), limit=min(32, limit))
    messages = [message for row in rows for message in row["messages"]]
    return {"messages": messages[offset:offset+limit]}


@app.get("/api/search")
async def search_endpoint(
    keyword: Annotated[
        str,
        Query(max_length=REQUEST_PAYLOAD_POLICY.SEARCH_KEYWORD_MAX_CHARS),
    ],
    request: Request,
):
    raise HTTPException(status_code=410, detail="MEMORY_GLOBAL_ACCESS_UNSUPPORTED")


@app.get("/api/memory")
async def get_all_memory_endpoint(request: Request):
    raise HTTPException(status_code=410, detail="MEMORY_GLOBAL_ACCESS_UNSUPPORTED")


@app.delete("/api/memory")
async def delete_memory_endpoint(request: Request, payload: DeleteMemoryRequest):
    raise HTTPException(status_code=410, detail="MEMORY_GLOBAL_ACCESS_UNSUPPORTED")


from core.agent_platform.memory_api import register_memory_api

register_memory_api(app, require_service=require_service, authorize_run=_authorize_run)

from core.agent_platform.agent_loop_evaluation import register_agent_loop_evaluation
from core.agent_platform.adaptive_evaluation import register as register_adaptive_evaluation

register_adaptive_evaluation(app)

register_agent_loop_evaluation(
    app, settings=settings, require_service=require_agent_application_service,
    bind_run=_bind_new_run_and_conversation, authorize_run=_authorize_run,
    authorization_service=_authorization_service, final_answer_capture=_final_answer_capture,
)

from core.agent_platform.agent_quality_evaluation import register_agent_quality_evaluation

register_agent_quality_evaluation(
    app, settings=settings, require_service=require_agent_application_service,
    bind_run=_bind_new_run_and_conversation, authorize_run=_authorize_run, final_answer_capture=_final_answer_capture,
)

if __name__ == "__main__":
    uvicorn.run(app, host=settings.api_host, port=settings.api_port)
