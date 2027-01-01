"""Stage10-WP1 model durable lifecycle seam tests."""

from dataclasses import dataclass
from types import SimpleNamespace
import asyncio
import tempfile

import pytest

from core.agent_router import AgentRouter
from core.agent_platform.registry import AgentRegistrationBundle, compile_agent_catalog
from core.llm_engine import ScriptedEvaluationLLMEngine, UsageDelta
from core.memory_manager import MemoryManager
from core.runtime.budget import BudgetLedger, RunBudget
from core.runtime.execution_aggregate import ModelAttemptState
from core.runtime.model_invocation import (
    DurableModelLifecycleError,
    ModelAdapterResolver,
    ModelAdapterResponse,
    ModelInvocationChainError,
    ModelInvocationRouter,
)
from core.runtime.circuit_breaker import ModelCircuitBreakerRegistry
from core.runtime.event_channel import RuntimeEventChannel
from core.runtime.event_emitter import RunEventEmitter
from core.runtime.model_routing import ModelFailureCategory
from core.runtime.retry import RetryExecutor, RetryPolicy
from core.runtime.context import create_run_context
from core.runtime.agent_registry import DEFAULT_AGENT_REGISTRY

from tests.test_model_invocation import LOCAL, RecordingAdapter, provider_error, routing


def _compiled_agent_registry():
    return compile_agent_catalog(
        AgentRegistrationBundle(registrations=()),
        builtin_registrations=tuple(
            DEFAULT_AGENT_REGISTRY.resolve(agent_id)
            for agent_id in DEFAULT_AGENT_REGISTRY.agent_ids
        ),
    ).agent_registry


@dataclass
class _ModelRow:
    step_id: str
    attempt_number: int
    model_attempt_number: int
    state: str
    request_digest: str
    result_binding: dict | None = None
    safe_error: str | None = None
    usage_evidence: dict | None = None


class _DurableRepository:
    def __init__(self) -> None:
        self.rows: list[_ModelRow] = []
        self.calls: list[tuple[str, int]] = []

    async def model_attempt_position(self, run_id, step_id):
        return 1, max((r.model_attempt_number for r in self.rows if r.step_id == step_id
                       and r.attempt_number == 1), default=0)

    async def load(self, run_id: str):
        return SimpleNamespace(
            steps=(SimpleNamespace(step_id="answer", current_attempt=1),),
            models=tuple(self.rows),
        )

    async def start_model_attempt(self, lease, **kwargs):
        self.calls.append(("start", kwargs["model_attempt"]))
        self.rows.append(
            _ModelRow(
                step_id=kwargs["step_id"],
                attempt_number=kwargs["attempt"],
                model_attempt_number=kwargs["model_attempt"],
                state=ModelAttemptState.STARTED.value,
                request_digest=kwargs["request_digest"],
            )
        )

    async def finish_model_attempt(self, lease, **kwargs):
        self.calls.append((kwargs["state"].value.lower(), kwargs["model_attempt"]))
        row = next(
            item
            for item in self.rows
            if item.step_id == kwargs["step_id"]
            and item.attempt_number == kwargs["attempt"]
            and item.model_attempt_number == kwargs["model_attempt"]
        )
        if row.state != ModelAttemptState.STARTED.value:
            raise RuntimeError("stale model attempt")
        row.state = kwargs["state"].value
        row.result_binding = kwargs.get("result")
        row.safe_error = kwargs.get("safe_error")
        row.usage_evidence = kwargs.get("usage")


def _invoke(context, repository, adapter, *, retry=False, submit=asyncio.run):
    context.attach_durable_lease(SimpleNamespace(run_id=context.run_id, fencing_token=1))
    context.attach_execution_repository(repository)
    ledger = BudgetLedger(RunBudget(), deadline_remaining=context.remaining_seconds)
    context.attach_budget_ledger(ledger)
    policy = RetryPolicy(max_attempts=2 if retry else 1, base_delay_seconds=0, max_delay_seconds=0)
    router = ModelInvocationRouter(retry_executor=RetryExecutor(policy))
    return router.invoke(
        run_context=context,
        budget_ledger=ledger,
        routing_decision=routing(LOCAL),
        messages=({"role": "user", "content": "secret prompt"},),
        adapter_resolver=ModelAdapterResolver({LOCAL.profile_id: adapter}),
        circuit_breaker_registry=ModelCircuitBreakerRegistry(),
        token_estimate=1,
        max_tokens=8,
        event_emitter=SimpleNamespace(step_id="answer"),
        async_submit=submit,
    )


def test_durable_model_started_then_completed_persists_safe_binding() -> None:
    context, _ = create_run_context(entry_agent_id="test")
    repository = _DurableRepository()

    result = _invoke(
        context,
        repository,
        RecordingAdapter([ModelAdapterResponse("ok")]),
    )

    assert result.output == "ok"
    assert [name for name, _ in repository.calls] == ["start", "completed"]
    row = repository.rows[0]
    assert row.state == ModelAttemptState.COMPLETED.value
    assert row.result_binding == {"output": "ok"}
    assert "secret prompt" not in row.request_digest


@pytest.mark.parametrize("usage_observed", [False, True])
def test_provider_started_failure_becomes_unknown_and_one_retry_is_new_attempt(usage_observed) -> None:
    context, _ = create_run_context(entry_agent_id="test")
    repository = _DurableRepository()

    first_usage = UsageDelta(input_tokens=2, output_tokens=1, total_tokens=3, reason=None) if usage_observed else UsageDelta()
    second_usage = UsageDelta(input_tokens=3, output_tokens=2, total_tokens=5, reason=None)
    failure = provider_error(ModelFailureCategory.TRANSIENT_PROVIDER_FAILURE)
    failure.provider_usage = first_usage
    result = _invoke(
        context,
        repository,
        RecordingAdapter([
            failure,
            ModelAdapterResponse("recovered", actual_usage=second_usage.actual_usage(), provider_usage=second_usage),
        ]),
        retry=True,
    )

    assert result.output == "recovered"
    assert [(row.model_attempt_number, row.state) for row in repository.rows] == [
        (1, ModelAttemptState.UNKNOWN.value),
        (2, ModelAttemptState.COMPLETED.value),
    ]
    assert [row.usage_evidence.get("total_tokens") for row in repository.rows] == [3 if usage_observed else None, 5]
    assert repository.rows[0].usage_evidence["provider_usage"]["quality"] == ("ACTUAL" if usage_observed else "UNAVAILABLE")
    assert [attempt.provider_usage for attempt in result.attempts] == [first_usage, second_usage]
    assert context.budget_ledger.snapshot().committed_usage.model_calls == 2



def test_second_provider_failure_stays_fail_closed_after_retry_budget() -> None:
    context, _ = create_run_context(entry_agent_id="test")
    repository = _DurableRepository()

    with pytest.raises(ModelInvocationChainError):
        _invoke(
            context,
            repository,
            RecordingAdapter([
                provider_error(ModelFailureCategory.TRANSIENT_PROVIDER_FAILURE),
                provider_error(ModelFailureCategory.TRANSIENT_PROVIDER_FAILURE),
            ]),
            retry=True,
        )

    assert [row.state for row in repository.rows] == [
        ModelAttemptState.UNKNOWN.value,
        ModelAttemptState.UNKNOWN.value,
    ]


@pytest.mark.asyncio
async def test_production_planner_run_emitter_executes_before_step_aggregate() -> None:
    """Dynamic core_router planning must not require a Step durable row."""
    context, _ = create_run_context(entry_agent_id="core_router")
    repository = _DurableRepository()
    context.attach_durable_lease(
        SimpleNamespace(run_id=context.run_id, fencing_token=1)
    )
    context.attach_execution_repository(repository)
    ledger = BudgetLedger(RunBudget(), deadline_remaining=context.remaining_seconds)
    context.attach_budget_ledger(ledger)

    channel = RuntimeEventChannel(8, run_id=context.run_id)
    emitter = RunEventEmitter(
        run_id=context.run_id,
        trace_id=context.trace_id,
        channel=channel,
    )
    with tempfile.TemporaryDirectory() as directory:
        router = AgentRouter(
            ScriptedEvaluationLLMEngine(),
            MemoryManager(f"{directory}/memory.db"),
            agent_registry=_compiled_agent_registry(),
            orchestration_enabled=False,
        )
        output = await asyncio.to_thread(
            router.complete_planning_decision,
            "fixture_env_probe",
            run_context=context,
            event_emitter=emitter,
        )

    assert '"decision":"DELEGATE"' in output
    # The planner ran through the production AgentRouter/model provider, but
    # no Step-scoped durable attempt exists before dynamic plan initialization.
    assert repository.calls == []

    await channel.close()
    events = [event async for event in channel]
    assert [event.event_type.value for event in events] == [
        "MODEL_STARTED",
        "MODEL_COMPLETED",
    ]


def test_step_scoped_model_without_step_id_remains_fail_closed() -> None:
    context, _ = create_run_context(entry_agent_id="test")
    repository = _DurableRepository()
    adapter = RecordingAdapter([ModelAdapterResponse("must not run")])

    with pytest.raises(DurableModelLifecycleError):
        _invoke_with_emitter(
            context,
            repository,
            adapter,
            event_emitter=SimpleNamespace(),
        )

    assert adapter.calls == 0
    assert repository.calls == []


def _invoke_with_emitter(
    context,
    repository,
    adapter,
    *,
    event_emitter,
):
    context.attach_durable_lease(SimpleNamespace(run_id=context.run_id, fencing_token=1))
    context.attach_execution_repository(repository)
    ledger = BudgetLedger(RunBudget(), deadline_remaining=context.remaining_seconds)
    context.attach_budget_ledger(ledger)
    return ModelInvocationRouter().invoke(
        run_context=context,
        budget_ledger=ledger,
        routing_decision=routing(LOCAL),
        messages=({"role": "user", "content": "redacted"},),
        adapter_resolver=ModelAdapterResolver({LOCAL.profile_id: adapter}),
        circuit_breaker_registry=ModelCircuitBreakerRegistry(),
        token_estimate=1,
        max_tokens=8,
        event_emitter=event_emitter,
        async_submit=lambda coroutine: asyncio.run(coroutine),
    )


@pytest.mark.asyncio
async def test_worker_bridge_keeps_cancelled_attempt_evidence():
    from core.runtime.model_invocation import GeneratorModelAdapter

    class CancelledEngine:
        async def agenerate(self, messages, **kwargs):
            yield UsageDelta(input_tokens=2, output_tokens=3, total_tokens=5, reason=None)
            raise asyncio.CancelledError("provider read cancelled")

    context, _ = create_run_context(entry_agent_id="test")
    repository = _DurableRepository()
    channel = RuntimeEventChannel(8, run_id=context.run_id)
    emitter = RunEventEmitter(run_id=context.run_id, trace_id=context.trace_id, channel=channel)
    try:
        with pytest.raises(asyncio.CancelledError, match="provider read cancelled") as caught:
            await asyncio.to_thread(_invoke, context, repository, GeneratorModelAdapter(CancelledEngine()),
                retry=True, submit=emitter.submit_coroutine_from_worker)
        assert caught.value.provider_usage.total_tokens == 5
        assert repository.calls == [("start", 1), ("unknown", 1)]
        assert repository.rows[0].usage_evidence["total_tokens"] == 5
        snapshot = context.budget_ledger.snapshot()
        assert snapshot.committed_usage.model_calls == 1
        assert snapshot.active_reservation_count == 0
    finally:
        await channel.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("terminal", "shared"), [("cancel", False), ("deadline", False), ("cancel", True)])
async def test_durable_terminal_after_usage_keeps_attempt_and_settles_operation(clean_database, tmp_path, terminal, shared):
    import httpx
    from core.llm_engine import RemoteLLMEngine
    from core.runtime.model_invocation import GeneratorModelAdapter
    from tests.test_agent_loop_runtime import assembly

    reached = asyncio.Event()
    calls = 0

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"usage":{"prompt_tokens":2,"completion_tokens":3,"total_tokens":5}}\n\n'
            reached.set()
            await asyncio.Future()

    async def handle(request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, stream=Stream(), request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        engine = RemoteLLMEngine("https://example.test", "deepseek-flash", provider_kind="deepseek", client=client)
        factory, repo, _, _ = await assembly(clean_database, tmp_path, [], context_policy={"version": 2},
            context_model=GeneratorModelAdapter(engine))
        if shared:
            from core.runtime.runtime_factory import CoordinatedRuntimeFactory
            factory = CoordinatedRuntimeFactory(factory._router, factory._services,
                agent_registry=factory._agent_registry, execution_repository=repo, shared_run_budget=True)
        scope = await factory.create_run_scope("core_router", "public input", execution_policy="durable-agent-loop.v2",
            timeout_seconds=5 if terminal == "deadline" else 10, persist=False)
        task = asyncio.create_task(scope.execute())
        try:
            await asyncio.wait_for(reached.wait(), timeout=4)
            if terminal == "cancel":
                await repo.run_control.request_cancel(scope.run_id, "REQUEST_CANCELLED")
            result = await asyncio.wait_for(task, timeout=8)
            assert result.status.value == ("CANCELLED" if terminal == "cancel" else "FAILED")
            assert result.stop_reason.value == ("USER_CANCELLED" if terminal == "cancel" else "DEADLINE_EXCEEDED")
            image = await repo.load(scope.run_id)
            attempt, = image.models
            assert calls == 1 and attempt.state == "UNKNOWN" and attempt.result_binding is None
            assert attempt.usage_evidence["total_tokens"] == 5
            operation, = image.root.budget_operations.values()
            assert operation["state"] == "SETTLED"
            assert operation["source"] == ("ACTUAL" if shared else "ESTIMATED")
            if shared:
                assert operation["actual"]["total_tokens"] == 5
            assert image.root.budget_consumed["model_calls"] == 1
            assert not any(image.root.budget_reserved.values())
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await scope.close(abort=True)
