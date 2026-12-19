"""个人 Connector 的 SQLite 命令、发前意图及确认结果台账。"""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sqlite3


@contextmanager
def open_ledger(workspace: Path):
    # 独立锁库的事务只驻留本地，同一用户及可写根只允许一个 Connector。
    state = Path.home() / ".agentcore-connector"
    state.mkdir(mode=0o700, exist_ok=True)
    key = sha256(str(workspace).casefold().encode() if workspace.drive else str(workspace).encode()).hexdigest()
    lock = sqlite3.connect(state / f"{key}.lock", timeout=0)
    try:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            raise RuntimeError("PERSONAL_RUNTIME_WORKSPACE_BUSY") from None
        with closing(sqlite3.connect(state / f"{key}.sqlite3")) as database:
            yield ConnectorLedger(database)
    finally:
        lock.close()


class ConnectorLedger:
    def __init__(self, database):
        self.database = database
        database.row_factory = sqlite3.Row
        database.execute("PRAGMA journal_mode = WAL")
        database.execute("PRAGMA synchronous = FULL")
        version = database.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1, 2):
            raise RuntimeError("PERSONAL_RUNTIME_LEDGER_VERSION")
        if not version:
            database.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE operations (
                    id TEXT PRIMARY KEY, digest TEXT NOT NULL, request TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'RECEIVED', session_id TEXT, user_message_id TEXT,
                    result TEXT, abort_accepted INTEGER, settled INTEGER NOT NULL DEFAULT 0, resource TEXT
                );
                CREATE TABLE deliveries (
                    id TEXT PRIMARY KEY, operation_id TEXT NOT NULL, digest TEXT NOT NULL,
                    generation INTEGER NOT NULL, kind TEXT NOT NULL
                );
                PRAGMA user_version = 2;
                COMMIT;
            """)
        elif version == 1:
            database.executescript("""
                BEGIN IMMEDIATE;
                ALTER TABLE operations ADD COLUMN resource TEXT;
                PRAGMA user_version = 2;
                COMMIT;
            """)

    def get(self, operation_id):
        return self.database.execute("SELECT * FROM operations WHERE id = ?", (str(operation_id),)).fetchone()

    def occupied(self, operation_id):
        return self.database.execute(
            "SELECT 1 FROM operations WHERE id <> ? AND state IN ('SESSION_INTENT','BOUND','PROMPT_INTENT') LIMIT 1",
            (str(operation_id),),
        ).fetchone() is not None

    def receive(self, delivery):
        with self.database:
            if delivery.kind == "START":
                self.database.execute(
                    "INSERT INTO operations (id, digest, request) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                    (str(delivery.operation_id), delivery.digest, json.dumps(delivery.request, ensure_ascii=False)),
                )
            row = self.get(delivery.operation_id)
            if row is not None and row["digest"] != delivery.digest:
                raise RuntimeError("PERSONAL_RUNTIME_LEDGER_DIGEST_CONFLICT")
            facts = (str(delivery.operation_id), delivery.digest, delivery.generation, delivery.kind)
            self.database.execute(
                "INSERT INTO deliveries VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING", (str(delivery.id), *facts),
            )
            existing = self.database.execute(
                "SELECT operation_id, digest, generation, kind FROM deliveries WHERE id = ?", (str(delivery.id),),
            ).fetchone()
            if tuple(existing) != facts:
                raise RuntimeError("PERSONAL_RUNTIME_LEDGER_DIGEST_CONFLICT")
        return row

    def _update(self, sql, values):
        with self.database:
            cursor = self.database.execute(sql, values)
            if cursor.rowcount != 1:
                raise RuntimeError("PERSONAL_RUNTIME_LEDGER_STATE_CONFLICT")

    def session_intent(self, operation_id):
        self._update("UPDATE operations SET state = 'SESSION_INTENT' WHERE id = ? AND state = 'RECEIVED'",
                     (str(operation_id),))

    def bind(self, operation_id, session_id, message_id):
        self._update(
            "UPDATE operations SET session_id = ?, user_message_id = ?, state = 'BOUND' "
            "WHERE id = ? AND state = 'SESSION_INTENT'", (session_id, message_id, str(operation_id)),
        )

    def record_resource(self, operation_id, resource):
        self._update("UPDATE operations SET resource = ? WHERE id = ?",
                     (json.dumps(resource, ensure_ascii=False), str(operation_id)))

    def bind_accepted_message(self, operation_id, message_id):
        self._update("UPDATE operations SET user_message_id = ? WHERE id = ? AND state = 'PROMPT_INTENT' "
                     "AND user_message_id IS NULL", (message_id, str(operation_id)))

    def prompt_intent(self, operation_id):
        self._update("UPDATE operations SET state = 'PROMPT_INTENT' WHERE id = ? AND state = 'BOUND'",
                     (str(operation_id),))

    def finish(self, operation_id, result):
        encoded = json.dumps(result, ensure_ascii=False)
        self._update(
            "UPDATE operations SET result = ?, state = 'RESULT' WHERE id = ? AND (result IS NULL OR result = ?)",
            (encoded, str(operation_id), encoded),
        )

    def record_abort(self, operation_id, accepted):
        self._update("UPDATE operations SET abort_accepted = ? WHERE id = ?", (int(accepted), str(operation_id)))

    def settle(self, operation_id):
        self._update("UPDATE operations SET settled = 1 WHERE id = ? AND state = 'RESULT'", (str(operation_id),))
