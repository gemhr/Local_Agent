"""TaskMesh WP1 业务身份、审批绑定与持久对账。"""

import asyncio
from dataclasses import asdict, replace
from datetime import UTC, datetime
import json
import os
import re

from sqlalchemy import select

from core.persistence.models import (
    DurableApprovalRow,
    DurableToolInvocationRow,
    DurableToolExecutionClaimRow,
    RuntimeRunExecutionRow,
)
from core.runtime.tool_contract import (
    RetryDisposition,
    ToolExecutionResult,
    ToolExecutionStatus,
    ToolInvocation,
    ToolOutput,
    ToolSideEffectState,
    canonical_json_digest,
    safe_key_digest,
    thaw_json,
)
from core.runtime.tool_idempotency import (
    DurableToolInvocationService,
    ProviderReconciliationEvidence,
    ProviderReconciliationResult,
)
from mcp.config import TASKMESH_JOB_TOOLS, TASKMESH_WRITE_TOOLS
from mcp.errors import McpProtocolError
from mcp.remote_authorization import execution_grant

_ARGUMENTS = {
    "submit_job": frozenset(
        {"resource_id", "capability", "version", "cases", "priority"}
    ),
    "stop_job": frozenset({"job_id", "reason"}),
    "get_job_status": frozenset({"job_id"}),
    "get_case_results": frozenset(
        {"job_id", "unit_id", "attempt_id", "after", "limit"}
    ),
}


def model_schema(schema, remote_name):
    allowed = _ARGUMENTS[remote_name]
    properties = schema.get("properties")
    required = schema.get("required")
    if not isinstance(properties, dict) or not isinstance(required, list):
        raise McpProtocolError("taskmesh_schema_invalid")
    return {
        **schema,
        "properties": {
            key: value for key, value in properties.items() if key in allowed
        },
        "required": [key for key in required if key in allowed],
        "additionalProperties": False,
    }


def validate_arguments(name, arguments):
    if (
        set(arguments) - _ARGUMENTS[name]
        or len(
            json.dumps(arguments, ensure_ascii=False, allow_nan=False).encode("utf-8")
        )
        > 32 * 1024
    ):
        raise McpProtocolError("taskmesh_argument_forbidden")


def operation_id(run_id, invocation_id):
    return "agentcore-" + canonical_json_digest([run_id, invocation_id])


async def _authorization(database, run_id, config, name):
    scope, refs = await execution_grant(
        database,
        run_id,
        config,
        name,
        write=name in TASKMESH_WRITE_TOOLS,
    )
    credentials = tuple(os.environ.get(ref, "") for ref in refs)
    if any(not re.fullmatch(r"[!-~]{1,4096}", value) for value in credentials):
        raise McpProtocolError("remote_execution_credentials_unavailable")
    return scope, refs, safe_key_digest(credentials[1]), safe_key_digest(credentials[0])


async def _submitted_operation(database, config, scope, subject, job_id):
    row = DurableToolInvocationRow
    remote = row.remote_operation
    async with database.session() as session:
        result = await session.execute(
            select(remote["operation_id"].as_string())
            .where(
                row.state == "COMMITTED",
                remote["tool"].as_string() == "submit_job",
                remote["server"].as_string() == config.server_id,
                remote["endpoint_digest"].as_string()
                == safe_key_digest(config.endpoint),
                remote["subject_digest"].as_string() == subject,
                remote["external_job_id"].as_string() == str(job_id),
                *(
                    remote["scope"][key].as_string() == scope[key]
                    for key in ("tenant_id", "space_id", "user_id")
                ),
            )
            .limit(1)
        )
        original = result.scalar_one_or_none()
    if not original:
        raise McpProtocolError("taskmesh_job_binding_not_found")
    return original


async def _binding(database, run_id, invocation, config, name, schema_digest):
    arguments = thaw_json(invocation.arguments)
    validate_arguments(name, arguments)
    scope, refs, subject, client_digest = await _authorization(
        database, run_id, config, name
    )
    if name in TASKMESH_WRITE_TOOLS:
        async with database.session() as session:
            root = await session.get(RuntimeRunExecutionRow, run_id)
            if (
                root is None
                or root.status != "ACTIVE"
                or not root.recovery_supported
                or root.execution_policy
                not in {"durable-agent-loop.v1", "durable-agent-loop.v2"}
            ):
                raise McpProtocolError("taskmesh_write_requires_recoverable_run")
    payload = {
        "run_id": run_id,
        "scope": scope,
        "server": config.server_id,
        "endpoint_digest": safe_key_digest(config.endpoint),
        "deployment_version": config.taskmesh_version,
        "policy": canonical_json_digest(asdict(config.tool_mapping_for(name))),
        "schema_digest": schema_digest,
        "tool": name,
        "subject_digest": subject,
        "client_digest": client_digest,
        "grant_digest": canonical_json_digest(refs),
        "arguments": arguments,
        "operation_id": operation_id(run_id, invocation.invocation_id),
    }
    if name in TASKMESH_JOB_TOOLS:
        payload["submission_operation_id"] = await _submitted_operation(
            database,
            config,
            scope,
            subject,
            arguments["job_id"],
        )
    return payload, refs


async def bind_approval(run_context, invocation, config, name, schema_digest):
    repository = run_context.durable_execution_repository
    if repository is None or run_context.durable_lease is None:
        raise McpProtocolError("remote_run_scope_unknown")
    payload, _ = await _binding(
        repository.database, run_context.run_id, invocation, config, name, schema_digest
    )
    return replace(invocation, idempotency_key=canonical_json_digest(payload))


def _wire_arguments(payload):
    arguments = dict(payload["arguments"])
    if payload["tool"] in TASKMESH_WRITE_TOOLS:
        arguments["operation_id"] = payload["operation_id"]
    if payload["tool"] in TASKMESH_JOB_TOOLS:
        arguments["submission_operation_id"] = payload["submission_operation_id"]
    return arguments


def submitted_job_id(content):
    job_id = json.loads(content)["data"]["job_id"]
    if type(job_id) is not int or job_id <= 0:
        raise ValueError("TaskMesh Job ID 无效")
    return job_id


def _check_result(result, name):
    if result.is_error or result.has_unsupported_content or len(result.text_parts) != 1:
        raise McpProtocolError("taskmesh_mutation_outcome_unknown")
    try:
        reply = json.loads(result.text_parts[0])
        valid = reply["state"] in {"ACCEPTED", "OK"}
        if name == "submit_job":
            submitted_job_id(result.text_parts[0])
    except (ValueError, KeyError, TypeError, RecursionError):
        valid = False
    if not valid:
        raise McpProtocolError("taskmesh_mutation_outcome_unknown")


async def execute(
    client, invocation, context, name, schema_digest, timeout, output_limit
):
    run_context = context.run_context
    repository = run_context.durable_execution_repository
    lease = run_context.durable_lease
    if repository is None or lease is None:
        raise McpProtocolError("remote_run_scope_unknown")
    database = repository.database
    config = client.server_config
    async with asyncio.timeout(timeout):
        payload, refs = await _binding(
            database, run_context.run_id, invocation, config, name, schema_digest
        )

        async def before_call():
            current, current_refs = await _binding(
                database, run_context.run_id, invocation, config, name, schema_digest
            )
            if current != payload or current_refs != refs:
                raise McpProtocolError("taskmesh_authorization_changed")
            if name in TASKMESH_WRITE_TOOLS:
                if invocation.idempotency_key != canonical_json_digest(payload):
                    raise McpProtocolError("taskmesh_approval_binding_mismatch")
                persisted = await DurableToolInvocationService(
                    database
                ).persist_remote_operation(
                    lease=lease,
                    invocation=invocation,
                    operation=payload,
                )
                if not persisted:
                    raise McpProtocolError("taskmesh_approval_claim_required")
                context.before_side_effect()
            else:
                context.raise_if_cancelled()

        result = await client._call_authorized(
            name,
            schema_digest,
            _wire_arguments(payload),
            refs,
            timeout,
            before_call=before_call,
        )
        _raise_known_rejection(result)
        if name in TASKMESH_WRITE_TOOLS:
            _check_result(result, name)
            if len(result.text_parts[0].encode("utf-8")) > output_limit:
                raise McpProtocolError("taskmesh_result_exceeds_limit")
        return result, payload["operation_id"]


def _raise_known_rejection(result):
    from core.runtime.tool_adapters import ToolAdapterInvocationError
    from core.runtime.tool_contract import ToolErrorCategory

    if (
        not result.is_error
        or result.has_unsupported_content
        or len(result.text_parts) != 1
    ):
        return
    try:
        state = json.loads(result.text_parts[0])["state"]
    except (ValueError, TypeError, KeyError, RecursionError):
        return
    if state in ("FORBIDDEN", "INVALID", "NOT_FOUND", "OVERLOADED"):
        raise ToolAdapterInvocationError(
            category=ToolErrorCategory.OUTPUT_INVALID,
            safe_error_code=f"TASKMESH_{state}",
            safe_message="TaskMesh 拒绝了当前写请求。",
            side_effect_state=ToolSideEffectState.NOT_STARTED,
            side_effect_state_authoritative=True,
        )


async def reconcile(
    client, record, *, lease, database, name, schema_digest, timeout, output_limit
):
    """仅按已持久化的 TaskMesh 幂等合同对账，重新验证当前授权。"""
    row_type = DurableToolInvocationRow
    async with database.session() as session:
        row = await session.get(row_type, record.invocation_id)
        operation = row.remote_operation
    if not operation:
        return ProviderReconciliationResult.UNKNOWN
    config = client.server_config
    invocation = ToolInvocation.create(
        invocation_id=record.invocation_id,
        tool_name=record.tool_name,
        arguments=operation["arguments"],
    )
    async with asyncio.timeout(timeout):
        current, refs = await _binding(
            database, lease.run_id, invocation, config, name, schema_digest
        )
        if current != operation or record.idempotency_key_digest != safe_key_digest(
            canonical_json_digest(current)
        ):
            return ProviderReconciliationResult.UNKNOWN

        async def before_call():
            latest, latest_refs = await _binding(
                database, lease.run_id, invocation, config, name, schema_digest
            )
            if latest != current or latest_refs != refs:
                raise McpProtocolError("taskmesh_authorization_changed")
            async with database.transaction() as session:
                control = await DurableToolInvocationService._lock_current_lease(
                    session, lease
                )
                row = await session.get(
                    row_type, record.invocation_id, with_for_update=True
                )
                approval = await session.get(DurableApprovalRow, row.approval_id)
                claim = await session.get(
                    DurableToolExecutionClaimRow, row.execution_claim_id
                )
                if (
                    control.cancel_requested_at is not None
                    or row.state != "UNKNOWN"
                    or row.remote_operation != current
                    or row.owner_id != lease.owner_id
                    or row.fencing_token != lease.fencing_token
                    or approval is None
                    or approval.state != "APPROVED"
                    or claim is None
                    or row.invocation_binding_digest
                    != approval.invocation_binding_digest
                    or row.invocation_binding_digest != claim.invocation_binding_digest
                ):
                    raise McpProtocolError("taskmesh_reconciliation_claim_required")

        result = await client._call_authorized(
            name,
            schema_digest,
            _wire_arguments(current),
            refs,
            timeout,
            before_call=before_call,
        )
        _check_result(result, name)
    content = result.text_parts[0]
    size = len(content.encode("utf-8"))
    if size > output_limit:
        return ProviderReconciliationResult.UNKNOWN
    now = datetime.now(UTC)
    return ProviderReconciliationEvidence(
        ProviderReconciliationResult.COMMITTED,
        ToolExecutionResult(
            invocation_id=record.invocation_id,
            attempt_id=record.invocation_id + "-reconciled",
            tool_name=record.tool_name,
            status=ToolExecutionStatus.SUCCEEDED,
            output=ToolOutput(
                "text/plain", content, size, size, False, safe_key_digest(content)
            ),
            safe_summary="已核对 TaskMesh 操作结果。",
            side_effect_state=ToolSideEffectState.COMMITTED,
            idempotency_replayed=True,
            retry_disposition=RetryDisposition.UNSAFE,
            resource_key_digest=None,
            started_at=now,
            completed_at=now,
            duration_ms=0,
        ),
    )
