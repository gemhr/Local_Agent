import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from mcp.config import McpServerConfig, McpToolPolicyMapping
from mcp.discovery import discover_server
from mcp.errors import McpBoundaryError
from mcp.models import McpDiscoverySnapshot
from mcp.registration import build_mcp_registrations


@pytest.mark.asyncio
async def test_remote_stateless_discovery(monkeypatch):
    calls = []
    info = {"name": "fixture", "version": "1"}

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(req["method"])
            assert self.headers["Authorization"] in (
                "Bearer fixture-subject",
                "Bearer execution-subject",
            )
            if req["method"] == "tools/call":
                assert self.headers["Authorization"] == "Bearer execution-subject"
            if req["method"] == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            if req["method"] == "initialize":
                result = {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": info,
                }
            elif req["method"] == "tools/call":
                result = {"content": [{"type": "text", "text": "test result"}]}
            else:
                result = {
                    "tools": [
                        {
                            "name": "read_example",
                            "description": "example",
                            "inputSchema": {"type": "object"},
                        }
                    ]
                }
            body = json.dumps(
                {"jsonrpc": "2.0", "id": req["id"], "result": result}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/mcp"
            monkeypatch.setenv("LOCAL_AGENT_MCP_ALLOWED_ENDPOINTS", url)
            monkeypatch.setenv("LOCAL_AGENT_MCP_SECRET_CLIENT", "fixture-client")
            monkeypatch.setenv("LOCAL_AGENT_MCP_SECRET_SUBJECT", "fixture-subject")
            result = await discover_server(
                McpServerConfig(
                    "fixture",
                    "",
                    endpoint=url, deployment_id="trusted",
                    discovery_credential_env=(
                        "LOCAL_AGENT_MCP_SECRET_CLIENT",
                        "LOCAL_AGENT_MCP_SECRET_SUBJECT",
                    ),
                ),
                connect_timeout_seconds=2,
                request_timeout_seconds=2,
            )
            assert calls == ["initialize", "notifications/initialized", "tools/list"]
            assert result.client is not None
            try:
                from mcp.errors import McpProtocolError

                with pytest.raises(
                    McpProtocolError, match="remote_invocation_governance_required"
                ):
                    await result.client.call_tool("read_example", {}, 2)
                assert calls[-1] == "tools/list"

                async def authorized(*_):
                    return (
                        "LOCAL_AGENT_MCP_SECRET_CLIENT",
                        "LOCAL_AGENT_MCP_SECRET_EXEC",
                    )

                monkeypatch.setattr(
                    "mcp.remote_authorization.execution_credentials", authorized
                )
                monkeypatch.setenv("LOCAL_AGENT_MCP_SECRET_EXEC", "execution-subject")
                from mcp.models import McpToolDescriptor

                descriptor = McpToolDescriptor.from_protocol_payload(
                    "fixture",
                    {
                        "name": "read_example",
                        "description": "example",
                        "inputSchema": {"type": "object"},
                    },
                )
                with pytest.raises(
                    McpProtocolError, match="remote_tool_schema_changed"
                ):
                    await result.client.execute_read(
                        run_context=None,
                        remote_name="read_example",
                        schema_digest="a" * 64,
                        arguments={},
                        timeout=2,
                    )
                assert "tools/call" not in calls
                with pytest.raises(
                    McpProtocolError, match="remote_identity_parameter_forbidden"
                ):
                    await result.client.execute_read(
                        run_context=None,
                        remote_name="read_example",
                        schema_digest=descriptor.input_schema_digest,
                        arguments={"user_id": "forged"},
                        timeout=2,
                    )
                await result.client.execute_read(
                    run_context=None,
                    remote_name="read_example",
                    schema_digest=descriptor.input_schema_digest,
                    arguments={},
                    timeout=2,
                )
                assert calls[-1] == "tools/call"
                from types import SimpleNamespace
                from core.runtime.execution_aggregate import canonical_payload_digest

                async def revoked(name):
                    assert name == "local"
                    raise McpProtocolError("revoked")

                ref = dict(server="fixture", name="read_example", local="local",
                           schema=descriptor.input_schema_digest, description=canonical_payload_digest("example"))
                cfg = result.client.server_config
                ref.update(endpoint=canonical_payload_digest(url), deployment=cfg.asset_deployment("fixture", "1"))

                async def allow(name):
                    assert name == "local"

                run = SimpleNamespace(asset_guard=allow, asset_mcp={"local": ref})
                async def invoke():
                    await result.client.execute_read(run_context=run, remote_name="read_example",
                        schema_digest=descriptor.input_schema_digest, arguments={}, timeout=2)

                await invoke()
                assert calls.count("tools/call") == 2
                for name, version, deployment in (("replacement","1","trusted"), ("fixture","2","trusted"),
                                                   ("fixture","1","old"), ("fixture","1",None)):
                    info.update(name=name, version=version)
                    ref["deployment"] = cfg.asset_deployment("fixture", "1") if deployment else None
                    if deployment:
                        ref["deployment"]["id"] = deployment
                    with pytest.raises(McpProtocolError, match="remote_deployment_changed"):
                        await invoke()
                    assert calls.count("tools/call") == 2
                    print(name, version, deployment, "remote_deployment_changed additional calls=0")
                from dataclasses import replace
                taskmesh = replace(cfg, taskmesh_version="1")
                assert taskmesh.asset_deployment("taskmesh", "1")
                assert not taskmesh.asset_deployment("taskmesh", "2")
                assert not taskmesh.asset_deployment("replacement", "1")
                assert not cfg.asset_deployment("", "1")
                assert not cfg.asset_deployment("fixture", "unknown")
                ref["deployment"] = cfg.asset_deployment("fixture", "1")
                run.asset_guard = revoked
                for message in ("revoked", "remote_tool_schema_changed"):
                    with pytest.raises(McpProtocolError, match=message):
                        await result.client.execute_read(run_context=run, remote_name="read_example",
                            schema_digest=descriptor.input_schema_digest, arguments={}, timeout=2)
                    ref["description"] = canonical_payload_digest("changed")
                assert calls.count("tools/call") == 2
            finally:
                await result.client.close()
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.asyncio
async def test_two_remote_servers_isolate_name_credentials_and_failure(monkeypatch):
    observations = []

    class ReadService(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = request["method"]
            service = self.server.service
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            auth = self.headers.get("Authorization")
            if method == "tools/call":
                observations.append((service, auth))
                if auth != f"Bearer {service}-execution" or self.server.unavailable:
                    self.send_response(503)
                    self.end_headers()
                    return
                result = {"content": [{"type": "text", "text": service}]}
            elif method == "initialize":
                result = {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": service, "version": "1"},
                }
            else:
                result = {
                    "tools": [{"name": "read", "inputSchema": {"type": "object"}}]
                }
            body = json.dumps(
                {"jsonrpc": "2.0", "id": request["id"], "result": result}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with (
        ThreadingHTTPServer(("127.0.0.1", 0), ReadService) as first,
        ThreadingHTTPServer(("127.0.0.1", 0), ReadService) as second,
    ):
        threads, configurations, discovery = [], [], []
        for service, label in ((first, "first"), (second, "second")):
            service.service = label
            service.unavailable = False
            thread = Thread(target=service.serve_forever, daemon=True)
            thread.start()
            threads.append(thread)
            prefix = f"LOCAL_AGENT_MCP_SECRET_{label.upper()}"
            for name in ("CLIENT", "DISCOVERY", "EXECUTION"):
                monkeypatch.setenv(f"{prefix}_{name}", f"{label}-{name.lower()}")
            configurations.append(
                McpServerConfig(
                    label,
                    "",
                    endpoint=f"http://127.0.0.1:{service.server_port}/mcp",
                    discovery_credential_env=(
                        f"{prefix}_CLIENT",
                        f"{prefix}_DISCOVERY",
                    ),
                    tools=(
                        McpToolPolicyMapping(
                            "read",
                            f"{label}_read",
                            "NONE",
                            "READ_ONLY",
                            ("EXTERNAL_NETWORK", "DATA_EGRESS"),
                        ),
                    ),
                )
            )
        monkeypatch.setenv(
            "LOCAL_AGENT_MCP_ALLOWED_ENDPOINTS",
            " ".join(config.endpoint for config in configurations),
        )

        async def credentials(_, config, __):
            prefix = f"LOCAL_AGENT_MCP_SECRET_{config.server_id.upper()}"
            return f"{prefix}_CLIENT", f"{prefix}_EXECUTION"

        monkeypatch.setattr(
            "mcp.remote_authorization.execution_credentials", credentials
        )
        try:
            for config in configurations:
                discovery.append(
                    await discover_server(
                        config, connect_timeout_seconds=2, request_timeout_seconds=2
                    )
                )
            sessions = {
                outcome.result.server_id: outcome.client for outcome in discovery
            }
            registered = build_mcp_registrations(
                snapshot=McpDiscoverySnapshot(
                    tuple(outcome.result for outcome in discovery)
                ),
                configs=tuple(configurations),
                session_resolver_factory=lambda key: lambda: sessions[key],
                existing_tool_names=frozenset(),
                request_timeout_seconds=2,
            )
            assert [row.registrations[0].descriptor.name for row in registered] == [
                "first_read",
                "second_read",
            ]

            async def call(index):
                outcome = discovery[index]
                (tool,) = outcome.result.tools
                return await outcome.client.execute_read(
                    run_context=None,
                    remote_name="read",
                    schema_digest=tool.input_schema_digest,
                    arguments={},
                    timeout=2,
                )

            assert (await call(0)).text_parts == ("first",)
            first.unavailable = True
            with pytest.raises(McpBoundaryError):
                await call(0)
            assert (await call(1)).text_parts == ("second",)
            assert observations == [
                ("first", "Bearer first-execution"),
                ("first", "Bearer first-execution"),
                ("second", "Bearer second-execution"),
            ]
        finally:
            for outcome in discovery:
                if outcome.client is not None:
                    await outcome.client.close()
            first.shutdown()
            second.shutdown()
            for thread in threads:
                thread.join()
