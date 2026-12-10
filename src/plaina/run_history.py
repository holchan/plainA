"""Read-only execution summaries derived from the canonical workspace history."""

from .api import ApiError, decode, encode, validate_record
from .workspace import Workspace


MAX_PAGE_SIZE = 1000
_STATUSES = frozenset(("accepted", "running", "succeeded", "failed", "interrupted"))
_MAX_SEQUENCE = 2**63 - 1

# Project metadata in SQLite: input/output payloads and arbitrary error text must
# not be loaded into dashboard summaries, even for a large retained result.
_SUMMARY = """
    json_object(
        'command_id', json_extract(r.body, '$.command_id'),
        'target', json_extract(r.body, '$.target'),
        'definition', json_extract(r.body, '$.definition'),
        'parent', json_extract(r.body, '$.parent'),
        'status', json_extract(r.body, '$.status'),
        'dispatch', json_extract(r.body, '$.dispatch'),
        'error_code', json_extract(r.body, '$.error.code')
    ) AS summary
"""
_RECEIPT = """
    SELECT json_object(
        'command_id', json_extract(body, '$.command_id'),
        'disposition', json_extract(body, '$.disposition'),
        'refs', json_extract(body, '$.refs'),
        'cursor', json_extract(body, '$.cursor'),
        'error_code', json_extract(body, '$.error.code')
    ) FROM receipts WHERE id=?
"""


def _json(text):
    return decode(text.encode("utf-8"))


def _invalid(message):
    raise ApiError("invalid_selection", message)


def _validate_port(value):
    if type(value) is not str or not value:
        _invalid("Target port must be a nonempty strict-Unicode string")
    try:
        encode(value)
    except ApiError as error:
        if error.error["code"] == "size_limit":
            raise
        _invalid("Target port must be a nonempty strict-Unicode string")


class RunHistory:
    """Borrow an open Workspace; never open, recover, execute or close its host.

    Queries raise ApiError on invalid selections or unavailable references.
    Pages contain newest-first summaries at a fixed persisted event boundary.
    """

    def __init__(self, workspace: Workspace):
        if not isinstance(workspace, Workspace):
            raise TypeError("RunHistory requires an open Workspace")
        self.workspace = workspace

    def page(self, *, limit=100, cursor=None, status=None, target=None, parent=None,
             target_port=None):
        """Return records and a nullable continuation cursor bound to the filters.

        Status is an exact execution status; target is an exact instance Ref.
        Target port matches captured target.port exactly, independently of target.
        Parent is None (all), 'root' (no parent), or an execution Ref (direct children).
        Continue with the same filters. Start without a cursor to refresh.
        """
        if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE:
            _invalid("History limit must be 1..1000")
        if status is not None and (type(status) is not str or status not in _STATUSES):
            _invalid("Unknown execution status")
        if target_port is not None:
            _validate_port(target_port)
        if target is not None:
            validate_record("Ref", target, "invalid_selection")
            self.workspace.object_id(target)
        if parent is not None and parent != "root":
            if type(parent) is not dict:
                _invalid("Parent must be 'root' or an execution Ref")
            try:
                validate_record("Ref", parent, "invalid_selection")
            except ApiError:
                _invalid("Parent must be 'root' or an execution Ref")
            self.workspace.object_id(parent)
        if cursor is not None:
            self._validate_cursor(cursor, status, target, parent, target_port)

        with self.workspace.read() as connection:
            connection.execute("PRAGMA query_only=ON")
            if parent is not None and parent != "root":
                exists = connection.execute(
                    "SELECT 1 FROM objects WHERE id=? AND kind='execution'",
                    (parent["object"],)).fetchone()
                if exists is None:
                    raise ApiError("missing_reference", "Parent execution is missing", [parent])
            current = connection.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
            through = current if cursor is None else cursor["through"]
            before = through if cursor is None else cursor["before"]
            if through > current:
                _invalid("History cursor is ahead of this workspace")
            rows = connection.execute(f"""
                WITH created AS (
                    SELECT object_id, min(seq) AS created_sequence, max(seq) AS observed_sequence
                    FROM events WHERE kind='execution' AND seq<=:through
                    GROUP BY object_id
                )
                SELECT c.object_id, c.created_sequence, e.seq AS observed_sequence,
                       e.revision, {_SUMMARY}
                FROM created c
                JOIN events e ON e.seq=c.observed_sequence
                JOIN revisions r ON r.object_id=e.object_id
                    AND r.kind='execution' AND r.revision=e.revision
                WHERE c.created_sequence<=:before
                    AND (:status IS NULL OR json_extract(r.body, '$.status')=:status)
                    AND (:target IS NULL OR json_extract(r.body, '$.target.node.object')=:target)
                    AND (:target_port IS NULL OR json_extract(r.body, '$.target.port')=:target_port)
                    AND (:parent IS NULL
                         OR (:parent='root' AND json_extract(r.body, '$.parent') IS NULL)
                         OR json_extract(r.body, '$.parent.execution.object')=:parent_id)
                ORDER BY c.created_sequence DESC LIMIT :limit
            """, {"before": before, "through": through, "status": status,
                  "target": None if target is None else target["object"],
                  "target_port": target_port,
                  "parent": None if parent is None else "root" if parent == "root" else "execution",
                  "parent_id": parent["object"] if type(parent) is dict else None,
                  "limit": limit + 1}).fetchall()
            records = [self._record(connection, row) for row in rows[:limit]]
            next_cursor = None
            if len(rows) > limit:
                version = 3 if target_port is not None else 1 if parent is None else 2
                next_cursor = {"version": version, "workspace": self.workspace.id,
                               "through": through, "before": rows[limit - 1]["created_sequence"] - 1,
                               "status": status, "target": None if target is None else dict(target)}
                if version >= 2:
                    next_cursor["parent"] = dict(parent) if type(parent) is dict else parent
                if version == 3:
                    next_cursor["target_port"] = target_port
            return {"records": records, "next_cursor": next_cursor,
                    "through": f"{self.workspace.id}:{through}"}

    def get(self, execution):
        """Return one current execution summary; missing/wrong-kind refs fail."""
        object_id = self.workspace.object_id(execution)
        with self.workspace.read() as connection:
            connection.execute("PRAGMA query_only=ON")
            row = connection.execute(f"""
                SELECT e.object_id, e.seq AS observed_sequence, e.revision,
                       (SELECT min(seq) FROM events
                        WHERE object_id=e.object_id AND kind='execution') AS created_sequence,
                       {_SUMMARY}
                FROM events e JOIN revisions r ON r.object_id=e.object_id
                    AND r.kind='execution' AND r.revision=e.revision
                WHERE e.seq=(SELECT max(seq) FROM events
                             WHERE object_id=? AND kind='execution')
            """, (object_id,)).fetchone()
            if row is None:
                raise ApiError("missing_reference", "Execution is missing", [execution])
            return self._record(connection, row)

    def receipt(self, command_id):
        """Return a persisted receipt summary, or None when no receipt exists.

        Absence does not mean rejection: malformed commands need not persist a
        receipt, and an attempt may not yet have published one.
        """
        if type(command_id) is not str or not command_id:
            _invalid("Command id must be a nonempty string")
        with self.workspace.read() as connection:
            connection.execute("PRAGMA query_only=ON")
            return self._receipt(connection, command_id)

    def _receipt(self, connection, command_id):
        row = connection.execute(_RECEIPT, (command_id,)).fetchone()
        return None if row is None else _json(row[0])

    def _record(self, connection, row):
        record = _json(row["summary"])
        record.update(execution_id=row["object_id"], ref=self.workspace.ref(row["object_id"]),
                      revision=row["revision"], created_sequence=row["created_sequence"],
                      observed_sequence=row["observed_sequence"],
                      receipt=self._receipt(connection, record["command_id"]),
                      timings={"accepted_at": None, "started_at": None,
                               "finished_at": None, "duration_ms": None})
        return record

    def _validate_cursor(self, cursor, status, target, parent, target_port):
        fields = {"version", "workspace", "through", "before", "status", "target"}
        if type(cursor) is not dict:
            _invalid("Invalid history cursor fields")
        version = cursor.get("version")
        if (type(version) is not int or version not in (1, 2, 3)
                or cursor.get("workspace") != self.workspace.id):
            _invalid("Unsupported or foreign history cursor")
        if version >= 2:
            fields.add("parent")
        if version == 3:
            fields.add("target_port")
        if set(cursor) != fields:
            _invalid("Invalid history cursor fields")
        if version == 3:
            _validate_port(cursor["target_port"])
        if any(type(cursor[key]) is not int or not 0 <= cursor[key] <= _MAX_SEQUENCE
               for key in ("through", "before")) or cursor["before"] > cursor["through"]:
            _invalid("Invalid history cursor sequence")
        if (cursor["status"] != status or cursor["target"] != target
                or cursor.get("parent") != parent or cursor.get("target_port") != target_port):
            _invalid("History cursor filters changed")
