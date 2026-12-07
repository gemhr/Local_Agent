"""当前远程读取凭据绑定由后端 Run 范围驱动。"""
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from mcp.config import McpServerConfig, McpToolPolicyMapping
from mcp.errors import McpProtocolError
from mcp.remote_authorization import execution_credentials


@pytest.mark.asyncio
@pytest.mark.parametrize(("scope", "expected"), [
    (("alice", "workspace-a"), True),
    (("bob", "workspace-a"), False),
    (("alice", "workspace-b"), False),
    (None, False),
])
async def test_execution_secret_is_scoped(monkeypatch, scope, expected):
    monkeypatch.setenv("LOCAL_AGENT_MCP_READ_GRANTS",
                      '{"fixture/t/workspace-a/alice/read": ["LOCAL_AGENT_MCP_SECRET_CLIENT", "LOCAL_AGENT_MCP_SECRET_ALICE"]}')
    monkeypatch.setenv("LOCAL_AGENT_MCP_SECRET_ALICE", "execution-subject")
    monkeypatch.setenv("LOCAL_AGENT_MCP_SECRET_DISCOVERY", "discovery-subject")

    class Session:
        async def execute(self, statement):
            assert "workspace_agent_submissions.run_id" in str(statement)
            assert "users.disabled_at IS NULL" in str(statement)
            assert "space_members" in str(statement)
            value = None if scope is None else SimpleNamespace(
                owner_user_id=scope[0], space_id=scope[1], tenant_id="t",
            )
            return SimpleNamespace(one_or_none=lambda: value)

    @asynccontextmanager
    async def session():
        yield Session()

    ctx = SimpleNamespace(
        durable_execution_repository=SimpleNamespace(database=SimpleNamespace(session=session)),
        data=SimpleNamespace(identifiers=SimpleNamespace(run_id="persistent-run")),
    )
    cfg = McpServerConfig("fixture", "", endpoint="https://127.0.0.1/mcp",
                          discovery_credential_env=("LOCAL_AGENT_MCP_SECRET_CLIENT", "LOCAL_AGENT_MCP_SECRET_DISCOVERY"),
                          tools=(McpToolPolicyMapping("read", "read", "NONE", "READ_ONLY"),))
    if expected:
        assert (await execution_credentials(ctx, cfg, "read"))[1] == "LOCAL_AGENT_MCP_SECRET_ALICE"
        monkeypatch.setenv("LOCAL_AGENT_MCP_READ_GRANTS", "{}")
    with pytest.raises(McpProtocolError):
        await execution_credentials(ctx, cfg, "read")

