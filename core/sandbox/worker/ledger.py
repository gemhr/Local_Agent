"""Worker 自有 SQLite WAL。事务只保护本机事实，Docker 请求在事务之外。"""

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from .contracts import PROFILE

SCHEMA_V1 = """
CREATE TABLE installation (
    id TEXT PRIMARY KEY, deployment TEXT NOT NULL, daemon TEXT NOT NULL, image TEXT NOT NULL
);
CREATE TABLE owners (id TEXT PRIMARY KEY, fence INTEGER NOT NULL);
CREATE TABLE sandboxes (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES owners(id), generation INTEGER NOT NULL,
    create_intent TEXT NOT NULL, digest TEXT NOT NULL, status TEXT NOT NULL,
    create_sent INTEGER NOT NULL DEFAULT 0, container_id TEXT,
    reclaim_intent TEXT, create_ms INTEGER, release_ms INTEGER, observed_at REAL,
    error TEXT, UNIQUE(owner,generation)
);
CREATE TABLE executions (
    id TEXT PRIMARY KEY, sandbox TEXT NOT NULL UNIQUE REFERENCES sandboxes(id),
    operation TEXT NOT NULL UNIQUE, digest TEXT NOT NULL, admitted_at REAL NOT NULL,
    deadline REAL NOT NULL, status TEXT NOT NULL, dispatch_intent INTEGER NOT NULL DEFAULT 0,
    cancel_intent TEXT, stop_intent TEXT, stop_requested_at REAL,
    termination_confirmed INTEGER NOT NULL DEFAULT 0, stopped_at REAL,
    release_pending INTEGER NOT NULL DEFAULT 1, final_status TEXT, output TEXT,
    start_ms INTEGER, oom_killed INTEGER, error TEXT
);
CREATE TABLE intents (
    id TEXT PRIMARY KEY, sandbox TEXT NOT NULL REFERENCES sandboxes(id),
    action TEXT NOT NULL, execution TEXT, digest TEXT NOT NULL
);
PRAGMA user_version = 1;
"""

EXEC_V2 = SCHEMA_V1.split("CREATE TABLE executions", 1)[1].split("CREATE TABLE intents", 1)[0]
EXEC_V2 = "CREATE TABLE executions" + EXEC_V2.replace(
    "sandbox TEXT NOT NULL UNIQUE", "sandbox TEXT NOT NULL",
).replace("oom_killed INTEGER, error TEXT", "oom_killed INTEGER, error TEXT, fence INTEGER, commit_intent TEXT")
INDEXES_V2 = """
CREATE UNIQUE INDEX sandbox_live_owner ON sandboxes(owner) WHERE status <> 'RECLAIMED';
CREATE UNIQUE INDEX sandbox_live_execution ON executions(sandbox) WHERE status IN
    ('ACCEPTED','RUNNING','QUIESCING','UNKNOWN','STOPPED') AND release_pending=1;
CREATE INDEX sandbox_execution_history ON executions(sandbox, admitted_at);
PRAGMA user_version = 2;
"""
SCHEMA = SCHEMA_V1.replace("PRAGMA user_version = 1;", "").replace(
    "image TEXT NOT NULL", "image TEXT NOT NULL, profile TEXT NOT NULL",
).replace("error TEXT, UNIQUE(owner,generation)", "error TEXT, restore_intent TEXT, restored_digest TEXT, "
          "supervisor_boot TEXT, UNIQUE(owner,generation)")
SCHEMA = SCHEMA.split("CREATE TABLE executions", 1)[0] + EXEC_V2 + "CREATE TABLE intents" + SCHEMA.split(
    "CREATE TABLE intents", 1,
)[1] + INDEXES_V2


class Ledger:
    def __init__(self, state_dir: Path, deployment: str, daemon: str, image: str, *, initialize=False, profile=PROFILE):
        # 初始化必须显式执行。意外遗失磁盘不能自动变成一个全新的 Worker 安装。
        if initialize:
            state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = (state_dir / "worker.lock").open("a+b")
        try:
            self._lock()
            path = state_dir / "worker.sqlite3"
            if initialize and path.exists():
                raise ValueError("sandbox ledger already exists")
            self.db = sqlite3.connect(path.as_uri() + ("?mode=rwc" if initialize else "?mode=rw"),
                                      uri=True, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys=ON")
            if self.db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise ValueError("sandbox ledger requires SQLite WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA wal_autocheckpoint=256")
            self.db.execute("PRAGMA journal_size_limit=8388608")
            if initialize:
                self.db.executescript("BEGIN IMMEDIATE;" + SCHEMA)
                self.db.execute("INSERT INTO installation VALUES (?,?,?,?,?)",
                                (str(uuid4()), deployment, daemon, image, profile))
                self.db.commit()
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if (version not in {1, 2}
                    or self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                    or self.db.execute("PRAGMA foreign_key_check").fetchone() is not None):
                raise ValueError("sandbox ledger integrity check failed")
            records = self.db.execute("SELECT * FROM installation").fetchall()
            expected = (deployment, daemon, image) if version == 1 else (deployment, daemon, image, profile)
            if (len(records) != 1 or tuple(records[0])[1:] != expected
                    or (version == 1 and profile != PROFILE)):
                raise ValueError("sandbox installation identity mismatch")
            self.installation = records[0]["id"]
            self.profile = profile
            self.identity = (self.installation, deployment, daemon, image, profile)
            self.path = path
            self.file_id = path.stat().st_dev, path.stat().st_ino
            if version == 1:
                self._migrate()
        except BaseException:
            self.close()
            raise

    def verify_identity(self):
        stat = self.path.stat()
        lock_stat = self.path.with_name("worker.lock").stat()
        locked = os.fstat(self.lock.fileno())
        rows = self.db.execute("SELECT * FROM installation").fetchall()
        return ((stat.st_dev, stat.st_ino) == self.file_id
                and (lock_stat.st_dev, lock_stat.st_ino) == (locked.st_dev, locked.st_ino)
                and len(rows) == 1
                and tuple(rows[0]) == self.identity and self.db.execute("PRAGMA user_version").fetchone()[0] == 2)

    def _migrate(self):
        # 所有旧字段保持原值，UNKNOWN 和未释放状态也不例外。
        fields = ",".join(row["name"] for row in self.db.execute("PRAGMA table_info(executions)"))
        self.db.executescript(
            "BEGIN IMMEDIATE; ALTER TABLE executions RENAME TO executions_v1;" + EXEC_V2
            + f"INSERT INTO executions ({fields}) SELECT {fields} FROM executions_v1;"
            + "DROP TABLE executions_v1;"
            + "ALTER TABLE installation ADD COLUMN profile TEXT NOT NULL DEFAULT 'tmpfs-v1';"
            + "ALTER TABLE sandboxes ADD COLUMN restore_intent TEXT;"
            + "ALTER TABLE sandboxes ADD COLUMN restored_digest TEXT;"
            + "ALTER TABLE sandboxes ADD COLUMN supervisor_boot TEXT;"
            + INDEXES_V2
        )
        self.db.commit()

    def _lock(self):
        if os.name == "nt":
            # Windows 用于账本协议测试；服务部署入口要求 Linux。
            import msvcrt
            self.lock.seek(0)
            msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def close(self):
        if hasattr(self, "db"):
            self.db.close()
        self.lock.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def row(self, statement, *params):
        return self.db.execute(statement, params).fetchone()

    def sandbox(self, sid):
        return self.row("SELECT * FROM sandboxes WHERE id=?", sid)

    def execution(self, sid):
        return self.row("SELECT * FROM executions WHERE sandbox=? ORDER BY admitted_at DESC,rowid DESC LIMIT 1", sid)

    def live(self):
        return self.db.execute("SELECT * FROM sandboxes WHERE status != 'RECLAIMED'").fetchall()
