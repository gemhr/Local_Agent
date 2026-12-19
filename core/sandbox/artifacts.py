"""正式 Artifact 以不可变的 Workspace 快照和原执行回执为来源。"""

from pathlib import PurePosixPath

from sqlalchemy import select

from .models import SandboxExecutionRow as Execution, SandboxLeaseRow as Lease
from .models import SandboxOwnerRow as Owner, SandboxSnapshotRow as Snapshot
from .worker.workspace_bundle import WorkspaceInvalid, sha, validate

TYPES = {".csv": "text/csv", ".txt": "text/plain", ".md": "text/plain", ".json": "application/json"}


def artifact_files(files):
    artifacts = {}
    for path, data in files.items():
        if not path.startswith("artifacts/"):
            continue
        kind = TYPES.get(PurePosixPath(path).suffix.lower())
        try:
            text = data.decode("utf-8")
        except UnicodeError:
            raise WorkspaceInvalid("SANDBOX_ARTIFACT_INVALID") from None
        if kind is None or any(ord(char) < 32 and char not in "\r\n\t" for char in text):
            raise WorkspaceInvalid("SANDBOX_ARTIFACT_INVALID")
        artifacts[path] = (data, kind)
    return artifacts


async def snapshot_artifacts(manager, snapshot, run_id):
    files, _ = validate(await manager._read_snapshot(snapshot))
    return [{
        "snapshot_id": str(snapshot.id), "execution_id": str(snapshot.execution), "workspace_version": snapshot.version,
        "path": path, "size": len(data), "sha256": sha(data), "media_type": kind, "task_id": run_id, "run_id": run_id,
    } for path, (data, kind) in artifact_files(files).items()]


async def product_status(manager, principal, run_id):
    async with manager.database.transaction() as session:
        task = await manager._authorized(session, principal, run_id)
        if not task.configuration.get("sandbox"):
            return None
        owner = await manager._owner(session, run_id)
        if owner is None:
            return {"state": "WAITING_FOR_TOOL", "executions": [], "artifacts": []}
        lease = await manager._live(session, owner.id)
        rows = (await session.execute(
            select(Execution, Lease.generation).join(Lease, Lease.id == Execution.sandbox)
            .where(Execution.owner == owner.id).order_by(Execution.deadline.desc()).limit(12)
        )).all()
        snapshots = (await session.scalars(
            select(Snapshot).join(Execution, Snapshot.execution == Execution.id).where(
                Snapshot.owner == owner.id, Snapshot.state == "PUBLISHED", Execution.state == "SUCCEEDED",
            ).order_by(Snapshot.version)
        )).all()
    artifacts = []
    for snapshot in snapshots:
        artifacts.extend(await snapshot_artifacts(manager, snapshot, run_id))
    executions = [dict(manager._execution_view(execution), generation=generation) for execution, generation in rows]
    state = ("CANCEL_PENDING" if executions and executions[0]["cancel_requested"]
             and executions[0]["state"] in {"RESERVED", "SUBMITTED", "INDETERMINATE", "QUIESCING"}
             else executions[0]["state"] if executions else None)
    if lease and lease.state == "PROVISIONING":
        state = "PROVISIONING"
    return {"state": state or ("QUEUED" if owner.queue_until else "WAITING_FOR_TOOL"),
            "executions": executions, "artifacts": artifacts}


async def download(manager, principal, run_id, snapshot_id, path):
    async with manager.database.transaction() as session:
        task = await manager._authorized(session, principal, run_id)
        if not task.configuration.get("sandbox"):
            return None
        snapshot = await session.scalar(select(Snapshot).join(Owner, Owner.id == Snapshot.owner)
                                        .join(Execution, Execution.id == Snapshot.execution)
                                        .where(Snapshot.id == snapshot_id, Owner.run_id == run_id,
                                               Owner.deployment == manager.worker.deployment,
                                               Snapshot.state == "PUBLISHED", Execution.state == "SUCCEEDED"))
    if snapshot is None:
        return None
    files, _ = validate(await manager._read_snapshot(snapshot))
    return artifact_files(files).get(path)
