#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Tool Attempt 与 Retry 编排；Runtime 是资源、预算、超时和事件 Owner。"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import inspect
import threading
import time
from typing import Callable
from uuid import uuid4

from core.runtime.memory_scope import MemoryContextError
from core.runtime.agent_loop.contracts import LoopSuspended
from core.runtime.budget import (
    BudgetExceededError,
    BudgetLedger,
    BudgetUsage,
    UsageSource,
)
from core.runtime.cancellation import (
    CancellationReason,
    CancellationSource,
    CancellationToken,
    RunCancelledError,
)
from core.runtime.context import RunContext, RunDeadlineExceededError
from core.runtime.event_emitter import StepEventEmitter
from core.runtime.event_journal import JournalError
from core.runtime.events import (
    RuntimeEventType,
    TOOL_EVIDENCE_SCHEMA_VERSION,
    ToolCompletedPayload,
    ToolStartedPayload,
)
from core.runtime.fault_injection import FaultInjectionController
from core.runtime.fault_injection_contract import (
    FaultAction,
    FaultMatchContext,
    FaultPoint,
    InjectedFailureResult,
    InjectedFaultCode,
    InjectedFaultError,
)
from core.runtime.model_routing import ModelFailureCategory
from core.runtime.retry import RetryDecision, RetryExecutor, RetryPolicy
from core.runtime.tool_adapters import (
    ToolAdapter,
    ToolAdapterInvocationError,
    ToolAdapterResponse,
)
from core.runtime.sandbox_execution import ToolExecutionBackendResolver
from core.runtime.tool_concurrency import (
    ToolConcurrencyController,
    ToolResourceAcquireError,
    ToolResourceLease,
)
from core.runtime.tool_contract import (
    RetryDisposition,
    SandboxExecutionMode,
    ToolErrorCategory,
    ToolExecutionError,
    ToolExecutionPhase,
    ToolExecutionResult,
    ToolExecutionSpec,
    ToolExecutionStatus,
    ToolInvocation,
    ToolOutputValidationError,
    ToolSideEffectState,
    build_tool_output,
    retry_disposition_for,
    safe_key_digest,
)
from core.runtime.tool_idempotency import (
    DurableToolInvocationService,
    ToolInvocationState,
)
from core.runtime.tracing import (
    NoopSpanRecorder,
    current_span_recorder,
    install_span_recorder,
    install_trace_context,
    reset_span_recorder,
    reset_trace_context,
    start_span_safely,
)


class AttemptSideEffectTracker:
    """线程安全地维护一次 Attempt 的正式副作用状态机。"""

    def __init__(self) -> None:
        self._state = ToolSideEffectState.NOT_STARTED
        self._lock = threading.Lock()

    @property
    def state(self) -> ToolSideEffectState:
        with self._lock:
            return self._state

    def before_side_effect(self) -> None:
        with self._lock:
            if self._state != ToolSideEffectState.NOT_STARTED:
                raise RuntimeError("before_side_effect 不能重复或在非法状态调用")
            self._state = ToolSideEffectState.STARTED

    def observe(self, state: ToolSideEffectState) -> None:
        if not isinstance(state, ToolSideEffectState):
            raise TypeError("state 必须是 ToolSideEffectState")
        with self._lock:
            if self._state == ToolSideEffectState.UNKNOWN:
                return
            if state == ToolSideEffectState.UNKNOWN:
                self._state = state
                return
            if state == ToolSideEffectState.NOT_STARTED:
                return
            if state == ToolSideEffectState.STARTED:
                if self._state == ToolSideEffectState.NOT_STARTED:
                    self._state = state
                return
            if state in {
                ToolSideEffectState.COMMITTED,
                ToolSideEffectState.COMPENSATED,
            }:
                self._state = state

    def resolve_authoritative(self, state: ToolSideEffectState) -> None:
        """Adapter 提供权威结果时允许从 STARTED 收口到明确终态。"""
        if not isinstance(state, ToolSideEffectState):
            raise TypeError("state 必须是 ToolSideEffectState")
        with self._lock:
            self._state = state

    def mark_unknown_if_started(self) -> ToolSideEffectState:
        with self._lock:
            if self._state == ToolSideEffectState.STARTED:
                self._state = ToolSideEffectState.UNKNOWN
            return self._state


class AttemptWorkerTerminationTracker:
    """记录 backend 对 worker 已终止状态的显式验证；False 优先。"""

    def __init__(self) -> None:
        self._verified: bool | None = None

    def record(self, verified: bool) -> None:
        if type(verified) is not bool:
            raise TypeError("verified 必须是 bool")
        if self._verified is not False:
            self._verified = verified

    @property
    def verified(self) -> bool | None:
        return self._verified


@dataclass(frozen=True, slots=True)
class ToolExecutionContext:
    run_context: RunContext
    step_id: str
    attempt_id: str
    retry_index: int
    budget_ledger: BudgetLedger
    event_emitter: StepEventEmitter | None
    concurrency_controller: ToolConcurrencyController
    effective_deadline_monotonic: float
    attempt_cancellation_token: CancellationToken
    side_effect_tracker: AttemptSideEffectTracker
    worker_termination_tracker: AttemptWorkerTerminationTracker
    before_side_effect_fault: Callable[[], None] | None = None

    def raise_if_cancelled(self) -> None:
        self.run_context.raise_if_inactive()
        self.attempt_cancellation_token.raise_if_cancelled()
        if self.remaining_seconds() <= 0:
            raise RunDeadlineExceededError("Tool Attempt 截止时间已到期")

    def remaining_seconds(self) -> float:
        attempt_remaining = max(
            0.0, self.effective_deadline_monotonic - time.monotonic()
        )
        run_remaining = self.run_context.remaining_seconds()
        if run_remaining is None:
            return attempt_remaining
        return max(0.0, min(attempt_remaining, run_remaining))

    def before_side_effect(self) -> None:
        """提交副作用前重新检查取消和 Deadline，再执行唯一合法状态转换。"""
        self.raise_if_cancelled()
        if self.before_side_effect_fault is not None:
            self.before_side_effect_fault()
        self.raise_if_cancelled()
        self.side_effect_tracker.before_side_effect()

    @property
    def side_effect_state(self) -> ToolSideEffectState:
        return self.side_effect_tracker.state

    def record_worker_termination(self, verified: bool) -> None:
        self.worker_termination_tracker.record(verified)

    @property
    def worker_termination_verified(self) -> bool | None:
        return self.worker_termination_tracker.verified


class ToolAttemptFailed(RuntimeError):
    def __init__(self, error: ToolExecutionError) -> None:
        self.error = error
        super().__init__(error.safe_message)


class ToolExecutionFailed(RuntimeError):
    """给 Step Driver 的安全异常；不暴露参数、原始异常或 Tool Output。"""

    def __init__(self, error: ToolExecutionError) -> None:
        self.error = error
        self.error_code = error.safe_error_code
        self.safe_message = error.safe_message
        super().__init__(error.safe_message)


class _ToolTimedOut(RuntimeError):
    def __init__(self, response: ToolAdapterResponse | None, *, lingering: bool) -> None:
        self.response = response
        self.lingering = lingering
        super().__init__("Tool Attempt timed out")


class ToolAttemptExecutor:
    """一次调用的唯一资源边界；不进行 Retry。"""

    def __init__(
        self,
        *,
        sync_timeout_grace_seconds: float = 0.05,
        sync_workers: int = 16,
        span_recorder=None,
        backend_resolver: ToolExecutionBackendResolver | None = None,
    ) -> None:
        if sync_timeout_grace_seconds < 0:
            raise ValueError("sync_timeout_grace_seconds 必须是非负数")
        self.sync_timeout_grace_seconds = sync_timeout_grace_seconds
        self._sync_executor = ThreadPoolExecutor(
            max_workers=sync_workers, thread_name_prefix="tool-attempt"
        )
        self.span_recorder = span_recorder
        self.backend_resolver = backend_resolver or ToolExecutionBackendResolver()

    async def execute(
        self,
        *,
        invocation: ToolInvocation,
        adapter: ToolAdapter,
        spec: ToolExecutionSpec,
        run_context: RunContext,
        budget_ledger: BudgetLedger,
        concurrency_controller: ToolConcurrencyController,
        step_id: str,
        retry_index: int,
        event_emitter: StepEventEmitter | None,
        fault_controller: FaultInjectionController | None = None,
        durable_invocation_service: DurableToolInvocationService | None = None,
        durable_approval_id: str | None = None,
        durable_execution_claim_id: str | None = None,
        durable_binding_digest: str | None = None,
    ) -> ToolExecutionResult:
        recorder = current_span_recorder() or self.span_recorder or NoopSpanRecorder()
        handle = start_span_safely(
            recorder,
            trace_id=run_context.trace_id,
            run_id=run_context.run_id,
            component="tool_attempt",
            operation="attempt",
            step_id=step_id,
        )
        if handle.context is not None:
            handle.set_safe_attribute("tool_name", invocation.tool_name)
            handle.set_safe_attribute("retry_index", retry_index)
            policy = spec.sandbox_policy
            handle.set_safe_attribute(
                "sandbox_backend",
                "docker_isolated"
                if policy.mode.value == "ISOLATED"
                else "trusted_in_process",
            )
            handle.set_safe_attribute("execution_mode", policy.mode.value)
            handle.set_safe_attribute("sandbox_policy_id", policy.policy_id)
            handle.set_safe_attribute("sandbox_policy_version", policy.policy_version)
            handle.set_safe_attribute("network_policy_mode", policy.network_mode.value)
        token = install_trace_context(handle.context)
        recorder_token = install_span_recorder(recorder)
        activity_tracker = run_context.activity_tracker
        if activity_tracker is not None:
            activity_tracker.increment("tool_attempts_active")
        try:
            result = await self._execute_impl(
                invocation=invocation,
                adapter=adapter,
                spec=spec,
                run_context=run_context,
                budget_ledger=budget_ledger,
                concurrency_controller=concurrency_controller,
                step_id=step_id,
                retry_index=retry_index,
                event_emitter=event_emitter,
                fault_controller=fault_controller,
                durable_invocation_service=durable_invocation_service,
                durable_approval_id=durable_approval_id,
                durable_execution_claim_id=durable_execution_claim_id,
                durable_binding_digest=durable_binding_digest,
            )
        except ToolAttemptFailed as failed:
            error = failed.error
            if handle.context is not None:
                handle.set_safe_attribute("provider_started", error.provider_started)
                handle.set_safe_attribute("side_effect_state", error.side_effect_state.value)
                handle.set_safe_attribute("retry_disposition", error.retry_disposition.value)
                handle.set_safe_attribute("execution_detached", error.execution_detached)
            if error.status is ToolExecutionStatus.TIMED_OUT:
                handle.end_timed_out(error.safe_error_code)
            elif error.status is ToolExecutionStatus.CANCELLED:
                handle.end_cancelled(error.safe_error_code)
            else:
                handle.end_error(error.safe_error_code)
            raise
        except RunCancelledError:
            handle.end_cancelled("RUN_CANCELLED")
            raise
        except (RunDeadlineExceededError, TimeoutError):
            handle.end_timed_out()
            raise
        except BaseException:
            handle.end_error()
            raise
        else:
            if handle.context is not None:
                handle.set_safe_attribute("provider_started", True)
                handle.set_safe_attribute("side_effect_state", result.side_effect_state.value)
                handle.set_safe_attribute("retry_disposition", result.retry_disposition.value)
                handle.set_safe_attribute("execution_detached", result.execution_detached)
            handle.end_ok()
            return result
        finally:
            if activity_tracker is not None:
                activity_tracker.decrement("tool_attempts_active")
            reset_trace_context(token)
            reset_span_recorder(recorder_token)

    async def _execute_impl(
        self,
        *,
        invocation: ToolInvocation,
        adapter: ToolAdapter,
        spec: ToolExecutionSpec,
        run_context: RunContext,
        budget_ledger: BudgetLedger,
        concurrency_controller: ToolConcurrencyController,
        step_id: str,
        retry_index: int,
        event_emitter: StepEventEmitter | None,
        fault_controller: FaultInjectionController | None,
        durable_invocation_service: DurableToolInvocationService | None,
        durable_approval_id: str | None,
        durable_execution_claim_id: str | None,
        durable_binding_digest: str | None,
    ) -> ToolExecutionResult:
        attempt_id = uuid4().hex
        tracker = AttemptSideEffectTracker()
        attempt_source = CancellationSource()
        effective_timeout = _effective_timeout(invocation, spec, run_context)
        effective_deadline = time.monotonic() + effective_timeout
        before_side_effect_fault = _tool_blocking_fault_callback(
            fault_controller,
            FaultPoint.TOOL_BEFORE_SIDE_EFFECT_COMMIT,
            run_context=run_context,
            invocation=invocation,
            attempt_number=retry_index + 1,
            raise_if_cancelled=lambda: _raise_if_tool_attempt_inactive(
                run_context,
                attempt_source.token,
                effective_deadline,
            ),
        )
        context = ToolExecutionContext(
            run_context=run_context,
            step_id=step_id,
            attempt_id=attempt_id,
            retry_index=retry_index,
            budget_ledger=budget_ledger,
            event_emitter=event_emitter,
            concurrency_controller=concurrency_controller,
            effective_deadline_monotonic=effective_deadline,
            attempt_cancellation_token=attempt_source.token,
            side_effect_tracker=tracker,
            worker_termination_tracker=AttemptWorkerTerminationTracker(),
            before_side_effect_fault=before_side_effect_fault,
        )
        lease: ToolResourceLease | None = None
        release_deferred = {"value": False}
        reservation = None
        started_event_emitted = False
        provider_started = False
        durable_started = False
        durable_finalized = False
        durable_unknown = False
        durable_commit_pending = False
        loop_frame_id = getattr(run_context, "loop_frame_id", None)
        budget_operation = None
        budget_kwargs = {}
        started_at = datetime.now(UTC)
        started_monotonic = time.monotonic()

        def elapsed_ms() -> int:
            return max(0, int((time.monotonic() - started_monotonic) * 1000))

        async def mark_durable_unknown(
            reason: str, provider_operation_id: str | None = None, *, remote_rejection_confirmed: bool = False,
            absence_confirmed: bool = False,
        ) -> None:
            nonlocal durable_finalized, durable_unknown
            if not durable_started or durable_finalized or durable_invocation_service is None:
                return
            require_checkpoint = getattr(adapter, "requires_remote_approval", False) is True
            record = await durable_invocation_service.unknown(
                lease=run_context.durable_lease,
                invocation_id=invocation.invocation_id,
                reason=reason,
                provider_operation_id=provider_operation_id,
                **(dict(remote_checkpoint_required=True, remote_rejection_confirmed=remote_rejection_confirmed)
                   if require_checkpoint else {}),
                **({"absence_confirmed": True} if absence_confirmed else {}),
                **budget_kwargs,
            )
            durable_finalized = True
            if record.state.value == "NOT_COMMITTED":
                tracker.resolve_authoritative(ToolSideEffectState.NOT_STARTED)
            else:
                durable_unknown = True
                tracker.resolve_authoritative(ToolSideEffectState.UNKNOWN)

        def failure_state(state: ToolSideEffectState) -> ToolSideEffectState:
            return ToolSideEffectState.UNKNOWN if durable_unknown else state

        def failure_disposition(disposition: RetryDisposition) -> RetryDisposition:
            return RetryDisposition.OUTCOME_UNKNOWN if durable_unknown else disposition

        try:
            context.raise_if_cancelled()
            lease = await concurrency_controller.acquire(
                tool_name=spec.tool_name,
                tool_max_concurrency=spec.max_concurrency,
                resource_key=invocation.resource_key,
                cancellation_token=run_context.cancellation_token,
                remaining_seconds=context.remaining_seconds,
            )
            context.raise_if_cancelled()
            usage = BudgetUsage(
                tool_calls=1,
                retries=1 if retry_index > 0 else 0,
            )
            reservation = budget_ledger.reserve(
                usage, reservation_type="tool_attempt", step_id=step_id, delegation_id=getattr(run_context, "delegation_id", None)
            )
            context.raise_if_cancelled()
            if event_emitter is not None:
                await event_emitter.emit(
                    RuntimeEventType.TOOL_STARTED,
                    ToolStartedPayload(
                        tool_name=spec.tool_name,
                        retry_index=retry_index,
                        tool_evidence_schema_version=TOOL_EVIDENCE_SCHEMA_VERSION,
                        invocation_identity_digest=safe_key_digest(
                            invocation.invocation_id
                        ),
                        attempt_identity_digest=safe_key_digest(attempt_id),
                        side_effect_kind=spec.side_effect_kind.value,
                        idempotency_kind=spec.idempotency.value,
                        idempotency_key_digest=safe_key_digest(
                            invocation.idempotency_key
                        ),
                        replay_supported=spec.supports_idempotency_replay,
                        side_effect_state=tracker.state.value,
                        compensation_state="NOT_ATTEMPTED",
                        retry_disposition="PENDING",
                        outcome_classification="PENDING",
                        execution_detached=False,
                        worker_terminated=False,
                        provider_started=False,
                    ),
                    component="tool_attempt_executor",
                )
            started_event_emitted = True
            context.raise_if_cancelled()
            await _execute_tool_fault_point(
                fault_controller,
                FaultPoint.TOOL_BEFORE_PROVIDER_CALL,
                run_context=run_context,
                invocation=invocation,
                attempt_number=retry_index + 1,
                raise_if_cancelled=context.raise_if_cancelled,
                remaining_seconds=context.remaining_seconds,
            )
            context.raise_if_cancelled()
            memory_guard = getattr(run_context, "memory_guard", None)
            if memory_guard is not None:
                await memory_guard.check_async()
            if durable_invocation_service is not None:
                if run_context.durable_lease is None:
                    raise RuntimeError("durable Tool invocation requires current Run lease")
                if loop_frame_id is not None:
                    budget_operation = dict(
                        operation_id=f"tool:{invocation.invocation_id}:{attempt_id}",
                        usage={name: getattr(usage, name) for name in BudgetUsage.__dataclass_fields__ if not name.startswith("_")},
                        kind="TOOL_ATTEMPT", frame_id=loop_frame_id,
                        resume_generation=run_context.loop_resume_generation,
                    )
                    budget_kwargs = dict(budget_repository=run_context.execution_repository, budget_operation=budget_operation)
                await durable_invocation_service.start(
                    lease=run_context.durable_lease,
                    invocation_id=invocation.invocation_id,
                    **budget_kwargs,
                )
                durable_started = True
            if memory_guard is not None:
                await memory_guard.check_async()
            provider_started = True
            try:
                response = await self._invoke_adapter(
                    adapter=adapter,
                    invocation=invocation,
                    spec=spec,
                    context=context,
                    attempt_source=attempt_source,
                    lease=lease,
                    release_deferred=release_deferred,
                )
            finally:
                budget_ledger.commit(
                    reservation,
                    usage,
                    usage_source=UsageSource.ESTIMATED,
                )
                reservation = None
            if response.side_effect_state_authoritative:
                tracker.resolve_authoritative(response.side_effect_state)
            else:
                tracker.observe(response.side_effect_state)
            from core.agent_platform.ci_status import durable_query
            if tracker.state is ToolSideEffectState.COMMITTED or (
                    spec.side_effect_kind.value == "NONE" and (loop_frame_id is not None or durable_query(run_context, spec.tool_name))):
                if durable_started and durable_invocation_service is not None:
                    # 先构造完整 typed result，再与 COMMITTED 状态一次性持久化，
                    # 使恢复路径可直接复用 output content 而不再调用 provider。
                    durable_commit_pending = True
                await _execute_tool_fault_point(
                    fault_controller,
                    FaultPoint.TOOL_AFTER_AUTHORITATIVE_SIDE_EFFECT_RESOLUTION,
                    run_context=run_context,
                    invocation=invocation,
                    attempt_number=retry_index + 1,
                    raise_if_cancelled=context.raise_if_cancelled,
                    remaining_seconds=context.remaining_seconds,
                    side_effect_phase="AUTHORITATIVE_COMMITTED",
                )
            elif durable_started:
                await mark_durable_unknown(
                    "PROVIDER_RETURN_WITHOUT_COMMIT_PROOF",
                    response.provider_operation_id,
                )
            await _execute_tool_fault_point(
                fault_controller,
                FaultPoint.TOOL_AFTER_PROVIDER_RETURN,
                run_context=run_context,
                invocation=invocation,
                attempt_number=retry_index + 1,
                raise_if_cancelled=context.raise_if_cancelled,
                remaining_seconds=context.remaining_seconds,
            )
            context.raise_if_cancelled()
            output = build_tool_output(
                response.content, response.content_type, spec.max_output_bytes
            )
            completed_at = datetime.now(UTC)
            result = ToolExecutionResult(
                invocation_id=invocation.invocation_id,
                attempt_id=attempt_id,
                tool_name=spec.tool_name,
                status=response.status,
                output=output,
                safe_summary=response.safe_summary,
                side_effect_state=tracker.state,
                idempotency_replayed=response.idempotency_replayed,
                retry_disposition=RetryDisposition.UNSAFE,
                resource_key_digest=safe_key_digest(invocation.resource_key),
                started_at=started_at,
                completed_at=completed_at,
                duration_ms=max(
                    0, int((time.monotonic() - started_monotonic) * 1000)
                ),
                retry_index=retry_index,
                provider_receipt=response.provider_receipt,
            )
            if durable_commit_pending and durable_invocation_service is not None:
                await durable_invocation_service.committed(
                    lease=run_context.durable_lease,
                    invocation_id=invocation.invocation_id,
                    provider_operation_id=response.provider_operation_id,
                    result=result,
                    **budget_kwargs,
                )
                durable_finalized = True
            completed = await self._emit_completed(
                event_emitter,
                spec=spec,
                invocation=invocation,
                result=result,
                run_context=run_context,
                fault_controller=fault_controller,
            )
            if isinstance(completed, ToolExecutionError):
                raise ToolAttemptFailed(completed)
            return completed
        except JournalError as exc:
            # Started 写入失败时 Tool 尚未调用；Completed 写入失败时也禁止重试，
            # 避免重复业务副作用。统一返回安全、不可重试的 Journal 错误。
            await mark_durable_unknown("JOURNAL_FAILURE_AFTER_SIDE_EFFECT_BOUNDARY")
            state = failure_state(tracker.mark_unknown_if_started())
            raise ToolAttemptFailed(
                ToolExecutionError(
                    invocation_id=invocation.invocation_id,
                    attempt_id=attempt_id,
                    tool_name=spec.tool_name,
                    category=ToolErrorCategory.INTERNAL,
                    safe_error_code=exc.error_code.value,
                    safe_message=exc.safe_message,
                    phase=ToolExecutionPhase.INVOCATION,
                    provider_started=provider_started,
                    side_effect_state=state,
                    retry_disposition=failure_disposition(RetryDisposition.UNSAFE),
                    retry_index=retry_index,
                )
            ) from None
        except ToolOutputValidationError as exc:
            await mark_durable_unknown("OUTPUT_VALIDATION_AFTER_PROVIDER")
            state = failure_state(tracker.state)
            error = ToolExecutionError(
                invocation_id=invocation.invocation_id,
                attempt_id=attempt_id,
                tool_name=spec.tool_name,
                category=exc.category,
                safe_error_code=exc.safe_error_code,
                safe_message=exc.safe_message,
                phase=ToolExecutionPhase.OUTPUT,
                provider_started=provider_started,
                side_effect_state=state,
                retry_disposition=failure_disposition(RetryDisposition.UNSAFE),
                partial_result=exc.safe_metadata,
                retry_index=retry_index,
            )
            if started_event_emitted:
                error = await self._emit_completed(
                    event_emitter,
                    spec=spec,
                    invocation=invocation,
                    error=error,
                    duration_ms=elapsed_ms(),
                    run_context=run_context,
                    fault_controller=fault_controller,
                )
            raise ToolAttemptFailed(error) from None
        except ToolAdapterInvocationError as exc:
            confirmed_no_script = (
                spec.sandbox_policy.policy_id == "workspace-checkpointed"
                and exc.side_effect_state_authoritative
                and exc.side_effect_state is ToolSideEffectState.NOT_STARTED
            )
            await mark_durable_unknown(
                "PROVIDER_ERROR_OUTCOME_UNCERTAIN",
                remote_rejection_confirmed=(
                    exc.side_effect_state_authoritative
                    and exc.side_effect_state is ToolSideEffectState.NOT_STARTED
                ),
                absence_confirmed=confirmed_no_script,
            )
            if exc.side_effect_state_authoritative:
                tracker.resolve_authoritative(exc.side_effect_state)
            else:
                tracker.mark_unknown_if_started()
            error = self._adapter_error(
                invocation=invocation,
                attempt_id=attempt_id,
                retry_index=retry_index,
                spec=spec,
                tracker=tracker,
                provider_started=provider_started,
                exc=exc,
                force_outcome_unknown=durable_unknown,
            )
            if started_event_emitted:
                error = await self._emit_completed(
                    event_emitter,
                    spec=spec,
                    invocation=invocation,
                    error=error,
                    duration_ms=elapsed_ms(),
                    run_context=run_context,
                    fault_controller=fault_controller,
                )
            raise ToolAttemptFailed(error) from None
        except _ToolTimedOut as exc:
            await mark_durable_unknown(
                "PROVIDER_TIMEOUT_AFTER_SIDE_EFFECT_BOUNDARY",
                exc.response.provider_operation_id if exc.response is not None else None,
            )
            if exc.response is not None:
                if exc.response.side_effect_state_authoritative:
                    tracker.resolve_authoritative(exc.response.side_effect_state)
                else:
                    tracker.mark_unknown_if_started()
            else:
                tracker.mark_unknown_if_started()
            if exc.lingering:
                tracker.resolve_authoritative(ToolSideEffectState.UNKNOWN)
            state = failure_state(tracker.state)
            disposition = retry_disposition_for(
                category=ToolErrorCategory.TIMEOUT,
                idempotency=spec.idempotency,
                idempotency_key=invocation.idempotency_key,
                side_effect_state=state,
                supports_idempotency_replay=spec.supports_idempotency_replay,
            )
            error = ToolExecutionError(
                invocation_id=invocation.invocation_id,
                attempt_id=attempt_id,
                tool_name=spec.tool_name,
                category=ToolErrorCategory.TIMEOUT,
                safe_error_code="TOOL_TIMEOUT",
                safe_message="Tool Attempt 超时。",
                phase=ToolExecutionPhase.INVOCATION,
                provider_started=provider_started,
                side_effect_state=state,
                retry_disposition=failure_disposition(disposition),
                retry_index=retry_index,
                status=ToolExecutionStatus.TIMED_OUT,
                worker_terminated=not exc.lingering,
                execution_detached=exc.lingering,
                resource_release_pending=exc.lingering,
            )
            if started_event_emitted:
                error = await self._emit_completed(
                    event_emitter,
                    spec=spec,
                    invocation=invocation,
                    error=error,
                    duration_ms=elapsed_ms(),
                    run_context=run_context,
                    fault_controller=fault_controller,
                )
            raise ToolAttemptFailed(error) from None
        except BudgetExceededError as exc:
            raise ToolAttemptFailed(
                ToolExecutionError(
                    invocation_id=invocation.invocation_id,
                    attempt_id=attempt_id,
                    tool_name=spec.tool_name,
                    category=ToolErrorCategory.BUDGET_EXHAUSTED,
                    safe_error_code=exc.error_code,
                    safe_message="Tool 调用预算不足。",
                    phase=ToolExecutionPhase.BUDGET,
                    provider_started=False,
                    side_effect_state=tracker.state,
                    retry_disposition=RetryDisposition.UNSAFE,
                    retry_index=retry_index,
                )
            ) from None
        except ToolResourceAcquireError as exc:
            raise ToolAttemptFailed(
                ToolExecutionError(
                    invocation_id=invocation.invocation_id,
                    attempt_id=attempt_id,
                    tool_name=spec.tool_name,
                    category=ToolErrorCategory.RESOURCE_CONFLICT,
                    safe_error_code=exc.safe_error_code,
                    safe_message=exc.safe_message,
                    phase=ToolExecutionPhase.RESOURCE_WAIT,
                    provider_started=False,
                    side_effect_state=tracker.state,
                    retry_disposition=retry_disposition_for(
                        category=ToolErrorCategory.RESOURCE_CONFLICT,
                        idempotency=spec.idempotency,
                        idempotency_key=invocation.idempotency_key,
                        side_effect_state=tracker.state,
                        supports_idempotency_replay=spec.supports_idempotency_replay,
                    ),
                    retry_index=retry_index,
                )
            ) from None
        except InjectedFaultError as exc:
            await mark_durable_unknown("INJECTED_FAULT_AFTER_SIDE_EFFECT_BOUNDARY")
            state = failure_state(tracker.mark_unknown_if_started())
            error = _tool_injected_error(
                exc,
                invocation=invocation,
                spec=spec,
                attempt_id=attempt_id,
                retry_index=retry_index,
                provider_started=provider_started,
                side_effect_state=state,
                post_provider=(
                    provider_started
                    and state
                    in {
                        ToolSideEffectState.COMMITTED,
                        ToolSideEffectState.UNKNOWN,
                    }
                ),
            )
            if started_event_emitted:
                error = await self._emit_completed(
                    event_emitter,
                    spec=spec,
                    invocation=invocation,
                    error=error,
                    duration_ms=elapsed_ms(),
                    run_context=run_context,
                    fault_controller=fault_controller,
                )
            raise ToolAttemptFailed(error) from None
        except RunCancelledError:
            await mark_durable_unknown("CANCELLED_AFTER_SIDE_EFFECT_BOUNDARY")
            state = failure_state(tracker.mark_unknown_if_started())
            detached = release_deferred["value"]
            worker_terminated = not detached
            if (
                provider_started
                and spec.sandbox_policy.mode is SandboxExecutionMode.ISOLATED
            ):
                worker_terminated = context.worker_termination_verified is True
            if detached:
                tracker.resolve_authoritative(ToolSideEffectState.UNKNOWN)
                state = ToolSideEffectState.UNKNOWN
            if started_event_emitted:
                completed = await self._emit_completed(
                    event_emitter,
                    spec=spec,
                    invocation=invocation,
                    duration_ms=elapsed_ms(),
                    error=ToolExecutionError(
                        invocation_id=invocation.invocation_id,
                        attempt_id=attempt_id,
                        tool_name=spec.tool_name,
                        category=ToolErrorCategory.CANCELLED,
                        safe_error_code="TOOL_CANCELLED",
                        safe_message="Tool 调用已取消。",
                        phase=ToolExecutionPhase.INVOCATION,
                        provider_started=provider_started,
                        side_effect_state=state,
                        retry_disposition=failure_disposition(
                            RetryDisposition.OUTCOME_UNKNOWN
                            if state == ToolSideEffectState.UNKNOWN
                            else RetryDisposition.UNSAFE
                        ),
                        retry_index=retry_index,
                        status=ToolExecutionStatus.CANCELLED,
                        worker_terminated=worker_terminated,
                        execution_detached=detached,
                        resource_release_pending=detached,
                    ),
                    run_context=run_context,
                    fault_controller=fault_controller,
                )
                if (
                    isinstance(completed, ToolExecutionError)
                    and completed.safe_error_code
                    == "TOOL_COMPLETION_PUBLICATION_FAILED"
                ):
                    raise ToolAttemptFailed(completed)
            raise
        except RunDeadlineExceededError:
            await mark_durable_unknown("DEADLINE_AFTER_SIDE_EFFECT_BOUNDARY")
            state = failure_state(tracker.mark_unknown_if_started())
            error = ToolExecutionError(
                invocation_id=invocation.invocation_id,
                attempt_id=attempt_id,
                tool_name=spec.tool_name,
                category=ToolErrorCategory.DEADLINE_EXCEEDED,
                safe_error_code="TOOL_DEADLINE_EXCEEDED",
                safe_message="Tool 调用截止时间已到期。",
                phase=(
                    ToolExecutionPhase.INVOCATION
                    if provider_started
                    else ToolExecutionPhase.RESOURCE_WAIT
                ),
                provider_started=provider_started,
                side_effect_state=state,
                retry_disposition=failure_disposition(
                    RetryDisposition.OUTCOME_UNKNOWN
                    if state == ToolSideEffectState.UNKNOWN
                    else RetryDisposition.UNSAFE
                ),
                retry_index=retry_index,
                status=ToolExecutionStatus.TIMED_OUT,
            )
            if started_event_emitted:
                error = await self._emit_completed(
                    event_emitter,
                    spec=spec,
                    invocation=invocation,
                    error=error,
                    duration_ms=elapsed_ms(),
                    run_context=run_context,
                    fault_controller=fault_controller,
                )
            raise ToolAttemptFailed(error) from None
        except (MemoryContextError, LoopSuspended):
            if durable_started:
                await mark_durable_unknown("MEMORY_CONTEXT_REVOKED")
                budget_ledger.commit(reservation, usage, usage_source=UsageSource.ESTIMATED)
            else:
                budget_ledger.release(reservation)
            reservation = None
            raise
        except ToolAttemptFailed:
            raise
        except BaseException:
            await mark_durable_unknown("LOCAL_FAILURE_AFTER_SIDE_EFFECT_BOUNDARY")
            state = failure_state(tracker.mark_unknown_if_started())
            error = ToolExecutionError(
                invocation_id=invocation.invocation_id,
                attempt_id=attempt_id,
                tool_name=spec.tool_name,
                category=ToolErrorCategory.INTERNAL,
                safe_error_code="TOOL_INTERNAL_ERROR",
                safe_message="Tool Runtime 内部失败。",
                phase=ToolExecutionPhase.INVOCATION,
                provider_started=provider_started,
                side_effect_state=state,
                retry_disposition=failure_disposition(
                    RetryDisposition.OUTCOME_UNKNOWN
                    if state == ToolSideEffectState.UNKNOWN
                    else RetryDisposition.UNSAFE
                ),
                retry_index=retry_index,
            )
            if started_event_emitted:
                error = await self._emit_completed(
                    event_emitter,
                    spec=spec,
                    invocation=invocation,
                    error=error,
                    duration_ms=elapsed_ms(),
                    run_context=run_context,
                    fault_controller=fault_controller,
                )
            raise ToolAttemptFailed(error) from None
        finally:
            if reservation is not None:
                budget_ledger.release(reservation)
            if lease is not None and not release_deferred["value"]:
                lease.release()
                concurrency_controller.complete_worker(attempt_id)

    async def _invoke_adapter(
        self,
        *,
        adapter: ToolAdapter,
        invocation: ToolInvocation,
        spec: ToolExecutionSpec,
        context: ToolExecutionContext,
        attempt_source: CancellationSource,
        lease: ToolResourceLease,
        release_deferred: dict[str, bool],
    ) -> ToolAdapterResponse:
        backend = self.backend_resolver.resolve(spec)
        return await backend.execute(
            adapter=adapter,
            invocation=invocation,
            spec=spec,
            execution_context=context,
            invoke_in_process=lambda: self._invoke_trusted_adapter(
                adapter=adapter,
                invocation=invocation,
                context=context,
                attempt_source=attempt_source,
                lease=lease,
                release_deferred=release_deferred,
            ),
        )

    async def _invoke_trusted_adapter(
        self,
        *,
        adapter: ToolAdapter,
        invocation: ToolInvocation,
        context: ToolExecutionContext,
        attempt_source: CancellationSource,
        lease: ToolResourceLease,
        release_deferred: dict[str, bool],
    ) -> ToolAdapterResponse:
        # The initial Run validation may have crossed the deadline while the
        # resource lease/backend was being acquired.  Re-check immediately
        # before crossing the provider boundary so expiry cannot start a new
        # side effect.
        context.raise_if_cancelled()
        if adapter.is_async:
            value = adapter.invoke_once(invocation, context)
            if not inspect.isawaitable(value):
                raise ToolAdapterInvocationError(
                    category=ToolErrorCategory.INTERNAL,
                    safe_error_code="ASYNC_TOOL_ADAPTER_INVALID",
                    safe_message="Async Tool Adapter 返回值无效。",
                )
            task = asyncio.create_task(value)
            return await self._await_async_task(task, context)
        future = self._sync_executor.submit(adapter.invoke_once, invocation, context)
        context.concurrency_controller.register_worker(
            invocation_id=invocation.invocation_id,
            attempt_id=context.attempt_id,
            started_at=datetime.now(UTC),
            tool_name=invocation.tool_name,
            resource_key_digest=safe_key_digest(invocation.resource_key),
        )
        return await self._await_sync_future(
            future=future,
            context=context,
            attempt_source=attempt_source,
            lease=lease,
            release_deferred=release_deferred,
        )

    async def _await_async_task(
        self, task: asyncio.Task[ToolAdapterResponse], context: ToolExecutionContext
    ) -> ToolAdapterResponse:
        try:
            while not task.done():
                context.raise_if_cancelled()
                remaining = context.remaining_seconds()
                if remaining <= 0:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    raise _ToolTimedOut(None, lingering=False)
                await asyncio.wait((task,), timeout=min(0.01, remaining))
            return await task
        except (RunCancelledError, RunDeadlineExceededError):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def _await_sync_future(
        self,
        *,
        future: Future[ToolAdapterResponse],
        context: ToolExecutionContext,
        attempt_source: CancellationSource,
        lease: ToolResourceLease,
        release_deferred: dict[str, bool],
    ) -> ToolAdapterResponse:
        wrapped = asyncio.wrap_future(future)
        while not future.done():
            try:
                context.raise_if_cancelled()
            except RunCancelledError:
                attempt_source.cancel(
                    context.run_context.cancellation_token.reason
                    or CancellationReason.REQUEST_CANCELLED
                )
                await self._wait_sync_grace(wrapped)
                if not future.done():
                    self._defer_lease_release(
                        future, lease, release_deferred, context
                    )
                else:
                    await asyncio.gather(wrapped, return_exceptions=True)
                raise
            except RunDeadlineExceededError:
                attempt_source.cancel(CancellationReason.REQUEST_DEADLINE_EXCEEDED)
                await self._wait_sync_grace(wrapped)
                if future.done():
                    response = await _wrapped_result_or_none(wrapped)
                    raise _ToolTimedOut(response, lingering=False)
                self._defer_lease_release(
                    future, lease, release_deferred, context
                )
                raise _ToolTimedOut(None, lingering=True)
            remaining = context.remaining_seconds()
            if remaining <= 0:
                attempt_source.cancel(CancellationReason.REQUEST_DEADLINE_EXCEEDED)
                await self._wait_sync_grace(wrapped)
                if future.done():
                    response = await _wrapped_result_or_none(wrapped)
                    raise _ToolTimedOut(response, lingering=False)
                self._defer_lease_release(
                    future, lease, release_deferred, context
                )
                raise _ToolTimedOut(None, lingering=True)
            await asyncio.wait((wrapped,), timeout=min(0.01, remaining))
        return await wrapped

    async def _wait_sync_grace(self, wrapped: asyncio.Future) -> None:
        if self.sync_timeout_grace_seconds <= 0:
            return
        await asyncio.wait(
            (wrapped,), timeout=self.sync_timeout_grace_seconds
        )

    @staticmethod
    def _defer_lease_release(
        future: Future,
        lease: ToolResourceLease,
        release_deferred: dict[str, bool],
        context: ToolExecutionContext,
    ) -> None:
        if release_deferred["value"]:
            return
        release_deferred["value"] = True
        context.concurrency_controller.mark_worker_detached(context.attempt_id)
        activity_tracker = context.run_context.activity_tracker
        if activity_tracker is not None:
            activity_tracker.increment("detached_tool_workers")

        def cleanup(_done: Future) -> None:
            # Detached Worker 后续只释放全部 Permit 并注销安全 Tracker，
            # 不发布第二个 Completed，也不接触 Run/Step 状态。
            lease.release()
            context.concurrency_controller.complete_worker(context.attempt_id)
            if activity_tracker is not None:
                activity_tracker.decrement("detached_tool_workers")

        future.add_done_callback(cleanup)

    @staticmethod
    def _adapter_error(
        *,
        invocation: ToolInvocation,
        attempt_id: str,
        retry_index: int,
        spec: ToolExecutionSpec,
        tracker: AttemptSideEffectTracker,
        provider_started: bool,
        exc: ToolAdapterInvocationError,
        force_outcome_unknown: bool = False,
    ) -> ToolExecutionError:
        side_effect_state = (
            ToolSideEffectState.UNKNOWN if force_outcome_unknown else tracker.state
        )
        disposition = retry_disposition_for(
            category=exc.category,
            idempotency=spec.idempotency,
            idempotency_key=invocation.idempotency_key,
            side_effect_state=side_effect_state,
            compensation_attempted=exc.compensation_attempted,
            compensation_succeeded=exc.compensation_succeeded,
            supports_idempotency_replay=spec.supports_idempotency_replay,
            output_started=exc.output_started,
        )
        if force_outcome_unknown:
            disposition = RetryDisposition.OUTCOME_UNKNOWN
        return ToolExecutionError(
            invocation_id=invocation.invocation_id,
            attempt_id=attempt_id,
            tool_name=spec.tool_name,
            category=exc.category,
            safe_error_code=exc.safe_error_code,
            safe_message=exc.safe_message,
            phase=exc.phase,
            provider_started=provider_started,
            side_effect_state=side_effect_state,
            retry_disposition=disposition,
            partial_result=exc.partial_result,
            compensation_attempted=exc.compensation_attempted,
            compensation_succeeded=exc.compensation_succeeded,
            retry_index=retry_index,
            output_started=exc.output_started,
            worker_terminated=exc.worker_terminated,
            execution_detached=exc.execution_detached,
            resource_release_pending=exc.resource_release_pending,
            status=(
                ToolExecutionStatus.TIMED_OUT
                if exc.category is ToolErrorCategory.TIMEOUT
                else ToolExecutionStatus.FAILED
            ),
        )

    @staticmethod
    async def _emit_completed(
        event_emitter: StepEventEmitter | None,
        *,
        spec: ToolExecutionSpec,
        invocation: ToolInvocation,
        result: ToolExecutionResult | None = None,
        error: ToolExecutionError | None = None,
        duration_ms: int | None = None,
        run_context: RunContext,
        fault_controller: FaultInjectionController | None,
    ):
        if result is not None:
            payload = ToolCompletedPayload(
                tool_name=result.tool_name,
                succeeded=True,
                retry_index=result.retry_index,
                side_effect_state=result.side_effect_state.value,
                retry_disposition=result.retry_disposition.value,
                worker_terminated=result.worker_terminated,
                execution_detached=result.execution_detached,
                resource_release_pending=result.resource_release_pending,
                duration_ms=result.duration_ms,
                status=result.status.value,
                tool_evidence_schema_version=TOOL_EVIDENCE_SCHEMA_VERSION,
                invocation_identity_digest=safe_key_digest(result.invocation_id),
                attempt_identity_digest=safe_key_digest(result.attempt_id),
                side_effect_kind=spec.side_effect_kind.value,
                idempotency_kind=spec.idempotency.value,
                idempotency_key_digest=safe_key_digest(invocation.idempotency_key),
                replay_supported=spec.supports_idempotency_replay,
                compensation_state="NOT_ATTEMPTED",
                outcome_classification=result.status.value,
                provider_started=True,
                result_present=True,
                result_digest=result.output.digest,
            )
            source: ToolExecutionResult | ToolExecutionError = replace(
                result, completion_evidence=payload
            )
        else:
            assert error is not None
            if duration_ms is None:
                raise ValueError("Tool error Completed 必须携带 duration_ms")
            payload = ToolCompletedPayload(
                tool_name=error.tool_name,
                succeeded=False,
                safe_error_code=error.safe_error_code,
                retry_index=error.retry_index,
                side_effect_state=error.side_effect_state.value,
                retry_disposition=error.retry_disposition.value,
                worker_terminated=error.worker_terminated,
                execution_detached=error.execution_detached,
                resource_release_pending=error.resource_release_pending,
                duration_ms=duration_ms,
                status=error.status.value,
                tool_evidence_schema_version=TOOL_EVIDENCE_SCHEMA_VERSION,
                invocation_identity_digest=safe_key_digest(error.invocation_id),
                attempt_identity_digest=safe_key_digest(error.attempt_id),
                side_effect_kind=spec.side_effect_kind.value,
                idempotency_kind=spec.idempotency.value,
                idempotency_key_digest=safe_key_digest(invocation.idempotency_key),
                replay_supported=spec.supports_idempotency_replay,
                compensation_state=(
                    "SUCCEEDED"
                    if error.compensation_attempted and error.compensation_succeeded
                    else "FAILED" if error.compensation_attempted else "NOT_ATTEMPTED"
                ),
                outcome_classification=error.category.value,
                provider_started=error.provider_started,
                result_present=False,
                result_digest=None,
            )
            source = replace(error, completion_evidence=payload)
        if event_emitter is None:
            return source
        try:
            await _execute_tool_fault_point(
                fault_controller,
                FaultPoint.TOOL_BEFORE_COMPLETION_EVENT,
                run_context=run_context,
                invocation=invocation,
                attempt_number=source.retry_index + 1,
                remaining_seconds=run_context.remaining_seconds,
                side_effect_phase="COMPLETION_EVIDENCE_FROZEN",
            )
            await event_emitter.emit(
                RuntimeEventType.TOOL_COMPLETED,
                payload,
                component="tool_attempt_executor",
                ignore_run_cancellation=True,
            )
            return source
        except BaseException:
            # Evidence 已冻结且 Tool 事实已确定；禁止补事件、重跑、Retry 或补偿。
            provider_started = (
                True
                if isinstance(source, ToolExecutionResult)
                else source.provider_started
            )
            return ToolExecutionError(
                invocation_id=source.invocation_id,
                attempt_id=source.attempt_id,
                tool_name=source.tool_name,
                category=ToolErrorCategory.INTERNAL,
                safe_error_code="TOOL_COMPLETION_PUBLICATION_FAILED",
                safe_message="Tool 完成事件发布失败。",
                phase=ToolExecutionPhase.EVENT,
                provider_started=provider_started,
                side_effect_state=source.side_effect_state,
                retry_disposition=RetryDisposition.UNSAFE,
                retry_index=source.retry_index,
                worker_terminated=source.worker_terminated,
                execution_detached=source.execution_detached,
                resource_release_pending=source.resource_release_pending,
                compensation_attempted=(
                    source.compensation_attempted
                    if isinstance(source, ToolExecutionError)
                    else False
                ),
                compensation_succeeded=(
                    source.compensation_succeeded
                    if isinstance(source, ToolExecutionError)
                    else False
                ),
                completion_evidence=payload,
            )


class ToolExecutionService:
    """通过既有 RetryExecutor 执行安全 Attempt；不解析 Planner 自由文本。"""

    def __init__(
        self,
        *,
        concurrency_controller: ToolConcurrencyController | None = None,
        retry_executor: RetryExecutor | None = None,
        attempt_executor: ToolAttemptExecutor | None = None,
        span_recorder=None,
        durable_invocation_service: DurableToolInvocationService | None = None,
    ) -> None:
        self.concurrency_controller = (
            concurrency_controller or ToolConcurrencyController()
        )
        self.retry_executor = retry_executor or RetryExecutor(
            RetryPolicy(base_delay_seconds=0, max_delay_seconds=0)
        )
        self.attempt_executor = attempt_executor or ToolAttemptExecutor()
        self.span_recorder = span_recorder
        self.durable_invocation_service = durable_invocation_service

    def attach_durable_invocation_service(
        self, service: DurableToolInvocationService
    ) -> None:
        if not isinstance(service, DurableToolInvocationService):
            raise TypeError("service 必须是 DurableToolInvocationService")
        if self.durable_invocation_service is not None and self.durable_invocation_service is not service:
            raise RuntimeError("ToolExecutionService 已绑定 durable invocation service")
        self.durable_invocation_service = service

    @staticmethod
    def reconciliation_retry_disposition(
        *,
        state: ToolInvocationState,
        spec: ToolExecutionSpec,
        invocation: ToolInvocation,
    ) -> RetryDisposition:
        """将 NOT_COMMITTED 交回既有 Tool retry/idempotency policy。

        This is a classification-only handoff.  It never creates an
        invocation or calls an adapter; RunCoordinator/Scheduler remains the
        owner of any subsequent canonical execution attempt.
        """
        if state is not ToolInvocationState.NOT_COMMITTED:
            return RetryDisposition.OUTCOME_UNKNOWN
        return retry_disposition_for(
            category=ToolErrorCategory.TRANSIENT,
            idempotency=spec.idempotency,
            idempotency_key=invocation.idempotency_key,
            side_effect_state=ToolSideEffectState.NOT_STARTED,
            supports_idempotency_replay=spec.supports_idempotency_replay,
        )

    async def execute(
        self,
        *,
        invocation: ToolInvocation,
        adapter: ToolAdapter,
        run_context: RunContext,
        step_id: str,
        event_emitter: StepEventEmitter | None = None,
        fault_controller: FaultInjectionController | None = None,
        durable_approval_id: str | None = None,
        durable_execution_claim_id: str | None = None,
        durable_binding_digest: str | None = None,
    ) -> ToolExecutionResult | ToolExecutionError:
        recorder = current_span_recorder() or self.span_recorder or NoopSpanRecorder()
        handle = start_span_safely(
            recorder,
            trace_id=run_context.trace_id,
            run_id=run_context.run_id,
            component="tool_invocation",
            operation="invoke",
            step_id=step_id,
        )
        if handle.context is not None:
            handle.set_safe_attribute("tool_name", invocation.tool_name)
        token = install_trace_context(handle.context)
        recorder_token = install_span_recorder(recorder)
        try:
            result = await self._execute_impl(
                invocation=invocation,
                adapter=adapter,
                run_context=run_context,
                step_id=step_id,
                event_emitter=event_emitter,
                fault_controller=fault_controller,
                durable_approval_id=durable_approval_id,
                durable_execution_claim_id=durable_execution_claim_id,
                durable_binding_digest=durable_binding_digest,
            )
            if isinstance(result, ToolExecutionError):
                if result.status is ToolExecutionStatus.TIMED_OUT:
                    handle.end_timed_out(result.safe_error_code)
                elif result.status is ToolExecutionStatus.CANCELLED:
                    handle.end_cancelled(result.safe_error_code)
                else:
                    handle.end_error(result.safe_error_code)
            else:
                handle.end_ok()
            return result
        except RunCancelledError:
            handle.end_cancelled("RUN_CANCELLED")
            raise
        except (RunDeadlineExceededError, TimeoutError):
            handle.end_timed_out()
            raise
        except BaseException:
            handle.end_error()
            raise
        finally:
            reset_trace_context(token)
            reset_span_recorder(recorder_token)

    async def _execute_impl(
        self,
        *,
        invocation: ToolInvocation,
        adapter: ToolAdapter,
        run_context: RunContext,
        step_id: str,
        event_emitter: StepEventEmitter | None = None,
        fault_controller: FaultInjectionController | None = None,
        durable_approval_id: str | None = None,
        durable_execution_claim_id: str | None = None,
        durable_binding_digest: str | None = None,
    ) -> ToolExecutionResult | ToolExecutionError:
        await run_context.validate_execution_ownership()
        ledger = run_context.budget_ledger
        if not isinstance(ledger, BudgetLedger):
            raise RuntimeError("Tool Execution 需要 RunContext 已绑定 BudgetLedger")
        recovered_invocation = getattr(run_context, "durable_tool_invocation", None)
        if getattr(run_context, "loop_frame_id", None) is not None:
            # Loop actions carry their own immutable invocation id; the legacy
            # Step-level recovery hint must never redirect a later action.
            recovered_invocation = None
        if recovered_invocation is not None:
            recovered_arguments_digest = getattr(recovered_invocation, "arguments_digest", None)
            if (
                getattr(recovered_invocation, "step_id", None) != step_id
                or getattr(recovered_invocation, "tool_name", None) != invocation.tool_name
                or (
                    recovered_arguments_digest
                    and recovered_arguments_digest != invocation.arguments_digest
                )
            ):
                return ToolExecutionError(
                    invocation_id=invocation.invocation_id,
                    attempt_id=None,
                    tool_name=invocation.tool_name,
                    category=ToolErrorCategory.VALIDATION,
                    safe_error_code="TOOL_RECOVERY_BINDING_MISMATCH",
                    safe_message="Recovered Tool invocation binding mismatch.",
                    phase=ToolExecutionPhase.INVOCATION,
                    provider_started=False,
                    side_effect_state=ToolSideEffectState.UNKNOWN,
                    retry_disposition=RetryDisposition.OUTCOME_UNKNOWN,
                )
            if invocation.invocation_id != recovered_invocation.invocation_id:
                invocation = ToolInvocation.create(
                    tool_name=invocation.tool_name,
                    invocation_id=recovered_invocation.invocation_id,
                    arguments=invocation.arguments,
                    idempotency_key=invocation.idempotency_key,
                    resource_key=invocation.resource_key,
                    requested_timeout_seconds=invocation.requested_timeout_seconds,
                )
            durable_approval_id = getattr(recovered_invocation, "approval_id", None)
            durable_execution_claim_id = getattr(
                recovered_invocation, "execution_claim_id", None
            )
            durable_binding_digest = getattr(
                recovered_invocation, "invocation_binding_digest", durable_binding_digest
            )
        try:
            spec = adapter.spec_for(invocation)
            _validate_invocation_against_spec(invocation, spec)
        except ToolAdapterInvocationError as exc:
            return ToolExecutionError(
                invocation_id=invocation.invocation_id,
                attempt_id=None,
                tool_name=invocation.tool_name,
                category=exc.category,
                safe_error_code=exc.safe_error_code,
                safe_message=exc.safe_message,
                phase=exc.phase,
                provider_started=False,
                side_effect_state=ToolSideEffectState.NOT_STARTED,
                retry_disposition=RetryDisposition.UNSAFE,
            )
        except (TypeError, ValueError):
            return ToolExecutionError(
                invocation_id=invocation.invocation_id,
                attempt_id=None,
                tool_name=invocation.tool_name,
                category=ToolErrorCategory.VALIDATION,
                safe_error_code="TOOL_CONTRACT_VALIDATION_FAILED",
                safe_message="Tool contract validation failed.",
                phase=ToolExecutionPhase.VALIDATION,
                provider_started=False,
                side_effect_state=ToolSideEffectState.NOT_STARTED,
                retry_disposition=RetryDisposition.UNSAFE,
            )

        durable_service = self.durable_invocation_service
        durable_lease = run_context.durable_lease
        side_effecting = spec.side_effect_kind.value != "NONE"
        loop_enabled = getattr(run_context, "loop_frame_id", None) is not None
        from core.agent_platform.ci_status import durable_query
        query_enabled = durable_query(run_context, spec.tool_name)
        if (side_effecting or loop_enabled or query_enabled) and durable_lease is not None and durable_service is None:
            raise RuntimeError("durable Run 的 side-effect Tool 缺少 invocation service")
        durable_enabled = (
            durable_service is not None
            and (side_effecting or loop_enabled or query_enabled)
        )
        def denied(code):
            return ToolExecutionError(invocation_id=invocation.invocation_id, attempt_id=None,
                tool_name=spec.tool_name, category=ToolErrorCategory.PERMISSION_DENIED,
                safe_error_code=code, safe_message="派发前授权失效，工具未启动",
                phase=ToolExecutionPhase.VALIDATION, provider_started=False,
                side_effect_state=ToolSideEffectState.NOT_STARTED, retry_disposition=RetryDisposition.UNSAFE)

        if durable_enabled:
            if durable_lease is None:
                raise RuntimeError("side-effect Tool 缺少 current durable Run lease")
            durable_record = await durable_service.prepare(
                lease=durable_lease,
                step_id=step_id,
                invocation=invocation,
                tool_name=spec.tool_name,
                approval_id=durable_approval_id,
                execution_claim_id=durable_execution_claim_id,
                invocation_binding_digest=durable_binding_digest,
                **(dict(loop_repository=run_context.execution_repository, loop_binding=dict(
                    frame_id=run_context.loop_frame_id, iteration_no=run_context.loop_iteration_no,
                    resume_generation=run_context.loop_resume_generation,
                )) if loop_enabled else {}),
            )
            if durable_record.state.value != "PREPARED":
                if (durable_record.state.value == "NOT_COMMITTED" and durable_record.started_at is None
                        and durable_record.last_safe_error_code):
                    return denied(durable_record.last_safe_error_code)
                if durable_record.state.value == "COMMITTED":
                    try:
                        return durable_service.restore_committed_result(durable_record)
                    except (TypeError, ValueError):
                        return ToolExecutionError(
                            invocation_id=invocation.invocation_id,
                            attempt_id=None,
                            tool_name=spec.tool_name,
                            category=ToolErrorCategory.SIDE_EFFECT_UNKNOWN,
                            safe_error_code="TOOL_COMMITTED_RESULT_MISSING",
                            safe_message="Committed Tool result is unavailable.",
                            phase=ToolExecutionPhase.INVOCATION,
                            provider_started=True,
                            side_effect_state=ToolSideEffectState.COMMITTED,
                            retry_disposition=RetryDisposition.UNSAFE,
                        )
                side_effect_state = (
                    ToolSideEffectState.COMMITTED
                    if durable_record.state.value == "COMMITTED"
                    else ToolSideEffectState.UNKNOWN
                )
                return ToolExecutionError(
                    invocation_id=invocation.invocation_id,
                    attempt_id=None,
                    tool_name=spec.tool_name,
                    category=(
                        ToolErrorCategory.SIDE_EFFECT_UNKNOWN
                        if side_effect_state is ToolSideEffectState.UNKNOWN
                        else ToolErrorCategory.RESOURCE_CONFLICT
                    ),
                    safe_error_code=(
                        "TOOL_INVOCATION_OUTCOME_UNKNOWN"
                        if side_effect_state is ToolSideEffectState.UNKNOWN
                        else "TOOL_INVOCATION_ALREADY_COMMITTED"
                    ),
                    safe_message=(
                        "Tool invocation outcome requires reconciliation before execution."
                        if side_effect_state is ToolSideEffectState.UNKNOWN
                        else "Tool invocation has already been committed."
                    ),
                    phase=ToolExecutionPhase.INVOCATION,
                    provider_started=side_effect_state is not ToolSideEffectState.UNKNOWN,
                    side_effect_state=side_effect_state,
                    retry_disposition=(
                        RetryDisposition.OUTCOME_UNKNOWN
                        if side_effect_state is ToolSideEffectState.UNKNOWN
                        else RetryDisposition.UNSAFE
                    ),
                )

        try:
            await _execute_tool_fault_point(
                fault_controller,
                FaultPoint.TOOL_BEFORE_INVOCATION,
                run_context=run_context,
                invocation=invocation,
            )
        except InjectedFaultError as exc:
            return _tool_injected_error(
                exc,
                invocation=invocation,
                spec=spec,
                attempt_id=None,
                retry_index=0,
            )

        last_error: ToolExecutionError | None = None

        async def attempt(retry_index: int) -> ToolExecutionResult:
            nonlocal last_error
            try:
                await run_context.validate_execution_ownership()
                if asset_guard := getattr(run_context, "asset_guard", None):
                    from core.workspace.service import WorkspaceError
                    from core.auth import AuthError
                    try:
                        await asset_guard(invocation.tool_name)
                    except (WorkspaceError, AuthError) as exc:
                        if durable_enabled:
                            await durable_service.deny_before_start(durable_lease, invocation.invocation_id, exc.code)
                        last_error = denied(exc.code)
                        raise ToolAttemptFailed(last_error) from None
                await _execute_tool_fault_point(
                    fault_controller,
                    FaultPoint.TOOL_BEFORE_ATTEMPT,
                    run_context=run_context,
                    invocation=invocation,
                    attempt_number=retry_index + 1,
                )
                return await self.attempt_executor.execute(
                    invocation=invocation,
                    adapter=adapter,
                    spec=spec,
                    run_context=run_context,
                    budget_ledger=ledger,
                    concurrency_controller=self.concurrency_controller,
                    step_id=step_id,
                    retry_index=retry_index,
                    event_emitter=event_emitter,
                    fault_controller=fault_controller,
                    durable_invocation_service=durable_service if durable_enabled else None,
                    durable_approval_id=durable_approval_id,
                    durable_execution_claim_id=durable_execution_claim_id,
                    durable_binding_digest=durable_binding_digest,
                )
            except InjectedFaultError as exc:
                last_error = _tool_injected_error(
                    exc,
                    invocation=invocation,
                    spec=spec,
                    attempt_id=None,
                    retry_index=retry_index,
                )
                raise ToolAttemptFailed(last_error) from None
            except ToolAttemptFailed as failed:
                last_error = failed.error
                raise

        def category_of(exc: BaseException) -> ModelFailureCategory:
            if not isinstance(exc, ToolAttemptFailed):
                raise exc
            return _model_category(exc.error.category)

        def should_retry(
            category: ModelFailureCategory, retry_index: int
        ) -> RetryDecision:
            assert last_error is not None
            decision = self.retry_executor.decide(
                category=category,
                retry_index=retry_index,
                output_started=False,
                remaining_seconds=run_context.remaining_seconds(),
            )
            if last_error.retry_disposition not in {
                RetryDisposition.SAFE,
                RetryDisposition.SAFE_WITH_IDEMPOTENCY_KEY,
            }:
                return RetryDecision(
                    False,
                    "TOOL_RETRY_UNSAFE",
                    retry_index,
                    decision.delay_seconds,
                    decision.required_budget,
                    decision.required_time_seconds,
                )
            return decision

        try:
            return await self.retry_executor.execute_async(
                attempt,
                category_of=category_of,
                should_retry=should_retry,
                raise_if_cancelled=run_context.raise_if_inactive,
            )
        except RunCancelledError:
            raise
        except ToolAttemptFailed as failed:
            return failed.error

    def execute_sync(
        self,
        *,
        invocation: ToolInvocation,
        adapter: ToolAdapter,
        run_context: RunContext,
        step_id: str,
        event_emitter: StepEventEmitter | None = None,
        fault_controller: FaultInjectionController | None = None,
        durable_approval_id: str | None = None,
        durable_execution_claim_id: str | None = None,
        durable_binding_digest: str | None = None,
    ) -> ToolExecutionResult | ToolExecutionError:
        coroutine = self.execute(
            invocation=invocation,
            adapter=adapter,
            run_context=run_context,
            step_id=step_id,
            event_emitter=event_emitter,
            fault_controller=fault_controller,
            durable_approval_id=durable_approval_id,
            durable_execution_claim_id=durable_execution_claim_id,
            durable_binding_digest=durable_binding_digest,
        )
        if event_emitter is not None:
            loop = event_emitter.parent._loop
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                coroutine.close()
                raise RuntimeError("Owner Event Loop 不能同步等待 ToolExecutionService")
            return asyncio.run_coroutine_threadsafe(coroutine, loop).result()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coroutine)
        result: list[ToolExecutionResult | ToolExecutionError] = []
        failure: list[BaseException] = []

        def runner() -> None:
            try:
                result.append(asyncio.run(coroutine))
            except BaseException as exc:
                failure.append(exc)

        thread = threading.Thread(target=runner, name="tool-execution-sync")
        thread.start()
        thread.join()
        if failure:
            raise failure[0]
        return result[0]


async def _execute_tool_fault_point(
    controller: FaultInjectionController | None,
    point: FaultPoint,
    *,
    run_context: RunContext,
    invocation: ToolInvocation,
    attempt_number: int | None = None,
    raise_if_cancelled: Callable[[], None] | None = None,
    remaining_seconds: Callable[[], float | None] | None = None,
    side_effect_phase: str | None = None,
) -> None:
    """Run one request-scoped pre-call seam without owning retry or tool state."""
    if controller is None or not controller.enabled:
        return
    context = FaultMatchContext(
        fault_point=point,
        component="tool",
        run_id_digest=safe_key_digest(run_context.run_id),
        invocation_id_digest=safe_key_digest(invocation.invocation_id),
        attempt_number=attempt_number,
        side_effect_phase=side_effect_phase,
    )
    task = asyncio.create_task(
        controller.execute_if_matched(
            context,
            allowed_actions={
                FaultAction.RAISE_TYPED_ERROR,
                FaultAction.DELAY,
                FaultAction.BLOCK_UNTIL_RELEASED,
            },
        )
    )
    check_inactive = raise_if_cancelled or run_context.raise_if_inactive
    get_remaining = remaining_seconds or run_context.remaining_seconds
    try:
        # Give a non-matching decision one scheduling turn before polling
        # cancellation. This preserves controller parity for terminal events
        # that intentionally ignore an already-observed run cancellation.
        await asyncio.sleep(0)
        while not task.done():
            check_inactive()
            remaining = get_remaining()
            if remaining is not None and remaining <= 0:
                check_inactive()
                raise RunDeadlineExceededError(
                    "Tool fault seam deadline expired"
                )
            poll_seconds = 0.01 if remaining is None else min(0.01, remaining)
            done, _ = await asyncio.wait((task,), timeout=poll_seconds)
            if done:
                break
        result = await task
    except BaseException:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
    if isinstance(result, InjectedFailureResult):
        raise RuntimeError("TOOL_INJECTED_ACTION_UNSUPPORTED")


def _tool_blocking_fault_callback(
    controller: FaultInjectionController | None,
    point: FaultPoint,
    *,
    run_context: RunContext,
    invocation: ToolInvocation,
    attempt_number: int,
    raise_if_cancelled: Callable[[], None],
) -> Callable[[], None] | None:
    """Build the synchronous Adapter-owned seam without owning tool state."""
    if controller is None or not controller.enabled:
        return None

    def execute() -> None:
        result = controller.execute_blocking_if_matched(
            FaultMatchContext(
                fault_point=point,
                component="tool",
                run_id_digest=safe_key_digest(run_context.run_id),
                invocation_id_digest=safe_key_digest(invocation.invocation_id),
                attempt_number=attempt_number,
                side_effect_phase="BEFORE_COMMIT",
            ),
            raise_if_cancelled=raise_if_cancelled,
            allowed_actions={
                FaultAction.RAISE_TYPED_ERROR,
                FaultAction.DELAY,
                FaultAction.BLOCK_UNTIL_RELEASED,
            },
        )
        if isinstance(result, InjectedFailureResult):
            raise RuntimeError("TOOL_INJECTED_ACTION_UNSUPPORTED")

    return execute


def _tool_injected_error(
    exc: InjectedFaultError,
    *,
    invocation: ToolInvocation,
    spec: ToolExecutionSpec,
    attempt_id: str | None,
    retry_index: int,
    provider_started: bool = False,
    side_effect_state: ToolSideEffectState = ToolSideEffectState.NOT_STARTED,
    post_provider: bool = False,
) -> ToolExecutionError:
    """Map controller codes at the Tool seam; never expose rule or input data."""
    if exc.code is InjectedFaultCode.INJECTED_TRANSIENT_FAILURE:
        category = ToolErrorCategory.TRANSIENT
        safe_error_code = "TOOL_INJECTED_TRANSIENT_FAILURE"
        safe_message = "Tool pre-call transient failure."
        status = ToolExecutionStatus.FAILED
    elif exc.code is InjectedFaultCode.INJECTED_TIMEOUT:
        category = ToolErrorCategory.TIMEOUT
        safe_error_code = "TOOL_INJECTED_TIMEOUT"
        safe_message = "Tool pre-call timed out."
        status = ToolExecutionStatus.TIMED_OUT
    elif exc.code is InjectedFaultCode.INJECTED_PERMANENT_FAILURE:
        category = ToolErrorCategory.INTERNAL
        safe_error_code = "TOOL_INJECTED_PERMANENT_FAILURE"
        safe_message = "Tool pre-call permanent failure."
        status = ToolExecutionStatus.FAILED
    else:
        category = ToolErrorCategory.INTERNAL
        safe_error_code = "TOOL_INJECTED_FAULT_UNSUPPORTED"
        safe_message = "Tool pre-call injected fault is unsupported."
        status = ToolExecutionStatus.FAILED
    if post_provider:
        category = ToolErrorCategory.POST_COMMIT_RESPONSE_FAILURE
        safe_error_code = "TOOL_POST_PROVIDER_FAILURE"
        safe_message = "Tool provider returned but Runtime completion failed."
        status = ToolExecutionStatus.FAILED
    elif provider_started:
        safe_message = safe_message.replace("pre-call", "provider boundary")
    disposition = retry_disposition_for(
        category=category,
        idempotency=spec.idempotency,
        idempotency_key=invocation.idempotency_key,
        side_effect_state=side_effect_state,
        supports_idempotency_replay=spec.supports_idempotency_replay,
    )
    return ToolExecutionError(
        invocation_id=invocation.invocation_id,
        attempt_id=attempt_id,
        tool_name=spec.tool_name,
        category=category,
        safe_error_code=safe_error_code,
        safe_message=safe_message,
        phase=ToolExecutionPhase.INVOCATION,
        provider_started=provider_started,
        side_effect_state=side_effect_state,
        retry_disposition=disposition,
        retry_index=retry_index,
        status=status,
    )


def _validate_invocation_against_spec(
    invocation: ToolInvocation, spec: ToolExecutionSpec
) -> None:
    if invocation.tool_name != spec.tool_name:
        raise ValueError("Invocation 与 Spec 的 tool_name 不一致")
    if spec.requires_resource_key and not invocation.resource_key:
        raise ValueError("该 Tool 必须提供稳定 Resource Key")
    if (
        spec.idempotency.value == "IDEMPOTENT_WITH_KEY"
        and not invocation.idempotency_key
    ):
        raise ValueError("IDEMPOTENT_WITH_KEY 必须提供稳定非空 Idempotency Key")


def _effective_timeout(
    invocation: ToolInvocation, spec: ToolExecutionSpec, run_context: RunContext
) -> float:
    values = [spec.default_timeout_seconds]
    if spec.sandbox_policy.mode is SandboxExecutionMode.ISOLATED:
        values.append(spec.sandbox_policy.timeout_seconds)
    if invocation.requested_timeout_seconds is not None:
        values.append(invocation.requested_timeout_seconds)
    run_remaining = run_context.remaining_seconds()
    if run_remaining is not None:
        values.append(run_remaining)
    timeout = min(values)
    if timeout <= 0:
        raise RunDeadlineExceededError("Tool 调用前 Deadline 已到期")
    return timeout


def _raise_if_tool_attempt_inactive(
    run_context: RunContext,
    attempt_token: CancellationToken,
    effective_deadline_monotonic: float,
) -> None:
    run_context.raise_if_inactive()
    attempt_token.raise_if_cancelled()
    if time.monotonic() >= effective_deadline_monotonic:
        raise RunDeadlineExceededError("Tool Attempt 截止时间已到期")


async def _wrapped_result_or_none(
    future: asyncio.Future[ToolAdapterResponse],
) -> ToolAdapterResponse | None:
    try:
        return await future
    except BaseException:
        return None


def _model_category(category: ToolErrorCategory) -> ModelFailureCategory:
    if category == ToolErrorCategory.TRANSIENT:
        return ModelFailureCategory.TRANSIENT_PROVIDER_FAILURE
    if category == ToolErrorCategory.POST_COMMIT_RESPONSE_FAILURE:
        return ModelFailureCategory.TRANSIENT_PROVIDER_FAILURE
    if category == ToolErrorCategory.TIMEOUT:
        return ModelFailureCategory.PROVIDER_TIMEOUT
    if category == ToolErrorCategory.RESOURCE_CONFLICT:
        return ModelFailureCategory.RATE_LIMITED
    return ModelFailureCategory.UNKNOWN_FAILURE


__all__ = [
    "AttemptSideEffectTracker",
    "ToolAttemptExecutor",
    "ToolExecutionContext",
    "ToolExecutionFailed",
    "ToolExecutionService",
]
