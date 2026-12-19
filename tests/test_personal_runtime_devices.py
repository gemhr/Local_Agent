"""个人 Runtime 设备的 PostgreSQL 授权与连接代际测试。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
import ssl
from threading import Thread
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from sqlalchemy import func, select

import server
from core.auth import AuthError
from core.persistence.models import PersonalRuntimeDeviceRow, WorkspaceAgentSubmissionRow
from core.settings import Settings, SettingsValidationError
from core.workspace.configuration import WorkspaceConfiguration
from core.workspace.contracts import AgentConfig, AgentTask, AgentUpdate
from core.workspace.evaluation_execution import _freeze_agent
from core.workspace.personal_runtime_client import PersonalRuntimeClient
from core.workspace.personal_runtime_devices import PersonalRuntimeDevices
from core.workspace.service import WorkspaceError, WorkspaceService
from core.workspace.tasks import WorkspaceTasks
from tests.test_stage6_wp2_ownership import _create_user, _principal


def test_personal_dsh_image_and_company_cloud_require_trusted_config(monkeypatch):
    monkeypatch.setenv("LOCAL_AGENT_PERSONAL_DSH_IMAGE", "untrusted-tag")
    with pytest.raises(SettingsValidationError, match="INVALID_IMAGE_DIGEST"):
        Settings.load()
    monkeypatch.setenv("LOCAL_AGENT_PERSONAL_DSH_IMAGE", "sha256:" + "a" * 64)
    monkeypatch.setenv("STAGE31_TEST_OPENCODE_PASSWORD", "fixture-only")
    target = {
        "instance_id": "cloud-fixture", "deployment": "LOCAL", "base_url": "http://127.0.0.1:4096",
        "workspace": "/workspace", "password_env": "STAGE31_TEST_OPENCODE_PASSWORD", "company_cloud": True,
    }
    monkeypatch.setenv("LOCAL_AGENT_OPENCODE_INSTANCES", json.dumps([target]))
    with pytest.raises(SettingsValidationError, match="INVALID_COMPANY_CLOUD_TARGET"):
        Settings.load()
    target.update(deployment="MANAGED", base_url="https://runtime.example")
    monkeypatch.setenv("LOCAL_AGENT_OPENCODE_INSTANCES", json.dumps([target]))
    settings = Settings.load()
    assert settings.personal_dsh_image == "sha256:" + "a" * 64 and settings.opencode_instances[0].company_cloud


async def _account(database, role):
    principal = _principal(await _create_user(database, (role,)), role)
    (access,) = await WorkspaceService(database).list_spaces(principal)
    return principal, access.space.id


@pytest.mark.asyncio
async def test_concurrent_pairing_expiry_and_owner_only_management(clean_database):
    devices = PersonalRuntimeDevices(clean_database)
    owner, space = await _account(clean_database, "USER")
    admin, other_space = await _account(clean_database, "ADMIN")
    first = await devices.create(owner, space, "first", "OPENCODE")
    second = await devices.create(admin, other_space, "second", "DSH")
    first_id = first["device"]["id"]
    first_pairing = "Bearer " + first["pairing_code"]
    second_pairing = "Bearer " + second["pairing_code"]

    with pytest.raises(WorkspaceError, match="PERSONAL_RUNTIME_DEVICE_UNAVAILABLE"):
        await devices.manage(owner, space, first_id, "enable")
    with pytest.raises(AuthError):
        await devices.manage(admin, other_space, first_id, "enable")
    with pytest.raises(AuthError):
        await devices.list(admin, space)
    with pytest.raises(AuthError):
        await devices.list(replace(owner, principal_kind="SERVICE"), space)
    team = await WorkspaceService(clean_database).create_team(owner, "shared")
    with pytest.raises(AuthError):
        await devices.create(owner, team.space.id, "shared", "OPENCODE")
    with pytest.raises(AuthError):
        await devices.pair(first_pairing, "DSH")

    results = await asyncio.gather(
        devices.pair(first_pairing, "OPENCODE"), devices.pair(first_pairing, "OPENCODE"), return_exceptions=True,
    )
    paired, = [result for result in results if isinstance(result, dict)]
    rejected, = [result for result in results if isinstance(result, AuthError)]
    assert paired["device_id"] == first_id and rejected.code == "PERSONAL_RUNTIME_INVALID_CREDENTIAL"
    second_device = await devices.pair(second_pairing, "DSH")
    assert second_device["device_id"] != first_id

    expired = await devices.manage(admin, other_space, second_device["device_id"], "rotate")
    async with clean_database.transaction() as session:
        row = await session.get(PersonalRuntimeDeviceRow, second_device["device_id"])
        row.pair_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    with pytest.raises(AuthError):
        await devices.pair("Bearer " + expired["pairing_code"], "DSH")
    assert [row["id"] for row in await devices.list(owner, space)] == [first_id]


@pytest.mark.asyncio
async def test_connector_http_validation_fencing_and_revocation(clean_database, monkeypatch):
    devices = PersonalRuntimeDevices(clean_database)
    owner, space = await _account(clean_database, "USER")
    pairing = await devices.create(owner, space, "device", "OPENCODE")
    device_id = pairing["device"]["id"]
    monkeypatch.setattr(server.app.state, "personal_runtime_devices", devices, raising=False)

    class Limiter:
        allowed = True

        async def check(self, domain):
            assert domain.startswith("personal-runtime:")
            return SimpleNamespace(allowed=self.allowed)

    ingress = Limiter()
    monkeypatch.setattr(server.app.state, "connector_ingress_limiter", ingress, raising=False)
    monkeypatch.setattr(server.app.state, "connector_identity_limiter", Limiter(), raising=False)
    transport = httpx.ASGITransport(app=server.app)
    pair_headers = {"Authorization": "Bearer " + pairing["pairing_code"]}
    async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
        response = await client.post("http://test/connector/v1/pair", json={"harness": "OPENCODE"}, headers=pair_headers)
        assert response.status_code == 400
        response = await client.post("/connector/v1/pair", json={"harness": "OPENCODE", "owner": "fake"}, headers=pair_headers)
        assert response.status_code == 422 and "fake" not in response.text
        response = await client.post("/connector/v1/pair", json={"harness": "x" * 1024}, headers=pair_headers)
        assert response.status_code == 413
        response = await client.post("/connector/v1/pair", json={"harness": "OPENCODE"}, headers=pair_headers)
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        auth = {"Authorization": "Bearer " + response.json()["credential"]}
        assert (await client.post("/connector/v1/connect", json={}, headers=auth)).status_code == 401
        await devices.manage(owner, space, device_id, "enable")
        ingress.allowed = False
        assert (await client.post("/connector/v1/connect", json={}, headers=auth)).status_code == 429
        ingress.allowed = True
        initial = (await client.post("/connector/v1/connect", json={}, headers=auth)).json()
        current = (await client.post("/connector/v1/connect", json={}, headers=auth)).json()
        assert initial["device_id"] == current["device_id"] == device_id
        assert current["generation"] == initial["generation"] + 1
        assert (await client.post("/connector/v1/heartbeat", json={"generation": initial["generation"]}, headers=auth)).status_code == 409
        assert (await client.post("/connector/v1/heartbeat", json={"generation": current["generation"]}, headers=auth)).status_code == 200
        online, = await devices.list(owner, space)
        assert online["status"] == "ONLINE" and online["paired"]
        async with clean_database.transaction() as session:
            row = await session.get(PersonalRuntimeDeviceRow, device_id)
            row.credential_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        assert (await client.post("/connector/v1/heartbeat", json={"generation": current["generation"]}, headers=auth)).status_code == 401
        rotation = await devices.manage(owner, space, device_id, "rotate")
        rotated = await devices.pair("Bearer " + rotation["pairing_code"], "OPENCODE")
        fresh_auth = {"Authorization": "Bearer " + rotated["credential"]}
        assert (await client.post("/connector/v1/connect", json={}, headers=auth)).status_code == 401
        refreshed = (await client.post("/connector/v1/connect", json={}, headers=fresh_auth)).json()
        assert refreshed["generation"] > current["generation"]
        await devices.manage(owner, space, device_id, "revoke")
        assert (await client.post("/connector/v1/heartbeat", json={"generation": refreshed["generation"]}, headers=fresh_auth)).status_code == 401
    with pytest.raises(WorkspaceError, match="PERSONAL_RUNTIME_REVOKED"):
        await devices.manage(owner, space, device_id, "rotate")


@pytest.mark.asyncio
async def test_personal_binding_freezes_revision_and_cannot_dispatch_on_legacy_path(clean_database):
    owner, space = await _account(clean_database, "USER")
    other, other_space = await _account(clean_database, "ADMIN")
    devices = PersonalRuntimeDevices(clean_database)
    pairing = await devices.create(owner, space, "device", "OPENCODE")
    device_id = pairing["device"]["id"]
    await devices.pair("Bearer " + pairing["pairing_code"], "OPENCODE")
    enabled = await devices.manage(owner, space, device_id, "enable")
    application = SimpleNamespace(
        workspace_text_agent=lambda *_: SimpleNamespace(agent_id="core_router", agent_version="v1"),
        runtime_kind=lambda _: "NATIVE",
    )
    configuration = WorkspaceConfiguration(clean_database, application, None, {})
    payload = AgentConfig(
        name="personal", instructions="owner instructions", base_agent_id="core_router", base_agent_version="v1",
        personal_runtime={"device_id": device_id, "harness": "OPENCODE", "revision": enabled["revision"]},
    )
    with pytest.raises(AuthError):
        await configuration.save_agent(other, other_space, payload)
    with pytest.raises(WorkspaceError, match="PERSONAL_RUNTIME_BINDING_DRIFT"):
        await configuration.save_agent(owner, space, payload.model_copy(update={
            "personal_runtime": payload.personal_runtime.model_copy(update={"revision": enabled["revision"] + 1}),
        }))
    saved = await configuration.save_agent(owner, space, payload)
    edited = await configuration.save_agent(
        owner, space, AgentUpdate(**payload.model_dump(exclude={"personal_runtime"}), expected_revision=saved["revision"]),
        saved["id"],
    )
    assert saved["personal_runtime"] == edited["personal_runtime"] == payload.personal_runtime.model_dump()
    with pytest.raises(ValueError, match="runtime_instance_id"):
        server.RuntimeExecuteRequest(agent_id="core_router", query="test", run_id=str(uuid4()), runtime_instance_id=device_id)
    with pytest.raises(WorkspaceError, match="EVALUATION_TARGET_UNAVAILABLE"):
        await _freeze_agent(
            SimpleNamespace(workspace_service=WorkspaceService(clean_database)),
            SimpleNamespace(space=space), owner, SimpleNamespace(id=str(edited["id"]), version=str(edited["revision"])),
        )
    tasks = WorkspaceTasks(clean_database, application, None, None, None, SimpleNamespace(accepts_new_runs=True))
    task = AgentTask(kind="AGENT", request_id=uuid4(), config_id=edited["id"], expected_revision=edited["revision"],
                     runtime_kind="OPENCODE", input="test")
    with pytest.raises(WorkspaceError, match="PERSONAL_RUNTIME_DISPATCH_UNAVAILABLE"):
        await tasks.launch_agent(owner, space, task)
    async with clean_database.session() as session:
        assert await session.scalar(select(func.count()).select_from(WorkspaceAgentSubmissionRow)) == 0


@pytest.mark.asyncio
async def test_connector_client_verifies_ca_and_host_and_does_not_follow_redirect(tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "local-test")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(minutes=5))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    certificate_file = tmp_path / "certificate.pem"
    key_file = tmp_path / "key.pem"
    certificate_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(self.path)
            self.send_response(307)
            self.send_header("Location", "/unexpected")
            self.end_headers()

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate_file, key_file)
    with HTTPServer(("127.0.0.1", 0), Handler) as endpoint:
        endpoint.socket = tls.wrap_socket(endpoint.socket, server_side=True)
        worker = Thread(target=endpoint.serve_forever)
        worker.start()
        try:
            port = endpoint.server_port
            async with PersonalRuntimeClient(f"https://127.0.0.1:{port}") as client:
                with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
                    await client.connect("test-credential")
            async with PersonalRuntimeClient(f"https://localhost:{port}", ca_file=str(certificate_file)) as client:
                with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
                    await client.connect("test-credential")
            async with PersonalRuntimeClient(f"https://127.0.0.1:{port}", ca_file=str(certificate_file)) as client:
                with pytest.raises(httpx.HTTPStatusError) as rejected:
                    await client.connect("test-credential")
                assert rejected.value.response.status_code == 307
        finally:
            endpoint.shutdown()
            worker.join()
    assert requests == ["/connector/v1/connect"]
