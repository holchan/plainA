"""Behavioral runtime tests; MemorySources is explicitly a unit operation port."""

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager

import pytest

from plaina.api import ApiError, INTERFACE_SHA256, validate_record
from plaina.runtime import open_workspace

TEXT = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
        "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
JSON = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
        "properties": {"kind": {"const": "json"}, "value": {}}}
EMPTY_STATE = {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}


@contextmanager
def sqlite_transaction(database, **options):
    with closing(sqlite3.connect(database, **options)) as db, db:
        yield db


def test_sqlite_transaction_closes_after_commit_and_rollback(tmp_path):
    database = tmp_path / "transactions.db"
    with sqlite_transaction(database) as committed:
        committed.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY)")
        committed.execute("INSERT INTO entries VALUES (1)")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        committed.execute("SELECT 1")

    with pytest.raises(sqlite3.IntegrityError):
        with sqlite_transaction(database) as failed:
            failed.execute("INSERT INTO entries VALUES (2)")
            failed.execute("INSERT INTO entries VALUES (1)")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        failed.execute("SELECT 1")

    reopened = database.rename(tmp_path / "reopened.db")
    with closing(sqlite3.connect(reopened)) as reader:
        assert reader.execute("SELECT id FROM entries").fetchall() == [(1,)]


class MemorySources:
    """Only immutable bytes/read observations; never substitutes for SQLite."""
    def __init__(self):
        self.data = {}
        self.reads = 0
        self.workspace = "unit-sources"

    def retain(self, data, **kwargs):
        key = hashlib.sha256(data).hexdigest()
        self.data[key] = data
        return {"workspace": self.workspace, "object": key}

    def read(self, request):
        self.reads += 1
        ref = request["capture"]
        data = self.data[ref["object"]]
        return {"value": {"kind": "text", "value": data.decode("utf-8")}, "sources": [
            {"kind": "capture", "ref": ref, "revision": ref["object"],
             "sha256": hashlib.sha256(data).hexdigest(), "encoding": "utf-8"}]}

    def inspect(self, ref):
        data = self.data[ref["object"]]
        digest = hashlib.sha256(data).hexdigest()
        return digest, {"kind": "capture", "sha256": digest, "encoding": "utf-8",
                        "selection": None}

    def verify_capture_text(self, ref, text):
        if ref["workspace"] != self.workspace:
            raise ApiError("missing_reference", "Foreign capture", [ref])
        if ref["object"] not in self.data:
            raise ApiError("capture_missing", "Missing capture", [ref])
        if self.data[ref["object"]].decode("utf-8") != text:
            raise ApiError("integrity_error", "Text differs from capture", [ref])


def port(key, direction="out", schema=TEXT, many=False, action=False):
    return {"id": key, "direction": direction, "type": {"type": "null"} if action else schema,
            "cardinality": "many" if many else "one", "mode": "action" if action else "value"}


def command(runtime, op, args, command_id=None):
    import uuid
    result = runtime.invoke({"id": command_id or uuid.uuid4().hex, "op": op, "args": args})
    validate_record("Receipt", result)
    assert result["error"] is None, result
    return result


def definition(runtime, sources, source, declared_ports, behavior="pure", effects=(), state=None,
               defaults=None, entrypoint="execute"):
    data = source.encode("utf-8")
    capture = sources.retain(data)
    body = {"ports": declared_ports, "defaults": defaults or {},
        "execution": {"behavior": behavior, "effects": list(effects)},
        "state": state or EMPTY_STATE,
        "implementation": {"kind": "python", "code": {
            "source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "entrypoint": entrypoint, "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64}}}
    return put(runtime, body)


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    snapshot = runtime.inspect(ref)
    return {"ref": ref, "revision": snapshot["revision"]}


def page(runtime):
    return command(runtime, "composition.create", {"name": "Research"})["refs"]["composition"]


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})


def add(key, definition_ref, settings=None, initial=None):
    child = {"key": key, "definition": definition_ref, "settings": settings or {}}
    if initial is not None:
        child["initial_state"] = initial
    return {"kind": "add", "child": child}


def binding(source, target, order=0, read="current"):
    return {"kind": "connect", "binding": {"source": {"child": source[0], "port": source[1]},
        "target": {"child": target[0], "port": target[1]}, "order": order, "read": read}}


def submit(runtime, node, command_id, inputs=None, parent=None):
    snapshot = runtime.inspect(node)
    return command(runtime, "execution.submit", {"target": {"node": node, "port": "run"},
        "expected_definition": snapshot["body"]["definition"]["revision"],
        "inputs": inputs or {}, "parent": parent}, command_id)


def saved(runtime, receipt, key="value"):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": key})


def selected_python(runtime, root, *, name="source.py", prefix="# retained prefix 🧭\n"):
    text = 'def execute(context, inputs):\n    return {"value": {"kind": "text", "value": "range"}}\n'
    whole = prefix + text + "# retained suffix\n"
    selection = {"start": len(prefix), "end": len(prefix + text)}
    file = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": whole, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file,
        "selection": selection})["refs"]["capture"]
    body = {"ports": [port("run", "in", action=True), port("value")], "defaults": {},
        "state": EMPTY_STATE, "execution": {"behavior": "explicit", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": {"source": capture,
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "entrypoint": "execute",
            "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64}}}
    expected = {"value": {"kind": "text", "value": text}, "sources": [{
        "kind": "capture", "ref": capture, "revision": hashlib.sha256(whole.encode("utf-8")).hexdigest(),
        "sha256": hashlib.sha256(whole.encode("utf-8")).hexdigest(), "encoding": "utf-8",
        "selection": selection}]}
    return body, expected


def test_selected_python_capture_publishes_exact_code_and_reopens(tmp_path):
    from plaina.sources import FileStore

    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = page(runtime)
        body, observation = selected_python(runtime, root)
        code = body["implementation"]["code"]
        capture = code["source"]
        assert observation["sources"][0]["selection"] == {"start": 20, "end": 107}
        assert observation["sources"][0]["sha256"] != code["sha256"]
        assert runtime.read({"kind": "capture", "capture": capture}) == observation
        leaf = put(runtime, body)
        assert runtime.inspect(leaf["ref"])["body"] == body
        node = edit(runtime, root, [add("selected", leaf)])["refs"]["selected"]
        receipt = submit(runtime, node, "selected-run")
        result = saved(runtime, receipt)
        assert result["value"] == {"kind": "text", "value": "range"}
        assert {"kind": "definition", **leaf} in result["sources"]
        # Identical executable bytes may share a cache, but retain distinct captures.
        other_body, other_observation = selected_python(runtime, root, name="other.py", prefix="# other 🧭\n")
        other = put(runtime, other_body)
        assert other_body["implementation"]["code"]["sha256"] == code["sha256"]
        assert runtime.inspect(other["ref"])["body"] == other_body
        assert other_observation["sources"][0]["sha256"] != observation["sources"][0]["sha256"]
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            rows = db.execute("SELECT source FROM code WHERE sha256=?", (code["sha256"],)).fetchall()
            assert rows == [(observation["value"]["value"].encode("utf-8"),)]
    script = '''
import json, sys
from plaina.runtime import open_workspace
workspace, capture, leaf, node, execution = json.loads(sys.argv[1])
with open_workspace(workspace) as runtime:
    print(json.dumps(runtime.read({"kind":"capture", "capture":capture})))
    print(json.dumps(runtime.inspect(leaf)["body"]))
    print(json.dumps(runtime.read({"kind":"execution_output", "execution":execution, "port":"value"})))
    result=runtime.invoke({"id":"after-reopen", "op":"execution.submit", "args":{
        "target":{"node":node, "port":"run"}, "expected_definition":runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs":{}, "parent":None}})
    assert result["error"] is None, result
    print(json.dumps(runtime.read({"kind":"execution_output", "execution":result["refs"]["execution"], "port":"value"})))
'''
    process = subprocess.run([sys.executable, "-B", "-c", script, json.dumps([
        str(workspace), capture, leaf["ref"], node, receipt["refs"]["execution"]])],
        capture_output=True, text=True, timeout=20,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert process.returncode == 0, process.stderr
    reopened = [json.loads(line) for line in process.stdout.splitlines()]
    assert reopened == [observation, body, result, result]


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("selected", [False, True])
def test_python_capture_refuses_same_length_substitution(tmp_path, monkeypatch, warm, selected):
    with open_workspace(tmp_path / "w") as runtime:
        root = page(runtime)
        body, expected = selected_python(runtime, root)
        code = body["implementation"]["code"]
        if not selected:
            whole = command(runtime, "file.create", {"owner": root, "relative_path": "whole.py",
                "content": expected["value"]["value"], "encoding": "utf-8", "immutable": True})
            code["source"] = whole["refs"]["capture"]
        genuine = runtime.sources.read({"kind": "capture", "capture": code["source"]})
        substitute = genuine["value"]["value"].replace('"range"', '"other"')
        assert len(substitute) == len(genuine["value"]["value"])
        code["sha256"] = hashlib.sha256(substitute.encode("utf-8")).hexdigest()
        if warm:
            # Populate the very cache key the faulty declaration would reuse.
            leaf = definition(runtime, runtime.sources, substitute, body["ports"],
                              "explicit", ["local_read"])
            node = edit(runtime, root, [add("other", leaf)])["refs"]["other"]
            assert saved(runtime, submit(runtime, node, "warm"))["value"]["value"] == "other"
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            before_definitions = db.execute("SELECT id FROM objects WHERE kind='definition'").fetchall()
            before_code = db.execute("SELECT * FROM code").fetchall()
        original_read = runtime.sources.read

        def faulty_read(request):
            observation = original_read(request)
            observation["value"]["value"] = substitute
            return observation

        with monkeypatch.context() as fault:
            fault.setattr(runtime.sources, "read", faulty_read)
            receipt = runtime.invoke({"id": "substituted", "op": "definition.put", "args": {"body": body}})
        assert receipt["disposition"] == "rejected", receipt
        assert receipt["error"]["code"] == "integrity_error", receipt
        assert runtime.sources.read({"kind": "capture", "capture": code["source"]}) == genuine
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            assert db.execute("SELECT id FROM objects WHERE kind='definition'").fetchall() == before_definitions
            assert db.execute("SELECT * FROM code").fetchall() == before_code


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("forgery", ["ref", "revision", "sha256", "selection", "omitted_selection",
                                    "omitted_encoding", "code_digest", "container_digest", "length"])
def test_selected_python_capture_refuses_forged_provenance(tmp_path, monkeypatch, warm, forgery):
    with open_workspace(tmp_path / "w") as runtime:
        root = page(runtime)
        body, observation = selected_python(runtime, root)
        if warm:
            leaf = put(runtime, body)
            node = edit(runtime, root, [add("original", leaf)])["refs"]["original"]
            assert saved(runtime, submit(runtime, node, "warm"))["value"]["value"] == "range"
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            before = db.execute("SELECT id FROM objects WHERE kind='definition'").fetchall()
        original_read = runtime.sources.read

        def forged_read(request):
            observed = original_read(request)
            source = observed["sources"][0]
            if forgery == "ref":
                source["ref"] = root
            elif forgery in ("revision", "sha256"):
                source[forgery] = "f" * 64
            elif forgery == "selection":
                source["selection"] = {"start": 21, "end": 108}
            elif forgery.startswith("omitted_"):
                source.pop(forgery.removeprefix("omitted_"))
            elif forgery == "length":
                observed["value"]["value"] += "\n"
            return observed

        if forgery in ("code_digest", "container_digest"):
            body["implementation"]["code"]["sha256"] = (
                "f" * 64 if forgery == "code_digest" else observation["sources"][0]["sha256"])
        else:
            # Corrupt only the returned observation; retained metadata/bytes remain real.
            monkeypatch.setattr(runtime.sources, "read", forged_read)
            if forgery == "length":
                body["implementation"]["code"]["sha256"] = hashlib.sha256(
                    (observation["value"]["value"] + "\n").encode("utf-8")).hexdigest()
        result = runtime.invoke({"id": "forged", "op": "definition.put", "args": {"body": body}})
        assert result["disposition"] == "rejected", result
        assert result["error"]["code"] == "integrity_error", result
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            assert db.execute("SELECT id FROM objects WHERE kind='definition'").fetchall() == before


@pytest.mark.parametrize("damage, error", [("foreign", "missing_reference"),
    ("missing", "capture_missing"), ("container", "integrity_error"), ("artifact", "invalid_version")])
def test_selected_python_capture_checks_real_retained_source(tmp_path, damage, error):
    with open_workspace(tmp_path / "w") as runtime:
        root = page(runtime)
        body, observation = selected_python(runtime, root)
        leaf = put(runtime, body)
        node = edit(runtime, root, [add("original", leaf)])["refs"]["original"]
        assert saved(runtime, submit(runtime, node, "warm"))["value"]["value"] == "range"
        code = body["implementation"]["code"]
        if damage == "foreign":
            code["source"]["workspace"] = "other-workspace"
        elif damage == "missing":
            code["source"]["object"] = "capture-missing"
        elif damage == "artifact":
            assert runtime.describe()["artifact_sha256"] is not None
            code["artifact_sha256"] = "f" * 64
        else:
            with closing(sqlite3.connect(runtime.workspace.database)) as db, db:
                rowid = db.execute("SELECT rowid FROM source_bodies WHERE digest=?",
                    (observation["sources"][0]["sha256"],)).fetchone()[0]
                # Simulate damaged storage without removing the immutability trigger.
                with db.blobopen("source_bodies", "body", rowid) as retained:
                    retained.write(b"!")
        result = runtime.invoke({"id": "damaged", "op": "definition.put", "args": {"body": body}})
        assert result["disposition"] == "rejected", result
        assert result["error"]["code"] == error, result
        assert saved(runtime, submit(runtime, node, "still-pinned"))["value"]["value"] == "range"


def core(runtime, sources, sink_path):
    text_state = {"schema": {"type": "object", "required": ["text"],
        "additionalProperties": False, "properties": {"text": {"type": "string"}}},
        "initial": {"text": ""}}
    text = definition(runtime, sources, '''
def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "text", "value": state["value"]["value"]["text"]},
                      "sources": state["sources"]}}
''', [port("value")], state=text_state)
    join = definition(runtime, sources, '''
def execute(context, inputs):
    parts = inputs["parts"]["value"]["value"]
    return {"value": {"kind": "text", "value": "".join(part["value"] for part in parts)}}
''', [port("parts", "in", many=True), port("value")])
    output = definition(runtime, sources, '''
from pathlib import Path
def execute(context, inputs):
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    with Path(settings["sink"]).open("a", encoding="utf-8") as stream:
        stream.write(inputs["input"]["value"]["value"] + "\\n")
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in"), port("value")],
        "explicit", ["local_commit"])
    root = page(runtime)
    refs = edit(runtime, root, [add("a", text, initial={"text": "alpha"}),
        add("b", text, initial={"text": "beta"}), add("join", join),
        add("output", output, {"sink": str(sink_path)}),
        binding(("a", "value"), ("join", "parts"), 0),
        binding(("b", "value"), ("join", "parts"), 1),
        binding(("join", "value"), ("output", "input"))])["refs"]
    return root, refs


def test_core_activation_reopen_dedupe_and_independent_store(tmp_path):
    sources = MemorySources()
    sink = tmp_path / "sink.txt"
    with open_workspace(tmp_path / "workspace", sources=sources) as runtime:
        root, refs = core(runtime, sources, sink)
        assert not sink.exists()
        value = runtime.evaluate({"node": refs["join"], "port": "value"})
        assert value["value"] == {"kind": "text", "value": "alphabeta"}
        assert not sink.exists()
        receipt = submit(runtime, refs["output"], "p1")
        assert saved(runtime, receipt)["value"]["value"] == "alphabeta"
        assert sink.read_text() == "alphabeta\n"
        before_reads = sources.reads
        request = {"id": "p1", "op": "execution.submit", "args": {
            "target": {"node": refs["output"], "port": "run"},
            "expected_definition": runtime.inspect(refs["output"])["body"]["definition"]["revision"],
            "inputs": {}, "parent": None}}
        assert runtime.invoke(request) == receipt
        assert sources.reads == before_reads
        state = runtime.read({"kind": "state_current", "instance": refs["a"]})
        command(runtime, "state.compare_set", {"instance": refs["a"],
            "expected_revision": state["sources"][0]["revision"], "value": {"text": "new draft"}})
        database = runtime.workspace.database
    script = '''
import json, sys
from plaina.runtime import open_workspace
request=json.loads(sys.argv[2])
with open_workspace(sys.argv[1]) as runtime:
    print(json.dumps(runtime.invoke(request)))
    result=runtime.read({"kind":"execution_output","execution":json.loads(sys.argv[3]),"port":"value"})
    print(json.dumps(result))
'''
    process = subprocess.run([sys.executable, "-c", script, str(tmp_path / "workspace"),
        json.dumps(request), json.dumps(receipt["refs"]["execution"])], capture_output=True, text=True, timeout=20)
    assert process.returncode == 0, process.stderr
    lines = process.stdout.splitlines()
    assert json.loads(lines[0]) == receipt
    assert json.loads(lines[1])["value"]["value"] == "alphabeta"
    assert sink.read_text() == "alphabeta\n"
    db = None
    try:
        with sqlite3.connect(database) as db:
            executions = [json.loads(row[0]) for row in db.execute("SELECT body FROM objects WHERE kind='execution'")]
            assert len(executions) == 1
            assert executions[0]["inputs"]["input"]["value"]["value"] == "alphabeta"
            state_sources = [s for s in executions[0]["inputs"]["input"]["sources"] if s["kind"] == "state"]
            assert {s["ref"]["object"] for s in state_sources} == {refs["a"]["object"], refs["b"]["object"]}
            assert {s["revision"] for s in state_sources} == {"s0"}
    finally:
        if db is not None:
            db.close()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        db.execute("SELECT 1")
    with open_workspace(tmp_path / "workspace") as runtime:
        receipt2 = submit(runtime, refs["output"], "p2")
        assert saved(runtime, receipt2)["value"]["value"] == "new draftbeta"
    assert sink.read_text() == "alphabeta\nnew draftbeta\n"


def repeat_graph(runtime, sources, sink, *, again=True, limits=None, pause=False):
    from plaina.runtime import __file__ as runtime_source
    source = '''
from pathlib import Path
def execute(context, inputs):
    settings=context.runtime.inspect(context.instance)["body"]["settings"]
    with Path(settings["sink"]).open("a") as stream: stream.write("body\\n")
'''
    if pause:
        source += '    from runtime_boundary import pause\n    pause()\n'
    step = '{"kind":"again", "carry":inputs["carry"]["value"]["value"]}' if again else '{"kind":"done", "value":{"kind":"text", "value":"finished"}}'
    source += '    return {"step":{"kind":"json", "value":' + step + '}}\n'
    body_ports = [port("run", "in", action=True), port("carry", "in", JSON),
                  port("index", "in", JSON), port("step", schema=JSON)]
    leaf = definition(runtime, sources, source, body_ports, "explicit", ["local_commit"])
    exposed = {key: [{"source": {"child": "leaf", "port": key},
                    "read": "result" if key == "step" else "current", "gate": None}]
               for key in ("carry", "index", "step")}
    body = put(runtime, {"ports": body_ports, "defaults": {},
        "state": EMPTY_STATE, "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "composition", "children": [
            {"key": "leaf", "definition": leaf, "settings": {"sink": str(sink)}}],
            "bindings": [], "actions": [{"edge": "step", "source": {"child": "$entry", "port": "run"},
                "target": {"child": "leaf", "port": "run"}, "gate": None}], "exposed": exposed}})
    data = Path(runtime_source).read_bytes()
    repeat = put(runtime, {"ports": [port("run", "in", action=True), port("seed", "in", JSON),
        port("result", schema={})], "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "repeat", "code": {"source": sources.retain(data),
            "sha256": hashlib.sha256(data).hexdigest(), "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64,
            "entrypoint": "repeat"}, "body": {"key": "body", "definition": body, "settings": {}},
            "limits": {"iterations": 2, "descendants": 8, "depth": 4,
                       "retained_bytes": 1048576, "deadline_ms": 30000, **(limits or {})}}})
    root = page(runtime)
    node = edit(runtime, root, [add("repeat", repeat)])["refs"]["repeat"]
    return node


@pytest.mark.parametrize("changed", [False, True])
def test_selected_native_repeat_requires_exact_host_source(tmp_path, changed):
    from plaina.runtime import __file__ as runtime_source

    sink = tmp_path / "body.txt"
    with open_workspace(tmp_path / "w") as runtime:
        node = repeat_graph(runtime, runtime.sources, sink, again=False)
        ref = runtime.inspect(node)["body"]["definition"]["ref"]
        body = runtime.inspect(ref)["body"]
        text = Path(runtime_source).read_bytes().decode("utf-8")
        if changed:
            text += "\n# different native source\n"
        prefix = "# retained 🧭\n"
        code = body["implementation"]["code"]
        code["source"] = runtime.sources.retain((prefix + text + "# suffix\n").encode("utf-8"),
            selection={"start": len(prefix), "end": len(prefix + text)})
        code["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        result = runtime.invoke({"id": "selected-native", "op": "definition.put", "args": {"body": body}})
        assert not sink.exists()
        if changed:
            assert result["disposition"] == "rejected", result
            assert result["error"]["code"] == "invalid_declaration", result
        else:
            assert result["disposition"] == "accepted", result
            ref = result["refs"]["definition"]
            leaf = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
            edit(runtime, runtime.inspect(node)["body"]["owner"], [
                {"kind": "adopt", "child": "repeat", "definition": leaf}])
            receipt = submit(runtime, node, "native-run", {"seed": {"kind": "json", "value": {}}})
            assert saved(runtime, receipt, "result")["value"] == {"kind": "text", "value": "finished"}
            assert sink.read_text() == "body\n"


@pytest.mark.parametrize(("limits", "code", "count"), [
    ({}, "iteration_limit", 2), ({"descendants": 3}, "execution_limit", 1),
    ({"depth": 1}, "depth_limit", 0)])
def test_repeat_bounds_stop_before_excess_leaf_work(tmp_path, limits, code, count):
    sources = MemorySources()
    sink = tmp_path / "body.txt"
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        node = repeat_graph(runtime, sources, sink, limits=limits)
        receipt = submit(runtime, node, "bounded", {"seed": {"kind": "json", "value": {}}})
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "failed", execution
        assert execution["error"]["code"] == code
        assert (sink.read_text().count("body\n") if sink.exists() else 0) == count
        db = None
        try:
            with sqlite3.connect(runtime.workspace.database) as db:
                assert db.execute("SELECT count(*) FROM slots WHERE parent=?", (receipt["refs"]["execution"]["object"],)).fetchone()[0] <= 2
        finally:
            if db is not None:
                db.close()


def test_repeat_direct_done_uses_one_body_and_persists_result(tmp_path):
    sources = MemorySources()
    sink = tmp_path / "body.txt"
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        node = repeat_graph(runtime, sources, sink, again=False)
        receipt = submit(runtime, node, "direct", {"seed": {"kind": "json", "value": {}}})
        assert saved(runtime, receipt, "result")["value"] == {"kind": "text", "value": "finished"}
        assert sink.read_text() == "body\n"
        db = None
        try:
            with sqlite3.connect(runtime.workspace.database) as db:
                assert db.execute("SELECT count(*) FROM slots").fetchone()[0] == 2
        finally:
            if db is not None:
                db.close()


def test_child_slot_dedupe_conflict_frame_and_deadline(tmp_path, monkeypatch):
    import threading
    import types
    sources = MemorySources()
    entered, release = threading.Event(), threading.Event()
    boundary = types.ModuleType("runtime_boundary")
    def pause():
        entered.set()
        assert release.wait(10)
    boundary.pause = pause
    monkeypatch.setitem(sys.modules, "runtime_boundary", boundary)
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        now = [0.0]
        runtime._clock = lambda: now[0]
        node = repeat_graph(runtime, sources, tmp_path / "body.txt", pause=True)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(submit, runtime, node, "parent", {"seed": {"kind": "json", "value": {}}})
            try:
                assert entered.wait(10)
                with sqlite_transaction(runtime.workspace.database) as db:
                    executions = [json.loads(row[0]) for row in db.execute("SELECT body FROM objects WHERE kind='execution'")]
                    leaf_id, leaf = next((row[0], json.loads(row[1])) for row in db.execute("SELECT id,body FROM objects WHERE kind='execution'") if json.loads(row[1])["target"]["node"] != node and json.loads(row[1])["dispatch"] == "unknown")
                request = {"id": leaf["command_id"], "op": "execution.submit", "args": {
                    "target": leaf["target"], "expected_definition": leaf["definition"]["revision"],
                    "inputs": {}, "parent": leaf["parent"]}}
                assert runtime.invoke(request)["refs"]["execution"]["object"] == leaf_id
                assert runtime.read({"kind": "execution_output", "execution": runtime.workspace.ref(leaf_id), "port": "step"})["error"]["code"] == "not_terminal"
                request["id"] = "fresh-slot"
                assert runtime.invoke(request)["error"]["code"] == "child_conflict"
                request["id"] = "forged-edge"
                request["args"]["parent"]["edge"] = "undeclared"
                assert runtime.invoke(request)["error"]["code"] == "invalid_child"
                now[0] = 31
            finally:
                release.set()
            receipt = future.result(timeout=10)
        result = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert result["error"]["code"] == "deadline"
        assert (tmp_path / "body.txt").read_text() == "body\n"



def test_explicit_producer_is_never_evaluated_or_selected_as_last_result(tmp_path):
    sources = MemorySources()
    counter = tmp_path / "requests.txt"
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        model = definition(runtime, sources, '''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["counter"]
    with Path(path).open("a") as stream: stream.write("request\\n")
    return {"reply": {"kind":"text", "value":"saved reply"}}
''', [port("run", "in", action=True), port("reply")], "explicit", ["inference"])
        projection = definition(runtime, sources, '''
def execute(context, inputs): return {"value": inputs["input"]}
''', [port("input", "in"), port("value")])
        root = page(runtime)
        refs = edit(runtime, root, [add("model", model, {"counter": str(counter)}),
            add("projection", projection), binding(("model", "reply"), ("projection", "input"))])["refs"]
        assert runtime.evaluate({"node": refs["projection"], "port": "value"})["error"]["code"] == "activation_required"
        assert not counter.exists()
        receipt = submit(runtime, refs["model"], "m1")
        assert saved(runtime, receipt, "reply")["value"]["value"] == "saved reply"
        assert runtime.evaluate({"node": refs["model"], "port": "reply"})["error"]["code"] == "activation_required"
        assert counter.read_text() == "request\n"


def test_pure_nested_composition_distributes_ordered_exposed_inputs(tmp_path):
    sources = MemorySources()
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        root, refs = core(runtime, sources, tmp_path / "sink.txt")
        join = runtime.inspect(refs["join"])["body"]["definition"]
        body = {"ports": [port("parts", "in", many=True), port("value")], "defaults": {},
            "state": EMPTY_STATE, "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "composition", "children": [{"key": "join", "definition": join, "settings": {}}],
                "bindings": [], "actions": [], "exposed": {
                    key: [{"source": {"child": "join", "port": key}, "read": "current", "gate": None}]
                    for key in ("parts", "value")}}}
        wrapper = put(runtime, body)
        wrapped = edit(runtime, root, [add("wrapped", wrapper),
            binding(("b", "value"), ("wrapped", "parts"), 0),
            binding(("a", "value"), ("wrapped", "parts"), 1)])["refs"]["wrapped"]
        observation = runtime.evaluate({"node": wrapped, "port": "value"})
        assert observation["value"] == {"kind": "text", "value": "betaalpha"}
        assert {source["ref"]["object"] for source in observation["sources"] if source["kind"] == "state"} == {
            refs["a"]["object"], refs["b"]["object"]}
        assert not (tmp_path / "sink.txt").exists()


def test_unknown_dispatch_is_retained_without_replay(tmp_path):
    sources = MemorySources()
    sink = tmp_path / "attempts.txt"
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        leaf = definition(runtime, sources, '''
from pathlib import Path
def execute(context, inputs):
    path=context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("a") as stream: stream.write("attempt\\n")
    raise TimeoutError("untrusted exception payload")
''', [port("run", "in", action=True), port("value")], "explicit", ["inference"])
        root = page(runtime)
        node = edit(runtime, root, [add("model", leaf, {"sink": str(sink)})])["refs"]["model"]
        receipt = submit(runtime, node, "ambiguous")
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "interrupted"
        assert execution["dispatch"] == "unknown"
        assert execution["error"]["code"] == "dispatch_unknown"
        assert execution["outputs"] is None
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert "untrusted" not in json.dumps(execution)
    with open_workspace(tmp_path / "w") as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
    assert sink.read_text() == "attempt\n"


def test_concurrent_submit_accepts_one_occurrence(tmp_path):
    sources = MemorySources()
    sink = tmp_path / "sink.txt"
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        _, refs = core(runtime, sources, sink)
        snapshot = runtime.inspect(refs["output"])
        request = {"id": "same", "op": "execution.submit", "args": {
            "target": {"node": refs["output"], "port": "run"},
            "expected_definition": snapshot["body"]["definition"]["revision"], "inputs": {}, "parent": None}}
        with ThreadPoolExecutor(max_workers=2) as executor:
            receipts = list(executor.map(runtime.invoke, [request, request]))
        assert receipts[0] == receipts[1]
        assert sink.read_text() == "alphabeta\n"


def test_active_nested_code_stays_pinned_and_next_root_adopts_edit(tmp_path, monkeypatch):
    import threading
    import types
    sources = MemorySources()
    sink = tmp_path / "body.txt"
    entered, release = threading.Event(), threading.Event()
    boundary = types.ModuleType("runtime_boundary")
    def pause():
        entered.set()
        assert release.wait(10)
    boundary.pause = pause
    monkeypatch.setitem(sys.modules, "runtime_boundary", boundary)
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        node = repeat_graph(runtime, sources, sink, pause=True)
        body = runtime.inspect(node)["body"]["children"]["body"]
        leaf = runtime.inspect(body)["body"]["children"]["leaf"]
        old_definition = runtime.inspect(leaf)["body"]["definition"]
        declared_ports = runtime.inspect(old_definition["ref"])["body"]["ports"]
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(submit, runtime, node, "old-root", {"seed": {"kind": "json", "value": {}}})
            try:
                assert entered.wait(10)
                replacement = definition(runtime, sources, '''
from pathlib import Path
def execute(context, inputs):
    path=context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("a") as stream: stream.write("new\\n")
    return {"step":{"kind":"json","value":{"kind":"done","value":{"kind":"text","value":"new finished"}}}}
''', declared_ports, "explicit", ["local_commit"])
                edit(runtime, body, [{"kind": "adopt", "child": "leaf", "definition": replacement}])
                assert runtime.inspect(leaf)["body"]["definition"] == replacement
            finally:
                release.set()
            old_receipt = future.result(timeout=10)
        assert runtime.inspect(old_receipt["refs"]["execution"])["body"]["error"]["code"] == "iteration_limit"
        assert sink.read_text() == "body\nbody\n"
        next_receipt = submit(runtime, node, "new-root", {"seed": {"kind": "json", "value": {}}})
        assert saved(runtime, next_receipt, "result")["value"]["value"] == "new finished"
        assert sink.read_text() == "body\nbody\nnew\n"
        old_execution = runtime.inspect(old_receipt["refs"]["execution"])["body"]
        closure = runtime.inspect(old_execution["closure"])["body"]
        assert closure["nodes"][leaf["object"]]["instance"]["definition"] == old_definition


@pytest.mark.parametrize("change", ["target_definition", "upstream_definition", "state"])
def test_root_rechecks_resolution_before_acceptance(tmp_path, monkeypatch, change):
    import threading
    import types

    sources = MemorySources()
    entered, release = threading.Event(), threading.Event()
    boundary = types.ModuleType("submission_boundary")

    def pause():
        entered.set()
        assert release.wait(10)

    boundary.pause = pause
    monkeypatch.setitem(sys.modules, boundary.__name__, boundary)
    sink = tmp_path / "effects.txt"
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        upstream_source = '''
from submission_boundary import pause
def execute(context, inputs):
    observed = context.runtime.read({"kind":"state_current", "instance":context.instance})
    pause()
    return {"value":{"value":{"kind":"text", "value":observed["value"]["value"]["text"]},
                     "sources":observed["sources"]}}
'''
        state = {"schema": {"type": "object", "properties": {"text": {"type": "string"}},
                            "required": ["text"], "additionalProperties": False},
                 "initial": {"text": "before"}}
        # Each parameter owns a distinct module; loaded globals intentionally live
        # for the host process and must not retain an earlier fixture's barrier.
        upstream_source += "\n# boundary case: " + change + "\n"
        upstream = definition(runtime, sources, upstream_source, [port("value")], state=state)
        output_source = '''
from pathlib import Path
def execute(context, inputs):
    sink = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(sink).open("a") as stream: stream.write("old-code\\n")
    return {"value":inputs["input"]}
'''
        declared = [port("run", "in", action=True), port("input", "in"), port("value")]
        output = definition(runtime, sources, output_source, declared, "explicit", ["local_commit"])
        replacement = definition(runtime, sources, output_source.replace("old-code", "new-code"),
                                 declared, "explicit", ["local_commit"])
        new_upstream = definition(runtime, sources, upstream_source + "\n# new revision\n",
                                  [port("value")], state=state)
        root = page(runtime)
        refs = edit(runtime, root, [add("upstream", upstream), add("output", output, {"sink": str(sink)}),
            binding(("upstream", "value"), ("output", "input"))])["refs"]
        request = {"id": "pending", "op": "execution.submit", "args": {
            "target": {"node": refs["output"], "port": "run"},
            "expected_definition": output["revision"], "inputs": {}, "parent": None}}
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(runtime.invoke, request)
            try:
                assert entered.wait(10)
                with closing(sqlite3.connect(runtime.workspace.database)) as db:
                    assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == 0
                if change == "state":
                    command(runtime, "state.compare_set", {"instance": refs["upstream"],
                        "expected_revision": "s0", "value": {"text": "after"}})
                else:
                    key, new = ("output", replacement) if change == "target_definition" else ("upstream", new_upstream)
                    edit(runtime, root, [{"kind": "adopt", "child": key, "definition": new}])
            finally:
                release.set()
            receipt = future.result(timeout=10)
        assert receipt["disposition"] == "rejected"
        assert receipt["error"]["code"] == "conflict"
        assert not sink.exists()
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == 0
        assert runtime.invoke(request) == receipt


@pytest.mark.parametrize("choice, expected", [("left", "chosen"), ("right", "other"),
                                             ("none", None), ("both", None)])
def test_current_conditional_outputs_resolve_in_owning_composition(tmp_path, choice, expected):
    sources = MemorySources()
    with open_workspace(tmp_path, sources=sources) as runtime:
        leaves = {key: definition(runtime, sources,
            'def execute(context, inputs): return {"value":{"kind":"text","value":' + repr(value) + '}}',
            [port("value")]) for key, value in (("choice", choice), ("left", "chosen"), ("right", "other"))}
        body = {"ports": [port("value")], "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "pure", "effects": []}, "implementation": {
                "kind": "composition", "children": [add(key, leaf)["child"] for key, leaf in leaves.items()],
                "bindings": [], "actions": [], "exposed": {"value": [
                    {"source": {"child": key, "port": "value"}, "read": "current", "gate": {
                        "source": {"child": "choice", "port": "value"},
                        "equals": "both" if choice == "both" else key}} for key in ("left", "right")]}}}
        inner = put(runtime, body)
        # A nested preview must use the inner gate's owner, not a running frame or outer graph.
        outer = put(runtime, {**body, "implementation": {"kind": "composition",
            "children": [add("inner", inner)["child"]], "bindings": [], "actions": [],
            "exposed": {"value": [{"source": {"child": "inner", "port": "value"},
                                    "read": "current", "gate": None}]}}})
        node = edit(runtime, page(runtime), [add("conditional", outer)])["refs"]["conditional"]
        observed = runtime.evaluate({"node": node, "port": "value"})
        if expected is None:
            assert observed["error"]["code"] == "invalid_result"
        else:
            assert observed["value"] == {"kind": "text", "value": expected}
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == 0


def conditional_sink(runtime, sink, *, choice="left", separate_selector=False, left_source=None):
    sources = runtime.sources
    selector = definition(runtime, sources, '''
def execute(context, inputs):
    observed = context.runtime.read({"kind":"state_current", "instance":context.instance})
    return {"value":{"value":{"kind":"text", "value":observed["value"]["value"]["choice"]},
                     "sources":observed["sources"]}}
''', [port("value")], state={"schema": {"type": "object", "required": ["choice"],
        "properties": {"choice": {"type": "string"}}, "additionalProperties": False},
        "initial": {"choice": choice}})
    leaves = {"choice": selector}
    if separate_selector:
        leaves["excluded_choice"] = selector
    for key, value in (("left", "ALLOW"), ("right", "DENY")):
        source = left_source if key == "left" else None
        source = source or ('def execute(context, inputs): return {"value":{"kind":"text","value":' + repr(value) + '}}')
        leaves[key] = definition(runtime, sources, source, [port("value")], "read", ["local_read"])
    selection = put(runtime, {"ports": [port("value")], "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "read", "effects": ["local_read"]}, "implementation": {
            "kind": "composition", "children": [add(key, leaf)["child"] for key, leaf in leaves.items()],
            "actions": [], "bindings": [], "exposed": {"value": [
                {"source": {"child": key, "port": "value"}, "read": "current", "gate": {
                    "source": {"child": "excluded_choice" if separate_selector and key == "right" else "choice",
                               "port": "value"}, "equals": key}} for key in ("left", "right")]}}})
    output = definition(runtime, sources, '''
from pathlib import Path
def execute(context, inputs):
    sink = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(sink).open("a", encoding="utf-8") as stream:
        stream.write(inputs["input"]["value"]["value"] + "\\n")
    return {"value":inputs["input"]}
''', [port("run", "in", action=True), port("input", "in"), port("value")], "explicit", ["local_commit"])
    refs = edit(runtime, page(runtime), [add("selection", selection), add("sink", output, {"sink": str(sink)}),
        binding(("selection", "value"), ("sink", "input"))])["refs"]
    children = runtime.inspect(refs["selection"])["body"]["children"]
    selectors = [children[key] for key in ("choice", "excluded_choice") if key in children]
    return refs, selectors


@pytest.mark.parametrize("separate_selector, choice, expected", [
    (False, "left", "ALLOW"), (False, "right", "DENY"), (True, "left", "ALLOW")])
def test_conditional_preview_and_saved_input_retain_gate_sources(tmp_path, separate_selector, choice, expected):
    from plaina.sources import FileStore

    sink = tmp_path / "effects.txt"
    workspace = tmp_path / "w"
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        refs, selectors = conditional_sink(runtime, sink, choice=choice, separate_selector=separate_selector)
        expected_sources = []
        for selector in selectors:
            captured = runtime.inspect(selector)["body"]
            assert captured["state_revision"] == "s0"
            expected_sources.extend([
                {"kind": "state", "ref": selector, "revision": "s0"},
                {"kind": "definition", **captured["definition"]}])
        preview = runtime.evaluate({"node": refs["selection"], "port": "value"})
        assert preview["value"] == {"kind": "text", "value": expected}
        assert not sink.exists()
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == 0
        receipt = submit(runtime, refs["sink"], "selected-state")
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        consumed = execution["inputs"]["input"]
        assert consumed["value"] == preview["value"]
        for observation in (preview, consumed, saved(runtime, receipt)):
            for source in expected_sources:
                assert observation["sources"].count(source) == 1
        assert sink.read_text() == expected + "\n"
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"]["input"] == consumed
        assert submit(runtime, refs["sink"], "selected-state") == receipt
        assert sink.read_text() == expected + "\n"


@pytest.mark.parametrize("changed_selector", ["choice", "excluded_choice"])
def test_conditional_gate_state_change_rejects_before_root_acceptance(tmp_path, monkeypatch, changed_selector):
    import threading
    import types
    from plaina.sources import FileStore

    entered, release = threading.Event(), threading.Event()
    boundary = types.ModuleType("conditional_boundary")

    def pause():
        entered.set()
        assert release.wait(10)

    boundary.pause = pause
    monkeypatch.setitem(sys.modules, boundary.__name__, boundary)
    sink = tmp_path / "forbidden.txt"
    with open_workspace(tmp_path / "w") as runtime:
        assert isinstance(runtime.sources, FileStore)
        refs, selectors = conditional_sink(runtime, sink, separate_selector=changed_selector == "excluded_choice",
            # Loaded modules share globals by digest; give each barrier its own source.
            left_source='from conditional_boundary import pause\ndef execute(context, inputs):\n    pause()\n    return {"value":{"kind":"text","value":"ALLOW"}}\n# ' + changed_selector)
        selector = selectors[-1]
        request = {"id": "pending-selection", "op": "execution.submit", "args": {
            "target": {"node": refs["sink"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": runtime.inspect(refs["sink"])["body"]["definition"]["revision"]}}
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(runtime.invoke, request)
            try:
                assert entered.wait(10)
                with closing(sqlite3.connect(runtime.workspace.database)) as db:
                    assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == 0
                command(runtime, "state.compare_set", {"instance": selector,
                    "expected_revision": "s0", "value": {"choice": "right"}})
                current = runtime.read({"kind": "state_current", "instance": selector})
                assert current["value"]["value"] == {"choice": "right"}
                assert current["sources"][0]["revision"] != "s0"
            finally:
                release.set()
            receipt = future.result(timeout=10)
        assert receipt["disposition"] == "rejected"
        assert receipt["error"]["code"] == "conflict"
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == 0
        assert not sink.exists()
        assert runtime.invoke(request) == receipt


@pytest.mark.parametrize("mode", ["binding", "route", "route_no_inputs"])
@pytest.mark.parametrize("changed", ["selected", "excluded", "unrelated", "none"])
def test_child_admission_rechecks_selectors_and_retains_route_sources(tmp_path, monkeypatch, mode, changed):
    import threading
    import types
    import uuid

    entered, release = threading.Event(), threading.Event()
    boundary = types.ModuleType("child_admission_boundary")

    def pause():
        entered.set()
        assert release.wait(10)

    boundary.pause = pause
    monkeypatch.setitem(sys.modules, boundary.__name__, boundary)
    # The no-input case pauses in admission's gate read, after route discovery.
    pause_code = ('    global calls\n    calls += 1\n    if calls == 2:\n        pause()\n'
                  if mode == "route_no_inputs" else '    pause()\n')
    payload_source = ('from child_admission_boundary import pause\ncalls = 0\n'
        'def execute(context, inputs):\n' + pause_code +
        '    return {"value":{"kind":"text","value":"ALLOW"}}\n# ' + uuid.uuid4().hex)
    sink = tmp_path / "effects.txt"
    workspace = tmp_path / "w"
    with open_workspace(workspace) as runtime:
        fixture, _ = conditional_sink(runtime, sink, separate_selector=True,
            left_source=payload_source if mode != "route" else None)
        selection = runtime.inspect(fixture["selection"])["body"]["definition"]
        output = runtime.inspect(fixture["sink"])["body"]["definition"]
        selector_ref = runtime.inspect(fixture["selection"])["body"]["children"]["choice"]
        selector = runtime.inspect(selector_ref)["body"]["definition"]
        declared_children = [add("selection", selection)["child"],
            add("sink", output, {"sink": str(sink)})["child"], add("unrelated", selector)["child"]]
        bindings = [binding(("selection", "value"), ("sink", "input"))["binding"]]
        if mode == "route":
            payload = definition(runtime, runtime.sources, payload_source, [port("value")], "read", ["local_read"])
            declared_children.append(add("payload", payload)["child"])
            bindings = [binding(("payload", "value"), ("sink", "input"))["binding"]]
        elif mode == "route_no_inputs":
            output = definition(runtime, runtime.sources, '''
from pathlib import Path
def execute(context, inputs):
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    with Path(settings["sink"]).open("a", encoding="utf-8") as stream:
        stream.write("ALLOW\\n")
    return {"value":{"kind":"text","value":"ALLOW"}}
''', [port("run", "in", action=True), port("value")], "explicit", ["local_commit"])
            declared_children[1] = add("sink", output, {"sink": str(sink)})["child"]
            bindings = []
        composition = put(runtime, {"ports": [port("run", "in", action=True), port("value")],
            "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "explicit", "effects": ["local_read", "local_commit"]},
            "implementation": {"kind": "composition", "children": declared_children, "bindings": bindings,
                "actions": [{"edge": "write", "source": {"child": "$entry", "port": "run"},
                    "target": {"child": "sink", "port": "run"}, "gate": None if mode == "binding" else {
                        "source": {"child": "selection", "port": "value"}, "equals": "ALLOW"}}],
                "exposed": {"value": [{"source": {"child": "sink", "port": "value"},
                    "read": "result", "gate": None}]}}})
        node = edit(runtime, page(runtime), [add("guarded", composition)])["refs"]["guarded"]
        children = runtime.inspect(node)["body"]["children"]
        selectors = runtime.inspect(children["selection"])["body"]["children"]
        governing = [selectors["choice"], selectors["excluded_choice"]]
        expected_sources = [{"kind": "state", "ref": ref, "revision": "s0"} for ref in governing]
        expected_sources += [{"kind": "definition", **runtime.inspect(ref)["body"]["definition"]}
                             for ref in [children["selection"], *governing]]
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(submit, runtime, node, "guarded-play")
            try:
                assert entered.wait(10)
                with closing(sqlite3.connect(runtime.workspace.database)) as db:
                    assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == 1
                    assert db.execute("SELECT count(*) FROM slots").fetchone()[0] == 0
                assert not sink.exists()
                if changed != "none":
                    target = {"selected": governing[0], "excluded": governing[1],
                              "unrelated": children["unrelated"]}[changed]
                    command(runtime, "state.compare_set", {"instance": target,
                        "expected_revision": "s0", "value": {"choice": "right"}})
                    assert runtime.read({"kind": "state_current", "instance": target})["sources"][0]["revision"] != "s0"
            finally:
                release.set()
            receipt = future.result(timeout=10)
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        refused = changed in ("selected", "excluded")
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == (1 if refused else 2)
            slots = db.execute("SELECT child FROM slots").fetchall()
        if refused:
            assert slots == []
            assert execution["status"] == "failed" and execution["error"]["code"] == "conflict"
            assert not sink.exists()
        else:
            assert execution["status"] == "succeeded"
            assert sink.read_bytes() == b"ALLOW" + os.linesep.encode("ascii")
            child = runtime.inspect(runtime.workspace.ref(slots[0][0]))["body"]
            observations = [saved(runtime, receipt), child["outputs"]["value"]]
            if mode != "route_no_inputs":
                observations.append(child["inputs"]["input"])
            else:
                assert child["inputs"] == {}
            for observation in observations:
                for source in expected_sources:
                    assert observation["sources"].count(source) == 1
        assert submit(runtime, node, "guarded-play") == receipt
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert submit(runtime, node, "guarded-play") == receipt
        assert sink.exists() == (not refused)
        if not refused:
            assert sink.read_bytes() == b"ALLOW" + os.linesep.encode("ascii")


def test_retained_input_admission_stops_before_leaf(tmp_path):
    sources = MemorySources()
    sink = tmp_path / "body.txt"
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        node = repeat_graph(runtime, sources, sink, limits={"retained_bytes": 256})
        result = runtime.invoke({"id": "too-large", "op": "execution.submit", "args": {
            "target": {"node": node, "port": "run"},
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": {"seed": {"kind": "json", "value": "x" * 512}}, "parent": None}})
        assert result["error"]["code"] == "size_limit"
        assert not sink.exists()
        db = None
        try:
            with sqlite3.connect(runtime.workspace.database) as db:
                assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == 0
        finally:
            if db is not None:
                db.close()


def test_generic_gated_read_body_uses_current_state_and_retained_results(tmp_path, monkeypatch):
    """Simulated inference with real FileStore; no live-provider conformance claim."""
    import types
    from plaina.runtime import __file__ as runtime_source
    source = '''
import json
def current(context, inputs):
    owner=inputs["carry"]["value"]["value"]["owner"]
    frame=context.runtime.inspect(context.execution)["body"]
    root=context.runtime.inspect(frame["parent"]["execution"])["body"]
    assert root["command_id"] == inputs["carry"]["value"]["value"]["run"]
    return {"basis":context.runtime.read({"kind":"state_current","instance":owner})}
def assemble(context, inputs):
    return {"request":{"kind":"text","value":json.dumps(inputs["basis"]["value"]["value"],sort_keys=True)}}
def model(context, inputs):
    from branch_boundary import provider
    reply=provider(inputs["request"]["value"]["value"].encode("utf-8"))
    return {"reply":{"kind":"json","value":reply},"execution":{"kind":"ref","value":context.execution}}
def route(context, inputs):
    return {"choice":{"kind":"text","value":inputs["reply"]["value"]["value"]["kind"]}}
def read_tool(context, inputs):
    file=context.runtime.inspect(context.instance)["body"]["settings"]["file"]
    capture=context.runtime.read({"kind":"file_current","file":file})["value"]["value"]
    observation=context.runtime.read({"kind":"capture","capture":capture})
    result={"request_execution":inputs["request_execution"]["value"]["value"],
            "tool_execution":context.execution,"capture":capture,"text":observation["value"]["value"],"call_id":"call-1"}
    return {"result":{"value":{"kind":"json","value":result},"sources":observation["sources"]}}
def record_pair(context, inputs):
    from branch_boundary import recorded
    result=inputs["result"]["value"]["value"]
    assert inputs["reply"]["value"]["value"]["call_id"] == result["call_id"]
    carry=inputs["carry"]["value"]["value"]
    state=context.runtime.read({"kind":"state_current","instance":carry["owner"]})
    value=state["value"]["value"]
    value["observed"]=result["text"]
    receipt=context.runtime.invoke({"id":context.execution["object"]+":state","op":"state.compare_set","args":{
        "instance":carry["owner"],"expected_revision":state["sources"][0]["revision"],"value":value}})
    assert receipt["error"] is None
    recorded(result)
    return {"step":{"kind":"json","value":{"kind":"again","carry":carry}}}
def record_final(context, inputs):
    return {"step":{"kind":"json","value":{"kind":"done","value":{"kind":"text","value":inputs["reply"]["value"]["value"]["text"]}}}}
'''
    reference_type = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
        "properties": {"kind": {"const": "ref"}, "value": {"type": "object"}}}
    external = tmp_path / "external.txt"
    external.write_bytes(b"alpha\n")
    requests, records, reads = [], [], []
    boundary = types.ModuleType("branch_boundary")
    monkeypatch.setitem(sys.modules, "branch_boundary", boundary)
    with open_workspace(tmp_path / "w") as runtime:
        root = page(runtime)
        owner_def = definition(runtime, runtime.sources, "def execute(context, inputs): return {}", [],
            state={"schema": {"type": "object", "required": ["governing", "observed"],
                "additionalProperties": False, "properties": {"governing": {"type": "string"}, "observed": {"type": "string"}}},
                "initial": {"governing": "G1", "observed": ""}})
        owner = edit(runtime, root, [add("owner", owner_def)])["refs"]["owner"]
        file = command(runtime, "file.reference", {"owner": root, "path": str(external)})["refs"]["file"]
        runtime.sources.checkpoint = lambda event: reads.append(event) if event == "source_opened" else None
        def provider(data):
            requests.append(data)
            with sqlite_transaction(runtime.workspace.database, timeout=0.1) as db:
                db.execute("BEGIN IMMEDIATE")
                db.rollback()
            if len(requests) == 1:
                command(runtime, "state.compare_set", {"instance": owner, "expected_revision": "s0",
                    "value": {"governing": "G2", "observed": ""}})
                return {"kind": "tool", "call_id": "call-1"}
            return {"kind": "final", "text": "alpha"}
        def recorded(result):
            records.append(result)
            external.write_bytes(b"beta\n")
        boundary.provider, boundary.recorded = provider, recorded
        run = port("run", "in", action=True)
        leaf_specs = {
            "current": ([port("carry", "in", JSON), port("basis", schema=JSON)], "read", ["local_read"]),
            "assemble": ([port("basis", "in", JSON), port("request")], "pure", []),
            "model": ([run, port("request", "in"), port("reply", schema=JSON), port("execution", schema=reference_type)], "explicit", ["inference"]),
            "route": ([port("reply", "in", JSON), port("choice")], "pure", []),
            "read_tool": ([run, port("request_execution", "in", reference_type), port("result", schema=JSON)], "read", ["local_read"]),
            "record_pair": ([run, port("carry", "in", JSON), port("reply", "in", JSON), port("result", "in", JSON), port("step", schema=JSON)], "explicit", ["local_commit"]),
            "record_final": ([run, port("reply", "in", JSON), port("step", schema=JSON)], "explicit", []),
        }
        leaf_refs = {key: definition(runtime, runtime.sources, source, declared, behavior, effects, entrypoint=key)
                     for key, (declared, behavior, effects) in leaf_specs.items()}
        bindings = [binding(a, b, read=read)["binding"] for a, b, read in (
            (("current", "basis"), ("assemble", "basis"), "current"),
            (("assemble", "request"), ("model", "request"), "current"),
            (("model", "reply"), ("route", "reply"), "result"),
            (("model", "execution"), ("read_tool", "request_execution"), "result"),
            (("model", "reply"), ("record_pair", "reply"), "result"),
            (("read_tool", "result"), ("record_pair", "result"), "result"),
            (("model", "reply"), ("record_final", "reply"), "result"))]
        def gate(choice):
            return {"source": {"child": "route", "port": "choice"}, "equals": choice}
        actions = [{"edge": key, "source": {"child": source_key, "port": "run" if source_key == "$entry" else "$succeeded"},
            "target": {"child": target, "port": "run"}, "gate": condition} for key, source_key, target, condition in (
            ("request", "$entry", "model", None), ("read", "model", "read_tool", gate("tool")),
            ("record", "read_tool", "record_pair", None), ("finish", "model", "record_final", gate("final")))]
        body = put(runtime, {"ports": [run, port("carry", "in", JSON), port("index", "in", JSON), port("step", schema=JSON)],
            "defaults": {}, "state": EMPTY_STATE, "execution": {"behavior": "explicit", "effects": ["local_read", "local_commit", "inference"]},
            "implementation": {"kind": "composition", "children": [{"key": key, "definition": ref,
                "settings": {"file": file} if key == "read_tool" else {}} for key, ref in leaf_refs.items()],
                "bindings": bindings, "actions": actions, "exposed": {
                    "carry": [{"source": {"child": key, "port": "carry"}, "read": "current", "gate": None} for key in ("current", "record_pair")],
                    "step": [{"source": {"child": key, "port": "step"}, "read": "result", "gate": gate(choice)}
                             for key, choice in (("record_pair", "tool"), ("record_final", "final"))]}}})
        data = Path(runtime_source).read_bytes()
        repeat = put(runtime, {"ports": [run, port("seed", "in", JSON), port("result", schema={})], "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "explicit", "effects": ["local_read", "local_commit", "inference"]},
            "implementation": {"kind": "repeat", "body": {"key": "body", "definition": body, "settings": {}},
                "code": {"source": runtime.sources.retain(data), "sha256": hashlib.sha256(data).hexdigest(),
                         "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "repeat"},
                "limits": {"iterations": 2, "descendants": 8, "depth": 4, "retained_bytes": 1048576, "deadline_ms": 30000}}})
        node = edit(runtime, root, [add("repeat", repeat)])["refs"]["repeat"]
        seed = {"seed": {"kind": "json", "value": {"owner": owner, "run": "read-turn"}}}
        receipt = submit(runtime, node, "read-turn", seed)
        assert saved(runtime, receipt, "result")["value"] == {"kind": "text", "value": "alpha"}
        assert [json.loads(data) for data in requests] == [
            {"governing": "G1", "observed": ""}, {"governing": "G2", "observed": "alpha\n"}]
        assert reads == ["source_opened"]
        assert len(records) == 1 and records[0]["text"] == "alpha\n"
        assert external.read_bytes() == b"beta\n"
        assert runtime.read({"kind": "capture", "capture": records[0]["capture"]})["value"]["value"] == "alpha\n"
        request_execution = runtime.inspect(records[0]["request_execution"])["body"]
        assert request_execution["inputs"]["request"]["value"]["value"].encode() == requests[0]
        tool_execution = runtime.inspect(records[0]["tool_execution"])["body"]
        assert tool_execution["inputs"]["request_execution"]["value"]["value"] == records[0]["request_execution"]
        db = None
        try:
            with sqlite3.connect(runtime.workspace.database) as db:
                assert db.execute("SELECT count(*) FROM slots").fetchone()[0] == 7
        finally:
            if db is not None:
                db.close()
        assert submit(runtime, node, "read-turn", seed) == receipt
        assert len(requests) == 2 and reads == ["source_opened"]
