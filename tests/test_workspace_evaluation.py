"""评测跨服务接纳的部署绑定、Space 权限与故障语义。"""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from core.workspace.evaluation_client import EvaluationBinding, EvaluationBindings, EvaluationClient
from core.workspace.evaluation_http import _scope, _send
from core.workspace.service import WorkspaceError


def binding(**overrides):
    return EvaluationBinding(**({"tenant": "alpha", "space": uuid4(), "organization": uuid4(),
                                 "project": uuid4()} | overrides))


def test_binding_refuses_cross_tenant_organization_and_shared_project():
    first = binding()
    for duplicate in (
        binding(tenant="beta", organization=first.organization),
        binding(organization=first.organization, project=first.project),
        binding(space=first.space, organization=first.organization),
        binding(tenant=first.tenant),
    ):
        with pytest.raises(ValidationError):
            EvaluationBindings(bindings=[first, duplicate])


@pytest.mark.asyncio
async def test_scope_rechecks_membership_and_requires_management_for_writes():
    class Service:
        role = "MEMBER"

        async def get_space(self, principal, space):
            assert principal.tenant_id == "alpha"
            return SimpleNamespace(role=self.role)

    row = binding()
    service = Service()
    client = SimpleNamespace(bindings={(row.tenant, row.space): row})
    request = SimpleNamespace(query_params={}, app=SimpleNamespace(state=SimpleNamespace(
        workspace_service=service, evaluation_client=client,
    )))
    principal = SimpleNamespace(tenant_id=row.tenant)
    assert await _scope(request, principal, row.space) == (client, row, False)
    with pytest.raises(WorkspaceError, match="EVALUATION_ACCESS_DENIED"):
        await _scope(request, principal, row.space, write=True)
    service.role = "OWNER"
    assert await _scope(request, principal, row.space, write=True) == (client, row, True)
    with pytest.raises(WorkspaceError, match="EVALUATION_NOT_CONFIGURED"):
        await _scope(request, principal, uuid4())
    request.query_params = {"project_id": str(uuid4())}
    with pytest.raises(WorkspaceError, match="EVALUATION_INVALID_REQUEST"):
        await _scope(request, principal, row.space)


@pytest.mark.asyncio
async def test_timeout_write_unknown_without_automatic_retry(monkeypatch):
    row = binding()
    client = EvaluationClient("http://127.0.0.1:18811", b"x" * 32, [row])
    calls = []

    async def timeout(request, **kwargs):
        calls.append((request, kwargs))
        raise TimeoutError

    monkeypatch.setattr(client.http, "send", timeout)
    principal = SimpleNamespace(user_id=uuid4())
    command = uuid4()
    try:
        with pytest.raises(WorkspaceError, match="EVALUATION_SUBMISSION_UNKNOWN"):
            await client.send(principal, row, True, "POST", "/runs", body={}, command=command)
        assert len(calls) == 1
        actual, kwargs = calls[0]
        assert actual.headers["Idempotency-Key"] == str(command)
        assert kwargs["stream"]
        with pytest.raises(WorkspaceError, match="EVALUATION_UNAVAILABLE"):
            await client.send(principal, row, False, "GET", "/runs")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_disconnect_cancels_waiting_go_request():
    started, cancelled = asyncio.Event(), asyncio.Event()

    class Client:
        async def send(self, *args, **kwargs):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

    async def disconnected():
        await started.wait()
        return True

    request = SimpleNamespace(is_disconnected=disconnected, state=SimpleNamespace())
    with pytest.raises(WorkspaceError, match="EVALUATION_CLIENT_DISCONNECTED"):
        await _send(request, None, (Client(), None, False), "/runs")
    assert cancelled.is_set()

