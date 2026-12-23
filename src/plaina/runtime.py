"""Foreground, bounded plainA evaluation and explicit durable occurrences."""

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import importlib.util
import importlib.metadata
from pathlib import Path
from types import MappingProxyType
import time
import re

from .api import (ApiError, DispatchRefused, INTERFACE_ID, INTERFACE_SHA256, MAX_BYTES, decode,
                  detached, encode, plain, validate_record, validate_schema)
from .definitions import (LIMITS, MAX_NODES, children, load_leaf, ports,
                          validate_definition)
from .run_history import RunHistory
from .workspace import Workspace, digest, identity

_LOCAL_OPS = ("definition.put", "composition.create", "graph.edit", "state.compare_set",
              "object.rename", "execution.submit")
_FILE_OPS = ("file.reference", "file.create", "source.capture")
_BEHAVIOR = ContextVar("plaina_behavior", default=None)
_STATE_READS = ContextVar("plaina_state_reads", default=None)


@contextmanager
def _behavior(value):
    token = _BEHAVIOR.set(value)
    try:
        yield
    finally:
        _BEHAVIOR.reset(token)


@contextmanager
def _observe_state(sources):
    # Nested public evaluations belong to the enclosing resolution boundary.
    active = _STATE_READS.get()
    token = _STATE_READS.set(sources if active is None else active)
    try:
        yield
    finally:
        _STATE_READS.reset(token)


@dataclass(frozen=True)
class Context:
    runtime: "Runtime"
    instance: dict
    execution: dict | None
    definition: dict

    def capability(self, name):
        """Resolve a host-owned live capability only during explicit execution.

        The host's binding table is fixed for its lifetime. Captured inputs name
        the binding; live objects never enter definitions or execution records.
        This is an authority seam for trusted leaves, not Python isolation.
        """
        if self.execution is None or _BEHAVIOR.get() != "explicit":
            raise ApiError("activation_required", "Host capabilities require explicit execution")
        if type(name) is not str or name not in self.runtime._capabilities:
            raise ApiError("unsupported_operation", "Required host capability is unavailable")
        return self.runtime._capabilities[name]


class Runtime:
    def __init__(self, workspace, *, sources=None, capabilities=None):
        self.workspace = workspace
        self._capabilities = MappingProxyType(dict(capabilities or {}))
        if any(type(name) is not str or not name for name in self._capabilities):
            raise ApiError("invalid_selection", "Host capability names must be nonempty strings")
        # File operations use public request shapes; source admission also needs
        # retained-text authority. FileStore owns both checks and storage.
        self.sources = sources
        if sources is None and importlib.util.find_spec("plaina.sources") is not None:
            from .sources import FileStore
            self.sources = FileStore(workspace.path, workspace.id)
        self._clock = time.monotonic

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        self.close()

    def close(self):
        self.workspace.close()

    def describe(self):
        return {"id": INTERFACE_ID, "interface_sha256": INTERFACE_SHA256,
                "artifact_sha256": _installed_artifact(),
                "operations": list(_LOCAL_OPS + (_FILE_OPS if self.sources is not None else ())),
                "capabilities": {"repeat": True, "child_slots": True,
                    "composition_entry_action": True,
                    "graph_edits": ["add", "connect", "disconnect", "route", "unroute", "adopt", "settings"],
                    "immutable_files": self.sources is not None,
                    **dict.fromkeys(("delete_retained_artifacts", "clear_draft", "streams", "steer",
                        "effects", "durable_work", "work_wake", "interrupt_and_resume",
                        "mutable_file_append", "multi_owner_transaction"), False)},
                "limits": detached(LIMITS),
                "python_lifetime": "shared modules per source/artifact per host; trusted code"}

    def inspect(self, ref):
        try:
            ref = detached(plain(ref))
            with self.workspace.read() as connection:
                row = self.workspace.get(connection, ref)
                body = row["body"]
                if row["kind"] == "instance":
                    body["state_revision"], body["state"] = self.workspace.cell(connection, ref, "state")
                    if body["implementation_kind"] == "composition":
                        body["graph_revision"], body["graph"] = self.workspace.cell(connection, ref, "graph")
                return {"ref": ref, "revision": row["revision"], "body": body,
                        "cursor": self.workspace.cursor(connection)}
        except ApiError as error:
            if error.error["code"] == "missing_reference" and self.sources is not None:
                try:
                    revision, body = self._source_call("inspect", ref)
                    with self.workspace.read() as connection:
                        return {"ref": ref, "revision": revision, "body": body,
                                "cursor": self.workspace.cursor(connection)}
                except ApiError as source_error:
                    return {"error": source_error.error}
            return {"error": error.error}

    def changes(self, cursor=None, limit=100):
        if type(limit) is not int or not 1 <= limit <= 1000:
            return {"error": ApiError("invalid_command", "Change limit must be 1..1000").error}
        with self.workspace.read() as connection:
            current = self.workspace.cursor(connection)
            prefix = self.workspace.id + ":"
            suffix = cursor[len(prefix):] if type(cursor) is str and cursor.startswith(prefix) else ""
            # SQLite sequences fit signed 64-bit integers. Bound before conversion;
            # Unicode digit predicates admit characters that int() cannot parse.
            valid = 1 <= len(suffix) <= 19 and suffix.isascii() and suffix.isdecimal()
            sequence = int(suffix) if valid else 0
            latest = int(current[len(prefix):])
            reset = cursor is not None and (not valid or sequence > latest)
            if reset:
                return {"changes": [], "cursor": current, "reset": True}
            rows = connection.execute("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT ?",
                                      (sequence, limit)).fetchall()
            hints = [{"ref": self.workspace.ref(row["object_id"]), "revision": row["revision"],
                      "kind": row["kind"], "command_id": row["command_id"]} for row in rows]
            next_cursor = prefix + str(rows[-1]["seq"]) if rows else current
            return {"changes": hints, "cursor": next_cursor, "reset": False}

    def read(self, request):
        capture_pending = False
        try:
            request = detached(request)
            validate_record("ReadRequest", request)
            kind = request["kind"]
            if kind == "command_receipt":
                if request["workspace"] != self.workspace.id:
                    raise ApiError("missing_reference", "Command belongs to another workspace")
                command_id = request["command_id"]
                receipt = RunHistory(self.workspace).receipt(command_id)
                value = {"workspace": self.workspace.id, "command_id": command_id, "receipt": receipt}
                return {"value": {"kind": "json", "value": value}, "sources": []}
            if kind in ("file_current", "capture"):
                if kind == "file_current" and _BEHAVIOR.get() == "pure":
                    raise ApiError("invalid_declaration", "Pure code cannot read a live File")
                if self.sources is None:
                    raise ApiError("unsupported_operation", "File operations are unavailable")
                capture_pending = kind == "file_current"
                result = self._source_call("read", request)
                validate_record("Observation", result, "integrity_error")
                return detached(result)
            with self.workspace.read() as connection:
                if kind == "state_current":
                    revision, state = self.workspace.cell(connection, request["instance"], "state")
                    source = {"kind": "state", "ref": request["instance"], "revision": revision}
                    if _STATE_READS.get() is not None:
                        _STATE_READS.get().append(detached(source))
                    return {"value": {"kind": "json", "value": state}, "sources": [source]}
                execution = self.workspace.get(connection, request["execution"], "execution")["body"]
                if execution["status"] in ("accepted", "running"):
                    raise ApiError("not_terminal", "Execution has no terminal result", [request["execution"]])
                if execution["status"] != "succeeded":
                    raise ApiError("execution_unsuccessful", "Execution did not succeed", [request["execution"]])
                if request["port"] not in execution["outputs"]:
                    raise ApiError("missing_port", "Execution has no such saved output", [request["execution"]])
                return execution["outputs"][request["port"]]
        except ApiError as error:
            if capture_pending and not isinstance(error, DispatchRefused):
                # Crossing the source boundary may commit retention even when
                # its acknowledgement raises. Only an explicit source refusal
                # establishes that no retention was attempted.
                error = ApiError("dispatch_unknown", "File capture outcome is unknown")
            return {"error": error.error}

    def evaluate(self, port, frame=None):
        try:
            port = detached(plain(port))
            validate_record("PortRef", port)
            frame = None if frame is None else detached(plain(frame))
            nodes = self._frame_nodes(frame) if frame is not None else self._current_nodes(port["node"])
            evaluation = Evaluation(self, nodes, frame)
            evaluation.preflight(port["node"])
            return evaluation.output(port["node"], port["port"])
        except ApiError as error:
            return {"error": error.error}
        except Exception:
            return {"error": ApiError("invalid_result", "Trusted Python evaluation did not return a result").error}

    def invoke(self, command):
        command_id = "invalid"
        registered = False
        try:
            if _BEHAVIOR.get() in ("pure", "read"):
                raise ApiError("activation_required", "Evaluation cannot invoke workspace commands")
            command = detached(plain(command))
            if type(command) is dict and type(command.get("id")) is str and command["id"]:
                command_id = command["id"]
            # Deduplication precedes *all* fresh reads, including malformed retries.
            with self.workspace.read() as connection:
                if command_id != "invalid":
                    prior = self.workspace.prior_receipt(connection, command)
                    if prior is not None:
                        return prior
            if type(command) is not dict or set(command) != {"id", "op", "args"}:
                raise ApiError("invalid_command", "Unknown or missing command fields")
            if command["op"] not in _LOCAL_OPS + _FILE_OPS:
                raise ApiError("unsupported_operation", "Operation is unsupported")
            if command["op"] == "definition.put" and type(command["args"]) is dict and "body" in command["args"]:
                validate_record("Definition", command["args"]["body"], "invalid_declaration")
            validate_record("Command", command)
            with self.workspace.write() as connection:
                prior = self.workspace.prior_receipt(connection, command)
                if prior is not None:
                    return prior
                connection.execute("INSERT OR IGNORE INTO commands VALUES(?,?)", (command_id, digest(command)))
            registered = True
            if "clear_draft" in command["args"]:
                raise ApiError("unsupported_operation", "Cross-owner draft clear is unsupported")
            if command["op"] in _FILE_OPS:
                if self.sources is None:
                    raise ApiError("unsupported_operation", "File operations are unavailable")
                return self._file_command(command)
            if command["op"] == "execution.submit":
                return self._submit(command)
            staged = self._stage_definition(command["args"]["body"]) if command["op"] == "definition.put" else None
            with self.workspace.write() as connection:
                prior = self.workspace.prior_receipt(connection, command)
                if prior is not None:
                    return prior
                refs = self._mutate(connection, command, staged)
                return self.workspace.save_receipt(connection, command, refs)
        except ApiError as error:
            if registered:
                with self.workspace.write() as connection:
                    prior = self.workspace.prior_receipt(connection, command)
                    if prior is not None:
                        return prior
                    return self.workspace.save_receipt(connection, command, {}, error.error)
            with self.workspace.read() as connection:
                return {"command_id": command_id, "disposition": "rejected", "refs": {},
                        "cursor": self.workspace.cursor(connection), "error": error.error}

    def _source_call(self, method, *args, **kwargs):
        try:
            result = getattr(self.sources, method)(*args, **kwargs)
        except Exception as exception:
            if not hasattr(exception, "error"):
                raise
            from .sources import SourceRefused
            validate_record("Error", exception.error)
            error_type = DispatchRefused if isinstance(exception, (SourceRefused, DispatchRefused)) else ApiError
            raise error_type(exception.error["code"], exception.error["message"],
                             exception.error["refs"]) from None
        if type(result) is dict and "error" in result:
            self._require(result)
        return result

    def _file_command(self, command):
        args = command["args"]
        if "owner" in args:
            with self.workspace.read() as connection:
                self.workspace.get(connection, args["owner"], "instance")
        refs = self._source_call("handle", command["op"], args, operation_id=command["id"])
        revisions = [(ref, *self._source_call("inspect", ref)) for ref in refs.values()]
        with self.workspace.write() as connection:
            prior = self.workspace.prior_receipt(connection, command)
            if prior is not None:
                return prior
            for ref, revision, body in revisions:
                connection.execute("INSERT INTO events(object_id,revision,kind,command_id) VALUES(?,?,?,?)",
                    (ref["object"], revision, body["kind"], command["id"]))
            return self.workspace.save_receipt(connection, command, refs)

    def _definition(self, connection, definition):
        row = self.workspace.get(connection, definition["ref"], "definition")
        if row["revision"] != definition["revision"]:
            raise ApiError("missing_reference", "Definition revision differs", [definition["ref"]])
        return row["body"]

    @staticmethod
    def _check_environment(definition):
        implementation = definition["implementation"]
        code = implementation.get("code")
        installed = _installed_artifact()
        if code is not None and installed is not None and code["artifact_sha256"] != installed:
            raise ApiError("invalid_version", "Captured Python environment artifact is unavailable")
        if implementation["kind"] == "repeat" and code["sha256"] != hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
            raise ApiError("integrity_error", "Captured native repeat implementation differs from this host")

    def _stage_definition(self, body):
        """Retain executable UTF-8 bytes after verifying their capture provenance.

        Code.sha256 addresses the executable text. For a selected capture, its
        separate digest addresses the containing bytes; selection uses code points.
        File authority verifies the exact text independently of the observation.
        """
        with self.workspace.read() as connection:
            validate_definition(body, lambda ref: self._definition(connection, ref))
        implementation = body["implementation"]
        if implementation["kind"] == "composition":
            return None
        code = implementation["code"]
        installed = _installed_artifact()
        if installed is not None and code["artifact_sha256"] != installed:
            raise ApiError("invalid_version", "Python environment artifact pin differs from the installed wheel")
        if self.sources is None:
            raise ApiError("capture_missing", "A retained Python source capture is required", [code["source"]])
        # Cached executable bytes cannot establish a new declaration's provenance.
        observation = self._source_call("read", {"kind": "capture", "capture": code["source"]})
        self._require(observation)
        validate_record("Observation", observation, "integrity_error")
        if observation["value"]["kind"] != "text":
            raise ApiError("invalid_declaration", "Python source must be UTF-8 text")
        source = observation["value"]["value"].encode("utf-8")
        if hashlib.sha256(source).hexdigest() != code["sha256"]:
            raise ApiError("integrity_error", "Python source digest differs")
        if not any(item["kind"] == "capture" and item["ref"] == code["source"]
                   for item in observation["sources"]):
            raise ApiError("integrity_error", "Python source observation differs from its declared capture")
        revision, capture = self._source_call("inspect", code["source"])
        provenance = {"kind": "capture", "ref": code["source"], "revision": revision,
                      "sha256": capture.get("sha256"), "encoding": capture.get("encoding")}
        selection = capture.get("selection")
        if selection is not None:
            provenance["selection"] = selection
        validate_record("Source", provenance, "integrity_error")
        if (capture.get("kind") != "capture" or revision != provenance["sha256"]
                or provenance not in observation["sources"]):
            raise ApiError("integrity_error", "Python source observation differs from its declared capture")
        if selection is None:
            if provenance["sha256"] != code["sha256"]:
                raise ApiError("integrity_error", "Python capture digest differs")
        elif selection["end"] - selection["start"] != len(observation["value"]["value"]):
            raise ApiError("integrity_error", "Python source length differs from its capture selection")
        self._source_call("verify_capture_text", code["source"], observation["value"]["value"])
        if implementation["kind"] == "repeat":
            if code["entrypoint"] != "repeat" or source != Path(__file__).read_bytes():
                raise ApiError("invalid_declaration", "Repeat must identify this native implementation")
        else:
            try:
                compile(source.decode("utf-8"), "<retained-source>", "exec")
            except (SyntaxError, UnicodeError):
                raise ApiError("invalid_declaration", "Invalid Python source") from None
        return source

    def _save_definition(self, connection, body, command_id=None, source=None):
        validate_definition(body, lambda ref: self._definition(connection, ref))
        if source is not None:
            code = body["implementation"]["code"]
            connection.execute("INSERT OR IGNORE INTO code VALUES(?,?,?)",
                               (code["sha256"], code["artifact_sha256"], source))
        ref = self.workspace.ref(identity("definition"))
        revision = "definition-" + digest(body)
        self.workspace.put(connection, ref["object"], "definition", body, command_id, revision)
        return {"ref": ref, "revision": revision}

    def _instantiate(self, connection, child, owner, command_id, depth=0, count=None):
        count = [0] if count is None else count
        count[0] += 1
        if depth > LIMITS["depth"] or count[0] > MAX_NODES:
            raise ApiError("depth_limit", "Owned definition tree exceeds host bounds")
        definition = self._definition(connection, child["definition"])
        ref = self.workspace.ref(identity("instance"))
        body = {"kind": "instance", "name": child["key"], "owner": owner,
                "metadata_revision": identity("metadata"),
                "definition": child["definition"],
                "settings": {**detached(definition["defaults"]), **detached(child["settings"])},
                "implementation_kind": definition["implementation"]["kind"], "children": {}}
        self.workspace.put(connection, ref["object"], "instance", body, command_id)
        self.workspace.put_cell(connection, ref, "state",
            child.get("initial_state", definition["state"]["initial"]), command_id, "s0")
        for descendant in children(definition):
            body["children"][descendant["key"]] = self._instantiate(
                connection, descendant, ref, command_id, depth + 1, count)
        if body["children"]:
            self.workspace.put(connection, ref["object"], "instance", body, command_id)
        if definition["implementation"]["kind"] == "composition":
            self.workspace.put_cell(connection, ref, "graph", definition["implementation"], command_id)
        return ref

    def _mutate(self, connection, command, staged):
        op, args, command_id = command["op"], command["args"], command["id"]
        if op == "definition.put":
            definition = self._save_definition(connection, args["body"], command_id, staged)
            return {"definition": definition["ref"]}
        if op == "composition.create":
            entry_ports = []
            if "entry_action" in args:
                entry_ports.append({"id": args["entry_action"], "direction": "in", "mode": "action",
                                    "type": {"type": "null"}, "cardinality": "one"})
            body = {"ports": entry_ports, "defaults": {}, "execution": {"behavior": "explicit",
                "effects": ["local_read", "local_commit", "inference"]},
                "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
                "implementation": {"kind": "composition", "children": [], "bindings": [],
                                   "actions": [], "exposed": {}}}
            definition = self._save_definition(connection, body, command_id)
            ref = self._instantiate(connection, {"key": args["name"], "definition": definition,
                                                 "settings": {}}, None, command_id)
            return {"composition": ref}
        if op == "object.rename":
            row = self.workspace.get(connection, args["target"], "instance")
            self._equal_revision(row["body"]["metadata_revision"], args["expected_revision"])
            row["body"]["name"] = args["name"]
            row["body"]["metadata_revision"] = identity("metadata")
            self.workspace.put(connection, args["target"]["object"], "instance", row["body"], command_id)
            return {"object": args["target"]}
        if op == "state.compare_set":
            row = self.workspace.get(connection, args["instance"], "instance")
            revision, _ = self.workspace.cell(connection, args["instance"], "state")
            self._equal_revision(revision, args["expected_revision"])
            definition = self._definition(connection, row["body"]["definition"])
            validate_schema(definition["state"]["schema"], args["value"])
            self.workspace.put_cell(connection, args["instance"], "state", args["value"], command_id)
            return {"instance": args["instance"]}
        return self._edit_graph(connection, command)

    @staticmethod
    def _equal_revision(actual, expected):
        if actual != expected:
            raise ApiError("conflict", "Expected revision is stale")

    def _edit_graph(self, connection, command):
        args, command_id = command["args"], command["id"]
        ref = args["composition"]
        row = self.workspace.get(connection, ref, "instance")
        revision, graph = self.workspace.cell(connection, ref, "graph")
        self._equal_revision(revision, args["expected_revision"])
        definition = self._definition(connection, row["body"]["definition"])
        refs = {"composition": ref}
        by_key = {child["key"]: child for child in graph["children"]}
        settings_keys = set()
        for edit in args["edits"]:
            kind = edit["kind"]
            if kind == "add":
                # Later edits mutate this declaration; preserve the registered
                # command's fingerprint for both accepted and rejected receipts.
                child = detached(edit["child"])
                if child["key"] in by_key:
                    raise ApiError("conflict", "Child key is occupied")
                by_key[child["key"]] = child
                graph["children"].append(child)
            elif kind == "connect":
                graph["bindings"].append(edit["binding"])
            elif kind == "disconnect":
                if edit["binding"] not in graph["bindings"]:
                    raise ApiError("missing_reference", "Cannot disconnect a missing binding", [ref])
                graph["bindings"].remove(edit["binding"])
            elif kind == "route":
                graph["actions"].append(edit["route"])
            elif kind == "unroute":
                route = next((route for route in graph["actions"]
                              if route["edge"] == edit["edge"]), None)
                if route is None:
                    raise ApiError("missing_reference", "Cannot remove a missing action edge", [ref])
                graph["actions"].remove(route)
            elif kind == "settings":
                if edit["child"] not in by_key:
                    raise ApiError("missing_reference", "Cannot revise settings of a missing child", [ref])
                by_key[edit["child"]]["settings"] = edit["settings"]
                settings_keys.add(edit["child"])
            else:
                if edit["child"] not in by_key:
                    raise ApiError("missing_reference", "Cannot adopt a missing child")
                by_key[edit["child"]]["definition"] = edit["definition"]
                by_key[edit["child"]].pop("initial_state", None)
        definition["implementation"] = graph
        validate_definition(definition, lambda target: self._definition(connection, target))
        for child in graph["children"]:
            key = child["key"]
            if key not in row["body"]["children"]:
                target = self._instantiate(connection, child, ref, command_id)
                row["body"]["children"][key] = target
                refs[key] = target
            else:
                target = row["body"]["children"][key]
                current = self.workspace.get(connection, target, "instance")
                if current["body"]["definition"] != child["definition"]:
                    self._adopt(connection, target, child, command_id)
                elif key in settings_keys:
                    defaults = self._definition(connection, child["definition"])["defaults"]
                    current["body"]["settings"] = {**defaults, **child["settings"]}
                    self.workspace.put(connection, target["object"], "instance", current["body"], command_id)
        row["body"]["definition"] = self._save_definition(connection, definition, command_id)
        self.workspace.put_cell(connection, ref, "graph", graph, command_id)
        self.workspace.put(connection, ref["object"], "instance", row["body"], command_id)
        self._propagate_definition(connection, ref, row["body"]["definition"], command_id)
        self._capture_nodes(connection, ref)
        return refs

    def _propagate_definition(self, connection, ref, definition_ref, command_id):
        row = self.workspace.get(connection, ref, "instance")
        owner = row["body"]["owner"]
        if owner is None:
            return
        parent = self.workspace.get(connection, owner, "instance")
        body = self._definition(connection, parent["body"]["definition"])
        key = next(key for key, target in parent["body"]["children"].items() if target == ref)
        declaration = next(child for child in children(body) if child["key"] == key)
        declaration["definition"] = definition_ref
        parent["body"]["definition"] = self._save_definition(connection, body, command_id)
        if body["implementation"]["kind"] == "composition":
            self.workspace.put_cell(connection, owner, "graph", body["implementation"], command_id)
        self.workspace.put(connection, owner["object"], "instance", parent["body"], command_id)
        self._propagate_definition(connection, owner, parent["body"]["definition"], command_id)

    def _adopt(self, connection, ref, child, command_id):
        row = self.workspace.get(connection, ref, "instance")
        definition_ref = child["definition"]
        definition = self._definition(connection, definition_ref)
        _, state = self.workspace.cell(connection, ref, "state")
        validate_schema(definition["state"]["schema"], state)
        old_keys = set(row["body"]["children"])
        new_keys = {child["key"] for child in children(definition)}
        if old_keys - new_keys:
            raise ApiError("unsupported_operation", "Adoption cannot remove owned descendants")
        for descendant in children(definition):
            key = descendant["key"]
            if key in old_keys:
                self._adopt(connection, row["body"]["children"][key], descendant, command_id)
            else:
                row["body"]["children"][key] = self._instantiate(connection, descendant, ref, command_id)
        row["body"].update(definition=definition_ref,
                           settings={**definition["defaults"], **child["settings"]},
                           implementation_kind=definition["implementation"]["kind"])
        if definition["implementation"]["kind"] == "composition":
            self.workspace.put_cell(connection, ref, "graph", definition["implementation"], command_id)
        self.workspace.put(connection, ref["object"], "instance", row["body"], command_id)

    def _current_nodes(self, ref):
        with self.workspace.read() as connection:
            return self._capture_nodes(connection, ref)

    def _capture_nodes(self, connection, ref):
        root = self.workspace.get(connection, ref, "instance")
        seen = set()
        while root["body"]["owner"] is not None:
            if root["ref"]["object"] in seen:
                raise ApiError("integrity_error", "Containment cycle")
            seen.add(root["ref"]["object"])
            root = self.workspace.get(connection, root["body"]["owner"], "instance")
        nodes = {}
        pending = [(root, 0)]
        while pending:
            row, depth = pending.pop()
            if len(nodes) >= MAX_NODES or depth > LIMITS["depth"]:
                raise ApiError("depth_limit", "Captured ownership tree exceeds host bound")
            body = row["body"]
            nodes[row["ref"]["object"]] = {"ref": row["ref"], "instance": body,
                "definition": self._definition(connection, body["definition"])}
            pending.extend((self.workspace.get(connection, child, "instance"), depth + 1)
                           for child in body["children"].values())
        return nodes

    def _frame_nodes(self, frame):
        with self.workspace.read() as connection:
            execution = self.workspace.get(connection, frame, "execution")["body"]
            if execution["status"] != "running":
                raise ApiError("activation_required", "Frame must be a running composition", [frame])
            closure = self.workspace.get(connection, execution["closure"], "closure")["body"]
            node = closure["nodes"][execution["target"]["node"]["object"]]
            if node["definition"]["implementation"]["kind"] not in ("composition", "repeat"):
                raise ApiError("activation_required", "Frame is not a composition", [frame])
            return closure["nodes"]

    @staticmethod
    def _require(result):
        if "error" in result:
            error = result["error"]
            raise ApiError(error["code"], error["message"], error["refs"])
        return result

    def _execution(self, ref):
        with self.workspace.read() as connection:
            return self.workspace.get(connection, ref, "execution")["body"]

    def _ancestors(self, connection, parent):
        result = []
        while parent is not None:
            execution = self.workspace.get(connection, parent, "execution")["body"]
            result.append((parent, execution))
            if len(result) > LIMITS["depth"] + 1:
                raise ApiError("depth_limit", "Execution ancestry exceeds host bound")
            parent = None if execution["parent"] is None else execution["parent"]["execution"]
        return result

    def _slot_target(self, parent, slot, nodes):
        if parent["status"] != "running":
            raise ApiError("invalid_child", "Parent must be running")
        node = nodes[parent["target"]["node"]["object"]]
        implementation = node["definition"]["implementation"]
        if implementation["kind"] == "repeat":
            if slot["edge"] != "body" or slot["iteration"] >= implementation["limits"]["iterations"]:
                raise ApiError("invalid_child", "Invalid repeat body slot")
            key, port = implementation["body"]["key"], "run"
        elif implementation["kind"] == "composition":
            iteration = 0 if parent["parent"] is None else parent["parent"]["iteration"]
            routes = [route for route in implementation["actions"] if route["edge"] == slot["edge"]]
            if not routes or slot["iteration"] != iteration:
                raise ApiError("invalid_child", "Undeclared child slot")
            key, port = routes[0]["target"]["child"], routes[0]["target"]["port"]
        else:
            raise ApiError("invalid_child", "Python leaves have no owned execution slots")
        ref = node["instance"]["children"][key]
        return {"node": ref, "port": port}, nodes[ref["object"]]["instance"]["definition"]

    def _check_child(self, connection, args, nodes):
        slot = args["parent"]
        if slot is None:
            return []
        parent = self.workspace.get(connection, slot["execution"], "execution")["body"]
        expected_target, expected_definition = self._slot_target(parent, slot, nodes)
        if args["target"] != expected_target or args["expected_definition"] != expected_definition["revision"]:
            raise ApiError("invalid_child", "Child target/definition differs from captured edge")
        occupied = connection.execute("SELECT child FROM slots WHERE parent=? AND edge=? AND iteration=?",
            (slot["execution"]["object"], slot["edge"], slot["iteration"])).fetchone()
        if occupied is not None:
            raise ApiError("child_conflict", "Child slot already has an occurrence")
        parent_node = nodes[parent["target"]["node"]["object"]]
        implementation = parent_node["definition"]["implementation"]
        if implementation["kind"] == "composition":
            route = next(route for route in implementation["actions"] if route["edge"] == slot["edge"])
            source = route["source"]
            if source["child"] == "$entry":
                if source["port"] != parent["target"]["port"]:
                    raise ApiError("invalid_child", "Route belongs to a different entry occurrence")
            else:
                producer = parent_node["instance"]["children"][source["child"]]
                rows = connection.execute("SELECT child FROM slots WHERE parent=?", (slot["execution"]["object"],)).fetchall()
                completed = [self.workspace.get(connection, self.workspace.ref(row["child"]), "execution")["body"] for row in rows]
                if not any(child["target"]["node"] == producer and child["status"] == "succeeded" for child in completed):
                    raise ApiError("invalid_child", "Route source has no succeeded occurrence in this frame")
        elif slot["iteration"] > 0:
            previous = connection.execute("SELECT child FROM slots WHERE parent=? AND edge='body' AND iteration=?",
                (slot["execution"]["object"], slot["iteration"] - 1)).fetchone()
            if previous is None:
                raise ApiError("invalid_child", "Prior repeat body is missing")
            previous_body = self.workspace.get(connection, self.workspace.ref(previous["child"]), "execution")["body"]
            if (previous_body["status"] != "succeeded" or previous_body["outputs"].get("step", {}).get("value", {}).get("value", {}).get("kind") != "again"):
                raise ApiError("invalid_child", "Prior repeat body did not request continuation")
        return self._ancestors(connection, slot["execution"])

    def _admit(self, connection, ancestors, size):
        for ref, _ in ancestors:
            budget = connection.execute("SELECT * FROM executions WHERE id=?", (ref["object"],)).fetchone()
            limits = decode(budget["limits"])
            if self._clock() >= budget["deadline"]:
                raise ApiError("deadline", "Execution admission deadline elapsed")
            if budget["descendants"] >= limits["descendants"]:
                raise ApiError("execution_limit", "Descendant execution limit reached")
            if len(ancestors) - budget["depth"] > limits["depth"]:
                raise ApiError("depth_limit", "Descendant depth limit reached")
            if budget["retained_bytes"] + size > limits["retained_bytes"]:
                raise ApiError("size_limit", "Cumulative retained byte limit reached")

    def _submit(self, command):
        args = command["args"]
        parent_ref = None if args["parent"] is None else args["parent"]["execution"]
        if parent_ref is None:
            nodes = self._current_nodes(args["target"]["node"])
        else:
            try:
                nodes = self._frame_nodes(parent_ref)
            except ApiError:
                raise ApiError("invalid_child", "Parent is not a running captured composition") from None
        node = nodes.get(args["target"]["node"]["object"])
        if node is None:
            raise ApiError("invalid_child", "Target is absent from captured closure")
        definition = node["definition"]
        self._check_environment(definition)
        self._equal_revision(node["instance"]["definition"]["revision"], args["expected_definition"])
        port = ports(definition).get(args["target"]["port"], {})
        if port.get("direction") != "in" or port.get("mode") != "action":
            raise ApiError("missing_port", "Submit requires a declared input action")
        with self.workspace.read() as connection:
            ancestors = self._check_child(connection, args, nodes)
            self._admit(connection, ancestors, 0)
        gates = []
        evaluation = Evaluation(self, nodes, parent_ref)
        if parent_ref is not None:
            parent = ancestors[0][1]
            parent_node = nodes[parent["target"]["node"]["object"]]
            implementation = parent_node["definition"]["implementation"]
            if implementation["kind"] == "composition":
                route = next(route for route in implementation["actions"] if route["edge"] == args["parent"]["edge"])
                if not evaluation.gate(route["gate"], observations=gates):
                    raise ApiError("invalid_child", "Child route gate is not selected")
        gate_sources = _sources(gates)
        inputs = evaluation.inputs(args["target"]["node"], args["inputs"])
        for observation in inputs.values():
            observation["sources"] = _sources([observation, {"sources": gate_sources}])
            if observation["value"]["kind"] != "text" or self.sources is None:
                continue
            capture = self._source_call("retain", observation["value"]["value"].encode("utf-8"),
                derived_from=[source["ref"] for source in observation["sources"] if source["kind"] == "capture"])
            captured = self._source_call("read", {"kind": "capture", "capture": capture})
            observation["sources"] = _sources([observation, captured])
        size = len(encode(inputs))
        if gate_sources and not inputs:
            size += len(encode(gate_sources))
        execution_ref = self.workspace.ref(identity("execution"))
        with self.workspace.write() as connection:
            prior = self.workspace.prior_receipt(connection, command)
            if prior is not None:
                return prior
            ancestors = self._check_child(connection, args, nodes)
            self._admit(connection, ancestors, size)
            # Saved results retain historical state provenance in root and child
            # inputs. Only state read during this resolution governs admission;
            # definition sources still name immutable retained records.
            for source in _sources([*inputs.values(), *gates, {"sources": evaluation.state_sources}]):
                if source["kind"] == "state" and source in evaluation.state_sources:
                    revision, _ = self.workspace.cell(connection, source["ref"], "state")
                    self._equal_revision(revision, source["revision"])
                elif source["kind"] == "definition":
                    self._definition(connection, {"ref": source["ref"], "revision": source["revision"]})
            closure = self.workspace.ref(identity("closure"))
            if parent_ref is None:
                # Resolution and File retention may allow concurrent edits. Check
                # the captured topology and consumed state in the acceptance lock.
                for captured in nodes.values():
                    current = self.workspace.get(connection, captured["ref"], "instance")["body"]
                    if current["definition"] != captured["instance"]["definition"]:
                        raise ApiError("conflict", "Definition changed during input resolution", [captured["ref"]])
                # Capture immutable code/topology; state is deliberately read at use.
                self.workspace.put(connection, closure["object"], "closure", {"kind": "closure", "nodes": nodes}, command["id"])
            else:
                closure = ancestors[0][1]["closure"]
            execution = {"kind": "execution", "command_id": command["id"], "target": args["target"],
                "definition": node["instance"]["definition"], "closure": closure, "parent": args["parent"],
                "inputs": inputs, "status": "accepted", "outputs": None, "error": None,
                "dispatch": "not_dispatched"}
            validate_record("Execution", execution)
            self.workspace.put(connection, execution_ref["object"], "execution", execution, command["id"])
            own_limits = definition["implementation"].get("limits", LIMITS)
            limits = dict(LIMITS)
            deadline = self._clock() + limits["deadline_ms"] / 1000
            root = execution_ref["object"]
            if ancestors:
                budget = connection.execute("SELECT * FROM executions WHERE id=?", (parent_ref["object"],)).fetchone()
                inherited = decode(budget["limits"])
                limits = {key: min(limits[key], inherited[key]) for key in limits}
                deadline, root = min(deadline, budget["deadline"]), budget["root"]
            limits = {key: min(limits[key], own_limits[key]) for key in limits}
            deadline = min(deadline, self._clock() + limits["deadline_ms"] / 1000)
            if size > limits["retained_bytes"]:
                raise ApiError("size_limit", "Retained input exceeds execution budget")
            connection.execute("INSERT INTO executions(id,root,depth,retained_bytes,deadline,limits) VALUES(?,?,?,?,?,?)",
                (execution_ref["object"], root, len(ancestors), size, deadline, encode(limits)))
            if parent_ref is not None:
                slot = args["parent"]
                connection.execute("INSERT INTO slots VALUES(?,?,?,?)",
                    (parent_ref["object"], slot["edge"], slot["iteration"], execution_ref["object"]))
            for ref, _ in ancestors:
                connection.execute("UPDATE executions SET descendants=descendants+1,retained_bytes=retained_bytes+? WHERE id=?",
                                   (size, ref["object"]))
            receipt = self.workspace.save_receipt(connection, command, {"execution": execution_ref})
        self._run(execution_ref, nodes, gate_sources)
        return receipt

    def _publish(self, ref, changes):
        with self.workspace.write() as connection:
            execution = self.workspace.get(connection, ref, "execution")["body"]
            execution.update(changes)
            validate_record("Execution", execution)
            self.workspace.put(connection, ref["object"], "execution", execution, execution["command_id"])

    def _run(self, ref, nodes, gate_sources=()):
        execution = self._execution(ref)
        node = nodes[execution["target"]["node"]["object"]]
        implementation = node["definition"]["implementation"]
        self._publish(ref, {"status": "running"})
        dispatched = implementation["kind"] == "python" and bool(
            set(node["definition"]["execution"]["effects"]) & {"inference", "local_commit"})
        try:
            if implementation["kind"] == "composition":
                outputs = self._run_composition(ref, nodes)
            elif implementation["kind"] == "repeat":
                outputs = self._run_repeat(ref, nodes)
            else:
                if dispatched:
                    self._publish(ref, {"dispatch": "unknown"})
                function = self._leaf(implementation["code"])
                with _behavior(node["definition"]["execution"]["behavior"]):
                    outputs = function(Context(self, node["ref"], ref, execution["definition"]),
                                       detached(execution["inputs"]))
                if dispatched:
                    self._publish(ref, {"dispatch": "observed"})
            observations = self._outputs(node, outputs, execution["inputs"])
            # A gated action with no value inputs still retains its route sources.
            for observation in observations.values():
                observation["sources"] = _sources([observation, {"sources": gate_sources}])
            self._retain_outputs(ref, observations)
            self._publish(ref, {"status": "succeeded", "outputs": observations})
        except Exception as exception:
            if isinstance(exception, ApiError):
                error = exception.error
            else:
                # Arbitrary leaf exception text can contain request data/secrets.
                error = ApiError("interrupted", "Trusted Python leaf did not return a result", [ref]).error
            dispatch = self._execution(ref)["dispatch"]
            if dispatch == "unknown" and isinstance(exception, DispatchRefused):
                # Trusted leaves may establish a definite refusal, but an
                # ordinary ApiError after possible dispatch remains unknown.
                dispatch = "not_dispatched"
            unknown = dispatch == "unknown"
            if unknown:
                error = ApiError("dispatch_unknown", "Leaf may have dispatched before interruption", [ref]).error
            self._publish(ref, {"status": "interrupted" if unknown else "failed", "dispatch": dispatch, "error": error,
                                "outputs": None})

    def _retain_outputs(self, ref, outputs):
        size = len(encode(outputs))
        with self.workspace.write() as connection:
            ancestors = self._ancestors(connection, ref)
            for ancestor, _ in ancestors:
                budget = connection.execute("SELECT * FROM executions WHERE id=?", (ancestor["object"],)).fetchone()
                if budget["retained_bytes"] + size > decode(budget["limits"])["retained_bytes"]:
                    raise ApiError("size_limit", "Retained output exceeds cumulative byte budget")
            for ancestor, _ in ancestors:
                connection.execute("UPDATE executions SET retained_bytes=retained_bytes+? WHERE id=?",
                                   (size, ancestor["object"]))

    def _leaf(self, code):
        with self.workspace.read() as connection:
            row = connection.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                (code["sha256"], code["artifact_sha256"])).fetchone()
        if row is None:
            raise ApiError("capture_missing", "Retained Python source is missing", [code["source"]])
        return load_leaf(code, row["source"])

    def _outputs(self, node, outputs, inputs):
        if type(outputs) is not dict:
            raise ApiError("invalid_result", "Leaf outputs must be a port map")
        declared = ports(node["definition"])
        inherited = _sources(inputs.values())
        result = {}
        for key, value in outputs.items():
            port = declared.get(key, {})
            if port.get("direction") != "out" or port.get("mode") != "value":
                raise ApiError("invalid_result", "Leaf returned an undeclared output")
            if type(value) is dict and "sources" in value:
                validate_record("Observation", value, "invalid_result")
                observation = detached(value)
            else:
                validate_record("Value", value, "invalid_result")
                observation = {"value": value, "sources": []}
            validate_schema(port["type"], observation["value"], "invalid_result")
            definition_ref = node["instance"]["definition"]
            own = {"kind": "definition", "ref": definition_ref["ref"], "revision": definition_ref["revision"]}
            observation["sources"] = _sources([observation, {"sources": inherited + [own]}])
            result[key] = observation
        encode(result)
        return result

    def _child(self, parent_ref, edge, iteration, target, nodes, inputs=None):
        node = nodes[target["node"]["object"]]
        command_id = f"{parent_ref['object']}:{edge}:{iteration}"
        command = {"id": command_id, "op": "execution.submit", "args": {
            "target": target, "expected_definition": node["instance"]["definition"]["revision"],
            "inputs": {} if inputs is None else inputs,
            "parent": {"execution": parent_ref, "edge": edge, "iteration": iteration}}}
        receipt = self.invoke(command)
        if receipt["error"] is not None:
            self._require({"error": receipt["error"]})
        execution_ref = receipt["refs"]["execution"]
        execution = self._execution(execution_ref)
        if execution["status"] != "succeeded":
            self._require({"error": execution["error"] or ApiError("not_terminal", "Child is not terminal").error})
        return execution_ref

    def _run_composition(self, ref, nodes):
        execution = self._execution(ref)
        node = nodes[execution["target"]["node"]["object"]]
        graph = node["definition"]["implementation"]
        evaluation = Evaluation(self, nodes, ref)
        routes = {}
        for route in graph["actions"]:
            key = (route["source"]["child"], route["source"]["port"])
            routes.setdefault(key, []).append(route)
        events = deque([("$entry", execution["target"]["port"])])
        iteration = 0 if execution["parent"] is None else execution["parent"]["iteration"]
        while events:
            for route in routes.get(events.popleft(), []):
                if not evaluation.gate(route["gate"]):
                    continue
                target = route["target"]
                self._child(ref, route["edge"], iteration,
                    {"node": node["instance"]["children"][target["child"]], "port": target["port"]}, nodes)
                # Current reads are fresh at each action boundary, not cached across requests.
                evaluation = Evaluation(self, nodes, ref)
                events.append((target["child"], "$succeeded"))
        return {port["id"]: evaluation.output(node["ref"], port["id"])
                for port in node["definition"]["ports"]
                if port["direction"] == "out" and port["mode"] == "value"}

    def _run_repeat(self, ref, nodes):
        execution = self._execution(ref)
        node = nodes[execution["target"]["node"]["object"]]
        implementation = node["definition"]["implementation"]
        carry = execution["inputs"]["seed"]["value"]
        if carry["kind"] != "json":
            raise ApiError("invalid_result", "Repeat seed must be JSON")
        body_ref = node["instance"]["children"][implementation["body"]["key"]]
        for index in range(implementation["limits"]["iterations"]):
            child = self._child(ref, "body", index, {"node": body_ref, "port": "run"}, nodes,
                {"carry": carry, "index": {"kind": "json", "value": index}})
            observation = self._require(self.read({"kind": "execution_output", "execution": child, "port": "step"}))
            if observation["value"]["kind"] != "json":
                raise ApiError("invalid_result", "Repeat body step must be JSON")
            step = observation["value"]["value"]
            validate_record("Step", step, "invalid_result")
            if step["kind"] == "done":
                return {"result": {"value": step["value"], "sources": observation["sources"]}}
            carry = {"kind": "json", "value": step["carry"]}
        raise ApiError("iteration_limit", "Repeat stopped before another body admission")


def _sources(observations):
    unique = {}
    for observation in observations:
        if type(observation) is list:
            for item in observation:
                for source in item["sources"]:
                    unique[encode(source)] = source
        else:
            for source in observation["sources"]:
                unique[encode(source)] = source
    return list(unique.values())


def _installed_artifact():
    """pip's direct wheel receipt binds an artifact; editable/source trees do not."""
    try:
        data = importlib.metadata.distribution("plaina").read_text("direct_url.json")
    except importlib.metadata.PackageNotFoundError:
        return None
    if data is None:
        return None
    receipt = decode(data.encode("utf-8"))
    value = receipt.get("archive_info", {}).get("hashes", {}).get("sha256")
    return value if type(value) is str and re.fullmatch("[0-9a-f]{64}", value) else None


class Evaluation:
    def __init__(self, runtime, nodes, frame):
        self.runtime, self.nodes, self.frame = runtime, nodes, frame
        self.memo = {}
        self.active = set()
        self.visited = set()
        self.state_sources = []
        self.frame_execution = None if frame is None else runtime._execution(frame)
        self.retained_bytes = 0
        self.deadline = runtime._clock() + LIMITS["deadline_ms"] / 1000

    def node(self, ref):
        self.runtime.workspace.object_id(ref)
        node = self.nodes.get(ref["object"])
        if node is None:
            raise ApiError("missing_reference", "Port is outside the captured ownership tree", [ref])
        if self.frame_execution is not None:
            frame_id = self.frame_execution["target"]["node"]["object"]
            owner = node
            while owner["ref"]["object"] != frame_id:
                parent = owner["instance"]["owner"]
                if parent is None or parent["object"] not in self.nodes:
                    raise ApiError("activation_required", "Port is outside this invocation frame", [ref])
                owner = self.nodes[parent["object"]]
        return node

    def preflight(self, ref):
        if ref["object"] in self.visited:
            return
        node = self.node(ref)
        self.runtime._check_environment(node["definition"])
        if node["definition"]["execution"]["behavior"] == "explicit":
            raise ApiError("activation_required", "Explicit producer requires an occurrence", [ref])
        self.visited.add(ref["object"])
        owner = self._owner(node)
        if owner is not None:
            for binding in owner["definition"]["implementation"].get("bindings", []):
                if binding["target"]["child"] == self._key(owner, ref):
                    if binding["read"] == "current":
                        self.preflight(owner["instance"]["children"][binding["source"]["child"]])
                    elif self.frame is None:
                        raise ApiError("activation_required", "Result binding requires an invocation frame")
        implementation = node["definition"]["implementation"]
        if implementation["kind"] == "composition":
            for child in node["instance"]["children"].values():
                self.preflight(child)

    def _owner(self, node):
        owner_ref = node["instance"]["owner"]
        owner = None if owner_ref is None else self.nodes.get(owner_ref["object"])
        if owner is None or owner["definition"]["implementation"]["kind"] != "composition":
            return None
        return owner

    @staticmethod
    def _key(owner, ref):
        return next(key for key, child in owner["instance"]["children"].items() if child == ref)

    def inputs(self, ref, submitted=None):
        node = self.node(ref)
        submitted = {} if submitted is None else submitted
        declared = ports(node["definition"])
        for key in submitted:
            port = declared.get(key, {})
            if port.get("direction") != "in" or port.get("mode") != "value":
                raise ApiError("invalid_command", "Submitted input has no declared value port")
        # Validate the whole dependency path before resolving even its first leaf.
        owner = self._owner(node)
        if owner is not None:
            child_key = self._key(owner, ref)
            for binding in owner["definition"]["implementation"]["bindings"]:
                if binding["target"]["child"] != child_key or binding["target"]["port"] in submitted:
                    continue
                if binding["read"] == "current":
                    self.preflight(owner["instance"]["children"][binding["source"]["child"]])
                elif self.frame is None:
                    raise ApiError("activation_required", "Result input requires its invocation frame")
        result = {}
        for key, port in declared.items():
            if port["direction"] != "in" or port["mode"] != "value":
                continue
            if key in submitted:
                if port["cardinality"] == "many":
                    raise ApiError("unsupported_operation", "Explicit many inputs require graph bindings")
                validate_schema(port["type"], submitted[key], "invalid_command")
                result[key] = {"value": submitted[key], "sources": []}
                continue
            result[key] = self.input(node, key, port)
        return result

    def input(self, node, key, port):
        observations = []
        owner = self._owner(node)
        if owner is not None:
            child_key = self._key(owner, node["ref"])
            graph = owner["definition"]["implementation"]
            bound = [binding for binding in graph["bindings"]
                     if binding["target"] == {"child": child_key, "port": key}]
            for binding in sorted(bound, key=lambda binding: binding["order"]):
                observations.append(self.endpoint(owner, binding["source"], binding["read"]))
            if not observations:
                for exposed_key, entries in graph["exposed"].items():
                    if not any(entry["source"] == {"child": child_key, "port": key} for entry in entries):
                        continue
                    if self.frame_execution is not None and self.frame_execution["target"]["node"] == owner["ref"]:
                        owner_inputs = self.frame_execution["inputs"]
                    else:
                        owner_inputs = self.inputs(owner["ref"])
                    observation = owner_inputs.get(exposed_key)
                    if observation is not None:
                        observations = [observation]
                        if port["cardinality"] == "many":
                            observations = [{"value": value, "sources": observation["sources"]}
                                            for value in observation["value"]["value"]]
        if not observations and key in node["instance"]["settings"]:
            value = node["instance"]["settings"][key]
            validate_record("Value", value, "invalid_command")
            observations = [{"value": value, "sources": []}]
        if not observations and port["cardinality"] == "one":
            raise ApiError("missing_port", "Required input has no binding or submitted value", [node["ref"]])
        for observation in observations:
            validate_schema(port["type"], observation["value"], "invalid_result")
        if port["cardinality"] == "many":
            return {"value": {"kind": "json", "value": [item["value"] for item in observations]},
                    "sources": _sources(observations)}
        if len(observations) != 1:
            raise ApiError("invalid_result", "Input does not resolve exactly one value")
        return observations[0]

    def endpoint(self, owner, endpoint, read):
        ref = owner["instance"]["children"][endpoint["child"]]
        if read == "current":
            self.preflight(ref)
            return self.output(ref, endpoint["port"])
        if self.frame is None or self.frame_execution["target"]["node"] != owner["ref"]:
            raise ApiError("activation_required", "Result requires the exact containing invocation")
        with self.runtime.workspace.read() as connection:
            rows = connection.execute("SELECT child FROM slots WHERE parent=?", (self.frame["object"],)).fetchall()
            matches = []
            for row in rows:
                child_ref = self.runtime.workspace.ref(row["child"])
                child = self.runtime.workspace.get(connection, child_ref, "execution")["body"]
                if child["target"]["node"] == ref:
                    matches.append(child_ref)
        if len(matches) != 1:
            raise ApiError("activation_required", "Frame has no unique child result", [ref])
        return self.runtime._require(self.runtime.read({"kind": "execution_output",
            "execution": matches[0], "port": endpoint["port"]}))

    def gate(self, gate, owner=None, *, observations=None):
        if gate is None:
            return True
        if owner is None:
            if self.frame_execution is None:
                raise ApiError("activation_required", "Gate requires its owning composition")
            owner = self.nodes[self.frame_execution["target"]["node"]["object"]]
        observation = self.endpoint(owner, gate["source"], "current")
        if observations is not None:
            observations.append(observation)
        value, expected = observation["value"]["value"], gate["equals"]
        # Gates accept strings or booleans; Python also equates bools to numbers.
        return type(value) is type(expected) and value == expected

    def output(self, ref, key):
        if self.runtime._clock() >= self.deadline:
            raise ApiError("deadline", "Evaluation admission deadline elapsed")
        node = self.node(ref)
        port = ports(node["definition"]).get(key, {})
        if port.get("direction") != "out" or port.get("mode") != "value":
            raise ApiError("missing_port", "Evaluate requires an output value port", [ref])
        if node["definition"]["execution"]["behavior"] == "explicit":
            # A composition's own outputs are inspected only inside its running frame.
            if self.frame_execution is None or self.frame_execution["target"]["node"] != ref:
                raise ApiError("activation_required", "Explicit output requires an occurrence", [ref])
        if ref["object"] in self.active:
            raise ApiError("invalid_declaration", "Cyclic value resolution")
        if ref["object"] not in self.memo:
            self.active.add(ref["object"])
            try:
                implementation = node["definition"]["implementation"]
                if implementation["kind"] == "composition":
                    outputs = {}
                    for output_key, entries in implementation["exposed"].items():
                        if ports(node["definition"])[output_key]["direction"] != "out":
                            continue
                        gates = []
                        selected = [entry for entry in entries if self.gate(entry["gate"], node, observations=gates)]
                        if len(selected) != 1:
                            raise ApiError("invalid_result", "Exposed output must select one source")
                        entry = selected[0]
                        observation = self.endpoint(node, entry["source"], entry["read"])
                        # Excluded branches also depend on their gate's observed state.
                        observation["sources"] = _sources([observation, *gates])
                        outputs[output_key] = observation
                    self.memo[ref["object"]] = self.runtime._outputs(node, outputs, {})
                elif implementation["kind"] == "python":
                    inputs = self.inputs(ref)
                    function = self.runtime._leaf(implementation["code"])
                    with _behavior(node["definition"]["execution"]["behavior"]), _observe_state(self.state_sources):
                        outputs = function(Context(self.runtime, ref, self.frame, node["instance"]["definition"]), inputs)
                    self.memo[ref["object"]] = self.runtime._outputs(node, outputs, inputs)
                else:
                    raise ApiError("activation_required", "Repeat requires explicit activation")
            finally:
                self.active.remove(ref["object"])
            self.retained_bytes += len(encode(self.memo[ref["object"]]))
            if self.retained_bytes > MAX_BYTES:
                raise ApiError("size_limit", "Evaluation exceeds its cumulative value budget")
        if key not in self.memo[ref["object"]]:
            raise ApiError("missing_port", "Producer returned no such output", [ref])
        return detached(self.memo[ref["object"]][key])


def open_workspace(path, *, sources=None, capabilities=None):
    """Open one foreground host. Reopen interrupts unfinished work and sends nothing.

    ``sources`` is an internal Python binding to the separately owned File module
    (or an explicit unit-test operation port), not an additional public protocol.
    ``capabilities`` explicitly binds stable names to host-owned live objects for
    this host's lifetime. Trusted explicit leaves use Context.capability(name).
    """
    workspace = Workspace(path)
    try:
        return Runtime(workspace, sources=sources, capabilities=capabilities)
    except BaseException:
        workspace.close()
        raise
