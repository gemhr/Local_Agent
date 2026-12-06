"""会话交互状态与持久接纳使用同一个 Space/会话锁顺序。"""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.auth import AuthError
from core.runtime.approval import ApprovalStatus
from core.runtime.durable_approval import DurableApprovalService
from core.runtime.run_control import DurableRunControlService
from core.settings import Settings
from core.runtime.multi_agent_driver import MultiAgentDriver
from core.runtime.planning import ExecutionKind
from core.workspace.chat import WorkspaceChat
from core.workspace.service import WorkspaceError, WorkspaceService
from tests.test_stage6_wp2_ownership import _create_user, _principal
from tests.test_stage7_wp2_durable_hitl import _request


def test_direct_agent_preserves_session_history_without_semantic_records():
    bundle = SimpleNamespace(
        entry_agent_id="core_router", record_count=0, scoped_history=({"role": "user", "content": "prior"},),
    )
    driver = SimpleNamespace(_coordinator=SimpleNamespace(memory_context_bundle=bundle))
    step = SimpleNamespace(execution_kind=ExecutionKind.AGENT)
    plan = SimpleNamespace(steps=(step,))
    select_bundle = MultiAgentDriver._entry_direct_memory_bundle
    assert select_bundle(driver, plan=plan, plan_step=step, claim_agent_id="core_router") is bundle
    assert select_bundle(driver, plan=plan, plan_step=step, claim_agent_id="specialist") is None


@pytest.mark.asyncio
async def test_session_idle_activity_wake_and_concurrent_admission(clean_database, monkeypatch):
    monkeypatch.delenv("LOCAL_AGENT_SESSION_IDLE_TIMEOUT_SECONDS", raising=False)
    assert Settings.load().session_idle_timeout_seconds == 120
    tenant = "chat-session-test"
    user = await _create_user(clean_database, ("USER",), tenant_id=tenant)
    owner = _principal(user, "USER", tenant_id=tenant)
    outsider = _principal(await _create_user(clean_database, ("USER",), tenant_id=tenant), "USER", tenant_id=tenant)
    spaces = WorkspaceService(clean_database)
    space = (await spaces.create_team(owner, "Chat")).space.id
    await spaces.put_member(owner, space, outsider.user_id, "MEMBER")
    chat = WorkspaceChat(clean_database, 120)
    sid, other = uuid4(), uuid4()
    for session_id in (sid, other):
        await chat.create(owner, space, session_id, "Test")
    completed = datetime(2026, 12, 6, tzinfo=UTC)
    clock = completed + timedelta(seconds=10)
    pending = set()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock

    original_turns = chat._turns

    async def turns(session, session_id, **kwargs):
        saved = await original_turns(session, session_id, **kwargs)
        if saved or session_id == other:
            return saved
        if session_id in pending:
            return [{"status": "PENDING"}]
        return [{"status": "SUCCEEDED", "completed_at": completed}]

    from core.persistence.models import WorkspaceChatSessionRow
    async with clean_database.transaction() as session:
        row = await session.get(WorkspaceChatSessionRow, sid)
        row.last_activity_at = completed
    monkeypatch.setattr("core.workspace.chat.datetime", Clock)
    monkeypatch.setattr(chat, "_turns", turns)
    assert (await chat.state(owner, space, sid))["status"] == "ACTIVE"
    clock = completed + timedelta(seconds=100)
    await chat.state(owner, space, sid, action="activity")
    clock = completed + timedelta(seconds=121)
    assert (await chat.state(owner, space, sid))["status"] == "ACTIVE"
    clock = completed + timedelta(seconds=221)
    pending.add(sid)
    assert (await chat.state(owner, space, sid))["status"] == "ACTIVE"
    pending.clear()
    run = str(uuid4())
    results = await asyncio.gather(chat.state(owner, space, sid),
                                   chat.reserve(owner, space, sid, run, "blocked"),
                                   return_exceptions=True)
    assert results[0]["status"] == "SUSPENDED"
    assert isinstance(results[1], WorkspaceError) and results[1].code == "CHAT_SESSION_SUSPENDED"
    with pytest.raises(AuthError):
        await chat.state(outsider, space, sid, action="wake")
    assert (await chat.state(owner, space, other))["status"] == "ACTIVE"
    assert (await chat.state(owner, space, sid, action="wake"))["status"] == "ACTIVE"
    repeated = await chat.state(owner, space, sid, action="wake")
    assert repeated["idle_deadline"] == clock + timedelta(seconds=120)
    assert await chat.reserve(owner, space, sid, run, "accepted")
    assert not await chat.reserve(owner, space, sid, run, "accepted")
    assert (await chat.state(owner, space, sid))["turns"][0]["run_id"] == run


@pytest.mark.asyncio
async def test_durable_pending_tool_approval_prevents_chat_suspension(clean_database, monkeypatch):
    tenant = "chat-tool-approval"
    owner = _principal(await _create_user(clean_database, ("USER",), tenant_id=tenant), "USER", tenant_id=tenant)
    space = (await WorkspaceService(clean_database).create_team(owner, "Approval")).space.id
    sid, run = uuid4(), str(uuid4())
    chat = WorkspaceChat(clean_database, 120)
    await chat.create(owner, space, sid, "Tool approval")
    await chat.reserve(owner, space, sid, run, "wait for owner")
    await DurableRunControlService(clean_database).claim(run, "test-owner")
    approvals = DurableApprovalService(clean_database)
    request = _request(run)
    await approvals.create(request)
    future = datetime.now(UTC) + timedelta(seconds=121)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return future

    monkeypatch.setattr("core.workspace.chat.datetime", Clock)
    state = await chat.state(owner, space, sid)
    assert await approvals.status(request.approval_id) is ApprovalStatus.PENDING
    assert state["status"] == "ACTIVE" and state["idle_deadline"] is None
    assert state["turns"][0]["status"] == "PENDING"
