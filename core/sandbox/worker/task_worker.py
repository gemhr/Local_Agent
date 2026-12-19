"""复用 Profile。发布快照前，Worker 持有 QUIESCING 且不接纳下一次执行。"""

import asyncio
import json
import logging
import sqlite3
import time
from types import SimpleNamespace
from uuid import UUID, uuid4, uuid5

from .contracts import AUDIENCE, FORMAL_MODE, FORMAL_PROFILE, TASK_PROFILE, ExecutionInput, digest
from .docker import DockerUncertain
from .service import MAX_SANDBOXES, Rejected, Worker
from .workspace_bundle import WorkspaceInvalid, pack, validate

EXECUTION_LIMIT = 1024
LOG = logging.getLogger(__name__)


class TaskWorker(Worker):
    profile = TASK_PROFILE
    storage = "checkpointed"

    def __init__(self, ledger, docker, deployment):
        super().__init__(ledger, docker, deployment)
        self.profile = ledger.profile
        self.initialized = False
        self.orphans = None
        self.last_inventory = float("-inf")
        self.probe_retry = 0
        self.probe_job = None
        self.probe_passed = False
        self.probe_owner = uuid5(UUID(ledger.installation), "checkpointed-readiness-v1")
        self.inventory_error = None

    async def _admission(self):
        if self.profile == FORMAL_PROFILE:
            facts = await self.readiness()
            if not facts["ready"]:
                raise Rejected(503, "WORKER_ADMISSION_CLOSED")
            return
        if self.orphans != 0:
            raise Rejected(503, "WORKER_ORPHAN_RECONCILIATION_REQUIRED")
        await super()._admission()

    async def _inspect(self, row):
        state = await super()._inspect(row)
        if state and row["supervisor_boot"] and state["State"].get("StartedAt") != row["supervisor_boot"]:
            raise DockerUncertain("SUPERVISOR_BOOT_CHANGED")
        return state

    async def _setup_container(self, row, cid, fence):
        def gate():
            return self._current_fence(row["owner"], fence) and not self.ledger.sandbox(row["id"])["reclaim_intent"]

        if await self.docker.start(cid, may_start=gate) is None:
            return False
        for _ in range(12):
            if not gate():
                return False
            if await self.docker.supervisor_ready(cid):
                state = await self._inspect(self.ledger.sandbox(row["id"]))
                if not gate():
                    return False
                if state and state["State"].get("Running") is True and state["State"].get("StartedAt"):
                    self.ledger.db.execute("UPDATE sandboxes SET supervisor_boot=? WHERE id=?",
                                           (state["State"]["StartedAt"], row["id"]))
                    return True
            await asyncio.sleep(.05)
        raise DockerUncertain("SUPERVISOR_NOT_READY")

    async def execute(self, permit, sid, eid, payload, *, capability_probe=False):
        self._scope(permit, sid)
        if self.ledger.row("SELECT 1 FROM executions WHERE id=?", eid) is None:
            if capability_probe:
                await Worker._admission(self)
            else:
                await self._admission()
        with self.ledger.transaction():
            sandbox = self._scope(permit, sid)
            old = self.ledger.row("SELECT * FROM executions WHERE id=?", eid)
            if old:
                if (old["sandbox"], old["operation"], old["digest"]) != (sid, str(permit.operation), permit.body_sha256):
                    raise Rejected(409, "EXECUTION_CONFLICT")
                self._fence(permit)
                return
            if sandbox["status"] != "READY" or sandbox["reclaim_intent"]:
                raise Rejected(409, "SANDBOX_NOT_READY")
            if self.ledger.row("SELECT count(*) FROM executions")[0] >= EXECUTION_LIMIT:
                raise Rejected(503, "WORKER_HISTORY_CAPACITY")
            self._fence(permit)
            self._intent(permit, sid, "execute", eid)
            now = time.time()
            deadline = now + payload.timeout_ms / 1000
            if payload.deadline_epoch_ms is not None:
                deadline = min(deadline, payload.deadline_epoch_ms / 1000)
            if deadline <= now:
                raise Rejected(409, "EXECUTION_DEADLINE_EXPIRED")
            self.ledger.db.execute(
                "INSERT INTO executions(id,sandbox,operation,digest,admitted_at,deadline,status,fence) "
                "VALUES (?,?,?,?,?,?,'ACCEPTED',?)",
                (eid, sid, str(permit.operation), permit.body_sha256, now, deadline, permit.fence),
            )
            self.ledger.db.execute("UPDATE sandboxes SET status='ACTIVE' WHERE id=?", (sid,))
        self._spawn(sid, self._execute(sandbox, eid, payload, deadline, permit.fence, capability_probe))

    async def _execute(self, row, eid, payload, deadline, fence, capability_probe=False):
        sid, cid = row["id"], row["container_id"]
        admitted_at = self.ledger.execution(sid)["admitted_at"]
        local_deadline = time.monotonic() + max(0, deadline - time.time())
        state = await self._inspect(row)
        if state is None or state["State"].get("Running") is not True:
            raise DockerUncertain("SUPERVISOR_NOT_RUNNING")
        if self.profile == FORMAL_PROFILE and not capability_probe and not (await self.readiness())["ready"]:
            await self._release(sid)
            return

        def gate():
            return not self._stopping(sid, local_deadline) and self._current_fence(row["owner"], fence)

        def mark_dispatch():
            if not gate():
                return False
            self.ledger.db.execute(
                "UPDATE executions SET dispatch_intent=1,status='RUNNING',start_ms=? WHERE id=?",
                (max(0, int((time.time() - admitted_at) * 1000)), eid),
            )
            return True

        started = await self.docker.task_deliver(cid, eid, payload, deadline, gate, mark_dispatch)
        if not started:
            await self._release(sid)
            return
        while gate():
            state = await self._inspect(row)
            if state is None or state["State"].get("Running") is not True:
                break
            receipt = await self.docker.receipt(cid, eid)
            if receipt:
                if not gate():
                    break
                if await self._save_receipt(sid, eid, receipt):
                    return
                break
            await asyncio.sleep(.15)
        await self._release(sid)

    async def _save_receipt(self, sid, eid, raw):
        result = self.docker.decode_result(raw, eid)
        if result is None or raw.get("quiescent") is not True:
            return False
        if result["exit_code"] != 0 or result["reason"] != "EXITED":
            outcome = {"TIMED_OUT": "TIMED_OUT", "INTERRUPTED": "UNKNOWN"}.get(result["reason"], "FAILED")
            self.ledger.db.execute(
                "UPDATE executions SET termination_confirmed=1,stopped_at=?,status='STOPPED',"
                "final_status=?,output=? WHERE id=?",
                (time.time(), outcome, json.dumps(result), eid),
            )
            return False
        manifest = raw.get("workspace")
        if not isinstance(manifest, dict) or set(manifest) != {"digest", "bytes", "files"}:
            return False
        result.update(workspace=manifest, export_ms=raw.get("export_ms"), quiesce_ms=raw.get("quiesce_ms"),
                      launch_ms=raw.get("launch_ms"))
        with self.ledger.transaction():
            self.ledger.db.execute(
                "UPDATE executions SET termination_confirmed=1,stopped_at=?,status='QUIESCING',output=? WHERE id=?",
                (time.time(), json.dumps(result), eid),
            )
            self.ledger.db.execute("UPDATE sandboxes SET status='QUIESCING' WHERE id=?", (sid,))
        return True

    def cancel(self, permit, sid, eid):
        super().cancel(permit, sid, eid)
        if self._execution(sid, eid)["status"] == "QUIESCING":
            with self.ledger.transaction():
                self.ledger.db.execute(
                    "UPDATE executions SET status='STOPPED',final_status='CANCELLED' WHERE id=?", (eid,),
                )
                self.ledger.db.execute("UPDATE sandboxes SET status='RECLAIMING' WHERE id=?", (sid,))
            if sid not in self.jobs:
                self._spawn(sid, self._repair(sid))

    def fence(self, permit, sid):
        with self.ledger.transaction():
            self._scope(permit, sid, required=False)
            if str(permit.operation) != sid:
                raise Rejected(409, "FENCE_OPERATION_CONFLICT")
            owner = self.ledger.row("SELECT 1 FROM owners WHERE id=?", str(permit.owner))
            if not owner and self.ledger.row("SELECT count(*) FROM owners")[0] >= MAX_SANDBOXES:
                raise Rejected(503, "WORKER_CAPACITY")
            self._fence(permit)

    async def export(self, permit, sid, eid):
        box = self._scope(permit, sid)
        result = self._execution(sid, eid)
        if result["status"] != "QUIESCING" or result["fence"] != permit.fence:
            raise Rejected(409, "WORKSPACE_NOT_FROZEN")
        try:
            state = await self._inspect(box)
            if state is None or state["State"].get("Running") is not True:
                raise DockerUncertain("SUPERVISOR_NOT_RUNNING")
            raw = await self.docker.workspace(box["container_id"])
            if raw is None or validate(raw)[1] != json.loads(result["output"])["workspace"]:
                raise Rejected(409, "WORKSPACE_DIGEST_MISMATCH")
        except DockerUncertain:
            raise Rejected(503, "WORKSPACE_UNAVAILABLE") from None
        except WorkspaceInvalid:
            raise Rejected(409, "WORKSPACE_INVALID") from None
        self._scope(permit, sid)
        if self._execution(sid, eid)["status"] != "QUIESCING":
            raise Rejected(409, "WORKSPACE_NOT_FROZEN")
        return raw

    async def commit(self, permit, sid, eid, digest):
        box = self._scope(permit, sid)
        existing = self._execution(sid, eid)
        if existing["status"] != "SUCCEEDED":
            try:
                active = await self._inspect(box)
            except DockerUncertain:
                raise Rejected(503, "WORKSPACE_UNAVAILABLE") from None
            if active is None or active["State"].get("Running") is not True:
                raise Rejected(409, "SUPERVISOR_NOT_RUNNING")
        with self.ledger.transaction():
            self._scope(permit, sid)
            row = self._execution(sid, eid)
            if row["fence"] != permit.fence or row["status"] not in {"QUIESCING", "SUCCEEDED"}:
                raise Rejected(409, "WORKSPACE_NOT_FROZEN")
            if json.loads(row["output"])["workspace"]["digest"] != digest:
                raise Rejected(409, "WORKSPACE_DIGEST_MISMATCH")
            if row["commit_intent"] and row["commit_intent"] != str(permit.operation):
                raise Rejected(409, "COMMIT_INTENT_CONFLICT")
            self._fence(permit)
            self._intent(permit, sid, "commit", eid)
            if row["status"] == "QUIESCING":
                self.ledger.db.execute(
                    "UPDATE executions SET status='SUCCEEDED',final_status='SUCCEEDED',commit_intent=? WHERE id=?",
                    (str(permit.operation), eid),
                )
                self.ledger.db.execute("UPDATE sandboxes SET status='READY' WHERE id=?", (sid,))

    def restore(self, permit, sid, raw):
        try:
            _, manifest = validate(raw)
        except WorkspaceInvalid:
            raise Rejected(422, "WORKSPACE_INVALID") from None
        with self.ledger.transaction():
            box = self._scope(permit, sid)
            if box["restore_intent"]:
                if box["restore_intent"] != str(permit.operation):
                    raise Rejected(409, "RESTORE_INTENT_CONFLICT")
                self._intent(permit, sid, "restore")
                self._fence(permit)
                return
            if box["status"] != "READY" or box["reclaim_intent"] or self.ledger.execution(sid):
                raise Rejected(409, "WORKSPACE_RESTORE_NOT_ALLOWED")
            self._fence(permit)
            self._intent(permit, sid, "restore")
            self.ledger.db.execute(
                "UPDATE sandboxes SET status='RESTORING',restore_intent=? WHERE id=?", (str(permit.operation), sid),
            )
        self._spawn(sid, self._restore(box, permit, raw, manifest))

    async def _restore(self, box, permit, raw, manifest):
        sid, cid = box["id"], box["container_id"]
        state = await self._inspect(box)
        if state is None or state["State"].get("Running") is not True:
            raise DockerUncertain("SUPERVISOR_NOT_RUNNING")

        def gate():
            return self._current_fence(box["owner"], permit.fence) and not self.ledger.sandbox(sid)["reclaim_intent"]

        op = str(permit.operation)
        if await self.docker.stage_restore(cid, raw, gate) and await self.docker.command(
            cid, ("restore", op, manifest["digest"]), gate=gate,
        ):
            for _ in range(16):
                if not gate():
                    break
                receipt = await self.docker.receipt(cid, op)
                if receipt and receipt.get("workspace") == manifest and gate():
                    self.ledger.db.execute(
                        "UPDATE sandboxes SET restored_digest=?,status='READY' WHERE id=?",
                        (manifest["digest"], sid),
                    )
                    return
                await asyncio.sleep(.08)
        await self._release(sid)

    def _needs_repair(self, row):
        if row["status"] == "QUIESCING":
            result = self.ledger.execution(row["id"])
            return not self._current_fence(row["owner"], result["fence"])
        return super()._needs_repair(row)

    async def _repair(self, sid):
        row = self.ledger.sandbox(sid)
        if row["status"] in {"READY", "QUIESCING"} and not row["reclaim_intent"] and not self._needs_repair(row):
            state = await self._inspect(row)
            if state and state["State"].get("Running") is True and await self.docker.supervisor_ready(row["container_id"]):
                return
        execution = self.ledger.execution(sid)
        if (execution and not execution["termination_confirmed"] and execution["dispatch_intent"]
                and not execution["stop_intent"] and not row["reclaim_intent"]
                and self._current_fence(row["owner"], execution["fence"])):
            state = await self._inspect(row)
            if state and state["State"].get("Running") is True:
                receipt = await self.docker.receipt(row["container_id"], execution["id"])
                current = self.ledger.execution(sid)
                if (receipt and not current["stop_intent"] and not self.ledger.sandbox(sid)["reclaim_intent"]
                        and self._current_fence(row["owner"], current["fence"])
                        and await self._save_receipt(sid, current["id"], receipt)):
                    return
        if execution and not execution["termination_confirmed"]:
            self._stop_intent(sid, "RECONCILE")
        await self._release(sid)

    async def start(self):
        await super().start()
        await self._audit_orphans()
        if self.profile == FORMAL_PROFILE:
            self.probe_passed = self.ledger.row(
                "SELECT 1 FROM sandboxes s JOIN executions e ON e.sandbox=s.id "
                "WHERE s.owner=? AND s.status='RECLAIMED' AND e.status='SUCCEEDED' "
                "AND s.restored_digest=? AND e.commit_intent IS NOT NULL LIMIT 1",
                str(self.probe_owner), validate(pack({"ready.txt": b"checkpointed-readiness"}))[1]["digest"],
            ) is not None
        self.initialized = True

    async def close(self):
        if self.probe_job and not self.probe_job.done():
            self.probe_job.cancel()
            await asyncio.gather(self.probe_job, return_exceptions=True)
        await super().close()

    async def _audit_orphans(self):
        prefix = "org.localagent.sandbox."
        labels = {prefix + "project": "agentcore", prefix + "deployment": self.deployment,
                  prefix + "installation": self.ledger.installation}
        known = {row["container_id"] for row in self.ledger.live()}
        try:
            self.orphans = await self.docker.orphan_count(labels, known)
            self.inventory_error = None
            if self.profile == FORMAL_PROFILE:
                for row in self.ledger.live():
                    if row["status"] in {"READY", "ACTIVE", "QUIESCING"}:
                        observed = await self._inspect(row)
                        if not observed or observed["State"].get("Running") is not True:
                            self.inventory_error = "SUPERVISOR_IDENTITY_UNCONFIRMED"
            if self.orphans:
                LOG.warning("Sandbox installation has %s unclaimed container(s)", self.orphans)
        except DockerUncertain:
            self.orphans = None
            self.inventory_error = "DOCKER_OBSERVATION_UNAVAILABLE"
        self.last_inventory = time.monotonic()

    async def readiness(self):
        if self.initialized and time.monotonic() - self.last_inventory >= 15:
            await self._audit_orphans()
        report = await super().readiness()
        formal = self.profile == FORMAL_PROFILE
        reconciler_running = self.reconciler is not None and not self.reconciler.done()
        local_ready = (self.initialized and reconciler_running and report["execution_ready"]
                       and self.orphans == 0 and not self.inventory_error)
        reason = None
        if not self.initialized:
            reason = "WORKER_INITIALIZING"
        elif not local_ready:
            reason = self.inventory_error or (
                "WORKER_ORPHAN_RECONCILIATION_REQUIRED" if self.orphans else "WORKER_DEPENDENCY_UNAVAILABLE"
            )
        if formal:
            try:
                ledger_ok = self.ledger.verify_identity()
            except (OSError, sqlite3.Error):
                ledger_ok = False
            if not ledger_ok:
                reason = "WORKER_LEDGER_IDENTITY_UNCONFIRMED"
            if not reason and not self.probe_passed:
                reason = "WORKER_CAPABILITY_PROBE_PENDING"
                if (self.probe_job is None or self.probe_job.done()) and time.monotonic() >= self.probe_retry:
                    self.probe_job = asyncio.create_task(self._probe())
        return dict(report, ready=formal and not reason,
                    mode=FORMAL_MODE if formal else "TASK_CHECKPOINT_VALIDATION",
                    checkpoint_protocol=True, orphan_count=self.orphans, profile=self.profile,
                    image=self.docker.image, deployment=self.deployment, audience=AUDIENCE,
                    installation=self.ledger.installation, daemon=self.docker.daemon,
                    execution_ready=not reason, reason=reason, observed_at=time.time())

    async def _probe(self):
        # 只在首次需要正式就绪时执行。探针与普通资源走相同的账本和回收合同。
        owner = self.probe_owner
        sid = uuid4()
        eid = uuid4()
        prior = self.ledger.row("SELECT MAX(generation) FROM sandboxes WHERE owner=?", str(owner))[0]

        def permit(raw=b""):
            return SimpleNamespace(owner=owner, sandbox=sid, generation=(prior or 0) + 1, fence=1,
                                   operation=uuid4(), body_sha256=digest(raw))

        passed = False
        try:
            async with asyncio.timeout(20):
                await self.create(permit(), str(sid), capability_probe=True)
                await asyncio.shield(self.jobs[str(sid)])
                raw = pack({"ready.txt": b"checkpointed-readiness"})
                self.restore(permit(raw), str(sid), raw)
                await asyncio.shield(self.jobs[str(sid)])
                payload = ExecutionInput(language="python", timeout_ms=8000,
                                         script="assert open('ready.txt', 'rb').read() == b'checkpointed-readiness'")
                await self.execute(permit(), str(sid), str(eid), payload, capability_probe=True)
                await asyncio.shield(self.jobs[str(sid)])
                if await self.export(permit(), str(sid), str(eid)) == raw:
                    await self.commit(permit(), str(sid), str(eid), validate(raw)[1]["digest"])
                    passed = True
        except (Rejected, DockerUncertain, TimeoutError, WorkspaceInvalid):
            LOG.warning("Formal Sandbox capability probe did not complete")
        finally:
            box = self.ledger.sandbox(str(sid))
            if box and box["status"] != "RECLAIMED":
                try:
                    execution = self.ledger.execution(str(sid))
                    if execution and execution["status"] in {"RUNNING", "ACCEPTED"}:
                        self.cancel(permit(), str(sid), str(eid))
                    self.reclaim(permit(), str(sid))
                    job = self.jobs.get(str(sid))
                    if job:
                        async with asyncio.timeout(10):
                            await asyncio.shield(job)
                except (Rejected, TimeoutError):
                    LOG.warning("Formal Sandbox capability probe awaits reconciliation")
            self.probe_retry = time.monotonic() + 15
        self.probe_passed = passed and self.ledger.sandbox(str(sid))["status"] == "RECLAIMED"
