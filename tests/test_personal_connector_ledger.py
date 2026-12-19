"""端侧台账重建后重发结果，始终使用原执行身份。"""

from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from core.agent_platform.personal_connector import PersonalConnector
from core.agent_platform.personal_connector_ledger import ConnectorLedger, open_ledger
from core.agent_platform.runtime_adapter import RuntimeAdapterError
from core.runtime.execution_aggregate import canonical_payload_digest
from core.runtime.state import RunStatus, StopReason
from core.workspace.personal_runtime_protocol import Delivery


@pytest.mark.asyncio
async def test_result_ack_lost_and_connector_restart_never_repeat_prompt(tmp_path):
    path = tmp_path / "device.sqlite"
    request = {"harness": "OPENCODE", "text": "hello"}
    start = Delivery(
        id=uuid4(), operation_id=uuid4(), run_id=uuid4(), generation=1, revision=2, kind="START",
        deadline=datetime.now(UTC) + timedelta(seconds=60), digest=canonical_payload_digest(request), request=request,
    )
    sent = []

    async def lost_ack(_, event, payload):
        sent.append((event, payload))
        if event == "result":
            raise httpx.ReadError("simulated lost result ACK")

    with closing(sqlite3.connect(path)) as database:
        ledger = ConnectorLedger(database)
        ledger.receive(start)
        ledger.session_intent(start.operation_id)
        ledger.bind(start.operation_id, "ses_original", "msg_original")
        ledger.prompt_intent(start.operation_id)
        connector = PersonalConnector(SimpleNamespace(receipt=lost_ack), None, ledger, "fixture")
        result = replace(
            connector._identity(start), status=RunStatus.SUCCEEDED, stop_reason=StopReason.COMPLETED,
            output="confirmed", external_assistant_id="msg_originalassistant",
        )
        with pytest.raises(httpx.ReadError):
            await connector._store_result(start, ledger.get(start.operation_id), result)

    async def recorded(_, event, payload):
        sent.append((event, payload))

    with closing(sqlite3.connect(path)) as database:
        ledger = ConnectorLedger(database)
        connector = PersonalConnector(SimpleNamespace(receipt=recorded), None, ledger, "fixture")
        connector.presence = SimpleNamespace(generation=2, revision=2)
        query = start.model_copy(update={"id": uuid4(), "kind": "QUERY", "request": None, "generation": 2})
        await connector._handle(query)
        assert [event for event, _ in sent] == ["result", "ack", "result"]
        assert sent[0][1]["result_digest"] == sent[-1][1]["result_digest"]
        assert sent[0][1]["delivery_id"] != sent[-1][1]["delivery_id"]
        assert ledger.get(start.operation_id)["settled"]
        with pytest.raises(RuntimeError, match="PERSONAL_RUNTIME_LEDGER_DIGEST_CONFLICT"):
            ledger.receive(query.model_copy(update={"digest": "a" * 64}))


@pytest.mark.asyncio
async def test_prompt_intent_survives_restart_and_blocks_other_task(tmp_path):
    path = tmp_path / "device.sqlite"
    start = Delivery(
        id=uuid4(), operation_id=uuid4(), run_id=uuid4(), generation=1, revision=2, kind="START",
        deadline=datetime.now(UTC) + timedelta(seconds=60), digest="a" * 64, request={"text": "ambiguous"},
    )
    with closing(sqlite3.connect(path)) as database:
        ledger = ConnectorLedger(database)
        ledger.receive(start)
        ledger.session_intent(start.operation_id)
        ledger.bind(start.operation_id, "ses_original", "msg_original")
        ledger.prompt_intent(start.operation_id)

    observed = []

    async def reread(_, session, message, **__):
        observed.append((session, message))
        raise RuntimeAdapterError("OPENCODE_RESULT_UNKNOWN", "")

    async def receipt(_, event, __):
        observed.append(event)

    with closing(sqlite3.connect(path)) as database:
        ledger = ConnectorLedger(database)
        assert ledger.occupied(uuid4())
        connector = PersonalConnector(SimpleNamespace(receipt=receipt), SimpleNamespace(_message_result=reread), ledger, "fixture")
        connector.presence = SimpleNamespace(generation=2, revision=2)
        query = start.model_copy(update={"id": uuid4(), "kind": "QUERY", "request": None, "generation": 2})
        await connector._handle(query)
    assert observed == ["ack", ("ses_original", "msg_original"), "unknown"]


def test_workspace_lock_is_exclusive(tmp_path, monkeypatch):
    monkeypatch.setattr("core.agent_platform.personal_connector_ledger.Path.home", lambda: tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with open_ledger(workspace):
        with pytest.raises(RuntimeError, match="PERSONAL_RUNTIME_WORKSPACE_BUSY"), open_ledger(workspace):
            pytest.fail("second Connector acquired the workspace")
    with open_ledger(workspace):
        pass
