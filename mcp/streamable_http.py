"""受信运维配置的 Streamable HTTP 发现连接。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import ipaddress
import os
import re

import httpx

from mcp.client import StdioMcpClient
from mcp.errors import (
    McpProtocolError,
    McpTransportClosedError,
    McpTransportTimeoutError,
)

_LIMIT = 256 * 1024


class StreamableHttpDiscoveryClient(StdioMcpClient):
    """复用 JSON-RPC 握手及分页，仅开放经审计的发现消息。"""

    _accepted_methods = frozenset(
        {"initialize", "notifications/initialized", "tools/list"}
    )

    @property
    def server_config(self):
        return self._server_config

    async def execute_read(
        self, *, run_context, remote_name, schema_digest, arguments, timeout
    ):
        """每次调用重新验证持久的 Run 归属，发现凭据不参与执行。"""
        if not self._server_config.enabled or self.closed or self.broken:
            raise McpTransportClosedError("remote_server_unavailable")
        if {"authorization", "user_id", "workspace_id", "operator_id", "role"} & {
            k.lower() for k in arguments
        }:
            raise McpProtocolError("remote_identity_parameter_forbidden")
        try:
            return await self._execute_read(
                run_context, remote_name, schema_digest, arguments, timeout
            )
        except TimeoutError:
            raise McpTransportTimeoutError("remote_read_timeout") from None

    async def _execute_read(
        self, run_context, remote_name, schema_digest, arguments, timeout
    ):
        from mcp.remote_authorization import execution_credentials

        async with asyncio.timeout(timeout):
            refs = await execution_credentials(
                run_context, self._server_config, remote_name
            )

            guard = getattr(run_context, "asset_guard", None)
            expected = None
            if guard:
                expected = next((v for v in run_context.asset_mcp.values()
                                 if v["server"] == self._server_config.server_id and v["name"] == remote_name), None)
                if not expected or expected["schema"] != schema_digest:
                    raise McpProtocolError("remote_asset_unbound")

            async def check_current_grant():
                current = await execution_credentials(
                    run_context, self._server_config, remote_name
                )
                if current != refs:
                    raise McpProtocolError("remote_execution_grant_changed")

                if guard:
                    await guard(expected["local"])

            return await self._call_authorized(
                remote_name,
                schema_digest,
                arguments,
                refs,
                timeout,
                before_call=check_current_grant, expected=expected,
            )

    async def _call_authorized(
        self, remote_name, schema_digest, arguments, refs, timeout, *, before_call=None, expected=None
    ):
        if not self._server_config.enabled or self.closed or self.broken:
            raise McpTransportClosedError("remote_server_unavailable")
        cfg = replace(self._server_config, discovery_credential_env=refs)
        async with self._slots:
            client = _AuthorizedCallClient(
                server_config=cfg,
                connect_timeout_seconds=timeout,
                request_timeout_seconds=timeout,
            )
            try:
                info = await client.initialize()
                if cfg.taskmesh_version and (
                    info.server_name != "taskmesh"
                    or info.server_version != cfg.taskmesh_version
                ):
                    raise McpProtocolError("taskmesh_version_changed")
                if expected is not None:
                    from core.runtime.execution_aggregate import canonical_payload_digest
                    identity = cfg.asset_deployment(info.server_name, info.server_version)
                    if (not identity or identity != expected.get("deployment")
                            or expected.get("endpoint") != canonical_payload_digest(cfg.endpoint)):
                        raise McpProtocolError("remote_deployment_changed")
                descriptors = await client.list_tools()
                if not any(
                    d.remote_name == remote_name
                    and d.input_schema_digest == schema_digest
                    and (not expected or canonical_payload_digest(d.description) == expected["description"])
                    for d in descriptors
                ):
                    raise McpProtocolError("remote_tool_schema_changed")
                if before_call is not None:
                    await before_call()
                return await client.call_tool(remote_name, arguments, timeout)
            finally:
                await client.close()

    async def _spawn(self) -> None:
        cfg = self._server_config
        if (
            cfg.endpoint is None
            or cfg.endpoint
            not in os.environ.get("LOCAL_AGENT_MCP_ALLOWED_ENDPOINTS", "").split()
        ):
            raise McpTransportClosedError("endpoint_not_allowlisted")
        try:
            url = httpx.URL(cfg.endpoint)
            target = ipaddress.ip_address(url.host)
        except (ValueError, httpx.InvalidURL):
            raise McpTransportClosedError("endpoint_requires_literal_address") from None
        if (
            target.is_multicast
            or target.is_unspecified
            or target.is_link_local
            or target.is_reserved
            or getattr(target, "ipv4_mapped", None) is not None
            or url.username
            or url.password
            or url.query
            or url.fragment
            or (
                url.scheme != "https"
                and not (url.scheme == "http" and target.is_loopback)
            )
        ):
            raise McpTransportClosedError("endpoint_invalid")
        # 不经过环境代理，不跟随重定向。数字地址使 DNS 重绑定无效。
        headers = {}
        if cfg.discovery_credential_env:
            client, subject = (
                os.environ.get(ref, "") for ref in cfg.discovery_credential_env
            )
            if any(
                not value or not re.fullmatch(r"[!-~]{1,4096}", value)
                for value in (client, subject)
            ):
                raise McpTransportClosedError(
                    "remote_discovery_credentials_unavailable"
                )
            headers = {
                "X-TaskMesh-Client": client,
                "Authorization": f"Bearer {subject}",
            }
        self._http = httpx.AsyncClient(
            trust_env=False, follow_redirects=False, headers=headers
        )
        self._session_id = None
        self._slots = asyncio.Semaphore(cfg.max_in_flight)

    async def _send(self, message: dict) -> None:
        if self.closed or self.broken:
            raise McpTransportClosedError("connection_not_open")
        method = message.get("method")
        if method not in self._accepted_methods:
            raise McpProtocolError("remote_invocation_governance_required")
        headers = {"Accept": "application/json, text/event-stream"}
        if method != "initialize":
            headers["MCP-Protocol-Version"] = "2025-06-18"
            if self._session_id:
                headers["Mcp-Session-Id"] = self._session_id
        timeout = (
            self._connect_timeout_seconds
            if method == "initialize"
            else self._request_timeout_seconds
        )
        try:
            async with asyncio.timeout(timeout), self._slots:
                async with self._http.stream(
                    "POST", self._server_config.endpoint, json=message, headers=headers
                ) as res:
                    # TaskMesh WP1 的 Go SDK 在无状态模式仍为 initialize 生成
                    # advisory ID，无服务端会话可恢复。其余目标保持当前兼容边界。
                    session_id = res.headers.get("Mcp-Session-Id")
                    if session_id:
                        if not (
                            method == "initialize"
                            and self._server_config.taskmesh_version
                            and re.fullmatch(r"[!-~]{1,256}", session_id)
                        ):
                            raise McpProtocolError(
                                "remote_stateful_session_unsupported"
                            )
                        self._session_id = session_id
                    if "id" not in message and res.status_code == 202:
                        return
                    if res.status_code != 200:
                        raise McpTransportClosedError("remote_http_rejected")
                    if (
                        res.headers.get("content-type", "").split(";")[0]
                        != "application/json"
                    ):
                        raise McpProtocolError("remote_json_response_required")
                    body = bytearray()
                    async for chunk in res.aiter_bytes(chunk_size=8192):
                        body.extend(chunk)
                        if len(body) > _LIMIT:
                            raise McpProtocolError("remote_response_too_large")
                    self._handle_line(bytes(body))
        except (httpx.TimeoutException, TimeoutError):
            raise McpTransportTimeoutError("remote_http_timeout") from None
        except httpx.HTTPError:
            raise McpTransportClosedError("remote_http_unavailable") from None

    async def close(self, timeout: float = 3.0) -> bool:
        closed = await super().close(timeout)
        http = getattr(self, "_http", None)
        if http is not None:
            async with asyncio.timeout(timeout):
                await http.aclose()
        return closed


class _AuthorizedCallClient(StreamableHttpDiscoveryClient):
    _accepted_methods = StreamableHttpDiscoveryClient._accepted_methods | {"tools/call"}
