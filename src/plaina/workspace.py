"""Targeted SQLite persistence and an exclusive foreground workspace host.

Transactions contain local records only. Runtime input resolution, source reads,
module loading and leaf calls must finish outside these writer transactions.
"""

from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import sqlite3
import uuid

from .api import ApiError, decode, encode


MAX_CATALOGUE_PAGE_SIZE = 1000
_COMPOSITION_NAME = "json_extract(CAST(body AS TEXT), '$.name')"
_TOP_LEVEL_COMPOSITION = """
    kind='instance'
    AND json_extract(CAST(body AS TEXT), '$.implementation_kind')='composition'
    AND json_type(CAST(body AS TEXT), '$.owner')='null'
    AND json_type(CAST(body AS TEXT), '$.name')='text'
"""
_COMPOSITION_SELECT = f"""
    SELECT id, revision, {_COMPOSITION_NAME} AS name
    FROM objects INDEXED BY composition_catalog_name_id
    WHERE {_TOP_LEVEL_COMPOSITION}
"""


def identity(prefix):
    return f"{prefix}-{uuid.uuid4().hex}"


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


class Workspace:
    def __init__(self, path):
        self.path = Path(path).resolve()
        directory = self.path / ".plaina"
        directory.mkdir(parents=True, exist_ok=True)
        self.database = directory / "workspace.sqlite3"
        self._lock = (directory / "host.lock").open("a+b")
        self._closed = False
        try:
            self._acquire()
            self._initialize()
        except BaseException:
            self._lock.close()
            raise

    def _acquire(self):
        # OS ownership disappears on process exit; stale PID files are not leases.
        self._lock.seek(0, os.SEEK_END)
        if self._lock.tell() == 0:
            self._lock.write(b"0")
            self._lock.flush()
        self._lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ApiError("conflict", "Workspace already has a foreground host") from None

    def _connect(self):
        if self._closed:
            raise ApiError("interrupted", "Workspace is closed")
        connection = sqlite3.connect(self.database, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    def _initialize(self):
        with closing(self._connect()) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2):
                raise ApiError("invalid_version", "Unsupported workspace format")
            if version == 0 and connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'"
            ).fetchone() is not None:
                raise ApiError("invalid_version", "Unversioned workspace records require their original reader")
            # Journal mode persists in the database; only change admitted formats.
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS objects(
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL,
                    revision TEXT NOT NULL, body BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS cells(
                    object_id TEXT NOT NULL REFERENCES objects(id), kind TEXT NOT NULL,
                    revision TEXT NOT NULL, body BLOB NOT NULL,
                    PRIMARY KEY(object_id, kind));
                CREATE TABLE IF NOT EXISTS revisions(
                    object_id TEXT NOT NULL, kind TEXT NOT NULL,
                    revision TEXT NOT NULL, body BLOB NOT NULL,
                    PRIMARY KEY(object_id, kind, revision));
                CREATE TABLE IF NOT EXISTS receipts(
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, body BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS commands(id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, object_id TEXT NOT NULL,
                    revision TEXT NOT NULL, kind TEXT NOT NULL, command_id TEXT);
                CREATE TABLE IF NOT EXISTS code(
                    sha256 TEXT NOT NULL, artifact TEXT NOT NULL, source BLOB NOT NULL,
                    PRIMARY KEY(sha256, artifact));
                CREATE TABLE IF NOT EXISTS executions(
                    id TEXT PRIMARY KEY REFERENCES objects(id), root TEXT NOT NULL,
                    depth INTEGER NOT NULL, descendants INTEGER NOT NULL DEFAULT 0,
                    retained_bytes INTEGER NOT NULL DEFAULT 0, deadline REAL NOT NULL,
                    limits BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS slots(
                    parent TEXT NOT NULL, edge TEXT NOT NULL, iteration INTEGER NOT NULL,
                    child TEXT NOT NULL UNIQUE REFERENCES objects(id),
                    PRIMARY KEY(parent, edge, iteration));
            """)
            connection.execute(f"""
                CREATE INDEX IF NOT EXISTS composition_catalog_name_id
                ON objects({_COMPOSITION_NAME}, id, revision)
                WHERE {_TOP_LEVEL_COMPOSITION}
            """)
            if version < 2:
                # Version 1 has no recovery metadata. Derive the small index once
                # in SQLite, without transferring historical payloads to Python.
                # Keep original object/revision bytes untouched during migration.
                connection.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE pending_executions(
                        id TEXT PRIMARY KEY REFERENCES objects(id));
                    INSERT INTO pending_executions
                        SELECT objects.id FROM objects JOIN executions ON objects.id=executions.id
                        WHERE json_extract(CAST(objects.body AS TEXT), '$.status') IN ('accepted','running');
                    PRAGMA user_version=2;
                    COMMIT;
                """)
            connection.execute("INSERT OR IGNORE INTO meta VALUES('workspace', ?)",
                               (identity("workspace"),))
            self.id = connection.execute("SELECT value FROM meta WHERE key='workspace'").fetchone()[0]
        while True:
            with self.write() as connection:
                unfinished = connection.execute(
                    "SELECT objects.* FROM pending_executions "
                    "JOIN objects ON objects.id=pending_executions.id LIMIT 32"
                ).fetchall()
                for row in unfinished:
                    body = decode(row["body"])
                    # Never replay or turn possible dispatch into definite failure.
                    unknown = body["dispatch"] == "unknown"
                    body.update(status="interrupted", outputs=None, error={
                        "code": "dispatch_unknown" if unknown else "interrupted",
                        "message": "Foreground host ended before terminal publication",
                        "refs": [self.ref(row["id"])], "evidence": []})
                    self.put(connection, row["id"], "execution", body)
            if not unfinished:
                break

    def ref(self, object_id):
        return {"workspace": self.id, "object": object_id}

    def object_id(self, ref):
        from .api import validate_record
        validate_record("Ref", ref)
        if ref["workspace"] != self.id:
            raise ApiError("missing_reference", "Reference belongs to another workspace", [ref])
        return ref["object"]

    @contextmanager
    def read(self):
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            yield connection
            connection.commit()
        finally:
            connection.close()

    @contextmanager
    def write(self):
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get(self, connection, ref, kind=None):
        object_id = self.object_id(ref)
        row = connection.execute("SELECT * FROM objects WHERE id=?", (object_id,)).fetchone()
        if row is None or (kind is not None and row["kind"] != kind):
            raise ApiError("missing_reference", "Object is missing or has a different kind", [ref])
        return {"ref": ref, "kind": row["kind"], "revision": row["revision"],
                "body": decode(row["body"])}

    def cell(self, connection, ref, kind):
        self.get(connection, ref, "instance")
        row = connection.execute("SELECT revision,body FROM cells WHERE object_id=? AND kind=?",
                                 (ref["object"], kind)).fetchone()
        if row is None:
            raise ApiError("missing_reference", "Requested cell is absent", [ref])
        return row["revision"], decode(row["body"])

    def put(self, connection, object_id, kind, body, command_id=None, revision=None):
        revision = revision or identity("revision")
        encoded = encode(body)
        connection.execute("INSERT INTO objects VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                           "revision=excluded.revision, body=excluded.body",
                           (object_id, kind, revision, encoded))
        if kind == "execution":
            # This index is derived from the canonical body in the same commit.
            if body["status"] in ("accepted", "running"):
                connection.execute("INSERT OR IGNORE INTO pending_executions VALUES(?)", (object_id,))
            else:
                connection.execute("DELETE FROM pending_executions WHERE id=?", (object_id,))
        self._history(connection, object_id, kind, revision, encoded, command_id)
        return revision

    def put_cell(self, connection, ref, kind, body, command_id=None, revision=None):
        revision = revision or identity(kind)
        encoded = encode(body)
        connection.execute("INSERT INTO cells VALUES(?,?,?,?) ON CONFLICT(object_id,kind) "
                           "DO UPDATE SET revision=excluded.revision,body=excluded.body",
                           (ref["object"], kind, revision, encoded))
        self._history(connection, ref["object"], kind, revision, encoded, command_id)
        return revision

    def _history(self, connection, object_id, kind, revision, encoded, command_id):
        connection.execute("INSERT INTO revisions VALUES(?,?,?,?)",
                           (object_id, kind, revision, encoded))
        connection.execute("INSERT INTO events(object_id,revision,kind,command_id) VALUES(?,?,?,?)",
                           (object_id, revision, kind, command_id))

    def cursor(self, connection):
        seq = connection.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
        return f"{self.id}:{seq}"

    def list_compositions(self, *, limit=100, cursor=None):
        """Return a bounded read-only page of saved top-level composition metadata."""
        if type(limit) is not int or not 1 <= limit <= MAX_CATALOGUE_PAGE_SIZE:
            raise ApiError("invalid_selection", "Composition limit must be 1..1000")
        if cursor is not None:
            self._validate_composition_cursor(cursor)

        with self.read() as connection:
            connection.execute("PRAGMA query_only=ON")
            if cursor is None:
                rows = connection.execute(
                    _COMPOSITION_SELECT + " ORDER BY name, id LIMIT ?", (limit + 1,)
                ).fetchall()
            else:
                rows = connection.execute(
                    _COMPOSITION_SELECT + " AND name=? AND id>? ORDER BY id LIMIT ?",
                    (cursor["name"], cursor["object"], limit + 1),
                ).fetchall()
                if len(rows) <= limit:
                    rows.extend(connection.execute(
                        _COMPOSITION_SELECT + " AND name>? ORDER BY name, id LIMIT ?",
                        (cursor["name"], limit + 1 - len(rows)),
                    ))
            page = rows[:limit]
            next_cursor = None
            if len(rows) > limit:
                last = page[-1]
                next_cursor = {"version": 1, "workspace": self.id,
                               "name": last["name"], "object": last["id"]}
            compositions = [{
                "ref": self.ref(row["id"]),
                "revision": row["revision"],
                "name": row["name"],
                "implementation_kind": "composition",
            } for row in page]
            return {"compositions": compositions, "next_cursor": next_cursor}

    def _validate_composition_cursor(self, cursor):
        fields = {"version", "workspace", "name", "object"}
        if type(cursor) is not dict or cursor.keys() != fields:
            raise ApiError("invalid_selection", "Invalid composition cursor fields")
        if (type(cursor["version"]) is not int or cursor["version"] != 1
                or type(cursor["workspace"]) is not str or cursor["workspace"] != self.id
                or type(cursor["name"]) is not str
                or type(cursor["object"]) is not str
                or not cursor["object"]):
            raise ApiError("invalid_selection", "Invalid or foreign composition cursor")
        try:
            encode(cursor)
        except ApiError as error:
            raise ApiError("invalid_selection", "Invalid composition cursor") from error

    def prior_receipt(self, connection, command):
        reserved = connection.execute("SELECT fingerprint FROM commands WHERE id=?",
                                      (command["id"],)).fetchone()
        if reserved is not None and reserved["fingerprint"] != digest(command):
            raise ApiError("command_conflict", "Command id already belongs to a different request")
        row = connection.execute("SELECT fingerprint,body FROM receipts WHERE id=?",
                                 (command["id"],)).fetchone()
        if row is None:
            return None
        if row["fingerprint"] != digest(command):
            raise ApiError("command_conflict", "Command id already belongs to a different request")
        return decode(row["body"])

    def save_receipt(self, connection, command, refs, error=None):
        receipt = {"command_id": command["id"],
                   "disposition": "accepted" if error is None else "rejected", "refs": refs,
                   "cursor": self.cursor(connection), "error": error}
        connection.execute("INSERT INTO receipts VALUES(?,?,?)",
                           (command["id"], digest(command), encode(receipt)))
        return receipt

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(self._lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(self._lock.fileno(), fcntl.LOCK_UN)
        self._lock.close()
