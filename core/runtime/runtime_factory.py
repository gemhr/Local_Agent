#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Per-request coordinated runtime assembly."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
import math
import time
from collections.abc import Mapping
from types import SimpleNamespace

from core.runtime.memory_scope import MemoryAccessContext
from core.runtime.application_services import (
    ApplicationRuntimeServices,
    RuntimeLifecycleState,
)
from core.runtime.cancellation import CancellationReason
from core.runtime.budget import BudgetLedger, BudgetUsage, RunBudget
from core.runtime.context import (
    DEFAULT_SESSION_ID,
    create_rehydrated_run_context,
    create_run_context,
)
from core.runtime.project_memory import ProjectIdentity, ProjectMemoryGrant
from core.runtime.event_channel import RuntimeEventChannel
from core.runtime.event_emitter import RunEventEmitter, StepEventEmitter
from core.runtime.fault_injection import FaultInjectionController
from core.runtime.model_invocation import ModelInvocationResult
from core.runtime.agent_adapter_factory import (
    AgentAdapterFactory,
    AgentRouterSingleAgentAdapter,
)
from core.runtime.agent_registry import AgentRegistry
from core.runtime.multi_agent_planning import PlanResolver, PlanningRequest
from core.runtime.multi_agent_driver import MultiAgentDriver
from core.runtime.plan_compiler import PlanCompiler, PlanCompileConfig
from core.runtime.planning import ExecutionKind, OutputPolicy, Plan
from core.runtime.planning_model_adapter import UnifiedPlanningModelAdapter
from core.runtime.synthesis import SynthesisAgentAdapter
from core.runtime.parallel_execution import (
    ParallelExecutionPolicy,
    ParallelExecutor,
    StepExecutionMode,
)
from core.runtime.run_coordinator import RunCoordinator, RunCoordinatorResult
from core.runtime.run_registry import ActiveRunControlHandle
from core.runtime.state import RunStatus
from core.runtime.scheduler import SerialScheduler, StepClaim
from core.runtime.state import AgentState, StepState, StepStatus, StopReason
from core.runtime.state_machine import AgentStateMachine
from core.runtime.tracing import OperationScopedSpanRecorder
from core.runtime.execution_aggregate import plan_from_payload
from core.runtime.plan_fingerprint import PlanFingerprinter
from core.runtime.step_result import (
    ResultContentType,
    ResultDisposition,
    SecurityDenialCode,
    StepResult,
)
from core.runtime.step_result_store import StepResultStore
from core.runtime.output_gate import OutputGate
from core.runtime.step_completion import StepResultCommitter
from core.runtime.invocation_bindings import (
    AgentInvocationSpec,
    InvocationRole,
    StepInvocationBindings,
)
from core.runtime.agent_loop.contracts import LOOP_POLICY, LOOP_POLICY_V2, LoopPolicyV2, LoopPolicyV1, LoopSuspended


def _required_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"durable {name} must be a non-empty string")
    return value.strip()


def _as_utc(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise ValueError("durable timestamp must be datetime")
    if value.tzinfo is None or value.utcoffset() != datetime.now(UTC).utcoffset():
        raise ValueError("durable timestamp must be timezone-aware UTC")
    return value


def _usage_from_mapping(value: object) -> BudgetUsage:
    if not isinstance(value, Mapping):
        return BudgetUsage()
    allowed = BudgetUsage.__dataclass_fields__
    return BudgetUsage(
        **{
            key: int(raw)
            for key, raw in value.items()
            if key in allowed and key != "_allow_independent_total"
        }
    )


def _rehydrated_budget(root: object, context) -> BudgetLedger:
    totals = getattr(root, "budget_totals", {}) or {}
    if not isinstance(totals, Mapping):
        raise TypeError("durable budget_totals must be a mapping")
    fields = set(RunBudget.__dataclass_fields__)
    limits = {
        key: value
        for key, value in totals.items()
        if key in fields and value is not None
    }
    budget = RunBudget(**limits)
    committed = _usage_from_mapping(getattr(root, "budget_consumed", {}))
    reserved = _usage_from_mapping(getattr(root, "budget_reserved", {}))
    ledger = BudgetLedger.from_durable(
        budget,
        committed_usage=committed,
        reserved_usage=reserved,
        budget_operations=getattr(root, "budget_operations", {}),
        deadline_remaining=context.remaining_seconds,
    )
    pin = (getattr(root, "resume_input", None) or {}).get("synthesis_budget")
    if pin is not None:
        from core.runtime.budget import SynthesisBudget
        ledger.synthesis_budget = SynthesisBudget(**pin)
    return ledger


def _rehydrate_agent_state(
    root: object, rows: tuple[object, ...], run_id: str, plan: Plan
) -> AgentState:
    root_status = str(getattr(root, "status", "ACTIVE"))
    if root_status in {"SUCCEEDED", "FAILED", "CANCELLED"}:
        status = RunStatus(root_status)
        stop_value = getattr(root, "stop_reason", None)
        if status is RunStatus.SUCCEEDED:
            stop_reason = StopReason.COMPLETED
        elif status is RunStatus.CANCELLED:
            try:
                stop_reason = StopReason(str(stop_value or StopReason.USER_CANCELLED.value))
            except ValueError:
                stop_reason = StopReason.USER_CANCELLED
        else:
            try:
                stop_reason = StopReason(str(stop_value or StopReason.UNHANDLED_ERROR.value))
            except ValueError:
                stop_reason = StopReason.UNHANDLED_ERROR
    else:
        # RunCoordinator owns the CREATED -> RUNNING transition when the
        # recovered scope starts; do not pre-mark a new worker's local copy as
        # already executing.
        status = RunStatus.CREATED
        stop_reason = None
    created_at = _as_utc(getattr(root, "created_at", None)) or datetime.now(UTC)
    updated_at = _as_utc(getattr(root, "updated_at", None)) or created_at
    state = AgentState(
        run_id=run_id,
        status=status,
        created_at=created_at,
        updated_at=max(created_at, updated_at),
        stop_reason=stop_reason,
        final_output=(
            (getattr(root, "final_result_binding", {}) or {}).get("content")
            if isinstance(getattr(root, "final_result_binding", None), Mapping)
            else None
        ),
    )
    step_titles = {step.step_id: step.title for step in plan.steps}
    for row in rows:
        step_id = _required_text(getattr(row, "step_id", None), "step_id")
        if step_id not in step_titles:
            raise ValueError("durable Step is not present in Plan")
        raw = str(getattr(row, "status", "PENDING"))
        try:
            durable_status = raw.rsplit(".", 1)[-1]
            step_status = StepStatus(durable_status)
        except ValueError as exc:
            raise ValueError(f"unsupported durable step status: {raw}") from exc
        # A process-local RUNNING claim is abandoned on takeover.  The
        # scheduler sees it as a replayable pending step; terminal rows remain
        # terminal and therefore cannot be claimed.
        if step_status is StepStatus.RUNNING:
            step_status = StepStatus.PENDING
        step_created = _as_utc(getattr(row, "created_at", None)) or created_at
        step_updated = _as_utc(getattr(row, "updated_at", None)) or updated_at
        ended_at = step_updated if step_status in {
            StepStatus.SUCCEEDED,
            StepStatus.FAILED,
            StepStatus.CANCELLED,
            StepStatus.BLOCKED,
            StepStatus.SKIPPED,
        } else None
        safe_error = getattr(row, "safe_error", None)
        error_code = safe_error if step_status is StepStatus.FAILED else None
        state.steps[step_id] = StepState(
            step_id=step_id,
            name=step_titles[step_id],
            status=step_status,
            created_at=step_created,
            ended_at=ended_at,
            error_code=error_code,
            error_message=safe_error if step_status is StepStatus.FAILED else None,
        )
    state.validate()
    return state


def _rehydrate_store_entries(
    store: StepResultStore,
    rows: tuple[object, ...],
    plan: Plan,
    state: AgentState,
) -> None:
    steps_by_id = {step.step_id: step for step in plan.steps}
    for row in rows:
        raw_status = str(getattr(row, "status", "PENDING")).rsplit(".", 1)[-1]
        if raw_status != StepStatus.SUCCEEDED.value:
            continue
        step_id = _required_text(getattr(row, "step_id", None), "step_id")
        payload = getattr(row, "typed_result_payload", None)
        if not isinstance(payload, Mapping):
            raise ValueError(f"durable succeeded Step {step_id} has no typed result")
        plan_step = steps_by_id.get(step_id)
        if plan_step is None:
            raise ValueError("durable Step is not present in Plan")
        content = payload.get("content", payload.get("text", payload.get("result")))
        producer = payload.get("producer_agent_id", plan_step.preferred_agent)
        content_type = ResultContentType(str(payload.get("content_type", ResultContentType.TEXT.value)))
        disposition = ResultDisposition(str(payload.get("result_disposition", ResultDisposition.NORMAL.value)))
        denial = payload.get("security_denial_code")
        denial_code = SecurityDenialCode(str(denial)) if denial is not None else None
        entry = StepResult(
            step_id,
            str(producer),
            content_type,
            str(content) if content is not None else "",
            bool(payload.get("complete", True)),
            result_disposition=disposition,
            security_denial_code=denial_code,
            max_content_chars=store._per_result_chars,
        )
        store.rehydrate_readable(entry, state)


def _rehydrated_bindings(plan: Plan) -> StepInvocationBindings:
    """Reconstruct bindings from the immutable Plan without invoking planning."""
    return StepInvocationBindings(
        AgentInvocationSpec(
            step.step_id,
            step.preferred_agent,
            step.description,
            role=(
                InvocationRole.SYNTHESIS
                if step.execution_kind is ExecutionKind.SYNTHESIS
                else InvocationRole.ENTRY
            ),
        )
        for step in plan.steps
    )


class CoordinatedSingleAgentDriver:
    """Execute the adapter without taking state, registry, or sequence ownership."""

    def __init__(
        self,
        router,
        *,
        user_query: str,
        agent_id: str,
        persist: bool,
        event_emitter: StepEventEmitter | None = None,
        fault_controller: FaultInjectionController | None = None,
        approval_controller=None,
        output_gate=None,
    ) -> None:
        self._router = router
        self._user_query = user_query
        self._agent_id = agent_id
        self._persist = persist
        self._event_emitter = event_emitter
        self._fault_controller = fault_controller
        self._approval_controller = approval_controller
        self._output_gate = output_gate
        self.emits_user_output = True
        self.output: str | None = None
        self.invocation_result: ModelInvocationResult | None = None

    def execute(self, claim: StepClaim, run_context) -> str:
        if claim.step_id != "answer" or claim.preferred_agent != self._agent_id:
            raise RuntimeError("Coordinated single-agent claim does not match driver")
        invocation_results: list[ModelInvocationResult] = []
        self.output = self._router.complete_single_agent(
            self._agent_id,
            self._user_query,
            run_context=run_context,
            capability_requirements=claim.capability_requirements,
            persist=self._persist,
            invocation_result_out=invocation_results,
            event_emitter=self._event_emitter,
            fault_controller=self._fault_controller,
            approval_controller=self._approval_controller,
            final_output_sink=(
                self._output_gate.stream_sink(claim)
                if self._output_gate is not None
                else None
            ),
        )
        self.invocation_result = (
            invocation_results[0] if invocation_results else None
        )
        return self.output


class ResolvedSingleStepDriver:
    """WP2 compatibility driver consuming the frozen claim Binding."""

    def __init__(
        self,
        router,
        *,
        coordinator: RunCoordinator,
        persist: bool,
        event_emitter: RunEventEmitter,
        fault_controller: FaultInjectionController | None = None,
    ) -> None:
        self._router = router
        self._coordinator = coordinator
        self._persist = persist
        self._event_emitter = event_emitter
        self._fault_controller = fault_controller
        self.emits_user_output = True
        self.output: str | None = None
        self.invocation_result: ModelInvocationResult | None = None

    def execute(self, claim: StepClaim, run_context) -> str:
        bindings = self._coordinator.invocation_bindings
        plan = self._coordinator.plan
        if bindings is None or plan is None or len(plan.steps) != 1:
            raise RuntimeError("Resolved single-step driver requires one frozen Plan")
        binding = bindings.resolve_for_step(
            claim.step_id, expected_agent_id=claim.preferred_agent
        )
        # WP4-B direct entry bundle reuse：single-step plan 且 step agent 等于
        # entry agent 时复用同一 immutable bundle（每 Run 至多一次 retrieval，
        # 禁止再次查询 SQLite）。delegated specialist step 不满足 agent 匹配，
        # 天然 fail closed（SPECIALIST_MEMORY_VISIBILITY = NO）。
        memory_context_bundle = None
        coordinator_bundle = self._coordinator.memory_context_bundle
        if (
            coordinator_bundle is not None
            and coordinator_bundle.entry_agent_id == claim.preferred_agent
            and plan.steps[0].execution_kind is ExecutionKind.AGENT
        ):
            memory_context_bundle = coordinator_bundle
        invocation_results: list[ModelInvocationResult] = []
        self.output = self._router.complete_single_agent(
            claim.preferred_agent,
            binding.instruction,
            run_context=run_context,
            capability_requirements=claim.capability_requirements,
            persist=self._persist,
            invocation_result_out=invocation_results,
            event_emitter=self._event_emitter.for_step(claim.step_id),
            fault_controller=self._fault_controller,
            memory_context_bundle=memory_context_bundle,
            approval_controller=getattr(
                self._coordinator, "tool_approval_controller", None
            ),
            final_output_sink=(
                self._coordinator.output_gate.stream_sink(claim)
                if self._coordinator.output_gate is not None
                else None
            ),
        )
        self.invocation_result = invocation_results[0] if invocation_results else None
        return self.output


@dataclass(slots=True)
class CoordinatedRunScope:
    """The strong owner of every object created for one coordinated request."""

    run_context: object
    cancellation_source: object
    agent_state: AgentState
    budget_ledger: BudgetLedger
    plan: object | None
    state_machine: AgentStateMachine
    policy: ParallelExecutionPolicy
    scheduler: SerialScheduler | None
    executor: ParallelExecutor | None
    event_channel: RuntimeEventChannel
    event_emitter: RunEventEmitter
    coordinator: RunCoordinator
    driver: CoordinatedSingleAgentDriver | ResolvedSingleStepDriver
    run_registry: object
    run_handle: ActiveRunControlHandle
    durable_lease: object = field(repr=False)
    durable_run_control: object = field(repr=False)
    fault_controller: FaultInjectionController | None = field(
        default=None,
        repr=False,
    )
    gauge_provider: object | None = field(default=None, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _executed: bool = field(default=False, init=False, repr=False)
    _producer_task: asyncio.Task | None = field(default=None, init=False, repr=False)
    _control_task: asyncio.Task | None = field(default=None, init=False, repr=False)
    _control_stop: asyncio.Event = field(
        default_factory=asyncio.Event, init=False, repr=False
    )
    _control_error: BaseException | None = field(default=None, init=False, repr=False)
    _close_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock, init=False, repr=False
    )

    @property
    def run_id(self) -> str:
        return self.run_context.run_id

    @property
    def checkpoint_coordinator(self):
        return self.coordinator.checkpoint_coordinator

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def is_executed(self) -> bool:
        return self._executed

    async def execute(self) -> RunCoordinatorResult:
        if self._closed:
            raise RuntimeError("coordinated run scope is closed")
        if self._executed:
            raise RuntimeError("coordinated run scope is single-use")
        self._executed = True
        self.durable_lease = await self.durable_run_control.renew(
            self.durable_lease
        )
        intent = await self.durable_run_control.cancel_intent(self.run_id)
        if intent is not None:
            self.cancellation_source.cancel(intent.reason, intent.created_at)
        self._control_task = asyncio.create_task(self._maintain_durable_control())
        try:
            result = await self.coordinator.execute(
                driver=self.driver,
                execution_mode=StepExecutionMode.SYNC_BLOCKING,
            )
            if self._control_error is not None:
                raise self._control_error
            return result
        except LoopSuspended:
            await self.durable_run_control.release(self.durable_lease)
            raise
        finally:
            await self._stop_durable_control()
            self.plan = self.coordinator.plan
            self.scheduler = self.coordinator.scheduler
            self.executor = self.coordinator.executor

    async def _maintain_durable_control(self) -> None:
        """续租并观察跨实例 CANCEL；任何 DB 不确定性都 fail closed。"""
        control = self.durable_run_control
        lease = self.durable_lease
        renew_interval = max(0.05, float(control.lease_seconds) / 3.0)
        poll_interval = min(1.0, renew_interval)
        next_renew = time.monotonic() + renew_interval
        try:
            while not self._control_stop.is_set():
                try:
                    await asyncio.wait_for(
                        self._control_stop.wait(), timeout=poll_interval
                    )
                    return
                except TimeoutError:
                    pass
                intent = await control.cancel_intent(self.run_id)
                if intent is not None:
                    self.cancellation_source.cancel(
                        intent.reason, intent.created_at
                    )
                if time.monotonic() >= next_renew:
                    lease = await control.renew(lease)
                    self.durable_lease = lease
                    next_renew = time.monotonic() + renew_interval
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            if getattr(self.agent_state.status, "value", None) not in {
                "SUCCEEDED",
                "FAILED",
                "CANCELLED",
            }:
                self._control_error = exc
                self.cancellation_source.cancel("OWNERSHIP_LOST")

    async def _stop_durable_control(self) -> None:
        self._control_stop.set()
        task = self._control_task
        if task is None:
            return
        await asyncio.gather(task, return_exceptions=True)
        self._control_task = None

    def bind_producer_task(self, task: asyncio.Task) -> None:
        if self._producer_task is not None:
            raise RuntimeError("coordinated producer task is already bound")
        self._producer_task = task

    def request_cancel(self, reason: CancellationReason) -> bool:
        """Request cooperative cancellation without closing run resources."""
        if self.agent_state.status in {
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }:
            return False
        return self.run_handle.request_cancel(reason)

    async def drain_and_close(self, timeout: float) -> bool:
        """Drain the bounded channel to discard and close normally."""
        if self._closed:
            return self.event_channel.state.value == "CLOSED"
        deadline = time.monotonic() + float(timeout)
        try:
            await asyncio.wait_for(
                self.event_channel.drain_to_discard(),
                timeout=max(0.0, deadline - time.monotonic()),
            )
            producer = self._producer_task
            if producer is not None:
                await asyncio.wait_for(
                    asyncio.shield(producer),
                    timeout=max(0.0, deadline - time.monotonic()),
                )
            await self.close()
            return True
        except TimeoutError:
            return False

    async def force_abort(self, reason: CancellationReason) -> None:
        """Abort request-owned tasks/channel; never close application services."""
        self.request_cancel(reason)
        producer = self._producer_task
        if producer is not None and not producer.done():
            producer.cancel()
        await self.event_channel.abort()
        if producer is not None:
            await asyncio.gather(producer, return_exceptions=True)
        if self.run_registry.get(self.run_id) is self.run_handle:
            self.run_registry.unregister(self.run_id)
        await self._finish_close()

    async def close(self, *, abort: bool = False) -> None:
        """Idempotently release only request-scoped transport registrations."""
        async with self._close_lock:
            if self._closed:
                return
            try:
                if abort:
                    await self.event_channel.abort()
                else:
                    await self.event_channel.close()
            finally:
                await self._finish_close()

    async def _finish_close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self.durable_run_control.release(self.durable_lease)
        except Exception:
            pass
        if self.run_registry.get(self.run_id) is self.run_handle:
            self.run_registry.unregister(self.run_id)
        if self.gauge_provider is not None:
            self.gauge_provider.unregister_channel(self.event_channel)

    async def abort(self) -> None:
        """Idempotently abort the request transport owned by this scope."""
        await self.force_abort(CancellationReason.REQUEST_CANCELLED)

    async def __aenter__(self) -> "CoordinatedRunScope":
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.close(abort=exc is not None)

    def __repr__(self) -> str:
        return (
            "CoordinatedRunScope("
            "component='coordinated_run_scope', "
            f"closed={self._closed!r}, executed={self._executed!r})"
        )


class CoordinatedRuntimeFactory:
    """Application-scoped factory; it never caches a returned run scope."""

    __slots__ = (
        "_router",
        "_services",
        "_event_channel_capacity",
        "_planning_timeout_seconds",
        "_adapter_factory",
        "_max_concurrency",
        "_step_result_per_result_chars",
        "_step_result_run_total_chars",
        "_step_result_max_entries",
        "_execution_repository",
        "_agent_registry",
        "_request_counting_exception",
        "_ordinary_request_counting_policy",
        "_shared_run_budget",
        "_workspace_chat_durable_loop",
    )

    def __init__(
        self,
        router,
        services: ApplicationRuntimeServices,
        *,
        agent_registry: AgentRegistry,
        event_channel_capacity: int = 32,
        planning_timeout_seconds: float = 15.0,
        max_concurrency: int = 2,
        step_result_per_result_chars: int = 20_000,
        step_result_run_total_chars: int = 60_000,
        step_result_max_entries: int = 16,
        execution_repository=None,
        request_counting_exception=None,
        ordinary_request_counting_policy=None,
        shared_run_budget: bool = False,
        workspace_chat_durable_loop: bool = False,
    ) -> None:
        self._workspace_chat_durable_loop = workspace_chat_durable_loop
        if not isinstance(services, ApplicationRuntimeServices):
            raise TypeError("services must be ApplicationRuntimeServices")
        if not isinstance(agent_registry, AgentRegistry):
            raise TypeError("agent_registry must be the compiled AgentRegistry")
        if (
            isinstance(event_channel_capacity, bool)
            or not isinstance(event_channel_capacity, int)
            or event_channel_capacity <= 0
        ):
            raise ValueError("event_channel_capacity must be a positive integer")
        if (
            isinstance(planning_timeout_seconds, bool)
            or not isinstance(planning_timeout_seconds, (int, float))
            or not math.isfinite(float(planning_timeout_seconds))
            or planning_timeout_seconds <= 0
        ):
            raise ValueError("planning_timeout_seconds must be positive")
        if (
            isinstance(max_concurrency, bool)
            or not isinstance(max_concurrency, int)
            or max_concurrency <= 0
        ):
            raise ValueError("max_concurrency must be a positive integer")
        for value, name in (
            (step_result_per_result_chars, "step_result_per_result_chars"),
            (step_result_run_total_chars, "step_result_run_total_chars"),
            (step_result_max_entries, "step_result_max_entries"),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value <= 0
            ):
                raise ValueError(f"{name} must be a positive integer")
        if step_result_run_total_chars < step_result_per_result_chars:
            raise ValueError(
                "step_result_run_total_chars must be >= step_result_per_result_chars"
            )
        self._router = router
        self._services = services
        self._event_channel_capacity = event_channel_capacity
        self._planning_timeout_seconds = float(planning_timeout_seconds)
        self._max_concurrency = max_concurrency
        self._step_result_per_result_chars = step_result_per_result_chars
        self._step_result_run_total_chars = step_result_run_total_chars
        self._step_result_max_entries = step_result_max_entries
        self._execution_repository = execution_repository
        self._agent_registry = agent_registry
        from core.runtime.request_counting_admission import ORDINARY_ESTIMATE
        if ordinary_request_counting_policy not in (None, ORDINARY_ESTIMATE):
            raise ValueError("CONTEXT_ADMISSION_POLICY_INVALID")
        self._ordinary_request_counting_policy = ordinary_request_counting_policy
        self._shared_run_budget = shared_run_budget
        self._request_counting_exception = request_counting_exception
        if request_counting_exception is not None:
            from core.runtime.request_counting_admission import TrustedException, AGENT, LIMITS
            if not isinstance(request_counting_exception, TrustedException) or request_counting_exception.authorization is None:
                raise ValueError("E2E_ADMISSION_CONFIGURATION_INVALID")
            p = request_counting_exception.policy
            definition = agent_registry.resolve(AGENT).definition
            profile = next((m for m in router.model_profiles if m.profile_id.value == p["profile_id"]), None)
            if (router.max_tokens != p["max_tokens"] or profile is None or not profile.effective_is_remote
                    or profile.request_counting_mode != "HEURISTIC" or profile.provider_kind != p["provider_kind"]
                    or profile.model_identity != p["model_identity"] or profile.max_output_tokens < p["max_tokens"]
                    or dict(definition.business_options.get("loop_policy", {})) != LIMITS):
                raise ValueError("E2E_ADMISSION_RUNTIME_CONFIGURATION_INVALID")
        from core.agent_platform.ci_status import ADAPTER_ID, CIStatusAdapter
        self._adapter_factory = AgentAdapterFactory(
            agent_registry,
            (
                ("agent_router_adapter", AgentRouterSingleAgentAdapter(router)),
                ("synthesis_agent_adapter", SynthesisAgentAdapter(router)),
                (ADAPTER_ID, CIStatusAdapter(router)),
            ),
        )

    @property
    def services(self) -> ApplicationRuntimeServices:
        return self._services

    async def create_run_scope(
        self,
        agent_id: str,
        query: str,
        *,
        session_id: str = DEFAULT_SESSION_ID,
        run_id: str | None = None,
        trace_id: str | None = None,
        timeout_seconds: float | None = None,
        budget: RunBudget | None = None,
        persist: bool = True,
        fault_controller: FaultInjectionController | None = None,
        episodic_evaluation_observer=None,
        evaluation_plan_resolver=None,
        project_identity: ProjectIdentity | None = None,
        project_grants: tuple[ProjectMemoryGrant, ...] = (),
        agent_version: str | None = None,
        workflow_id: str | None = None,
        workflow_version: str | None = None,
        execution_policy: str | None = None,
        loop_policy: LoopPolicyV1 | None = None,
        loop_correlation: dict | None = None,
        adaptive_stop_enabled: bool | None = None,
        adaptive_route: dict | None = None,
        memory_access_context: MemoryAccessContext | None = None,
        require_new_run: bool = False,
        workflow_dispatch_token: str | None = None,
        ordinary_chat: bool = False,
        evaluation_read_only: bool = False,
        chat_model_profile: str | None = None,
        chat_use_knowledge: bool = False,
    ) -> CoordinatedRunScope:
        """普通聊天使用信任入口选择的单 Agent 计划，其余沿用动态规划。"""
        return await self._create_run_scope(
            agent_id,
            query,
            session_id=session_id,
            run_id=run_id,
            trace_id=trace_id,
            timeout_seconds=timeout_seconds,
            budget=budget,
            persist=persist,
            fault_controller=fault_controller,
            episodic_evaluation_observer=episodic_evaluation_observer,
            evaluation_plan_resolver=evaluation_plan_resolver,
            project_identity=project_identity,
            project_grants=project_grants,
            agent_version=agent_version,
            workflow_id=workflow_id,
            workflow_version=workflow_version,
            static_plan=None,
            ordinary_chat=ordinary_chat,
            evaluation_read_only=evaluation_read_only,
            chat_model_profile=chat_model_profile,
            chat_use_knowledge=chat_use_knowledge,
            execution_policy=execution_policy,
            loop_policy=loop_policy,
            loop_correlation=loop_correlation,
            adaptive_stop_enabled=adaptive_stop_enabled,
            adaptive_route=adaptive_route,
            memory_access_context=memory_access_context,
            require_new_run=require_new_run,
            workflow_dispatch_token=workflow_dispatch_token,
        )

    async def create_static_run_scope(
        self,
        agent_id: str,
        query: str,
        *,
        trusted_plan: Plan | None = None,
        session_id: str = DEFAULT_SESSION_ID,
        run_id: str | None = None,
        trace_id: str | None = None,
        timeout_seconds: float | None = None,
        budget: RunBudget | None = None,
        persist: bool = True,
        memory_access_context: MemoryAccessContext | None = None,
        fault_controller: FaultInjectionController | None = None,
        episodic_evaluation_observer=None,
        project_identity: ProjectIdentity | None = None,
        project_grants: tuple[ProjectMemoryGrant, ...] = (),
    ) -> CoordinatedRunScope:
        """仅供可信内部 Plan、测试和兼容路径使用。"""
        plan = trusted_plan or self._router.build_single_agent_plan(agent_id, query)
        if (
            len(plan.steps) != 1
            or plan.steps[0].step_id != "answer"
            or plan.steps[0].preferred_agent != agent_id
            or plan.steps[0].depends_on
            or plan.steps[0].execution_kind is not ExecutionKind.AGENT
            or plan.steps[0].output_policy is not OutputPolicy.FINAL_PASSTHROUGH
        ):
            raise ValueError(
                "static factory compatibility path requires one answer passthrough step"
            )
        return await self._create_run_scope(
            agent_id,
            query,
            session_id=session_id,
            run_id=run_id,
            trace_id=trace_id,
            timeout_seconds=timeout_seconds,
            budget=budget,
            persist=persist,
            memory_access_context=memory_access_context,
            fault_controller=fault_controller,
            episodic_evaluation_observer=episodic_evaluation_observer,
            project_identity=project_identity,
            project_grants=project_grants,
            static_plan=plan,
        )

    async def create_rehydrated_run_scope(
        self,
        recovery_image: object,
        *,
        lease: object,
        run_id: str | None = None,
        query: str | None = None,
        persist: bool = True,
        fault_controller: FaultInjectionController | None = None,
        project_identity: ProjectIdentity | None = None,
        project_grants: tuple[ProjectMemoryGrant, ...] = (),
    ) -> CoordinatedRunScope:
        """Build a Run scope directly from the canonical durable aggregate."""
        root = getattr(recovery_image, "root", None)
        rows = tuple(getattr(recovery_image, "steps", ()))
        if root is None:
            raise TypeError("recovery_image.root is required")
        durable_run_id = _required_text(getattr(root, "run_id", None), "run_id")
        if run_id is not None:
            if run_id != durable_run_id:
                raise ValueError("recovery callback run_id mismatch")
        run_id = durable_run_id
        if getattr(lease, "run_id", run_id) != run_id:
            raise ValueError("recovery lease run_id mismatch")
        is_loop = getattr(root, "execution_policy", "fixed-plan.v1") in {LOOP_POLICY, LOOP_POLICY_V2}
        if (is_loop or root.resume_input.get("adaptive_route") is not None
                or "synthesis_budget" in root.resume_input) and query is not None:
            raise ValueError("Recovery cannot override frozen input")
        payload = getattr(root, "plan_payload", None)
        plan = plan_from_payload(payload)
        expected_fingerprint = getattr(root, "plan_fingerprint", None)
        if expected_fingerprint and PlanFingerprinter.fingerprint(plan) != expected_fingerprint:
            raise ValueError("durable Plan fingerprint mismatch")
        resume_input = getattr(root, "resume_input", {})
        if not isinstance(resume_input, Mapping):
            raise TypeError("durable resume_input must be a mapping")
        if is_loop:
            persist = resume_input["agent_loop"]["persist"]
        agent_id = str(
            resume_input.get("entry_agent_id")
            or (plan.steps[0].preferred_agent if plan.steps else "core_router")
        )
        if resume_input.get("resolved_agent_id") != agent_id:
            raise ValueError("Recovery resolved Agent identity mismatch")
        registration = self._agent_registry.require_entry(agent_id)
        definition = registration.definition
        if definition is None or resume_input.get("agent_version") != definition.agent_version:
            raise ValueError("Recovery Agent identity/version mismatch")
        recorded_performers = resume_input.get("performer_versions")
        if not isinstance(recorded_performers, Mapping):
            raise ValueError("Recovery performer identity/version missing")
        current_performers = {
            step.preferred_agent for step in plan.steps
        } | {agent_id}
        if set(recorded_performers) != current_performers:
            raise ValueError("Recovery performer identity set mismatch")
        for performer_id, recorded_version in recorded_performers.items():
            current = self._agent_registry.resolve(performer_id).definition
            if current is None or recorded_version != current.agent_version:
                raise ValueError("Recovery performer identity/version mismatch")
        expected_workflow = registration.workflow
        actual_workflow_id = (
            expected_workflow.workflow_id if expected_workflow is not None else None
        )
        actual_workflow_version = (
            expected_workflow.workflow_version if expected_workflow is not None else None
        )
        if (
            resume_input.get("workflow_id") != actual_workflow_id
            or resume_input.get("workflow_version") != actual_workflow_version
        ):
            raise ValueError("Recovery Workflow identity/version mismatch")
        expected_provider_identity = {
            "toolset_identity": registration.toolset_identity,
            "resolved_model_profile_id": definition.model_profile_id,
            "resolved_retrieval_profile_id": definition.retrieval_profile_id or "NONE",
            "resolved_memory_profile_id": definition.memory_profile_id or "NONE",
        }
        recorded_profile = resume_input.get("resolved_model_profile_id")
        if (str(resume_input.get("session_id")).startswith("web-chat-")
                and definition.model_profile_id == "default"
                and recorded_profile in {profile.profile_id.value for profile in self._router.model_profiles}):
            expected_provider_identity["resolved_model_profile_id"] = recorded_profile
        if (str(resume_input.get("session_id")).startswith("web-chat-")
                and resume_input.get("resolved_retrieval_profile_id") == "web-chat-knowledge"):
            expected_provider_identity["resolved_retrieval_profile_id"] = "web-chat-knowledge"
        for key, actual in expected_provider_identity.items():
            if resume_input.get(key) != actual:
                raise ValueError(f"Recovery {key} mismatch")
        recorded_identities = resume_input.get("performer_identities")
        if not isinstance(recorded_identities, Mapping) or set(recorded_identities) != current_performers:
            raise ValueError("Recovery performer binding identity set mismatch")
        for performer_id, identity in recorded_identities.items():
            if identity != self._agent_registry.resolve(performer_id).binding_identity():
                raise ValueError("Recovery performer binding identity mismatch")
        client_event_feed = getattr(self._services, "client_event_feed", None)
        register_delivery = getattr(client_event_feed, "register_structured_output", None)
        if definition.output_schema is not None and callable(register_delivery):
            register_delivery(run_id, definition.output_schema)
        session_id = str(resume_input.get("session_id") or DEFAULT_SESSION_ID)
        trace_id = str(resume_input.get("trace_id") or run_id)
        durable_query = query if query is not None else str(
            resume_input.get("user_query") or resume_input.get("query") or ""
        )
        created_at = _as_utc(getattr(root, "created_at", None)) or datetime.now(UTC)
        absolute_deadline = _as_utc(getattr(root, "absolute_deadline", None))
        context, cancellation_source = create_rehydrated_run_context(
            entry_agent_id=agent_id,
            session_id=session_id,
            trace_id=trace_id,
            run_id=run_id,
            created_at=created_at,
            absolute_deadline=absolute_deadline,
            agent_version=resume_input.get("agent_version"),
            workflow_id=resume_input.get("workflow_id"),
            workflow_version=resume_input.get("workflow_version"),
            toolset_identity=resume_input.get("toolset_identity"),
            resolved_model_profile_id=resume_input.get("resolved_model_profile_id"),
            resolved_retrieval_profile_id=resume_input.get("resolved_retrieval_profile_id"),
            resolved_memory_profile_id=resume_input.get("resolved_memory_profile_id"),
            performer_binding_versions=recorded_performers,
            performer_binding_identities=recorded_identities,
        )
        # Preserve the durable Tool identity for approval/replay.  Recovery
        # intentionally leaves approval-bound Steps replayable as PENDING;
        # the existing controller will rebuild its local waiter from this row.
        tool_rows = tuple(getattr(recovery_image, "tool_invocations", ()))
        if is_loop:
            # LoopDriver 仅按当前 action_id 加载，禁用旧 Step 第一条工具绑定。
            tool_rows = ()
        active_step_ids = {
            getattr(row, "step_id", None)
            for row in rows
            if str(getattr(row, "status", "" )).rsplit(".", 1)[-1] == "RUNNING"
        }
        for invocation in tool_rows:
            if getattr(invocation, "step_id", None) in active_step_ids:
                context.attach_durable_tool_invocation(invocation)
                break
        else:
            approvals = () if is_loop else tuple(getattr(recovery_image, "approvals", ()))
            claims_by_approval = {
                getattr(claim, "approval_id", None): claim
                for claim in tuple(
                    getattr(recovery_image, "execution_claims", ())
                )
            }
            for approval in approvals:
                if getattr(approval, "step_id", None) not in active_step_ids:
                    continue
                claim = claims_by_approval.get(
                    getattr(approval, "approval_id", None)
                )
                context.attach_durable_tool_invocation(
                    SimpleNamespace(
                        run_id=run_id,
                        step_id=approval.step_id,
                        invocation_id=approval.invocation_id,
                        tool_name=approval.tool_name,
                        arguments_digest=approval.arguments_digest,
                        approval_id=approval.approval_id,
                        execution_claim_id=(
                            getattr(claim, "claim_id", None)
                            if claim is not None
                            else None
                        ),
                        invocation_binding_digest=(
                            approval.invocation_binding_digest
                        ),
                    )
                )
                break
        return await self._create_run_scope(
            agent_id,
            durable_query,
            session_id=session_id,
            run_id=run_id,
            trace_id=trace_id,
            timeout_seconds=None,
            budget=None,
            persist=persist,
            fault_controller=fault_controller,
            episodic_evaluation_observer=None,
            static_plan=plan,
            project_identity=project_identity,
            project_grants=project_grants,
            existing_lease=lease,
            existing_context=(context, cancellation_source),
            rehydrated_steps=rows,
            rehydrated_root=root,
            rehydrated_ledger=_rehydrated_budget(root, context),
        )

    async def _create_run_scope(
        self,
        agent_id: str,
        query: str,
        *,
        session_id: str,
        run_id: str | None,
        trace_id: str | None,
        timeout_seconds: float | None,
        budget: RunBudget | None,
        persist: bool,
        fault_controller: FaultInjectionController | None,
        episodic_evaluation_observer=None,
        static_plan: Plan | None,
        ordinary_chat: bool = False,
        evaluation_read_only: bool = False,
        chat_model_profile: str | None = None,
        chat_use_knowledge: bool = False,
        evaluation_plan_resolver=None,
        project_identity: ProjectIdentity | None = None,
        project_grants: tuple[ProjectMemoryGrant, ...] = (),
        agent_version: str | None = None,
        workflow_id: str | None = None,
        workflow_version: str | None = None,
        existing_lease=None,
        existing_context=None,
        rehydrated_steps=(),
        rehydrated_root=None,
        rehydrated_ledger=None,
        execution_policy: str | None = None,
        loop_policy: LoopPolicyV1 | None = None,
        loop_correlation: dict | None = None,
        adaptive_stop_enabled: bool | None = None,
        adaptive_route: dict | None = None,
        memory_access_context: MemoryAccessContext | None = None,
        require_new_run: bool = False,
        workflow_dispatch_token: str | None = None,
    ) -> CoordinatedRunScope:
        """Create one identity set and clean up any partially built transport."""
        if self._services.lifecycle_state is not RuntimeLifecycleState.READY:
            raise RuntimeError("application runtime services are not ready")
        definition = self._agent_registry.resolve(agent_id).definition
        if evaluation_read_only:
            if not ordinary_chat or execution_policy not in (None, LOOP_POLICY_V2) or adaptive_route or rehydrated_root:
                raise ValueError("EVALUATION_READ_ONLY_REQUIRED")
            execution_policy = execution_policy or "fixed-plan.v1"
            persist = False
        selected_policy = (getattr(rehydrated_root, "execution_policy", None)
                           or execution_policy or definition.business_options.get("execution_policy", "fixed-plan.v1"))
        if workflow_dispatch_token and workflow_dispatch_token.startswith("task:") and ":asset:" in workflow_dispatch_token:
            ordinary_chat = True
        if (rehydrated_root is None and execution_policy is None and ordinary_chat
                and self._workspace_chat_durable_loop):
            selected_policy = LOOP_POLICY_V2
        from core.agent_platform.ci_status import AGENT_ID as STATUS_AGENT, ADAPTER_ID as STATUS_ADAPTER, MODES, validate_route
        if rehydrated_root is not None:
            adaptive_route = rehydrated_root.resume_input.get("adaptive_route")
        if adaptive_route is not None:
            if self._agent_registry.resolve(agent_id).execution_adapter_id != STATUS_ADAPTER:
                raise ValueError("CI_STATUS_DEFINITION_BINDING_INVALID")
            adaptive_route = validate_route(adaptive_route, agent_id=agent_id,
                execution_policy=selected_policy if rehydrated_root is not None else None)
            # 查询两组均不写对话记忆/触发模型提炼；Run 与 Tool 持久化独立保留。
            persist = False
            selected_policy = MODES[adaptive_route["mode"]]
            if rehydrated_root is None:
                static_plan = self._router.build_single_agent_plan(agent_id, query)
        elif agent_id == STATUS_AGENT:
            raise ValueError("CI_STATUS_TRUSTED_BINDING_REQUIRED")
        if selected_policy not in {"fixed-plan.v1", LOOP_POLICY, LOOP_POLICY_V2}:
            raise ValueError("unsupported execution policy")
        if workflow_dispatch_token and workflow_dispatch_token.startswith("task:"):
            asset_step = ":asset:" in workflow_dispatch_token
            if agent_id != "core_router" or selected_policy != (LOOP_POLICY_V2 if asset_step else "fixed-plan.v1") or rehydrated_root:
                raise ValueError("TASK_RUNTIME_DENIED")
            persist = False
            static_plan = self._router.build_single_agent_plan(agent_id, query)
            from core.persistence.repositories.workflow_checkpoints import token_envelope
            bounds = token_envelope(query, asset_step)
            tool_limit = int(workflow_dispatch_token.rsplit(":", 1)[1])
            model_limit = 5 if asset_step else 1
            budget = RunBudget(max_model_calls=model_limit, max_remote_model_calls=model_limit, max_tool_calls=tool_limit,
                               max_input_tokens=bounds["input_tokens"], max_output_tokens=bounds["output_tokens"],
                               max_total_tokens=bounds["total_tokens"],
                               max_retries=0, max_concurrency=1, max_step_starts=1,
                               max_elapsed_seconds=min(90, timeout_seconds or 90))
        explicit_budget, explicit_loop_policy = budget, loop_policy
        if selected_policy in {LOOP_POLICY, LOOP_POLICY_V2}:
            if self._agent_registry.resolve(agent_id).workflow is not None:
                raise ValueError("Loop policy requires a single Agent registration")
            if any(profile.cost_profile is None for profile in self._router.model_profiles):
                raise ValueError("Loop policy requires pinned model cost metadata")
            if definition.output_schema is not None:
                refusal_kinds = definition.output_schema.get("properties", {}).get("kind", {}).get("enum", ())
                if "REFUSAL" not in refusal_kinds and adaptive_route is None:
                    raise ValueError("Loop output schema must explicitly declare a REFUSAL kind")
            loop_policy = loop_policy or (LoopPolicyV2 if selected_policy == LOOP_POLICY_V2 else LoopPolicyV1)(**dict(definition.business_options.get("loop_policy", {})))
            if selected_policy == LOOP_POLICY_V2 and not isinstance(loop_policy, LoopPolicyV2):
                raise ValueError("v2 requires LoopPolicyV2")
            if rehydrated_root is None:
                if getattr(loop_policy, "budget_strategy", None) is not None:
                    raise ValueError("共享预算必须由 Factory 选择")
                budget_values = {name: getattr(budget or RunBudget(), name) for name in RunBudget.__dataclass_fields__}
                for name in ("max_model_calls", "max_tool_calls", "max_retries", "max_elapsed_seconds"):
                    cap = getattr(loop_policy, name)
                    budget_values[name] = min(budget_values[name], cap) if budget_values[name] is not None else cap
                if selected_policy == LOOP_POLICY_V2:
                    for name in ("total_tokens", "cost_units"):
                        old = budget_values[f"max_{name}"]
                        budget_values[f"max_{name}"] = min(old, getattr(loop_policy, name)) if old is not None else getattr(loop_policy, name)
                budget = RunBudget(**budget_values)
                timeout_seconds = min(timeout_seconds or loop_policy.max_elapsed_seconds, budget.max_elapsed_seconds)
                static_plan = static_plan or self._router.build_single_agent_plan(agent_id, query)
            if (len(static_plan.steps) != 1 or static_plan.steps[0].execution_kind is not ExecutionKind.AGENT
                    or static_plan.steps[0].output_policy is not OutputPolicy.FINAL_PASSTHROUGH):
                raise ValueError("Loop policy requires one final AGENT Step")
            if not callable(getattr(getattr(self._services, "client_event_feed", None), "append_event_in_transaction", None)):
                raise ValueError("Loop policy requires durable atomic client feed")
            if (self._execution_repository or getattr(self._services, "execution_repository", None)) is None:
                raise ValueError("Loop policy requires durable execution repository")
        if fault_controller is not None and not isinstance(
            fault_controller,
            FaultInjectionController,
        ):
            raise TypeError("fault_controller must be FaultInjectionController or None")
        if episodic_evaluation_observer is not None and not (
            callable(getattr(episodic_evaluation_observer, "on_evidence", None))
            and callable(
                getattr(episodic_evaluation_observer, "on_formation", None)
            )
        ):
            raise TypeError(
                "episodic_evaluation_observer must implement on_evidence/on_formation"
            )
        channel: RuntimeEventChannel | None = None
        registered_channel = False
        gauge_provider = getattr(
            self._services.observability_dispatcher, "gauge_provider", None
        )
        try:
            self._services.admission_gate.acquire()
            admission_acquired = True
            if existing_context is not None:
                run_context, cancellation_source = existing_context
            else:
                registration = self._agent_registry.resolve(agent_id)
                definition = registration.definition
                if definition is None:
                    raise ValueError("resolved Agent definition is required for Run identity")
                if agent_version is not None and agent_version != definition.agent_version:
                    raise ValueError("resolved Agent version mismatch")
                registered_workflow = registration.workflow
                resolved_workflow_id = (
                    registered_workflow.workflow_id if registered_workflow is not None else None
                )
                resolved_workflow_version = (
                    registered_workflow.workflow_version if registered_workflow is not None else None
                )
                if workflow_id not in {None, resolved_workflow_id} or workflow_version not in {None, resolved_workflow_version}:
                    raise ValueError("resolved Workflow identity mismatch")
                run_context, cancellation_source = create_run_context(
                    entry_agent_id=agent_id,
                    session_id=session_id,
                    trace_id=trace_id,
                    run_id=run_id,
                    timeout_seconds=timeout_seconds,
                    agent_version=definition.agent_version,
                    workflow_id=resolved_workflow_id,
                    workflow_version=resolved_workflow_version,
                    toolset_identity=registration.toolset_identity,
                    resolved_model_profile_id=chat_model_profile or definition.model_profile_id,
                    resolved_retrieval_profile_id="web-chat-knowledge" if chat_use_knowledge else (definition.retrieval_profile_id or "NONE"),
                    resolved_memory_profile_id=definition.memory_profile_id or "NONE",
                )
            durable_control = self._services.durable_run_control
            run_context.execution_policy = selected_policy
            run_context.adaptive_route = adaptive_route
            run_context.adaptive_stop_enabled = adaptive_stop_enabled
            run_context.loop_policy = loop_policy
            run_context.loop_correlation = ((rehydrated_root.resume_input.get("agent_loop") or {}).get("correlation", {})
                if rehydrated_root is not None else loop_correlation or {})
            claim_options = {"require_new_run": True} if require_new_run else {}
            if workflow_dispatch_token is not None:
                from core.agent_platform.runtime_adapter import RuntimeRequest

                claim_options["workflow_request"] = RuntimeRequest(
                    agent_id=run_context.data.entry_agent_id, input=query, agent_version=definition.agent_version,
                    run_id=run_context.run_id, session_id=run_context.session_id,
                    memory_access_context=memory_access_context, workflow_dispatch_token=workflow_dispatch_token,
                )
            durable_lease = existing_lease or await durable_control.claim(
                run_context.run_id,
                self._services.run_control_owner_id,
                **claim_options,
            )
            if existing_lease is not None and getattr(existing_lease, "run_id", run_context.run_id) != run_context.run_id:
                raise ValueError("durable lease run_id mismatch")
            if existing_context is None and definition.output_schema is not None:
                client_event_feed = getattr(self._services, "client_event_feed", None)
                register_delivery = getattr(client_event_feed, "register_structured_output", None)
                if callable(register_delivery):
                    register_delivery(run_context.run_id, definition.output_schema)
            run_context.attach_ownership_validator(
                lambda: durable_control.assert_current(durable_lease)
            )
            run_context.attach_durable_lease(durable_lease)
            if workflow_dispatch_token and ":asset:" in workflow_dispatch_token:
                run_context.workflow_asset = True
            elif workflow_dispatch_token and workflow_dispatch_token.startswith("task:"):
                import json
                run_context.task_intent = workflow_dispatch_token.split(":")[1]
                if ":mission:" in workflow_dispatch_token:
                    from core.agent_platform.mission_execution import operation_guard
                    run_context.mission_guard = operation_guard(durable_control.database, run_context.run_id)
                run_context.task_evidence = json.loads(query) if tool_limit else None
            repository = self._execution_repository or getattr(
                self._services, "execution_repository", None
            )
            if repository is not None:
                run_context.attach_execution_repository(repository)
            if repository and hasattr(self._router, "workspace_mcp"):
                from core.workspace.assets import bind_run
                run_context.recovering_asset_candidate = rehydrated_root is not None and selected_policy == LOOP_POLICY_V2
                await bind_run(repository.database, run_context, self._router.workspace_mcp)
                if hasattr(run_context, "asset_guard") and selected_policy != LOOP_POLICY_V2:
                    raise ValueError("ASSET_REQUIRES_DURABLE_LOOP")
            if getattr(run_context, "workflow_asset", False) and not hasattr(run_context, "asset_guard"):
                raise ValueError("TASK_ASSET_UNBOUND")
            from core.persistence.repositories.agent_quality import AgentQualityReceiptRepository
            quality_receipt = await AgentQualityReceiptRepository(repository.database).read(run_context.run_id) if repository else None
            run_context.enable_synthesis_budget = (
                self._shared_run_budget and rehydrated_root is None and selected_policy == "fixed-plan.v1"
                and quality_receipt is None and adaptive_route is None and explicit_budget is not None
            )
            if (self._shared_run_budget and rehydrated_root is None and selected_policy == LOOP_POLICY_V2
                    and quality_receipt is None and not run_context.loop_correlation):
                explicit = explicit_budget or RunBudget()
                if explicit_loop_policy is None:
                    budget = replace(budget, max_total_tokens=explicit.max_total_tokens, max_cost_units=explicit.max_cost_units)
                loop_policy = replace(loop_policy, budget_strategy="shared-root.v1",
                    total_tokens=budget.max_total_tokens, cost_units=budget.max_cost_units)
                run_context.loop_policy = loop_policy
            frozen_effect = ((rehydrated_root.resume_input.get("agent_loop") or {}).get("memory_effect_policy")
                             if rehydrated_root is not None else
                             quality_receipt.execution_manifest.get("memory_effect_policy") if quality_receipt else None)
            if frozen_effect is not None:
                if (frozen_effect != "SERVICE_PROJECT_READ_ONLY.v1" or quality_receipt is None
                        or quality_receipt.execution_manifest.get("memory_effect_policy") != frozen_effect or not persist):
                    raise ValueError("QUALITY_MEMORY_EFFECT_PIN_INVALID")
                run_context.memory_effect_policy = frozen_effect
            from core.runtime.memory_service import MemoryService
            from core.runtime.memory_context_guard import MemoryContextGuard
            from core.runtime.memory_scope import MemoryAccessContext, MemoryContextError
            from core.runtime.memory_retrieval import MemoryContextBundle
            from core.persistence.repositories.memory_lifecycle import MemoryLifecycleRepository
            run_context.memory_access_context = None
            run_context.memory_service = None
            run_context.memory_guard = None
            run_context.scoped_memory_bundle = MemoryContextBundle.empty(agent_id, "STATELESS")
            if repository is not None:
                memory_repository = MemoryLifecycleRepository(repository.database)
                run_context.memory_service = MemoryService(memory_repository)
                if rehydrated_root is not None:
                    binding = await memory_repository.binding(run_context.run_id)
                    if binding is not None and binding.mode == "SCOPED":
                        memory_access_context = MemoryAccessContext.from_dict(binding.access)
                    # 恢复只使用原 Seed；没有可信 binding 的旧 Run 不补造 STATELESS。
                else:
                    if persist and memory_access_context is None:
                        raise MemoryContextError("MEMORY_PRINCIPAL_REQUIRED")
                    scopes, manifest = [], []
                    if memory_access_context is not None and persist:
                        if memory_access_context.agent_id != agent_id or memory_access_context.session_id != session_id:
                            raise MemoryContextError("MEMORY_IDENTITY_CONFLICT")
                        bundle, scopes, manifest = await run_context.memory_service.load_context(memory_access_context, query)
                        run_context.scoped_memory_bundle = bundle
                    else:
                        memory_access_context = None
                    await memory_repository.bind_run(durable_lease, memory_access_context, scopes, manifest)
                run_context.memory_access_context = memory_access_context
                if run_context.memory_effect_policy is not None and (
                        memory_access_context is None or memory_access_context.principal_kind != "SERVICE"
                        or memory_access_context.user_id != quality_receipt.principal_id
                        or memory_access_context.tenant_id != quality_receipt.tenant_id):
                    raise MemoryContextError("MEMORY_IDENTITY_CONFLICT")
                run_context.memory_guard = MemoryContextGuard(memory_repository, durable_lease)
            elif persist or memory_access_context is not None:
                raise MemoryContextError("MEMORY_CONTEXT_UNVERIFIABLE")
            from core.runtime.request_counting_admission import bind_context, ordinary_policy_for_run
            run_context.ordinary_request_counting_policy = ordinary_policy_for_run(
                self._ordinary_request_counting_policy, run_context.execution_policy,
                root=rehydrated_root, receipt=quality_receipt, correlation=run_context.loop_correlation,
            )
            run_context.request_counting_admission = bind_context(self._request_counting_exception,
                quality_receipt, run_context, memory_access_context, rehydrated_root=rehydrated_root)
            run_context.attach_project_memory_access(project_identity, project_grants)
            if evaluation_read_only and selected_policy == LOOP_POLICY_V2:
                if (not getattr(run_context, "candidate_execution", False) or run_context.asset_mcp
                        or not run_context.asset_tools <= {"load_skill", "read_skill_resource"}):
                    raise ValueError("EVALUATION_ASSET_DENIED")
            elif evaluation_read_only:
                # 复用资产工具白名单及快照一致性检查，拒绝任何动态发现的工具。
                run_context.asset_mcp = {}
                run_context.asset_tools = frozenset({"get_system_status"})
            prepare_tool_snapshot = getattr(
                self._router, "prepare_tool_resolution_snapshot", None
            )
            if callable(prepare_tool_snapshot):
                # Snapshot 持久化/兼容校验完成后，才允许 PlanResolver 或模型运行。
                await prepare_tool_snapshot(run_context, agent_id, query)
            if quality_receipt is not None and quality_receipt.execution_manifest.get("protocol_version") == "adaptive-execution-evaluate.v1":
                from core.runtime.adaptive_execution_evidence import pin_environment
                run_context.adaptive_evaluation_environment = (rehydrated_root.resume_input["adaptive_evaluation_environment"]
                    if rehydrated_root is not None else pin_environment(self._router, run_context, quality_receipt))
            ledger = rehydrated_ledger or BudgetLedger(
                budget or RunBudget(), deadline_remaining=run_context.remaining_seconds
            )
            run_context.attach_budget_ledger(ledger)
            tracker = self._services.new_activity_tracker(run_context.run_id)
            run_context.attach_activity_tracker(tracker)
            span_recorder = self._services.span_recorder
            if fault_controller is not None:
                span_recorder = OperationScopedSpanRecorder(
                    span_recorder,
                    fault_controller=fault_controller,
                    cancellation_token=run_context.cancellation_token,
                )
            agent_state = (
                _rehydrate_agent_state(
                    rehydrated_root, rehydrated_steps, run_context.run_id, static_plan
                )
                if rehydrated_root is not None
                else AgentState.for_run_context(run_context.run_id)
            )
            machine = AgentStateMachine()
            policy = ParallelExecutionPolicy(max_concurrency=self._max_concurrency)
            client_event_feed = getattr(
                self._services, "client_event_feed", None
            )
            atomic_client_event_feed = (
                client_event_feed
                if callable(
                    getattr(
                        client_event_feed,
                        "append_event_in_transaction",
                        None,
                    )
                )
                else None
            )

            # Dynamic planning can fail before its Plan/Step execution
            # aggregate exists.  Keep that pre-initialization terminal on the
            # Run-control seam; after aggregate initialization, use the
            # repository's atomic execution-root finalization.
            coordinator_holder: dict[str, object] = {}

            async def finalize_terminal(event):
                coordinator = coordinator_holder.get("coordinator")
                durable_initialized = bool(
                    getattr(
                        coordinator,
                        "_durable_initialized",
                        rehydrated_root is not None,
                    )
                )
                if repository is not None and durable_initialized:
                    return await repository.finalize_terminal(
                        durable_lease,
                        event=event,
                        journal=self._services.event_journal,
                        client_event_feed=atomic_client_event_feed,
                    )
                return await durable_control.finalize_terminal(
                    durable_lease,
                    event,
                    self._services.event_journal,
                    atomic_client_event_feed,
                )

            channel = RuntimeEventChannel(
                self._event_channel_capacity,
                run_id=run_context.run_id,
                cancellation_token=run_context.cancellation_token,
                journal=self._services.event_journal,
                terminal_append=finalize_terminal,
                observability_dispatcher=self._services.observability_dispatcher,
                fault_controller=fault_controller,
                client_event_feed=client_event_feed,
            )
            if gauge_provider is not None and callable(
                getattr(gauge_provider, "register_channel", None)
            ):
                gauge_provider.register_channel(channel)
                registered_channel = True
            emitter = RunEventEmitter(
                run_id=run_context.run_id,
                trace_id=run_context.trace_id,
                channel=channel,
            )
            def execution_factory() -> tuple[SerialScheduler, ParallelExecutor]:
                return (
                    SerialScheduler(machine),
                    ParallelExecutor(
                        machine,
                        max_concurrency=1,
                        event_emitter=emitter,
                        span_recorder=span_recorder,
                        blocking_executor=self._services.coordinated_step_executor,
                        fault_controller=fault_controller,
                        durable_repository=repository,
                        durable_lease=durable_lease,
                        durable_journal=self._services.event_journal,
                    ),
                )
            run_handle = ActiveRunControlHandle(
                run_id=run_context.run_id,
                runtime_mode="COORDINATED",
                cancellation_source=cancellation_source,
                owner="coordinated_runtime_factory",
                active_step_count=lambda: len(agent_state.active_step_ids),
            )
            snapshot_store = (
                self._services.snapshot_store
                if self._services.snapshot_enabled
                else None
            )
            if static_plan is not None:
                scheduler, executor = execution_factory()
                coordinator = RunCoordinator.for_static_plan(
                    run_context=run_context,
                    plan=static_plan,
                    agent_state=agent_state,
                    budget_ledger=ledger,
                    run_handle=run_handle,
                    scheduler=scheduler,
                    executor=executor,
                    run_registry=self._services.run_registry,
                    policy=policy,
                    state_machine=machine,
                    event_emitter=emitter,
                    span_recorder=span_recorder,
                    snapshot_store=snapshot_store,
                    metrics_recorder=self._services.runtime_metrics_recorder,
                    durable_approval_service=self._services.durable_approval,
                    durable_lease=durable_lease,
                    durable_repository=repository,
                    durable_journal=self._services.event_journal,
                    durable_initialized=rehydrated_root is not None,
                )
                if rehydrated_root is None:
                    performer_ids = {agent_id, *(step.preferred_agent for step in static_plan.steps)}
                    performer_identities = {
                        performer_id: self._agent_registry.resolve(performer_id).binding_identity()
                        for performer_id in performer_ids
                    }
                    run_context.bind_performer_identities(performer_identities)
                if selected_policy in {LOOP_POLICY, LOOP_POLICY_V2} or adaptive_route is not None:
                    coordinator._planning_request = PlanningRequest(agent_id, query)
                    coordinator._persist = persist
                    coordinator._invocation_bindings = (StepInvocationBindings((AgentInvocationSpec(
                        static_plan.steps[0].step_id, agent_id, query, role=InvocationRole.ENTRY),))
                        if rehydrated_root is None else _rehydrated_bindings(static_plan))
                    coordinator.attach_multi_agent_runtime(MultiAgentDriver(
                        router=self._router, coordinator=coordinator, adapter_factory=self._adapter_factory,
                        registry=self._agent_registry, fault_controller=fault_controller))
                    if rehydrated_root is None:
                        coordinator._initialize_typed_runtime()
                rehydrated_store = None
                rehydrated_gate = None
                rehydrated_driver = None
                if rehydrated_root is not None:
                    if ledger.synthesis_budget is not None:
                        coordinator._planning_request = PlanningRequest(agent_id, query)
                    rehydrated_store = StepResultStore(
                        static_plan,
                        run_id=run_context.run_id,
                        per_result_chars=self._step_result_per_result_chars,
                        run_total_chars=self._step_result_run_total_chars,
                        max_entries=self._step_result_max_entries,
                        fault_controller=fault_controller,
                    )
                    _rehydrate_store_entries(
                        rehydrated_store, rehydrated_steps, static_plan, agent_state
                    )
                    rehydrated_gate = OutputGate(
                        plan=static_plan,
                        store=rehydrated_store,
                        event_emitter=emitter,
                        state_getter=lambda: agent_state,
                        run_active=lambda: agent_state.status
                        in {RunStatus.CREATED, RunStatus.RUNNING},
                        span_recorder=span_recorder,
                        metrics_recorder=self._services.runtime_metrics_recorder,
                        fault_controller=fault_controller,
                        loop_context=run_context if selected_policy in {LOOP_POLICY, LOOP_POLICY_V2} else None,
                        memory_context=run_context,
                    )
                    rehydrated_committer = StepResultCommitter(
                        store=rehydrated_store,
                        state_machine=machine,
                        event_emitter=emitter,
                        plan=static_plan,
                        output_gate=rehydrated_gate,
                        durable_repository=repository,
                        durable_lease=durable_lease,
                        durable_journal=self._services.event_journal,
                    )
                    if selected_policy in {LOOP_POLICY, LOOP_POLICY_V2}:
                        from core.runtime.final_memory_writer import RunFinalMemoryWriter
                        rehydrated_committer._final_memory_writer = RunFinalMemoryWriter(
                            self._router, entry_agent_id=agent_id, user_request=query,
                            persist=bool((rehydrated_root.resume_input.get("agent_loop") or {}).get("persist", persist)) and run_context.memory_effect_policy is None,
                            run_id=run_context.run_id, span_recorder=span_recorder,
                            metrics_recorder=self._services.runtime_metrics_recorder, idempotent_replay=True,
                            run_context=run_context)
                        memory_store = getattr(getattr(self._router, "memory_manager", None), "advanced_store", None)
                        if memory_store is not None and run_context.memory_access_context is not None and run_context.memory_effect_policy is None:
                            from core.runtime.semantic_memory_formation import SemanticMemoryFormation, UnifiedFormationExtractionAdapter
                            rehydrated_committer._semantic_memory_formation = SemanticMemoryFormation(
                                entry_agent_id=agent_id, user_request=query, memory_store=memory_store,
                                extraction_model=UnifiedFormationExtractionAdapter(self._router,run_context=run_context,event_emitter=emitter),
                                run_id=run_context.run_id,run_context=run_context,event_emitter=emitter,
                                span_recorder=span_recorder,metrics_recorder=self._services.runtime_metrics_recorder)
                    rehydrated_bindings = _rehydrated_bindings(static_plan)
                    rehydrated_driver = MultiAgentDriver(
                        router=self._router,
                        coordinator=coordinator,
                        adapter_factory=self._adapter_factory,
                        registry=self._agent_registry,
                        fault_controller=fault_controller,
                    )
                    coordinator.attach_rehydrated_typed_runtime(
                        step_result_store=rehydrated_store,
                        output_gate=rehydrated_gate,
                        completion_owner=rehydrated_committer,
                        multi_agent_driver=rehydrated_driver,
                        invocation_bindings=rehydrated_bindings,
                    )
                approval_controller = coordinator._ensure_tool_approval_controller()
                driver = rehydrated_driver or CoordinatedSingleAgentDriver(
                    self._router,
                    user_query=query,
                    agent_id=agent_id,
                    persist=persist,
                    event_emitter=emitter.for_step("answer"),
                    fault_controller=fault_controller,
                    approval_controller=approval_controller,
                    output_gate=rehydrated_gate or coordinator.output_gate,
                )
                plan = static_plan
            else:
                planning_model = UnifiedPlanningModelAdapter(
                    self._router,
                    blocking_executor=self._services.coordinated_step_executor,
                    event_emitter=emitter,
                    fault_controller=fault_controller,
                )
                entry_definition = self._agent_registry.resolve(agent_id).definition
                compile_config = (PlanCompileConfig(max_agents=1, max_steps=1,
                    max_instruction_chars=262144, max_total_instruction_chars=262144)
                    if entry_definition.business_options.get("stage13_single_call") is True else None)
                resolver = evaluation_plan_resolver or PlanResolver(
                    self._agent_registry,
                    PlanCompiler(self._agent_registry, compile_config),
                    planning_model,
                    direct_only=ordinary_chat,
                )
                coordinator = RunCoordinator.for_dynamic_resolver(
                    run_context=run_context,
                    plan_resolver=resolver,
                    planning_request=PlanningRequest(agent_id, query),
                    execution_factory=execution_factory,
                    agent_state=agent_state,
                    budget_ledger=ledger,
                    run_handle=run_handle,
                    run_registry=self._services.run_registry,
                    policy=policy,
                    state_machine=machine,
                    event_emitter=emitter,
                    span_recorder=span_recorder,
                    snapshot_store=snapshot_store,
                    planning_timeout_seconds=self._planning_timeout_seconds,
                    metrics_recorder=self._services.runtime_metrics_recorder,
                    persist=persist,
                    step_result_per_result_chars=self._step_result_per_result_chars,
                    step_result_run_total_chars=self._step_result_run_total_chars,
                    step_result_max_entries=self._step_result_max_entries,
                    fault_controller=fault_controller,
                    episodic_evaluation_observer=episodic_evaluation_observer,
                    durable_approval_service=self._services.durable_approval,
                    durable_lease=durable_lease,
                    durable_repository=repository,
                    durable_journal=self._services.event_journal,
                    durable_initialized=rehydrated_root is not None,
                )
                multi_agent_driver = MultiAgentDriver(
                    router=self._router,
                    coordinator=coordinator,
                    adapter_factory=self._adapter_factory,
                    registry=self._agent_registry,
                    fault_controller=fault_controller,
                )
                coordinator.attach_multi_agent_runtime(multi_agent_driver)
                driver = ResolvedSingleStepDriver(
                    self._router,
                    coordinator=coordinator,
                    persist=persist,
                    event_emitter=emitter,
                    fault_controller=fault_controller,
                )
                plan = None
                scheduler = None
                executor = None
            coordinator_holder["coordinator"] = coordinator
            scope = CoordinatedRunScope(
                run_context=run_context,
                cancellation_source=cancellation_source,
                agent_state=agent_state,
                budget_ledger=ledger,
                plan=plan,
                state_machine=machine,
                policy=policy,
                scheduler=scheduler,
                executor=executor,
                event_channel=channel,
                event_emitter=emitter,
                coordinator=coordinator,
                driver=driver,
                run_registry=self._services.run_registry,
                run_handle=run_handle,
                durable_lease=durable_lease,
                durable_run_control=durable_control,
                fault_controller=fault_controller,
                gauge_provider=gauge_provider if registered_channel else None,
            )
            run_handle.bind_force_abort(scope.force_abort)
            self._services.run_registry.register(run_handle)
            return scope
        except BaseException:
            if locals().get("durable_lease") is not None:
                try:
                    await durable_control.release(durable_lease)
                except Exception:
                    pass
            if registered_channel and channel is not None:
                try:
                    gauge_provider.unregister_channel(channel)
                except Exception:
                    pass
            if channel is not None:
                try:
                    await channel.abort()
                except Exception:
                    pass
            raise
        finally:
            if locals().get("admission_acquired", False):
                self._services.admission_gate.release()

    async def create(self, *args, **kwargs) -> CoordinatedRunScope:
        return await self.create_run_scope(*args, **kwargs)

    async def create_scope(self, *args, **kwargs) -> CoordinatedRunScope:
        return await self.create_run_scope(*args, **kwargs)

    def __repr__(self) -> str:
        return (
            "CoordinatedRuntimeFactory("
            "component='coordinated_runtime_factory', "
            f"event_channel_capacity={self._event_channel_capacity})"
        )


__all__ = [
    "CoordinatedRunScope",
    "CoordinatedRuntimeFactory",
    "CoordinatedSingleAgentDriver",
    "ResolvedSingleStepDriver",
]
