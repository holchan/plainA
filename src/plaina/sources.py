"""Bounded File storage used by the workspace runtime; see docs/files.md."""

from __future__ import annotations

from contextlib import closing, contextmanager
from hashlib import sha256
from itertools import islice
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Callable, Iterable
from uuid import uuid4


MAX_BYTES = 1_048_576
MAX_DERIVATION = 256


class SourceError(RuntimeError):
    """A storage error; its category alone does not prove absence of effects."""

    def __init__(self, code: str, message: str, refs=()):
        super().__init__(message)
        self.error = {"code": code, "message": message, "refs": list(refs), "evidence": []}


class SourceRefused(SourceError):
    """A definite source refusal before any retention was attempted.

    Source adapters must not use this for lost acknowledgements or other errors
    after possible retention. Runtime preserves those outcomes as unknown.
    """


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _operation_fingerprint(operation, args):
    return sha256(_json({"op": operation, "args": args}).encode("utf-8")).hexdigest()


def _text(value, *, nonempty=False):
    if type(value) is not str or (nonempty and not value):
        raise SourceError("invalid_command", "Expected a UTF-8 string")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise SourceError("invalid_utf8", "Unpaired surrogates are not UTF-8") from exc
    return value


def _fields(value, required, optional=()):
    if type(value) is not dict or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        raise SourceError("invalid_command", "Missing or unknown fields")


def _catalog_parameters(text='', *, owner=None, owned=None, offset=0, limit=50):
    _text(text)
    if len(text) > 256:
        raise SourceError("size_limit", "File query text exceeds 256 characters")
    if owner is not None:
        _fields(owner, {"workspace", "object"})
        _text(owner["workspace"], nonempty=True)
        _text(owner["object"], nonempty=True)
    if owned is not None and type(owned) is not bool:
        raise SourceError("invalid_selection", "Owned filter must be a built-in bool or null")
    if type(offset) is not int or offset < 0:
        raise SourceError("invalid_selection", "Offset must be a nonnegative built-in integer")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise SourceError("invalid_selection", "Limit must be a built-in integer within 1..100")


def _selection(value):
    if value is None:
        return None
    if type(value) is not dict or set(value) != {"start", "end"}:
        raise SourceError("invalid_selection", "Use start/end code-point offsets")
    start, end = value["start"], value["end"]
    if type(start) is not int or type(end) is not int or not 0 <= start <= end:
        raise SourceError("invalid_selection", "Offsets must be ordered nonnegative built-in integers")
    return {"start": start, "end": end}


def _capture_catalog_parameters(workspace, *, file=None, parent=None, derived_from=None,
                               file_source=None, offset=0, limit=50):
    refs = [ref for ref in (file, parent, derived_from) if ref is not None]
    if file_source is not None:
        _fields(file_source, {"kind", "ref", "revision", "sha256", "encoding"}, {"selection"})
        refs.append(file_source["ref"])
    for ref in refs:
        _fields(ref, {"workspace", "object"})
        _text(ref["workspace"], nonempty=True)
        _text(ref["object"], nonempty=True)
        if ref["workspace"] != workspace:
            raise SourceError("missing_reference", "Reference belongs to another workspace", [ref])
    if file_source is not None:
        if _text(file_source["kind"]) != "file" or _text(file_source["encoding"]) != "utf-8":
            raise SourceError("invalid_selection", "Expected a UTF-8 File Source")
        digest = _text(file_source["sha256"])
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or _text(file_source["revision"]) != digest:
            raise SourceError("invalid_selection", "File Source revision must equal its SHA-256 digest")
        if "selection" in file_source and _selection(file_source["selection"]) is None:
            raise SourceError("invalid_selection", "Selection must be omitted or start/end")
        if file is not None and file != file_source["ref"]:
            raise SourceError("invalid_selection", "File filter contradicts File Source")
    if type(offset) is not int or offset < 0:
        raise SourceError("invalid_selection", "Offset must be a nonnegative built-in integer")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise SourceError("invalid_selection", "Limit must be a built-in integer within 1..100")


def _decode(data, selection=None):
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise SourceError("invalid_utf8", "Source is not strict UTF-8") from exc
    if selection is None:
        return text
    if selection["end"] > len(text):
        raise SourceError("invalid_selection", "Selection exceeds captured code points")
    return text[selection["start"]:selection["end"]]


def validate_owned_relative_path(value: str) -> str:
    """Return the unchanged name or raise SourceError, without filesystem I/O.

    Check portable relative syntax, the 1024-character path limit and native
    255-unit component limits (UTF-16 on Windows, filesystem bytes elsewhere).
    Destination occupancy, containment and absolute path limits need a FileStore.
    """
    _text(value, nonempty=True)
    if len(value) > 1024:
        raise SourceError("size_limit", "Owned path exceeds 1024 characters")
    parts = value.split("/")
    for part in parts:
        units = len(part.encode("utf-16-le")) // 2 if os.name == "nt" else len(os.fsencode(part))
        if units > 255:
            unit = "UTF-16 code units" if os.name == "nt" else "filesystem bytes"
            raise SourceError("invalid_command", f"Shorten each owned path component to at most 255 {unit}")
        if (not part or part in {".", ".."} or part[-1] in " ."
                or re.search(r'[<>:"/\\|?*\x00-\x1f]', part)
                or part.split(".")[0].rstrip(" ").upper() in {
                    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
                    *(f"COM{i}" for i in "123456789\u00b9\u00b2\u00b3"),
                    *(f"LPT{i}" for i in "123456789\u00b9\u00b2\u00b3"),
                }):
            raise SourceError("invalid_command", "Use a portable relative owned path")
    return "/".join(parts)


def _reference_path_type():
    return {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
            "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}


def reference_definition(code):
    """Declare an explicit File registration with a Capture-ready result."""
    from plaina.api import detached, validate_record

    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_reference"
    return {"ports": [
        {"id": "path", "direction": "in", "mode": "value", "cardinality": "one",
         "type": _reference_path_type()},
        {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}},
        {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
         "type": {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
                  "properties": {"kind": {"const": "json"}, "value": {}}}}],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "python", "code": code}}


def _reference_copy(value, invalid):
    from plaina.api import ApiError
    from plaina.serialization import Limits, SerializationError, decode_json, encode_json

    limits = Limits(max_bytes=65536, max_depth=16, max_values=16384)
    try:
        return decode_json(encode_json(value, limits=limits), limits=limits)
    except SerializationError as error:
        if error.code in ("byte_limit", "depth_limit", "value_limit"):
            invalid = "size_limit"
        elif error.code in ("invalid_unicode", "invalid_utf8"):
            invalid = "invalid_utf8"
        raise ApiError(invalid, "Invalid File reference envelope") from None


def execute_reference(context, inputs):
    """Register a locator, never its contents. Runtime owns both receipts."""
    from plaina.api import ApiError, DispatchRefused, validate_record, validate_schema

    refused = True
    try:
        inputs = _reference_copy(inputs, "invalid_selection")
        if type(inputs) is not dict or set(inputs) != {"path"}:
            raise ApiError("invalid_selection", "Expected one path input")
        observation = inputs["path"]
        validate_record("Observation", observation, "invalid_selection")
        validate_schema(_reference_path_type(), observation["value"], "invalid_selection")
        path = observation["value"]["value"]
        if len(path) > 4096:
            raise ApiError("size_limit", "File path exceeds 4096 characters")
        if "\x00" in path or not Path(path).is_absolute():
            raise ApiError("invalid_selection", "Expected an absolute File path without NUL")
        command_id = "reference:" + context.execution["object"]
        refused = False
        receipt = context.runtime.invoke({"id": command_id, "op": "file.reference",
                                          "args": {"owner": context.instance, "path": path}})
        receipt = _reference_copy(receipt, "invalid_result")
        validate_record("Receipt", receipt, "invalid_result")
        if receipt["command_id"] != command_id:
            raise ApiError("invalid_result", "Unmatched File reference receipt")
        registered = context.runtime.sources.reference_result(command_id, owner=context.instance, path=path)
        if receipt["disposition"] == "rejected":
            code = receipt["error"]["code"]
            refused = registered is None and code in ("invalid_command", "unsupported_operation")
            raise ApiError(code, "File registration rejected")
        refs = receipt["refs"]
        if set(refs) != {"file"} or refs != registered:
            raise ApiError("invalid_result", "File receipt differs from the registration")
        return _reference_copy({"value": {"kind": "json", "value": refs}}, "invalid_result")
    except ApiError as error:
        if refused:
            raise DispatchRefused(error.error["code"], str(error)) from None
        raise ApiError("dispatch_unknown", "Inspect the File registration before retrying") from None


def _catalog_request_type():
    return {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {
                "type": "object", "additionalProperties": False,
                "properties": {name: {} for name in ("text", "owner", "owned", "offset", "limit")}}}}


def file_catalog_definition(code):
    """Declare an ordinary read node pinned to caller-retained source/artifact."""
    from plaina.api import ApiError, detached, validate_record

    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    if code["entrypoint"] != "execute_catalog":
        raise ApiError("invalid_declaration", "File catalog requires execute_catalog")
    return {"ports": [
        {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}},
        {"id": "request", "direction": "in", "mode": "value", "cardinality": "one",
         "type": _catalog_request_type()},
        {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
         "type": {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
                  "properties": {"kind": {"const": "json"}, "value": {}}}}],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code}}


def execute_catalog(context, inputs):
    """Read one detached query request; Runtime owns saving explicit observations."""
    from plaina.api import ApiError, detached, validate_schema
    from plaina.sources import SourceError as StoreError

    request = detached(inputs["request"]["value"])
    validate_schema(_catalog_request_type(), request, "invalid_selection")
    try:
        parameters = request["value"]
        _catalog_parameters(**parameters)
        response = context.runtime.sources.query(**parameters)
    except (SourceError, StoreError) as exc:
        raise ApiError(exc.error["code"], exc.error["message"], exc.error["refs"]) from None
    return {"value": {"kind": "json", "value": detached(response)}}


def _capture_catalog_request_type(*, include_parent=True, include_derived_from=True, include_file_source=True):
    fields = ("file", "offset", "limit") + (("parent",) if include_parent else ())
    fields += (("derived_from",) if include_derived_from else ())
    fields += (("file_source",) if include_file_source else ())
    return {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {
                "type": "object", "additionalProperties": False,
                "properties": {name: {} for name in fields}}}}


def capture_catalog_definition(code, *, include_parent=False, include_derived_from=False,
                               include_file_source=False):
    """Declare a metadata reader with independently optional evidence and lineage filters.

    Keep the default port schema identical to existing request producers because
    graph bindings require exact schema equality. All filters share the same page contract.
    """
    from plaina.api import ApiError, detached, validate_record

    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    if type(include_parent) is not bool:
        raise ApiError("invalid_declaration", "include_parent must be a built-in bool")
    if type(include_derived_from) is not bool:
        raise ApiError("invalid_declaration", "include_derived_from must be a built-in bool")
    if type(include_file_source) is not bool:
        raise ApiError("invalid_declaration", "include_file_source must be a built-in bool")
    if code["entrypoint"] != "execute_capture_catalog":
        raise ApiError("invalid_declaration", "Capture catalog requires execute_capture_catalog")
    return {"ports": [
        {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}},
        {"id": "request", "direction": "in", "mode": "value", "cardinality": "one",
         "type": _capture_catalog_request_type(include_parent=include_parent,
                                               include_derived_from=include_derived_from,
                                               include_file_source=include_file_source)},
        {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
         "type": {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
                  "properties": {"kind": {"const": "json"}, "value": {}}}}],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code}}


def execute_capture_catalog(context, inputs):
    """Observe one bounded metadata page; never resolve a discovered capture."""
    from plaina.api import ApiError, detached, validate_schema
    from plaina.sources import SourceError as StoreError

    request = detached(inputs["request"]["value"])
    validate_schema(_capture_catalog_request_type(), request, "invalid_selection")
    try:
        parameters = request["value"]
        _capture_catalog_parameters(context.runtime.sources.workspace, **parameters)
        response = context.runtime.sources.query_captures(**parameters)
    except (SourceError, StoreError) as exc:
        raise ApiError(exc.error["code"], exc.error["message"], exc.error["refs"]) from None
    return {"value": {"kind": "json", "value": detached(response)}}


class FileStore:
    """File/capture authority in the workspace's single canonical SQLite database.

    Runtime owns workspace identity, owner existence, receipts and change cursors.
    This module never opens user code or registers a second object/state service.
    ``checkpoint`` is a synchronous diagnostic/crash barrier, normally omitted.
    """

    def __init__(self, root: str | Path, workspace: str, *, byte_limit=MAX_BYTES,
                 checkpoint: Callable[[str], None] | None = None):
        self.root = Path(root).resolve()
        self.workspace = _text(workspace, nonempty=True)
        if type(byte_limit) is not int or not 0 <= byte_limit <= MAX_BYTES:
            raise SourceError("size_limit", "File byte limit must be within 0..1048576")
        self.byte_limit = byte_limit
        self.checkpoint = checkpoint
        self.storage = self.root / ".plaina"
        self.database = self.storage / "workspace.sqlite3"
        for legacy in (self.root / ".plainA" / "sources.sqlite", self.storage / "sources.sqlite"):
            if legacy.exists():
                raise SourceError("invalid_version", "Legacy source store retained; reopen with its original reader or use a new workspace")
        self.root.mkdir(parents=True, exist_ok=True)
        self._contained(self.storage)
        self.storage.mkdir(exist_ok=True)
        self._contained(self.database)
        self._initialize()
        self.recover()

    def _barrier(self, name):
        if self.checkpoint is not None:
            self.checkpoint(name)

    def _ref(self, identity):
        return {"workspace": self.workspace, "object": identity}

    def _identity(self, ref):
        _fields(ref, {"workspace", "object"})
        _text(ref["workspace"], nonempty=True)
        _text(ref["object"], nonempty=True)
        if ref["workspace"] != self.workspace:
            raise SourceError("missing_reference", "Reference belongs to another workspace", [ref])
        return ref["object"]

    def _contained(self, path):
        # Reject links/junctions, including the final component. This is containment
        # validation for a trusted local workspace, not a hostile-writer sandbox.
        if not path.resolve().is_relative_to(self.root):
            raise SourceError("conflict", "Owned path escapes the workspace")
        relative = path.relative_to(self.root)
        current = self.root
        for part in relative.parts:
            current = current / part
            if current.is_symlink() or current.is_junction():
                raise SourceError("conflict", "Owned paths cannot traverse links or junctions")
        return path

    def _owned_path(self, relative):
        path = self.storage / "files" / validate_owned_relative_path(relative)
        if os.name == "nt" and len(str(path).encode("utf-16-le")) // 2 >= 32767:
            raise SourceError("invalid_command", "Shorten the workspace root or owned path below 32767 UTF-16 code units")
        return self._contained(path)

    @staticmethod
    def _physical_identity(path):
        info = path.stat()
        if not info.st_ino:
            raise SourceError("conflict", "Filesystem identity unavailable; preserve files and reconcile")
        return [info.st_dev, info.st_ino]

    def _connect(self):
        db = sqlite3.connect(self.database, timeout=2)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def _initialize(self):
        with closing(self._connect()) as db, db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "source_schema" in tables:
                row = db.execute("SELECT version, workspace FROM source_schema WHERE singleton=1").fetchone()
                if row is None or row[0] != 1 or row[1] != self.workspace:
                    raise SourceError("invalid_version", "Unsupported File schema or workspace identity; original retained")
                return
            if any(name.startswith("source_") for name in tables) or {"records", "capture_bodies"} <= tables:
                raise SourceError("invalid_version", "Unknown source tables retained; use their original reader")
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE source_schema (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL,
                    workspace TEXT NOT NULL);
                CREATE TABLE source_files (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, path TEXT NOT NULL,
                    path_key TEXT UNIQUE, owned INTEGER NOT NULL, digest TEXT,
                    revision TEXT NOT NULL);
                CREATE TABLE source_bodies (digest TEXT PRIMARY KEY, body BLOB NOT NULL);
                CREATE TABLE source_captures (
                    id TEXT PRIMARY KEY, file_id TEXT REFERENCES source_files(id),
                    digest TEXT NOT NULL REFERENCES source_bodies(digest), selection TEXT,
                    parent TEXT REFERENCES source_captures(id), derivation TEXT NOT NULL);
                CREATE TABLE source_results (
                    operation_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, refs TEXT NOT NULL);
                CREATE TABLE source_pending (
                    operation_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
                    kind TEXT NOT NULL, details TEXT NOT NULL);
                CREATE TRIGGER source_bodies_no_update BEFORE UPDATE ON source_bodies
                    BEGIN SELECT RAISE(ABORT, 'immutable retained body'); END;
                CREATE TRIGGER source_bodies_no_delete BEFORE DELETE ON source_bodies
                    BEGIN SELECT RAISE(ABORT, 'immutable retained body'); END;
                CREATE TRIGGER source_captures_no_update BEFORE UPDATE ON source_captures
                    BEGIN SELECT RAISE(ABORT, 'immutable capture'); END;
                CREATE TRIGGER source_captures_no_delete BEFORE DELETE ON source_captures
                    BEGIN SELECT RAISE(ABORT, 'immutable capture'); END;
            """)
            db.execute("INSERT INTO source_schema VALUES (1, 1, ?)", (self.workspace,))

    @contextmanager
    def _transaction(self, *, write=False, recovering=False):
        with closing(self._connect()) as db, db:
            if not write:
                db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if not recovering and db.execute("SELECT 1 FROM source_pending LIMIT 1").fetchone():
                raise SourceError("conflict", "Pending File publication; call recover before using Files")
            yield db

    def _file(self, db, identity):
        row = db.execute("SELECT * FROM source_files WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise SourceError("missing_reference", "File is not present", [self._ref(identity)])
        return dict(row)

    def _capture(self, db, identity):
        row = db.execute("SELECT * FROM source_captures WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise SourceError("capture_missing", "Retained capture is not present", [self._ref(identity)])
        return dict(row)

    def _body(self, db, digest):
        row = db.execute("SELECT body FROM source_bodies WHERE digest=?", (digest,)).fetchone()
        if row is None:
            raise SourceError("capture_missing", "Retained body is missing; current source will not be substituted")
        data = row[0]
        if type(data) is not bytes or sha256(data).hexdigest() != digest:
            raise SourceError("integrity_error", "Retained body fails digest verification")
        return data

    def _put_body(self, db, data):
        digest = sha256(data).hexdigest()
        row = db.execute("SELECT body FROM source_bodies WHERE digest=?", (digest,)).fetchone()
        if row is None:
            db.execute("INSERT INTO source_bodies VALUES (?, ?)", (digest, data))
        elif row[0] != data:
            raise SourceError("integrity_error", "Existing addressed bytes differ; original retained")
        return digest

    def _validate_body(self, data, selection):
        if type(data) is not bytes:
            raise SourceError("invalid_command", "Retain exact bytes")
        if len(data) > self.byte_limit:
            raise SourceError("size_limit", "Source exceeds the configured byte limit")
        _decode(data, selection)

    def _insert_capture(self, db, identity, file_id, data, selection, parent, derivation):
        if parent is not None:
            previous = self._capture(db, parent)
            if previous["file_id"] != file_id:
                raise SourceError("conflict", "Capture parent belongs to another File")
            self._body(db, previous["digest"])
        for ref in derivation:
            capture = self._capture(db, self._identity(ref))
            self._body(db, capture["digest"])
        digest = self._put_body(db, data)
        db.execute("INSERT INTO source_captures VALUES (?, ?, ?, ?, ?, ?)",
                   (identity, file_id, digest, _json(selection) if selection is not None else None,
                    parent, _json(derivation)))
        return digest

    def inspect(self, ref):
        """Return (revision, detached body); runtime supplies Snapshot/cursor."""
        identity = self._identity(ref)
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM source_files WHERE id=?", (identity,)).fetchone():
                row = self._file(db, identity)
                return row["revision"], self._file_metadata(row)
            row = self._capture(db, identity)
            return row["digest"], self._capture_metadata(row)

    def _capture_metadata(self, row):
        return {"kind": "capture", "file": self._ref(row["file_id"]) if row["file_id"] else None,
                "sha256": row["digest"], "encoding": "utf-8",
                "selection": json.loads(row["selection"]) if row["selection"] is not None else None,
                "parent": self._ref(row["parent"]) if row["parent"] else None,
                "derived_from": json.loads(row["derivation"])}

    @staticmethod
    def _file_metadata(row):
        body = {"kind": "file", "owner": json.loads(row["owner"]),
                "path": row["path"], "owned": bool(row["owned"]),
                "immutable": bool(row["owned"]), "encoding": "utf-8"}
        if row["owned"]:
            body["sha256"] = row["digest"]
        return body

    def query(self, text='', *, owner=None, owned=None, offset=0, limit=50):
        """Observe a bounded live page of File metadata, without reading sources."""
        _catalog_parameters(text, owner=owner, owned=owned, offset=offset, limit=limit)
        clauses, parameters = [], []
        if owner is not None:
            identity = self._identity(owner)
            clauses.append("owner=?")
            parameters.append(_json(self._ref(identity)))
        if owned is not None:
            clauses.append("owned=?")
            parameters.append(int(owned))
        if text:
            clauses.append("instr(file_casefold(path), ?) > 0")
            parameters.append(text.casefold())
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._transaction() as db:
            db.create_function("file_casefold", 1, str.casefold, deterministic=True)
            total = db.execute("SELECT count(*) FROM source_files" + where, parameters).fetchone()[0]
            # Python offsets need not fit SQLite's signed integer. Beyond total,
            # the page is empty regardless, and no narrowing/coercion is needed.
            rows = [] if offset >= total else db.execute(
                "SELECT * FROM source_files" + where + " ORDER BY id ASC LIMIT ? OFFSET ?",
                [*parameters, limit, offset]).fetchall()
            return {"entries": [{"ref": self._ref(row["id"]), "revision": row["revision"],
                                 "body": self._file_metadata(row)} for row in rows],
                    "total": total, "offset": offset, "limit": limit}

    def query_captures(self, *, file=None, parent=None, derived_from=None, file_source=None,
                       offset=0, limit=50):
        """Observe a live ID-ordered page of retained metadata, without bodies."""
        _capture_catalog_parameters(self.workspace, file=file, parent=parent,
                                    derived_from=derived_from, file_source=file_source,
                                    offset=offset, limit=limit)
        clauses, parameters = [], []
        if file_source is not None:
            file = file_source["ref"]
            selection = file_source.get("selection")
            if selection is not None and selection["end"] > MAX_BYTES:
                clauses.append("0")
            else:
                clauses.extend(("digest=?", "selection IS ?"))
                parameters.extend((file_source["sha256"], _json(selection) if selection is not None else None))
        for column, ref in (("file_id", file), ("parent", parent)):
            if ref is not None:
                clauses.append(column + "=?")
                parameters.append(ref["object"])
        if derived_from is not None:
            clauses.append("EXISTS (SELECT 1 FROM json_each(source_captures.derivation) AS lineage "
                           "WHERE json_extract(lineage.value, '$.workspace')=? "
                           "AND json_extract(lineage.value, '$.object')=?)")
            parameters.extend((derived_from["workspace"], derived_from["object"]))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._transaction() as db:
            total = db.execute("SELECT count(*) FROM source_captures" + where, parameters).fetchone()[0]
            # Avoid narrowing arbitrary Python offsets to SQLite's signed integer.
            rows = [] if offset >= total else db.execute(
                "SELECT * FROM source_captures" + where + " ORDER BY id ASC LIMIT ? OFFSET ?",
                [*parameters, limit, offset]).fetchall()
            return {"entries": [{"ref": self._ref(row["id"]), "revision": row["digest"],
                                 "body": self._capture_metadata(row)} for row in rows],
                    "total": total, "offset": offset, "limit": limit}

    def _read_current(self, file):
        identity = self._identity(file)
        with self._transaction() as db:
            row = self._file(db, identity)
        path = self._owned_path(row["path"]) if row["owned"] else Path(row["path"])
        data = self._read_path(path)
        if row["owned"] and sha256(data).hexdigest() != row["digest"]:
            raise SourceError("integrity_error", "Immutable owned File was changed outside the runtime", [file])
        return row, data

    def _read_path(self, path):
        try:
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(path, flags), "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise SourceError("invalid_command", "Read requires a regular file")
                if before.st_size > self.byte_limit:
                    raise SourceError("size_limit", "Source exceeds the configured byte limit")
                self._barrier("source_opened")
                data = stream.read(self.byte_limit + 1)
                self._barrier("source_read")
                after = os.fstat(stream.fileno())
            self._barrier("source_closed")
            current = path.stat()
        except FileNotFoundError as exc:
            raise SourceError("missing_reference", "Current source is missing; use a retained capture") from exc
        except OSError as exc:
            raise SourceError("conflict", "Current source cannot be read; check access and retry explicitly") from exc
        if len(data) > self.byte_limit:
            raise SourceError("size_limit", "Source exceeds the configured byte limit")
        def signature(info):
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        # On Windows Python 3.13, stat.ctime describes creation while fstat's
        # ctime describes change. Compare ctime only between the two handles.
        if signature(before) != signature(after) or signature(after)[:4] != signature(current)[:4]:
            raise SourceError("source_changed", "Source changed during the read; no capture published")
        return data

    def retain(self, data: bytes, *, file=None, selection=None, parent=None,
               derived_from: Iterable[dict] = ()):
        """Retain already-consumed bytes once, without reopening their source."""
        selection = _selection(selection)
        self._validate_body(data, selection)
        file_id = self._identity(file) if file is not None else None
        parent_id = self._identity(parent) if parent is not None else None
        derivation = list(islice(iter(derived_from), MAX_DERIVATION + 1))
        if len(derivation) > MAX_DERIVATION:
            raise SourceError("size_limit", "Capture derivation exceeds 256 references")
        for ref in derivation:
            self._identity(ref)
        identity = "capture-" + uuid4().hex
        with self._transaction(write=True) as db:
            if file_id is not None:
                self._file(db, file_id)
            self._insert_capture(db, identity, file_id, data, selection, parent_id, derivation)
        return self._ref(identity)

    def read(self, request):
        """Handle canonical file_current/capture ReadRequests; return Observation."""
        try:
            if type(request) is not dict:
                raise SourceError("invalid_command", "Expected a ReadRequest")
            kind = _text(request.get("kind"), nonempty=True)
            if kind not in {"file_current", "capture"}:
                raise SourceError("unsupported_operation", "FileStore handles only File/capture reads")
            field = "file" if kind == "file_current" else "capture"
            _fields(request, {"kind", field}, {"selection"})
            if "selection" in request and request["selection"] is None:
                raise SourceError("invalid_selection", "Selection must be omitted or start/end")
            selection = _selection(request.get("selection"))
            identity = self._identity(request[field])
            if kind == "file_current":
                _, data = self._read_current(request["file"])
                self._validate_body(data, selection)
        except SourceError as error:
            # This block performs validation and reads only. The separate retain
            # transaction below may commit before an acknowledgement is lost.
            raise SourceRefused(error.error["code"], error.error["message"],
                                error.error["refs"]) from None
        if kind == "file_current":
            capture = self.retain(data, file=request["file"], selection=selection)
            source = self._source("file", request["file"], sha256(data).hexdigest(), selection)
            return {"value": {"kind": "capture", "value": capture}, "sources": [source]}
        with self._transaction() as db:
            row = self._capture(db, identity)
            data = self._body(db, row["digest"])
        if selection is None and row["selection"] is not None:
            selection = json.loads(row["selection"])
        self._validate_body(data, selection)
        return {"value": {"kind": "text", "value": _decode(data, selection)},
                "sources": [self._source("capture", request["capture"], row["digest"], selection)]}

    def verify_capture_text(self, capture_ref, text):
        """Verify exact text against retained bytes and their saved selection.

        This read-only authority check never calls the observation reader or
        reopens the current File. Offsets address Unicode code points.
        """
        identity = self._identity(capture_ref)
        text = _text(text)
        with self._transaction() as db:
            row = self._capture(db, identity)
            data = self._body(db, row["digest"])
            try:
                saved = json.loads(row["selection"]) if row["selection"] is not None else None
            except (ValueError, TypeError):
                raise SourceError("integrity_error", "Retained capture selection is invalid", [capture_ref]) from None
            selection = _selection(saved)
            self._validate_body(data, selection)
            if text != _decode(data, selection):
                raise SourceError("integrity_error", "Text differs from the retained capture selection", [capture_ref])

    @staticmethod
    def _source(kind, ref, digest, selection):
        source = {"kind": kind, "ref": ref, "revision": digest, "sha256": digest, "encoding": "utf-8"}
        if selection is not None:
            source["selection"] = selection
        return source

    def _result(self, db, operation_id, fingerprint):
        row = db.execute("SELECT fingerprint, refs FROM source_results WHERE operation_id=?", (operation_id,)).fetchone()
        if row is None:
            return None
        if row[0] != fingerprint:
            raise SourceError("command_conflict", "File operation id has different arguments")
        refs = json.loads(row[1])
        if type(refs) is not dict:
            raise SourceError("integrity_error", "Invalid stored File operation result")
        return refs

    def reference_result(self, operation_id, *, owner, path):
        """Read verified registration metadata, or None only for an absent operation."""
        fingerprint = _operation_fingerprint("file.reference", {"owner": owner, "path": path})
        with self._transaction() as db:
            refs = self._result(db, operation_id, fingerprint)
            if refs is None:
                return None
            _fields(refs, {"file"})
            row = self._file(db, self._identity(refs["file"]))
            if row["owned"] or json.loads(row["owner"]) != owner or row["path"] != os.path.abspath(path):
                raise SourceError("integrity_error", "Stored File differs from the registration request")
            return refs

    def _finish(self, db, operation_id, fingerprint, refs):
        db.execute("INSERT INTO source_results VALUES (?, ?, ?)", (operation_id, fingerprint, _json(refs)))

    def handle(self, operation: str, args: dict, *, operation_id: str):
        """Canonical args -> named Refs, not a Receipt. Stable id allows recovery."""
        _text(operation, nonempty=True)
        _text(operation_id, nonempty=True)
        allowed = {
            "file.reference": ({"owner", "path"}, set()),
            "file.create": ({"owner", "relative_path", "content", "encoding", "immutable"}, set()),
            "source.capture": ({"file"}, {"selection"}),
            "object.rename": ({"target", "expected_revision", "name"}, set()),
        }
        if operation not in allowed:
            raise SourceError("unsupported_operation", "Unsupported File operation")
        _fields(args, *allowed[operation])
        # Validate codecs, types and bounded content before any publication or I/O.
        selection = None
        if operation in {"file.reference", "file.create"}:
            self._identity(args["owner"])
        if operation == "file.reference":
            _text(args["path"], nonempty=True)
            if "\x00" in args["path"] or len(args["path"]) > 4096:
                raise SourceError("invalid_command", "Invalid external path")
        elif operation == "file.create":
            validate_owned_relative_path(args["relative_path"])
            content = _text(args["content"])
            if args["encoding"] != "utf-8" or args["immutable"] is not True:
                raise SourceError("invalid_command", "Create requires immutable UTF-8 content")
            if len(content) > self.byte_limit:
                raise SourceError("size_limit", "Source exceeds the configured byte limit")
            data = content.encode("utf-8")
            self._validate_body(data, None)
        elif operation == "source.capture":
            self._identity(args["file"])
            if "selection" in args and args["selection"] is None:
                raise SourceError("invalid_selection", "Selection must be omitted or start/end")
            selection = _selection(args.get("selection"))
        else:
            self._identity(args["target"])
            _text(args["expected_revision"], nonempty=True)
            if "/" in validate_owned_relative_path(args["name"]):
                raise SourceError("invalid_command", "Rename accepts one file name")
        fingerprint = _operation_fingerprint(operation, args)
        self.recover()
        with self._transaction() as db:
            result = self._result(db, operation_id, fingerprint)
        if result is not None:
            return result
        if operation == "file.create":
            return self._create(args, data, operation_id, fingerprint)
        if operation == "object.rename":
            return self._rename(args, operation_id, fingerprint)
        if operation == "source.capture":
            row, data = self._read_current(args["file"])
            self._validate_body(data, selection)
        with self._transaction(write=True) as db:
            result = self._result(db, operation_id, fingerprint)
            if result is not None:
                return result
            if operation == "file.reference":
                path = os.path.abspath(args["path"])
                if Path(path).is_relative_to(self.storage):
                    raise SourceError("invalid_command", "Use file.create for workspace-owned paths")
                identity = "file-" + uuid4().hex
                db.execute("INSERT INTO source_files VALUES (?, ?, ?, NULL, 0, NULL, ?)",
                           (identity, _json(args["owner"]), path, uuid4().hex))
                refs = {"file": self._ref(identity)}
            else:
                self._file(db, row["id"])
                identity = "capture-" + uuid4().hex
                self._insert_capture(db, identity, row["id"], data, selection, None, [])
                refs = {"capture": self._ref(identity)}
            self._finish(db, operation_id, fingerprint, refs)
        return refs

    def _collision(self, db, relative, *, exclude=None):
        row = db.execute("SELECT id FROM source_files WHERE path_key=?", (relative.casefold(),)).fetchone()
        if row is not None and row[0] != exclude:
            raise SourceError("path_collision", "Owned path is already registered")
        path = self._owned_path(relative)
        # Check case-insensitive names on case-sensitive filesystems too.
        current = self.storage / "files"
        for part in Path(relative).parts:
            if current.exists():
                if not current.is_dir():
                    raise SourceError("path_collision", "Owned path parent is a file")
                for child in current.iterdir():
                    if child.name.casefold() == part.casefold() and child.name != part:
                        raise SourceError("path_collision", "Owned path has a case collision")
            current = current / part
        if path.exists():
            raise SourceError("path_collision", "Destination already exists; no overwrite performed")
        return path

    def _create(self, args, data, operation_id, fingerprint):
        relative = args["relative_path"]
        with self._transaction() as db:
            self._collision(db, relative)
        stage = self._contained(self.storage / "staging" / (uuid4().hex + ".tmp"))
        stage.parent.mkdir(exist_ok=True)
        with stage.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        self._barrier("staged")
        details = {"file": "file-" + uuid4().hex, "capture": "capture-" + uuid4().hex,
                   "owner": args["owner"], "path": relative, "revision": uuid4().hex,
                   "stage": stage.relative_to(self.storage).as_posix()}
        with self._transaction(write=True) as db:
            result = self._result(db, operation_id, fingerprint)
            if result is not None:
                stage.unlink()
                return result
            self._collision(db, relative)
            details["digest"] = self._put_body(db, data)
            db.execute("INSERT INTO source_pending VALUES (?, ?, 'create', ?)",
                       (operation_id, fingerprint, _json(details)))
        self._barrier("journaled")
        self.recover()
        with self._transaction() as db:
            return self._result(db, operation_id, fingerprint)

    def _rename(self, args, operation_id, fingerprint):
        identity = self._identity(args["target"])
        with self._transaction(write=True) as db:
            result = self._result(db, operation_id, fingerprint)
            if result is not None:
                return result
            row = self._file(db, identity)
            if row["revision"] != args["expected_revision"]:
                raise SourceError("conflict", "File metadata revision changed; inspect before renaming")
            if not row["owned"]:
                raise SourceError("unsupported_operation", "External references cannot be renamed by FileStore")
            refs = {"target": args["target"]}
            if Path(row["path"]).name == args["name"]:
                self._finish(db, operation_id, fingerprint, refs)
                return refs
            relative = (Path(row["path"]).parent / args["name"]).as_posix()
            self._collision(db, relative, exclude=identity)
            details = {"file": identity, "old": row["path"], "path": relative,
                       "revision": uuid4().hex, "digest": row["digest"],
                       "identity": self._physical_identity(self._owned_path(row["path"]))}
            db.execute("INSERT INTO source_pending VALUES (?, ?, 'rename', ?)",
                       (operation_id, fingerprint, _json(details)))
        self._barrier("journaled")
        self.recover()
        return refs

    def recover(self):
        """Finish journaled publication or raise with its record/files preserved."""
        with self._transaction(recovering=True) as db:
            pending = db.execute("SELECT * FROM source_pending LIMIT 1").fetchone()
        if pending is None:
            return
        # Filesystem operations are bounded and local. The writer lock fences other
        # FileStore recovery/writers during this journal's physical publication.
        with self._transaction(write=True, recovering=True) as db:
            pending = db.execute("SELECT * FROM source_pending LIMIT 1").fetchone()
            if pending is None:
                return
            details = json.loads(pending["details"])
            target = self._owned_path(details["path"])
            kind = pending["kind"]
            if kind not in {"create", "rename"}:
                raise SourceError("invalid_version", "Unknown pending File publication; original retained")
            source = (self._contained(self.storage / details["stage"]) if kind == "create"
                      else self._owned_path(details["old"]))
            try:
                source_exists = source.exists()
                if not source_exists and (kind == "create" or "identity" not in details):
                    raise SourceError("conflict", "Pending source is missing; publication ownership is unknown; preserve files and reconcile")
                target_exists = target.exists()
                if source_exists and target_exists and not os.path.samefile(source, target):
                    raise SourceError("path_collision", "Pending destination is occupied; preserve files and reconcile")
                candidate = source if source_exists else target
                if (kind == "rename" and "identity" in details
                        and self._physical_identity(candidate) != details["identity"]):
                    raise SourceError("conflict", "Pending file identity differs; publication ownership is unknown; preserve files and reconcile")
                data = self._read_path(candidate)
                if sha256(data).hexdigest() != details["digest"]:
                    raise SourceError("integrity_error", "Pending file bytes differ; preserve files and reconcile")
                if source_exists and not target_exists:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if kind == "create" or os.name != "nt":
                        os.link(source, target)  # Atomic no-clobber publication.
                    else:
                        os.rename(source, target)  # Windows rename refuses an existing target.
                if kind == "rename" and source.exists():
                    source.unlink()
                self._barrier("published")
                if kind == "create":
                    self._body(db, details["digest"])
                    db.execute("INSERT INTO source_files VALUES (?, ?, ?, ?, 1, ?, ?)",
                               (details["file"], _json(details["owner"]), details["path"],
                                details["path"].casefold(), details["digest"], details["revision"]))
                    self._insert_capture(db, details["capture"], details["file"], data, None, None, [])
                    refs = {"file": self._ref(details["file"]), "capture": self._ref(details["capture"])}
                else:
                    db.execute("UPDATE source_files SET path=?, path_key=?, revision=? WHERE id=?",
                               (details["path"], details["path"].casefold(), details["revision"], details["file"]))
                    refs = {"target": self._ref(details["file"])}
                self._finish(db, pending["operation_id"], pending["fingerprint"], refs)
                db.execute("DELETE FROM source_pending WHERE operation_id=?", (pending["operation_id"],))
            except OSError as exc:
                raise SourceError("conflict", "File publication is pending; release locks/check access, then call recover") from exc
        self._barrier("committed")
        if kind == "create":
            try:
                source.unlink(missing_ok=True)
            except OSError as exc:
                raise SourceError("conflict", "File is published but staging cleanup failed; inspect before retry") from exc
