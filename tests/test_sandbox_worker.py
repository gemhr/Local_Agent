"""真实 SQLite、ASGI 及 Docker API 故障边界的定向测试。"""

import asyncio
import base64
from copy import deepcopy
import hashlib
import hmac
import json
import time
from uuid import UUID, uuid4

import httpx
import pytest

from core.sandbox.worker.contracts import AUDIENCE, FORMAL_PROFILE, PREFIX, PROFILE
from core.sandbox.worker.docker import Docker
from core.sandbox.worker.http import create_app
from core.sandbox.worker.ledger import Ledger
from core.sandbox.worker.service import Worker
from core.sandbox.worker.task_worker import TaskWorker

KEY = b"x" * 32
DEPLOYMENT = "sandbox-test"
IMAGE = "sha256:" + "a" * 64
DAEMON = "test-daemon"
CID = "b" * 64


def permit(method, path, raw, owner, sid, generation=1, fence=1, operation=None, key=KEY, **override):
    now = int(time.time())
    payload = {
        "deployment": DEPLOYMENT, "audience": AUDIENCE, "method": method, "path": path,
        "body_sha256": hashlib.sha256(raw).hexdigest(), "owner": str(owner), "sandbox": str(sid),
        "generation": generation, "fence": fence, "operation": str(operation or uuid4()), "profile": PROFILE,
        "issued_at": now, "expires_at": now + 30, **override,
    }
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=")
    return encoded.decode() + "." + hmac.digest(key, encoded, "sha256").hex()


def url(sid):
    return f"{PREFIX}/sandboxes/{sid}"


async def send(client, method, path, owner, sid, *, raw=b"", **kwargs):
    token = permit(method, path, raw, owner, sid, **kwargs)
    return await client.request(method, path, content=raw, headers={"X-Sandbox-Permit": token})


class Engine:
    def __init__(self):
        self.info_id = DAEMON
        self.container = None
        self.count = {"create": 0, "start": 0, "exec": 0, "stop": 0, "remove": 0}
        self.miss_create = False
        self.fail_delete = False
        self.lose_delete = False
        self.inspection_error = 0

    def __call__(self, request):
        path = request.url.path.removeprefix("/v1.43")
        if path == "/info":
            return httpx.Response(200, json={
                "ID": self.info_id, "OSType": "linux", "SecurityOptions": ["name=seccomp,profile=builtin"],
                "CgroupVersion": "2", "CpuCfsQuota": True, "MemoryLimit": True, "SwapLimit": True,
                "PidsLimit": True,
            })
        if path.startswith("/images/"):
            return httpx.Response(200, json={"Id": IMAGE, "Os": "linux", "Config": {}})
        if path == "/containers/create":
            self.count["create"] += 1
            config = json.loads(request.content)
            self.container = {
                "Id": CID, "Name": "/" + request.url.params["name"], "Image": IMAGE, "Config": config,
                "HostConfig": config["HostConfig"],
                "State": {"Status": "created", "Running": False, "Pid": 0, "ExitCode": 0},
            }
            if self.miss_create:
                raise httpx.ReadError("create response lost")
            return httpx.Response(201, json={"Id": CID})
        if path.endswith("/json"):
            if self.inspection_error:
                return httpx.Response(self.inspection_error)
            if self.container and path.split("/")[-2] in {CID, self.container["Name"][1:]}:
                return httpx.Response(200, json=self.container)
            return httpx.Response(404)
        if path == f"/containers/{CID}/start":
            self.count["start"] += 1
            self.container["State"].update(Status="running", Running=True, Pid=101)
            return httpx.Response(204)
        if path == f"/containers/{CID}/exec":
            self.count["exec"] += 1
            return httpx.Response(201, json={"Id": "c" * 64})
        if path == "/exec/" + "c" * 64 + "/start":
            return httpx.Response(200)
        if path == f"/containers/{CID}/stop":
            self.count["stop"] += 1
            self.container["State"].update(Status="exited", Running=False, Pid=0, ExitCode=143)
            return httpx.Response(204)
        if path == f"/containers/{CID}" and request.method == "DELETE":
            if self.fail_delete:
                return httpx.Response(500)
            self.count["remove"] += 1
            self.container = None
            if self.lose_delete:
                raise httpx.ReadError("delete response lost")
            return httpx.Response(204)
        raise AssertionError(path)


def composition(tmp_path, engine, *, initialize):
    place = tmp_path / "sandbox"
    ledger = Ledger(place, DEPLOYMENT, DAEMON, IMAGE, initialize=initialize)
    worker = Worker(ledger, Docker("/unused", DAEMON, IMAGE, transport=httpx.MockTransport(engine)), DEPLOYMENT)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(worker, KEY)), base_url="http://local")
    return worker, client


async def finish(worker, sid):
    job = worker.jobs.get(str(sid))
    if job:
        await job
        await asyncio.sleep(0)
    assert not worker.faulted


@pytest.mark.asyncio
async def test_formal_permits_require_installation_and_worker_readiness(tmp_path):
    ledger = Ledger(tmp_path, DEPLOYMENT, DAEMON, IMAGE, initialize=True, profile=FORMAL_PROFILE)
    engine = Engine()
    worker = TaskWorker(ledger, Docker("/unused", DAEMON, IMAGE, transport=httpx.MockTransport(engine)), DEPLOYMENT)
    nil = UUID(int=0)
    identity = {"profile": FORMAL_PROFILE, "installation": ledger.installation, "operation": nil}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(worker, KEY)),
                                     base_url="https://worker") as client:
            path = PREFIX + "/health/ready"
            denied = await send(client, "GET", path, nil, nil, **(identity | {"installation": str(uuid4())}))
            assert denied.status_code == 401
            scoped = await send(client, "GET", path, uuid4(), nil, **identity)
            assert scoped.status_code == 403
            pending = await send(client, "GET", path, nil, nil, **identity)
            assert pending.status_code == 503 and pending.json()["reason"] == "WORKER_INITIALIZING"
            sid = uuid4()
            result = await send(client, "PUT", url(sid), uuid4(), sid, raw=b'{"storage":"checkpointed"}',
                                profile=FORMAL_PROFILE, installation=ledger.installation)
            assert result.status_code == 503 and result.json() == {"error": "WORKER_ADMISSION_CLOSED"}
            assert engine.count["create"] == 0 and ledger.sandbox(str(sid)) is None
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_protocol_permission_fence_and_concurrent_idempotency(tmp_path):
    owner, sid, oid, eid, execute_id = (uuid4() for _ in range(5))
    create = b'{"storage":"ephemeral"}'
    execution = b'{"language":"shell","script":"printf ok","timeout_ms":5000}'
    path, engine = url(sid), Engine()
    exec_path = f"{path}/executions/{eid}"
    worker, client = composition(tmp_path, engine, initialize=True)
    async with client:
        try:
            with pytest.raises(OSError):
                Ledger(tmp_path / "sandbox", DEPLOYMENT, DAEMON, IMAGE)
            assert (await client.get(path, headers={"Authorization": "Bearer synthetic"})).status_code == 401
            for changes in (
                {"key": b"wrong"}, {"audience": "wrong"}, {"deployment": "elsewhere"},
                {"expires_at": int(time.time()) - 1}, {"body_sha256": "0" * 64},
                {"sandbox": str(uuid4())}, {"path": "/wrong"},
            ):
                # 签名绑定路径由参数构造；显式错误路径也不能验证。
                actual = changes.pop("path", path)
                token = permit("PUT", actual, create, owner, sid, operation=oid, **changes)
                reply = await client.put(path, content=create, headers={"X-Sandbox-Permit": token})
                assert reply.status_code in {401, 403}
            assert worker.ledger.sandbox(str(sid)) is None
            signed = permit("PUT", path, create, owner, sid, operation=oid)
            for noncanonical in (path + "?unused=1", path[:-36] + f"%{ord(str(sid)[0]):02x}" + str(sid)[1:]):
                assert (await client.put(noncanonical, content=create,
                                         headers={"X-Sandbox-Permit": signed})).status_code == 401

            async def large():
                yield b"x" * 40000
                yield b"z" * 30000

            reply = await client.put(path, content=large(), headers={"X-Sandbox-Permit": "invalid"})
            assert reply.status_code == 413
            illegal = b'{"storage":"ephemeral","bind":"/host"}'
            assert (await send(client, "PUT", path, owner, sid, raw=illegal)).status_code == 422
            assert (await send(client, "PUT", path, owner, sid, raw=b'{"storage":"persistent"}')).status_code == 422
            calls = await asyncio.gather(*(
                send(client, "PUT", path, owner, sid, raw=create, operation=oid) for _ in range(3)
            ))
            assert [reply.status_code for reply in calls] == [202] * 3
            await finish(worker, sid)
            assert engine.count["create"] == 1
            assert (await send(client, "GET", path, uuid4(), sid)).status_code == 404
            assert (await send(client, "PUT", path, owner, sid, raw=b'{"storage": "ephemeral"}',
                               operation=oid, fence=2)).status_code == 409
            calls = await asyncio.gather(*(
                send(client, "PUT", exec_path, owner, sid, raw=execution, operation=execute_id, fence=2)
                for _ in range(3)
            ))
            assert [reply.status_code for reply in calls] == [202] * 3
            for _ in range(30):
                if engine.count["exec"]:
                    break
                await asyncio.sleep(.015)
            assert engine.count["start"] == engine.count["exec"] == 1
            assert (await send(client, "GET", exec_path, owner, sid)).json()["error"] == "STALE_FENCE"
            abort = uuid4()
            for _ in range(2):
                response = await send(client, "POST", exec_path + "/cancel", owner, sid, operation=abort, fence=2)
                assert response.status_code == 202
            await finish(worker, sid)
            result = (await send(client, "GET", exec_path, owner, sid, fence=2)).json()
            assert result["status"] == "CANCELLED" and not result["resource_release_pending"]
            assert engine.count["stop"] == engine.count["remove"] == 1
            assert result["termination_confirmed"]
            health = (await client.get(PREFIX + "/health/ready"))
            assert health.status_code == 503 and health.json()["execution_ready"] is True
        finally:
            await worker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["create", "start", "deliver"])
async def test_fence_advance_before_docker_dispatch_skips_old_job(tmp_path, boundary):
    owner, sid, eid, create_id, execute_id = (uuid4() for _ in range(5))
    path = url(sid)
    exec_path = f"{path}/executions/{eid}"
    create = b'{"storage":"ephemeral"}'
    execute = b'{"language":"shell","script":"printf ok","timeout_ms":5000}'
    engine = Engine()
    waiting = asyncio.Event()
    resumed = asyncio.Event()
    identity_checks = 0
    handoffs = 0

    async def transport(request):
        nonlocal identity_checks, handoffs
        route = request.url.path.removeprefix("/v1.43")
        if route == "/info" and worker.ledger.execution(str(sid)):
            identity_checks += 1
        if route.startswith("/exec/") and route.endswith("/start"):
            handoffs += 1
        if (
            (boundary == "create" and route.startswith("/images/") and worker.ledger.sandbox(str(sid)))
            or (boundary == "start" and route == "/info" and identity_checks == 3)
            or (boundary == "deliver" and route == f"/containers/{CID}/exec")
        ):
            waiting.set()
            await resumed.wait()
        return engine(request)

    worker, client = composition(tmp_path, transport, initialize=True)
    async with client:
        try:
            assert (await send(client, "PUT", path, owner, sid, raw=create, operation=create_id)).status_code == 202
            if boundary != "create":
                await finish(worker, sid)
                assert (await send(client, "PUT", exec_path, owner, sid,
                                   raw=execute, operation=execute_id)).status_code == 202
            await asyncio.wait_for(waiting.wait(), 2)
            # 原幂等请求由新控制者读取，推进服务器已见到的 fence。
            assert (await send(client, "PUT", path, owner, sid,
                               raw=create, operation=create_id, fence=2)).status_code == 202
            resumed.set()
            await finish(worker, sid)
            assert engine.count["create"] == int(boundary != "create")
            assert engine.count["start"] == int(boundary == "deliver")
            assert handoffs == 0
            assert worker.ledger.sandbox(str(sid))["status"] == "RECLAIMED"
            if boundary != "create":
                result = (await send(client, "GET", exec_path, owner, sid, fence=2)).json()
                assert result["status"] == "NOT_STARTED" and not result["resource_release_pending"]
        finally:
            await worker.close()


@pytest.mark.asyncio
async def test_lost_create_restart_exact_identity_and_uncertain_reclaim(tmp_path):
    owner, sid, oid, reclaim_id = (uuid4() for _ in range(4))
    path, engine = url(sid), Engine()
    engine.miss_create = True
    worker, client = composition(tmp_path, engine, initialize=True)
    async with client:
        assert (await send(client, "PUT", path, owner, sid, raw=b'{"storage":"ephemeral"}', operation=oid)).status_code == 202
        await finish(worker, sid)
        assert worker.ledger.sandbox(str(sid))["status"] == "RECONCILING"
        install = worker.ledger.installation
    await worker.close()

    recovered, client = composition(tmp_path, engine, initialize=False)
    try:
        assert recovered.ledger.installation == install
        await recovered.start()
        assert recovered.ledger.sandbox(str(sid))["container_id"] == CID
        assert engine.count["create"] == 1
        async with client:
            original = deepcopy(engine.container)
            engine.container["Config"]["Labels"]["org.localagent.sandbox.owner"] = str(uuid4())
            reclaim_url = path + "/reclaim"
            assert (await send(client, "POST", reclaim_url, owner, sid, operation=reclaim_id)).status_code == 202
            await finish(recovered, sid)
            assert engine.count["remove"] == 0
            for code in (500, 403):
                engine.container = deepcopy(original)
                engine.inspection_error = code
                await recovered._record(str(sid), recovered._repair(str(sid)))
                assert recovered.ledger.sandbox(str(sid))["status"] == "RECONCILING"
                assert engine.count["remove"] == 0
            engine.inspection_error = 0
            engine.info_id = "wrong daemon"
            await recovered._record(str(sid), recovered._repair(str(sid)))
            assert engine.count["remove"] == 0
            assert recovered.ledger.sandbox(str(sid))["error"] == "DOCKER_IDENTITY_MISMATCH"
            engine.info_id = DAEMON
            engine.fail_delete = True
            await recovered._record(str(sid), recovered._repair(str(sid)))
            assert recovered.ledger.sandbox(str(sid))["status"] == "RECONCILING"
            engine.fail_delete = False
            engine.lose_delete = True
            await recovered._record(str(sid), recovered._repair(str(sid)))
            assert recovered.ledger.sandbox(str(sid))["status"] == "RECONCILING"
            assert engine.container is None
            await recovered._repair(str(sid))
            assert recovered.ledger.sandbox(str(sid))["status"] == "RECLAIMED"
            assert engine.count["remove"] == 1
    finally:
        await recovered.close()
