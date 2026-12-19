"""单节点 Worker 的持久准入、运行与物理资源对账。"""

import asyncio
import json
import logging
import time

from .contracts import PROFILE
from .docker import LIMITS, DockerUncertain

MAX_LIVE = 4
MAX_SANDBOXES = 4096
LOGGER = logging.getLogger(__name__)


class Rejected(ValueError):
    def __init__(self, status, code):
        self.status = status
        self.code = code


class Worker:
    profile = PROFILE
    storage = "ephemeral"

    def __init__(self, ledger, docker, deployment):
        self.ledger = ledger
        self.docker = docker
        self.deployment = deployment
        self.jobs = {}
        self.reconciler = None
        self.faulted = False

    def _name(self, row):
        return f"localagent-sbx-{self.ledger.installation.replace('-', '')}-{row['id'].replace('-', '')}"

    def _labels(self, row):
        return {f"org.localagent.sandbox.{k}": value for k, value in {
            "project": "agentcore", "deployment": self.deployment, "installation": self.ledger.installation,
            "owner": row["owner"], "id": row["id"], "generation": str(row["generation"]),
            "create-intent": row["create_intent"], "profile": self.profile,
        }.items()}

    def _scope(self, permit, sid, *, required=True):
        if str(permit.sandbox) != sid:
            raise Rejected(403, "PERMIT_SCOPE_MISMATCH")
        sandbox = self.ledger.sandbox(sid)
        if sandbox is None and required:
            raise Rejected(404, "SANDBOX_NOT_FOUND")
        if sandbox and (sandbox["owner"] != str(permit.owner) or sandbox["generation"] != permit.generation):
            raise Rejected(404, "SANDBOX_NOT_FOUND")
        owner = self.ledger.row("SELECT fence FROM owners WHERE id=?", str(permit.owner))
        if owner and permit.fence < owner["fence"]:
            raise Rejected(409, "STALE_FENCE")
        return sandbox

    def _fence(self, permit):
        self.ledger.db.execute(
            "INSERT INTO owners VALUES (?,?) ON CONFLICT(id) DO UPDATE SET fence=excluded.fence",
            (str(permit.owner), permit.fence),
        )

    def _intent(self, permit, sid, action, execution=None):
        wanted = (str(permit.operation), sid, action, execution, permit.body_sha256)
        old = self.ledger.row("SELECT * FROM intents WHERE id=?", wanted[0])
        if old:
            if tuple(old) != wanted:
                raise Rejected(409, "OPERATION_CONFLICT")
            return
        self.ledger.db.execute("INSERT INTO intents VALUES (?,?,?,?,?)", wanted)

    async def _admission(self):
        if self.faulted:
            raise Rejected(503, "WORKER_RECONCILIATION_REQUIRED")
        try:
            await self.docker.ready()
        except DockerUncertain:
            raise Rejected(503, "DOCKER_UNAVAILABLE") from None

    async def create(self, permit, sid, *, capability_probe=False):
        if self._scope(permit, sid, required=False) is None:
            if capability_probe:
                await Worker._admission(self)
            else:
                await self._admission()
        with self.ledger.transaction():
            row = self._scope(permit, sid, required=False)
            if row:
                if row["create_intent"] != str(permit.operation) or row["digest"] != permit.body_sha256:
                    raise Rejected(409, "SANDBOX_CONFLICT")
                self._fence(permit)
                return
            owner = str(permit.owner)
            prior = self.ledger.row("SELECT MAX(generation) FROM sandboxes WHERE owner=?", owner)[0]
            if prior is not None and permit.generation <= prior:
                raise Rejected(409, "STALE_GENERATION")
            live = self.ledger.live()
            if any(item["owner"] == owner for item in live):
                raise Rejected(409, "OWNER_GENERATION_BUSY")
            if len(live) >= MAX_LIVE or self.ledger.row("SELECT COUNT(*) FROM sandboxes")[0] >= MAX_SANDBOXES:
                raise Rejected(503, "WORKER_CAPACITY")
            self._fence(permit)
            self.ledger.db.execute(
                "INSERT INTO sandboxes(id,owner,generation,create_intent,digest,status) VALUES (?,?,?,?,?,'PROVISIONING')",
                (sid, owner, permit.generation, str(permit.operation), permit.body_sha256),
            )
            self._intent(permit, sid, "create")
        self._spawn(sid, self._create(sid, permit.fence))

    def _current_fence(self, owner, fence):
        return self.ledger.row("SELECT fence FROM owners WHERE id=?", owner)["fence"] == fence

    async def _create(self, sid, fence):
        row = self.ledger.sandbox(sid)

        def before_create():
            if self.ledger.sandbox(sid)["reclaim_intent"] or not self._current_fence(row["owner"], fence):
                return False
            self.ledger.db.execute("UPDATE sandboxes SET create_sent=1 WHERE id=?", (sid,))
            return True

        created = await self.docker.create(self._name(row), self._labels(row), before_create=before_create)
        if created is None:
            await self._release(sid)
            return
        cid, duration = created
        self.ledger.db.execute("UPDATE sandboxes SET container_id=?,create_ms=? WHERE id=?", (cid, duration, sid))
        state = await self._inspect(self.ledger.sandbox(sid))
        if state is None or state["State"]["Status"] != "created":
            raise DockerUncertain("CREATE_NOT_CONFIRMED")
        if self.ledger.sandbox(sid)["reclaim_intent"] or not self._current_fence(row["owner"], fence):
            await self._release(sid)
        else:
            if await self._setup_container(row, cid, fence):
                self.ledger.db.execute("UPDATE sandboxes SET status='READY',observed_at=? WHERE id=?", (time.time(), sid))
            else:
                await self._release(sid)

    async def _setup_container(self, row, cid, fence):
        return True

    async def execute(self, permit, sid, eid, payload):
        self._scope(permit, sid)
        if self.ledger.execution(sid) is None:
            await self._admission()
        with self.ledger.transaction():
            row = self._scope(permit, sid)
            old = self.ledger.execution(sid)
            if old:
                if (old["id"], old["operation"], old["digest"]) != (eid, str(permit.operation), permit.body_sha256):
                    raise Rejected(409, "EXECUTION_CONFLICT")
                self._fence(permit)
                return
            if row["status"] != "READY" or row["reclaim_intent"]:
                raise Rejected(409, "SANDBOX_NOT_READY")
            if self.ledger.row("SELECT 1 FROM executions WHERE id=?", eid):
                raise Rejected(409, "EXECUTION_CONFLICT")
            self._fence(permit)
            self._intent(permit, sid, "execute", eid)
            now = time.time()
            self.ledger.db.execute(
                "INSERT INTO executions(id,sandbox,operation,digest,admitted_at,deadline,status) "
                "VALUES (?,?,?,?,?,?,'ACCEPTED')",
                (eid, sid, str(permit.operation), permit.body_sha256, now, now + payload.timeout_ms / 1000),
            )
            self.ledger.db.execute("UPDATE sandboxes SET status='ACTIVE' WHERE id=?", (sid,))
        self._spawn(sid, self._run(sid, payload, time.monotonic() + payload.timeout_ms / 1000, permit.fence))

    def cancel(self, permit, sid, eid):
        with self.ledger.transaction():
            self._scope(permit, sid)
            row = self._execution(sid, eid)
            if row["cancel_intent"] and row["cancel_intent"] != str(permit.operation):
                raise Rejected(409, "CANCEL_INTENT_CONFLICT")
            self._fence(permit)
            self._intent(permit, sid, "cancel", eid)
            self.ledger.db.execute("UPDATE executions SET cancel_intent=? WHERE id=?", (str(permit.operation), eid))
            if not row["termination_confirmed"]:
                self._stop_intent(sid, "CANCEL")

    def reclaim(self, permit, sid):
        with self.ledger.transaction():
            row = self._scope(permit, sid)
            if row["reclaim_intent"] and row["reclaim_intent"] != str(permit.operation):
                raise Rejected(409, "RECLAIM_INTENT_CONFLICT")
            execution = self.ledger.execution(sid)
            if execution and execution["status"] in {"ACCEPTED", "RUNNING"} and not execution["stop_intent"]:
                raise Rejected(409, "EXECUTION_ACTIVE")
            self._fence(permit)
            self._intent(permit, sid, "reclaim")
            self.ledger.db.execute("UPDATE sandboxes SET reclaim_intent=? WHERE id=?", (str(permit.operation), sid))
        if row["status"] != "RECLAIMED" and sid not in self.jobs:
            self._spawn(sid, self._repair(sid))

    def _execution(self, sid, eid):
        row = self.ledger.row("SELECT * FROM executions WHERE sandbox=? AND id=?", sid, eid)
        if row is None:
            raise Rejected(404, "EXECUTION_NOT_FOUND")
        return row

    async def _inspect(self, row):
        name = self._name(row)
        state = await self.docker.inspect(row["container_id"] or name, name, self._labels(row))
        if state is not None and not isinstance(state.get("State"), dict):
            raise DockerUncertain("DOCKER_STATE_INVALID")
        return state

    @staticmethod
    def _stopped(state):
        return (state.get("Status") in {"created", "exited", "dead"}
                and state.get("Running") is False and state.get("Pid") == 0)

    def _stop_intent(self, sid, reason):
        self.ledger.db.execute(
            "UPDATE executions SET stop_intent=COALESCE(stop_intent,?), "
            "stop_requested_at=COALESCE(stop_requested_at,?) WHERE id=?",
            (reason, time.time(), self.ledger.execution(sid)["id"]),
        )

    def _stopping(self, sid, monotonic_deadline):
        row = self.ledger.execution(sid)
        if row["stop_intent"] is None and (
            time.time() >= row["deadline"] or time.monotonic() >= monotonic_deadline
        ):
            self._stop_intent(sid, "DEADLINE")
            return True
        return row["stop_intent"] is not None

    async def _run(self, sid, payload, monotonic_deadline, fence):
        sandbox = self.ledger.sandbox(sid)
        cid = sandbox["container_id"]
        state = await self._inspect(sandbox)
        if state is None or state["State"]["Status"] != "created":
            raise DockerUncertain("DISPATCH_IDENTITY_UNCONFIRMED")
        def may_dispatch():
            return not self._stopping(sid, monotonic_deadline) and self._current_fence(sandbox["owner"], fence)

        def before_deliver():
            if not may_dispatch():
                return False
            self.ledger.db.execute("UPDATE executions SET dispatch_intent=1 WHERE sandbox=?", (sid,))
            return True

        start = await self.docker.start(cid, may_start=may_dispatch)
        if start is None:
            await self._release(sid)
            return
        self.ledger.db.execute("UPDATE executions SET status='RUNNING',start_ms=? WHERE sandbox=?", (start, sid))
        execution = self.ledger.execution(sid)
        await self.docker.deliver(cid, execution["id"], payload, execution["deadline"],
                                  may_deliver=may_dispatch, before_deliver=before_deliver)
        if not self.ledger.execution(sid)["dispatch_intent"]:
            await self._release(sid)
            return
        while not self._stopping(sid, monotonic_deadline):
            state = await self._inspect(sandbox)
            if state is None:
                raise DockerUncertain("RUN_RESULT_UNCONFIRMED")
            if self._stopped(state["State"]):
                break
            await asyncio.sleep(.1)
        await self._release(sid)

    async def _release(self, sid):
        row = self.ledger.sandbox(sid)
        self.ledger.db.execute("UPDATE sandboxes SET status='RECLAIMING' WHERE id=?", (sid,))
        release_started = time.monotonic()
        cid = row["container_id"]
        execution = self.ledger.execution(sid)
        if cid is None and row["create_sent"]:
            # 名称不存在时，先前超时的 create 仍可能在 daemon 内执行。
            found = await self._inspect(row)
            if found is None:
                raise DockerUncertain("CREATE_OUTCOME_UNCONFIRMED")
            cid = found["Id"]
            self.ledger.db.execute("UPDATE sandboxes SET container_id=? WHERE id=?", (cid, sid))
            row = self.ledger.sandbox(sid)

        inspected = await self._inspect(row) if cid else None
        if inspected is not None:
            state = inspected["State"]
            if not self._stopped(state):
                if execution and execution["stop_intent"] is None:
                    self._stop_intent(sid, "RECONCILE")
                await self.docker.stop(cid)
                inspected = await self._inspect(row)
                state = inspected["State"] if inspected else None
                if state and not self._stopped(state):
                    raise DockerUncertain("STOP_UNCONFIRMED")
        else:
            state = None

        if execution and not execution["termination_confirmed"]:
            execution = self.ledger.execution(sid)
            result = None
            oom = bool(state and state.get("OOMKilled") is True)
            if state and state.get("Status") == "exited" and state.get("ExitCode") == 0:
                result = await self.docker.result(cid, execution["id"])
            requested = execution["stop_intent"]
            if requested == "CANCEL":
                final = "CANCELLED"
            elif requested == "DEADLINE" or (result and result["reason"] == "TIMED_OUT"):
                final = "TIMED_OUT"
            elif oom:
                final = "FAILED"
            elif result and result["reason"] == "EXITED":
                final = "SUCCEEDED" if result["exit_code"] == 0 else "FAILED"
            elif not execution["dispatch_intent"]:
                final = "NOT_STARTED"
            else:
                final = "UNKNOWN"
            self.ledger.db.execute(
                "UPDATE executions SET termination_confirmed=1,stopped_at=?,final_status=?,status='STOPPED',"
                "output=?,oom_killed=?,error=? WHERE id=?",
                (time.time(), final, json.dumps(result) if result is not None else None,
                 oom, "RESULT_UNCONFIRMED" if final == "UNKNOWN" else None, execution["id"]),
            )
        elif execution and execution["status"] == "QUIESCING":
            self.ledger.db.execute(
                "UPDATE executions SET final_status='UNKNOWN',error='WORKSPACE_NOT_COMMITTED' WHERE id=?",
                (execution["id"],),
            )

        # 删除不使用 force。若并发启动造成 409，保留待回收状态，绝不成功结算。
        if inspected is not None:
            await self.docker.delete(cid)
            if await self._inspect(row) is not None:
                raise DockerUncertain("DELETE_UNCONFIRMED")
        with self.ledger.transaction():
            self.ledger.db.execute(
                "UPDATE sandboxes SET status='RECLAIMED',error=NULL,observed_at=?,release_ms=? WHERE id=?",
                (time.time(), int((time.monotonic() - release_started) * 1000), sid),
            )
            if execution:
                self.ledger.db.execute(
                    "UPDATE executions SET release_pending=0,status=final_status WHERE sandbox=?", (sid,),
                )

    async def _repair(self, sid):
        row = self.ledger.sandbox(sid)
        execution = self.ledger.execution(sid)
        if execution or row["reclaim_intent"] or not row["create_sent"]:
            if execution and not execution["termination_confirmed"]:
                self._stop_intent(sid, "RECONCILE")
            await self._release(sid)
            return
        state = await self._inspect(row)
        if state and state["State"]["Status"] == "created":
            self.ledger.db.execute(
                "UPDATE sandboxes SET status='READY',container_id=?,error=NULL,observed_at=? WHERE id=?",
                (state["Id"], time.time(), sid),
            )
        elif row["container_id"] or state is not None:
            await self._release(sid)
        else:
            raise DockerUncertain("CREATE_OUTCOME_UNCONFIRMED")

    async def _record(self, sid, work):
        try:
            await work
        except DockerUncertain as exc:
            self.ledger.db.execute("UPDATE sandboxes SET status='RECONCILING',error=? WHERE id=?", (str(exc), sid))
            self.ledger.db.execute(
                "UPDATE executions SET status='UNKNOWN',error=? WHERE sandbox=? AND termination_confirmed=0",
                (str(exc), sid),
            )
        except Exception as exc:
            self.faulted = True
            LOGGER.error("Sandbox Worker quarantined (%s)", type(exc).__name__)

    def _spawn(self, sid, work):
        task = asyncio.create_task(self._record(sid, work))
        self.jobs[sid] = task
        def finished(done):
            if self.jobs.get(sid) is done:
                self.jobs.pop(sid)
        task.add_done_callback(finished)

    async def _retry(self):
        while True:
            await asyncio.sleep(2)
            if self.faulted:
                continue
            for row in self.ledger.live():
                if self._needs_repair(row) and row["id"] not in self.jobs:
                    self._spawn(row["id"], self._repair(row["id"]))

    def _needs_repair(self, row):
        return row["status"] != "READY"

    async def start(self):
        await asyncio.gather(*(self._record(row["id"], self._repair(row["id"])) for row in self.ledger.live()))
        self.reconciler = asyncio.create_task(self._retry())

    async def close(self):
        if self.reconciler:
            self.reconciler.cancel()
            await asyncio.gather(self.reconciler, return_exceptions=True)
        # 此处停止本机协程不等同于停止执行。原容器 watchdog 和重启对账继续负责。
        jobs = tuple(self.jobs.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await self.docker.client.aclose()
        self.ledger.close()

    async def readiness(self):
        try:
            await self.docker.ready()
            healthy = not self.faulted and all(row["status"] != "RECONCILING" for row in self.ledger.live())
        except DockerUncertain:
            healthy = False
        return {"ready": False, "execution_ready": healthy, "mode": "EPHEMERAL_VALIDATION",
                "persistent_workspace": False}

    async def sandbox_status(self, permit, sid):
        row = self._scope(permit, sid)
        evidence = "RELEASE_CONFIRMED" if row["status"] == "RECLAIMED" else "UNKNOWN"
        observed = row["observed_at"] if row["status"] == "RECLAIMED" else None
        if row["container_id"] and row["status"] != "RECLAIMED":
            try:
                state = await self._inspect(row)
                if state:
                    evidence = state["State"]["Status"].upper()
                    observed = time.time()
            except DockerUncertain:
                pass
        self._scope(permit, sid)
        row = self.ledger.sandbox(sid)
        if row["status"] == "RECLAIMED":
            evidence, observed = "RELEASE_CONFIRMED", row["observed_at"]
        return {"sandbox_id": sid, "owner": row["owner"], "generation": row["generation"], "profile": self.profile,
                "status": row["status"], "observation": evidence, "resource_release_pending": row["status"] != "RECLAIMED",
                "container_id": row["container_id"], "error": row["error"], "create_ms": row["create_ms"],
                "release_ms": row["release_ms"], "observed_at": observed, "restored_digest": row["restored_digest"]}

    def execution_status(self, permit, sid, eid):
        sandbox = self._scope(permit, sid)
        row = self._execution(sid, eid)
        status = row["status"]
        if status in {"ACCEPTED", "RUNNING"} and row["stop_intent"]:
            status = "CANCEL_PENDING" if row["stop_intent"] == "CANCEL" else "STOP_PENDING"
        result = json.loads(row["output"]) if row["output"] else {}
        return {
            "sandbox_id": sid, "execution_id": eid, "operation_id": row["operation"], "generation": sandbox["generation"],
            "status": status, "exit_code": result.get("exit_code"), "stdout": result.get("stdout", ""),
            "stderr": result.get("stderr", ""), "duration_ms": result.get("duration_ms"),
            "truncated": result.get("truncated", False), "retained_bytes": result.get("retained_bytes", 0),
            "stdout_observed_bytes": result.get("stdout_observed_bytes"),
            "stderr_observed_bytes": result.get("stderr_observed_bytes"),
            "termination_confirmed": bool(row["termination_confirmed"]), "resource_release_pending": bool(row["release_pending"]),
            "deadline": row["deadline"], "admitted_at": row["admitted_at"], "start_ms": row["start_ms"],
            "stop_requested_at": row["stop_requested_at"], "stopped_at": row["stopped_at"],
            "oom_killed": None if row["oom_killed"] is None else bool(row["oom_killed"]),
            "error": row["error"] or sandbox["error"],
            "workspace": result.get("workspace"), "quiesce_ms": result.get("quiesce_ms"),
            "export_ms": result.get("export_ms"), "launch_ms": result.get("launch_ms"),
        }

    async def usage(self, permit, sid):
        row = self._scope(permit, sid)
        values = None
        if row["container_id"] and row["status"] == "ACTIVE":
            try:
                state = await self._inspect(row)
                if state and state["State"].get("Running"):
                    values = await self.docker.stats(row["container_id"])
            except DockerUncertain:
                pass
        self._scope(permit, sid)
        return {"sandbox_id": sid, "generation": row["generation"], "sampled_at": time.time(),
                "measurement": "OBSERVED" if values is not None else "UNAVAILABLE", "values": values, "limits": LIMITS}
