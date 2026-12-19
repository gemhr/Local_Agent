"""SQLite WP2 升级与有界快照的直接回归。"""

import json
import sqlite3
from uuid import uuid4

import pytest

from core.sandbox.store import HEADER, SnapshotStore
from core.sandbox.worker.ledger import Ledger, SCHEMA_V1
from core.sandbox.worker.workspace_bundle import WIRE_LIMIT, WorkspaceInvalid, pack, validate


def test_sqlite_upgrade_preserves_installation_uncertainty_and_history(tmp_path):
    path = tmp_path / "worker.sqlite3"
    db = sqlite3.connect(path)
    db.executescript(SCHEMA_V1)
    installation = (str(uuid4()), "fixture", "test-daemon", "sha256:" + "c"*64)
    db.execute("INSERT INTO installation VALUES (?,?,?,?)", installation)
    owner, sid, eid, create, operation = [str(uuid4()) for _ in range(5)]
    db.execute("INSERT INTO owners VALUES (?,?)", (owner, 7))
    db.execute("INSERT INTO sandboxes(id,owner,generation,create_intent,digest,status) VALUES (?,?,?,?,?,'READY')",
               (sid, owner, 2, create, "b"*64))
    db.execute("INSERT INTO executions(id,sandbox,operation,digest,admitted_at,deadline,status,release_pending) "
               "VALUES (?,?,?,?,1,2,'UNKNOWN',0)", (eid, sid, operation, "a"*64))
    db.commit()
    db.close()
    ledger = Ledger(tmp_path, *installation[1:])
    try:
        assert ledger.installation == installation[0]
        assert ledger.db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert ledger.execution(sid)["status"] == "UNKNOWN"
        assert not ledger.execution(sid)["release_pending"]
        statement = ("INSERT INTO executions(id,sandbox,operation,digest,admitted_at,deadline,status) "
                     "VALUES (?,?,?,?,3,4,'ACCEPTED')")
        ledger.db.execute(statement, (str(uuid4()), sid, str(uuid4()), "a"*64))
        with pytest.raises(sqlite3.IntegrityError):
            ledger.db.execute(statement, (str(uuid4()), sid, str(uuid4()), "b"*64))
        assert ledger.row("SELECT count(*) FROM executions")[0] == 2
        ledger.db.execute("PRAGMA user_version=88")
    finally:
        ledger.close()
    with pytest.raises(ValueError, match="integrity check"):
        Ledger(tmp_path, *installation[1:])


def test_snapshot_fixed_writes_and_canonical_paths(tmp_path):
    target = tmp_path / "arena"
    store = SnapshotStore.initialize(target, 2)
    raw = pack({"src/table.csv": b"name,value\nexample,42\n"})
    digest = validate(raw)[1]["digest"]
    store.write(1, raw, digest)
    assert SnapshotStore(target, 2).read(1, len(raw), digest) == raw
    assert target.stat().st_size == HEADER.size + 2 * WIRE_LIMIT
    with pytest.raises(ValueError, match="invalid snapshot slot"):
        store.write(2, raw, digest)
    for invalid in ("/etc/passwd", "../x", "src/../x", "src\\x", "src//x", "AUX.txt", "a:b"):
        with pytest.raises(WorkspaceInvalid):
            pack({invalid: b"x"})
    for files in ({"a/X": b"x", "A/z": b"x"}, {"a": b"x", "a/b": b"x"},
                  {f"f{i}":b"x" for i in range(25)}, {"oversized": b"x" * 65537},
                  {str(i): b"x"*65536 for i in range(5)}):
        with pytest.raises(WorkspaceInvalid):
            pack(files)
    edited = json.loads(raw)
    edited["files"][0]["size"] += 1
    with pytest.raises(WorkspaceInvalid):
        validate(json.dumps(edited).encode())
