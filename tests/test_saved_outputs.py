"""Chosen historical values through installed code, real FileStore and SQLite."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import json
import math
from pathlib import Path
import sqlite3
import sys
from threading import Event
from types import ModuleType, SimpleNamespace
import uuid

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.node_library as library
from plaina.runtime import open_workspace
import plaina.saved_outputs as saved
from plaina.sources import FileStore


TEXT = library.node_definition({}, "encode_text")["ports"][0]["type"]
JSON = library.node_definition({}, "encode_json")["ports"][0]["type"]
EMPTY = {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
OLD = "old\r\ncompass \U0001f9ed"
OLD_BYTES = b"old\r\ncompass \xf0\x9f\xa7\xad"


def value(kind, payload):
    return {"kind": kind, "value": payload}


def port(name, direction="out", schema=TEXT, *, action=False):
    return {"id": name, "direction": direction, "type": {"type": "null"} if action else schema,
            "cardinality": "one", "mode": "action" if action else "value"}


def rows(runtime):
    """Complete persisted column values, including source bodies and receipts."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {table: db.execute('SELECT * FROM "' + table + '" ORDER BY rowid').fetchall()
                for table in tables}


def retained(before, after, *, changed=()):
    # Explicit outer reader work adds rows, but cannot rewrite an older fact.
    for table, records in before.items():
        if table != "sqlite_sequence":
            assert all(record in after[table] for record in records
                       if not (table in ("objects", "cells") and record[0] in changed)), table


def files(runtime):
    directory = runtime.workspace.path / ".plaina" / "files"
    return {str(path.relative_to(directory)): path.read_bytes()
            for path in directory.rglob("*") if path.is_file()}


def occurrences(runtime):
    return len(rows(runtime)["executions"])


class WorkspaceGraph:
    def __init__(self, runtime):
        self.runtime = runtime
        assert isinstance(runtime.sources, FileStore)
        self.artifact = runtime.describe()["artifact_sha256"]
        assert self.artifact is not None, "Run against an isolated installed wheel"
        self.root = self.command("composition.create", {"name": "Saved values"})["refs"]["composition"]

    def command(self, op, args, identity=None):
        result = self.runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
        assert result["error"] is None, result
        return result

    def capture(self, data):
        ref = self.command("file.create", {"owner": self.root,
            "relative_path": uuid.uuid4().hex + ".py", "content": data.decode("utf-8"),
            "encoding": "utf-8", "immutable": True})["refs"]["file"]
        return self.command("source.capture", {"file": ref})["refs"]["capture"]

    def code(self, source):
        data = source if type(source) is bytes else Path(source.__file__).read_bytes()
        return {"source": self.capture(data), "sha256": hashlib.sha256(data).hexdigest(),
                "artifact_sha256": self.artifact, "entrypoint": "execute"}

    def put(self, body):
        ref = self.command("definition.put", {"body": body})["refs"]["definition"]
        return {"ref": ref, "revision": self.runtime.inspect(ref)["revision"]}

    def edit(self, edits):
        return self.command("graph.edit", {"composition": self.root,
            "expected_revision": self.runtime.inspect(self.root)["body"]["graph_revision"],
            "edits": edits})["refs"]

    def place(self, definition, *, settings=None, state=None, key=None):
        key = key or uuid.uuid4().hex
        child = {"key": key, "definition": definition, "settings": settings or {}}
        if state is not None:
            child["initial_state"] = state
        return self.edit([{"kind": "add", "child": child}])[key]

    def wire(self, source, target, target_port="request", source_port="value"):
        self.edit([{"kind": "connect", "binding": {
            "source": {"child": source, "port": source_port},
            "target": {"child": target, "port": target_port}, "order": 0, "read": "current"}}])

    def leaf(self, source, ports=None, *, behavior="explicit", effects=(), state=EMPTY):
        return self.put({"ports": ports or [port("run", "in", action=True), port("value")],
            "defaults": {}, "state": deepcopy(state),
            "execution": {"behavior": behavior, "effects": list(effects)},
            "implementation": {"kind": "python", "code": self.code(source)}})

    def reader(self, kind="text", *, key=None):
        return self.place(self.put(saved.saved_output_definition(self.code(saved), kind)), key=key)

    def request(self, node, identity=None, inputs=None, *, action="run"):
        return {"id": identity or uuid.uuid4().hex, "op": "execution.submit", "args": {
            "target": {"node": node, "port": action},
            "expected_definition": self.runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": inputs or {}, "parent": None}}

    def run(self, node, *, inputs=None, identity=None, action="run"):
        result = self.runtime.invoke(self.request(node, identity, inputs, action=action))
        assert result["error"] is None, result
        return result["refs"]["execution"]

    def state(self, node, payload):
        observation = self.runtime.read({"kind": "state_current", "instance": node})
        return self.command("state.compare_set", {"instance": node,
            "expected_revision": observation["sources"][0]["revision"], "value": payload})

    def selector(self, selection, *, key="selector"):
        definition = self.leaf(b'''def execute(context, inputs):
    return {"value": context.runtime.read({"kind": "state_current", "instance": context.instance})}
''', [port("value", schema=JSON)], behavior="read", effects=["local_read"],
            state={"schema": {"type": "object"}, "initial": {}})
        return self.place(definition, state=selection, key=key)


@pytest.fixture
def graph(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        yield WorkspaceGraph(runtime)


def selection(execution, port="value"):
    return {"execution": deepcopy(execution), "port": port}


def read(runtime, execution, port="value"):
    return runtime.read({"kind": "execution_output", **selection(execution, port)})


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def execution(runtime, ref):
    return runtime.inspect(ref)["body"]


def read_calls(monkeypatch, runtime):
    """Observe genuine delegation; never replace validation or persistence."""
    calls = []
    original = runtime.read

    def observed(request):
        calls.append(deepcopy(request))
        return original(request)

    monkeypatch.setattr(runtime, "read", observed)
    return calls


def test_installed_source_and_real_artifact_identity(graph):
    candidate = Path(__file__).resolve().parents[1] / "src" / "plaina" / "saved_outputs.py"
    installed = Path(saved.__file__).resolve()
    assert installed != candidate
    assert installed.read_bytes() == candidate.read_bytes()
    assert len(graph.artifact) == 64
    code = graph.code(saved)
    observation = graph.runtime.read({"kind": "capture", "capture": code["source"]})
    assert observation["value"]["value"].encode("utf-8") == installed.read_bytes()


@pytest.mark.parametrize("kind", ["text", "json", "ref", "capture"])
def test_declarations_are_detached_typed_and_inert(kind):
    code = {"source": {"workspace": "w", "object": "capture"},
            "sha256": "0" * 64, "entrypoint": "unused", "artifact_sha256": "1" * 64}
    original = deepcopy(code)
    body = saved.saved_output_definition(code, kind)
    assert code == original
    assert body["state"] == EMPTY and body["defaults"] == {}
    assert body["execution"] == {"behavior": "read", "effects": ["local_read"]}
    assert body["implementation"]["code"] == {**original, "entrypoint": "execute_" + kind}
    assert body["ports"][:2] == [port("request", "in", JSON), port("run", "in", action=True)]
    output = body["ports"][-1]
    assert output["id"] == "value" and output["type"]["properties"]["kind"] == {"const": kind}
    if kind in ("text", "json"):
        assert output["type"] == (TEXT if kind == "text" else JSON)
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert saved.saved_output_definition(code, kind)["ports"][0]["type"] == JSON
    assert code == original


@pytest.mark.parametrize("kind", ["latest", "Text", "", None, False, [], {}])
def test_unsupported_kind_fails_without_using_code(kind):
    with pytest.raises(ApiError) as caught:
        saved.saved_output_definition(None, kind)
    assert caught.value.error["code"] == "invalid_declaration"


def test_editable_text_history_composes_and_survives_adoption_reopen(graph, monkeypatch):
    g, r = graph, graph.runtime
    text_module = importlib.import_module("plaina.text")
    text_code = g.code(text_module)
    text_def = g.put(text_definition(text_code))
    producer = g.place(text_def, state={"text": OLD}, key="producer")
    first = g.run(producer)
    original = read(r, first)
    assert original["value"] == value("text", OLD)
    assert original["value"]["value"].encode("utf-8") == OLD_BYTES
    assert original["sources"] == [
        {"kind": "state", "ref": producer, "revision": "s0"}, {"kind": "definition", **text_def}]
    # Independently verify retained code capture bytes and digest, too.
    with closing(sqlite3.connect(r.workspace.database)) as db:
        source_bytes = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
            (text_code["sha256"], g.artifact)).fetchone()[0]
    assert source_bytes == Path(text_module.__file__).read_bytes()
    assert hashlib.sha256(source_bytes).hexdigest() == text_code["sha256"]
    g.state(producer, {"text": "new"})
    second = g.run(producer)
    assert preview(r, producer)["value"] == value("text", "new")
    assert read(r, second)["value"] == value("text", "new")
    old_rows = rows(r)
    selector = g.selector(selection(first))
    reader = g.reader(key="reader")
    join = g.place(g.put(text_definition(text_code, "join")), key="join")
    encoder = g.place(g.put(library.node_definition(g.code(library), "encode_text")), key="encoder")
    g.wire("selector", "reader")
    g.wire("reader", "join", "parts")
    g.wire("join", "encoder", "input")
    assert occurrences(r) == 2
    retained(old_rows, rows(r), changed=[g.root["object"]])
    preimage, source_files = rows(r), files(r)
    calls = read_calls(monkeypatch, r)
    for _ in range(3):
        observed = preview(r, reader)
        assert observed["value"] == value("text", OLD)
        assert all(source in observed["sources"] for source in original["sources"])
        assert preview(r, join)["value"] == value("text", OLD)
        assert preview(r, encoder)["value"] == value("json", list(OLD_BYTES))
    assert rows(r) == preimage and files(r) == source_files
    request = g.request(reader, "chosen-old")
    receipt = r.invoke(request)
    assert receipt["error"] is None
    chosen = receipt["refs"]["execution"]
    record = execution(r, chosen)
    assert record["status"] == "succeeded"
    assert record["inputs"]["request"]["value"] == value("json", selection(first))
    selector_source = {"kind": "state", "ref": selector, "revision": "s0"}
    assert selector_source in record["inputs"]["request"]["sources"]
    reader_definition = r.inspect(reader)["body"]["definition"]
    expected_sources = original["sources"] + record["inputs"]["request"]["sources"] + [
        {"kind": "definition", **reader_definition}]
    assert record["outputs"]["value"] == {"value": value("text", OLD), "sources": expected_sources}
    assert occurrences(r) == 3
    retained(preimage, rows(r))
    assert files(r) == source_files
    # Explicit downstream work must consume historical evidence even when the
    # original producer's current state has advanced beyond its saved revision.
    before_consumer = rows(r)
    encoded = g.run(encoder, identity="encode-chosen-old")
    encoded_record = execution(r, encoded)
    assert encoded_record["status"] == "succeeded"
    assert encoded_record["inputs"]["input"]["value"] == value("text", OLD)
    assert read(r, encoded)["value"] == value("json", list(OLD_BYTES))
    assert all(s in encoded_record["inputs"]["input"]["sources"] for s in expected_sources)
    capture_source, = [s for s in encoded_record["inputs"]["input"]["sources"] if s["kind"] == "capture"]
    with closing(sqlite3.connect(r.workspace.database)) as db:
        assert db.execute("SELECT body FROM source_bodies WHERE digest=?",
            (capture_source["sha256"],)).fetchone()[0] == OLD_BYTES
    assert capture_source["sha256"] == hashlib.sha256(OLD_BYTES).hexdigest()
    assert occurrences(r) == 4
    retained(before_consumer, rows(r))
    g.state(selector, selection(second))
    after_edit = rows(r)
    assert preview(r, reader)["value"] == value("text", "new")
    assert rows(r) == after_edit
    newer = g.run(reader)
    assert read(r, newer)["value"] == value("text", "new")
    assert read(r, chosen) == record["outputs"]["value"]
    assert execution(r, chosen) == record
    # Adopt code which refuses evaluation on the original producer placement.
    revised = g.leaf(b'def execute(context, inputs):\n    raise AssertionError("current producer evaluated")\n',
        behavior="read", effects=["local_read"], state={
            "schema": {"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}},
            "initial": {"text": ""}})
    g.edit([{"kind": "adopt", "child": "producer", "definition": revised}])
    assert preview(r, producer)["error"]["code"] == "invalid_result"
    preimage, source_files = rows(r), files(r)
    calls.clear()
    assert r.invoke(request) == receipt
    assert calls == []
    assert rows(r) == preimage
    conflicting = deepcopy(request)
    conflicting["args"]["inputs"] = {"request": value("json", selection(second))}
    assert r.invoke(conflicting)["error"]["code"] == "command_conflict"
    assert calls == []
    workspace = r.workspace.path
    r.close()
    with open_workspace(workspace) as reopened:
        assert rows(reopened) == preimage and files(reopened) == source_files
        assert read(reopened, first) == original
        assert read(reopened, chosen) == record["outputs"]["value"]
        assert execution(reopened, chosen) == record
        assert execution(reopened, encoded) == encoded_record
        assert read(reopened, encoded)["value"] == value("json", list(OLD_BYTES))
        reopened_calls = read_calls(monkeypatch, reopened)
        assert reopened.invoke(request) == receipt
        assert reopened_calls == []
        assert rows(reopened) == preimage


def test_real_effectful_producer_is_never_replayed_and_keeps_capture_sources(graph, tmp_path, monkeypatch):
    g, r = graph, graph.runtime
    effect = tmp_path / "effects.bin"
    text = g.place(g.put(text_definition(g.code(importlib.import_module("plaina.text")))),
        state={"text": OLD}, key="text")
    producer = g.place(g.leaf(b'''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["effect"]
    with Path(path).open("ab") as stream:
        stream.write(b"once\\n")
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in"), port("value")],
        effects=["local_commit"]), settings={"effect": str(effect)}, key="effect")
    g.wire("text", "effect", "input")
    assert not effect.exists() and occurrences(r) == 0
    first = g.run(producer)
    assert effect.read_bytes() == b"once\n" and occurrences(r) == 1
    original = read(r, first)
    capture_source, = [s for s in original["sources"] if s["kind"] == "capture"]
    assert {"kind": "state", "ref": text, "revision": "s0"} in original["sources"]
    with closing(sqlite3.connect(r.workspace.database)) as db:
        assert db.execute("SELECT body FROM source_bodies WHERE digest=?",
            (capture_source["sha256"],)).fetchone()[0] == OLD_BYTES
    assert capture_source["sha256"] == hashlib.sha256(OLD_BYTES).hexdigest()
    g.state(text, {"text": "new"})
    g.selector(selection(first))
    reader = g.reader(key="reader")
    g.wire("selector", "reader")
    encoder = g.place(g.put(library.node_definition(g.code(library), "encode_text")), key="encoder")
    g.wire("reader", "encoder", "input")
    before, source_files = rows(r), files(r)
    calls = read_calls(monkeypatch, r)
    for _ in range(3):
        observation = preview(r, reader)
        assert observation["value"] == value("text", OLD)
        assert all(s in observation["sources"] for s in original["sources"])
    assert len([c for c in calls if c["kind"] == "execution_output"]) == 3
    assert rows(r) == before and files(r) == source_files
    request = g.request(reader, "effect-reader")
    receipt = r.invoke(request)
    assert receipt["error"] is None
    captured = receipt["refs"]["execution"]
    result = execution(r, captured)
    assert result["status"] == "succeeded"
    assert result["outputs"]["value"]["value"] == value("text", OLD)
    assert all(s in result["outputs"]["value"]["sources"] for s in original["sources"])
    retained(before, rows(r))
    assert occurrences(r) == 2 and effect.read_bytes() == b"once\n"
    assert files(r) == source_files
    calls.clear()
    after_capture = rows(r)
    assert r.invoke(request) == receipt and calls == []
    assert rows(r) == after_capture and effect.read_bytes() == b"once\n"
    encoded = g.run(encoder)
    encoded_record = execution(r, encoded)
    assert encoded_record["status"] == "succeeded"
    assert read(r, encoded)["value"] == value("json", list(OLD_BYTES))
    assert all(s in encoded_record["inputs"]["input"]["sources"] for s in original["sources"])
    assert all(s in read(r, encoded)["sources"] for s in original["sources"])
    assert len([c for c in calls if c["kind"] == "execution_output" and c["execution"] == first]) == 1
    assert occurrences(r) == 3 and effect.read_bytes() == b"once\n"
    retained(after_capture, rows(r))
    assert files(r) == source_files
    after_capture = rows(r)
    workspace = r.workspace.path
    r.close()
    with open_workspace(workspace) as reopened:
        assert read(reopened, first) == original
        assert read(reopened, captured) == result["outputs"]["value"]
        assert execution(reopened, encoded) == encoded_record
        assert reopened.invoke(request) == receipt
        assert rows(reopened) == after_capture
        assert effect.read_bytes() == b"once\n"


@pytest.mark.parametrize("changed", ["selector", "producer"])
@pytest.mark.parametrize("retain_selector_sources", [True, False])
def test_historical_input_admission_rechecks_only_fresh_state(
        graph, tmp_path, monkeypatch, changed, retain_selector_sources):
    g, r = graph, graph.runtime
    producer = g.place(g.put(text_definition(g.code(importlib.import_module("plaina.text")))),
        state={"text": OLD}, key="producer")
    first = g.run(producer)
    g.state(producer, {"text": "new"})
    entered, release = Event(), Event()
    boundary = ModuleType("saved_selection_boundary_" + uuid.uuid4().hex)

    def pause():
        entered.set()
        assert release.wait(10), "selector release timed out"

    boundary.pause = pause
    monkeypatch.setitem(sys.modules, boundary.__name__, boundary)
    selector_definition = g.leaf(('from ' + boundary.__name__ + ' import pause\n'
        'def execute(context, inputs):\n'
        '    observed = context.runtime.read({"kind":"state_current", "instance":context.instance})\n'
        '    pause()\n' +
        ('    return {"value": observed}\n' if retain_selector_sources else
         '    return {"value": observed["value"]}\n')).encode(),
        [port("value", schema=JSON)], behavior="read", effects=["local_read"],
        state={"schema": {"type": "object"}, "initial": {}})
    selector = g.place(selector_definition, state=selection(first), key="selector")
    g.reader(key="reader")
    effect = tmp_path / "consumer.bin"
    consumer = g.place(g.leaf(b'''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["effect"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8") + b"\\n")
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in"), port("value")],
        effects=["local_commit"]), settings={"effect": str(effect)}, key="consumer")
    g.wire("selector", "reader")
    g.wire("reader", "consumer", "input")
    request = g.request(consumer, "pending-consumption")
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(r.invoke, request)
        try:
            assert entered.wait(10), "selector did not reach boundary"
            assert occurrences(r) == 1 and not effect.exists()
            if changed == "selector":
                g.state(selector, selection(first, "missing"))
            else:
                g.state(producer, {"text": "newer"})
            before, source_files = rows(r), files(r)
        finally:
            release.set()
        receipt = future.result(timeout=10)
    retained(before, rows(r))
    if changed == "selector":
        assert receipt["error"]["code"] == "conflict" and receipt["refs"] == {}
        assert occurrences(r) == 1 and not effect.exists()
    else:
        assert receipt["error"] is None
        captured = execution(r, receipt["refs"]["execution"])
        assert captured["status"] == "succeeded"
        assert captured["inputs"]["input"]["value"] == value("text", OLD)
        assert {"kind": "state", "ref": producer, "revision": "s0"} in captured["inputs"]["input"]["sources"]
        assert effect.read_bytes() == OLD_BYTES + b"\n" and occurrences(r) == 2
    settled = rows(r)
    calls = read_calls(monkeypatch, r)
    assert r.invoke(request) == receipt and calls == [] and rows(r) == settled
    if changed == "selector":
        assert files(r) == source_files
        g.state(selector, selection(first))
        fresh = g.run(consumer)
        assert execution(r, fresh)["status"] == "succeeded"
        assert read(r, fresh)["value"] == value("text", OLD)
        assert occurrences(r) == 2 and effect.read_bytes() == OLD_BYTES + b"\n"


def test_saved_json_preserves_types_zero_signs_and_literal_paths(graph):
    g, r = graph, graph.runtime
    payload = {"__proto__": {"a/b.\U0001f9ed": [None, False, 0, 1.0, -0.0]}}
    source = ('def execute(context, inputs):\n    return {"value": ' + repr(value("json", payload)) + '}\n').encode()
    producer = g.place(g.leaf(source, [port("run", "in", action=True), port("value", schema=JSON)]))
    first = g.run(producer)
    reader = g.reader("json", key="reader")
    g.selector(selection(first))
    g.wire("selector", "reader")
    selector = g.place(g.put(library.node_definition(g.code(library), "select")),
        settings={"path": value("json", ["__proto__", "a/b.\U0001f9ed"])}, key="select")
    encoder = g.place(g.put(library.node_definition(g.code(library), "encode_json")), key="encode")
    g.wire("reader", "select", "input")
    g.wire("select", "encode", "input")
    before = rows(r)
    actual = preview(r, selector)["value"]["value"]
    assert [type(item) for item in actual] == [type(None), bool, int, float, float]
    assert actual[:3] == [None, False, 0] and actual[3] == 1.0
    assert math.copysign(1, actual[4]) == -1
    assert preview(r, encoder)["value"] == value("text", "[null,false,0,1.0,-0.0]")
    changed = preview(r, reader)
    changed["value"]["value"]["__proto__"]["a/b.\U0001f9ed"][0] = "mutated"
    assert preview(r, reader)["value"] == value("json", payload)
    assert rows(r) == before and occurrences(r) == 1
    reader_run = g.run(reader)
    assert read(r, reader_run)["value"] == value("json", payload)
    assert occurrences(r) == 2


@pytest.mark.parametrize("kind", ["ref", "capture"])
def test_saved_reference_returns_identity_without_dereferencing_target(graph, tmp_path, monkeypatch, kind):
    g, r = graph, graph.runtime
    path = tmp_path / "registered.txt"
    path.write_bytes(OLD_BYTES)
    file_ref = g.command("file.reference", {"owner": g.root, "path": str(path)})["refs"]["file"]
    target = file_ref if kind == "ref" else g.command("source.capture", {"file": file_ref})["refs"]["capture"]
    schema = saved.saved_output_definition({}, kind)["ports"][-1]["type"]
    source = ('def execute(context, inputs):\n    return {"value": ' + repr(value(kind, target)) + '}\n').encode()
    producer = g.place(g.leaf(source, [port("run", "in", action=True), port("value", schema=schema)]))
    first = g.run(producer)
    reader = g.reader(kind)
    path.unlink()
    calls = read_calls(monkeypatch, r)
    original_sources = r.sources.read
    source_calls = []

    def observed(request):
        source_calls.append(deepcopy(request))
        return original_sources(request)

    monkeypatch.setattr(r.sources, "read", observed)
    before = rows(r)
    result = g.run(reader, inputs={"request": value("json", selection(first))})
    assert execution(r, result)["outputs"]["value"]["value"] == value(kind, target)
    assert calls == [{"kind": "execution_output", **selection(first)}]
    assert source_calls == []
    retained(before, rows(r))
    assert occurrences(r) == 2


@pytest.mark.parametrize("name", ["run", "Run", " run.%_\u96ea\U0001f9ed "])
def test_saved_port_selection_is_literal(graph, name):
    g, r = graph, graph.runtime
    producer = g.place(g.leaf(('def execute(context, inputs):\n    return {' +
        repr(name) + ': {"kind": "text", "value": "chosen"}}\n').encode(),
        [port("save", "in", action=True), port(name)]))
    first = g.run(producer, action="save")
    reader = g.reader()
    good = g.run(reader, inputs={"request": value("json", selection(first, name))})
    assert read(r, good)["value"] == value("text", "chosen")
    for wrong in {name + ".*", name + " ", name.casefold(), name.strip()} - {name}:
        bad = g.run(reader, inputs={"request": value("json", selection(first, wrong))})
        assert execution(r, bad)["error"]["code"] == "missing_port"
        assert execution(r, bad)["outputs"] is None


@pytest.mark.parametrize("case,expected", [
    ("missing", "missing_reference"), ("foreign", "missing_reference"),
    ("wrong_ref", "missing_reference"), ("port", "missing_port"),
    ("kind", "invalid_result"), ("empty", "invalid_selection"),
    ("extra", "invalid_selection"), ("ref_extra", "invalid_selection"),
    ("no_port", "invalid_selection"), ("no_execution", "invalid_selection"),
    ("empty_port", "invalid_selection"), ("non_string_port", "invalid_selection"),
    ("oversize", "size_limit"), ("deep", "size_limit"), ("many", "size_limit"),
])
def test_admissible_bad_selection_fails_only_its_reader_and_can_be_corrected(graph, case, expected):
    g, r = graph, graph.runtime
    producer = g.place(g.leaf(b'def execute(context, inputs): return {"value": {"kind":"text", "value":"old"}}'))
    first = g.run(producer)
    reader = g.reader("json" if case == "kind" else "text", key="reader")
    chosen = selection(first)
    if case == "missing":
        chosen["execution"]["object"] = "unknown-is-never-latest"
    elif case == "foreign":
        chosen["execution"] = {"workspace": "foreign", "object": first["object"]}
    elif case == "wrong_ref":
        chosen["execution"] = producer
    elif case == "port":
        chosen["port"] = "absent"
    elif case == "empty":
        chosen = {}
    elif case == "extra":
        chosen["latest"] = True
    elif case == "ref_extra":
        chosen["execution"] = {**first, "revision": "latest"}
    elif case in ("no_port", "no_execution"):
        del chosen[case.removeprefix("no_")]
    elif case == "empty_port":
        chosen["port"] = ""
    elif case == "non_string_port":
        chosen["port"] = False
    elif case == "oversize":
        chosen["port"] = "x" * 65536
    elif case == "deep":
        nested = None
        for _ in range(18):
            nested = [nested]
        chosen["extra"] = nested
    elif case == "many":
        chosen["extra"] = [None] * 16384
    # The editable selector itself is valid JSON, so preview and action reach
    # the same leaf boundary. Invalid selection is a failed accepted occurrence.
    selector = g.selector(chosen)
    g.wire("selector", "reader")
    before, source_files = rows(r), files(r)
    assert preview(r, reader)["error"]["code"] == expected
    assert rows(r) == before
    failed = g.run(reader)
    old_failure = execution(r, failed)
    assert old_failure["status"] == "failed" and old_failure["outputs"] is None
    assert old_failure["error"]["code"] == expected
    retained(before, rows(r))
    assert files(r) == source_files and occurrences(r) == 2
    if case != "kind":
        g.state(selector, selection(first))
        corrected = g.run(reader)
        assert read(r, corrected)["value"] == value("text", "old")
        assert execution(r, failed) == old_failure
    workspace, preimage = r.workspace.path, rows(r)
    r.close()
    with open_workspace(workspace) as reopened:
        assert execution(reopened, failed) == old_failure
        assert rows(reopened) == preimage


@pytest.mark.parametrize("bad,expected", [
    ({"kind": "json", "value": {}, "extra": True}, "invalid_command"),
    ({"kind": "unknown", "value": {}}, "invalid_command"),
    ({"kind": "json"}, "invalid_command"),
    (value("json", {"execution": {"workspace": "w", "object": "x"}, "port": "\ud800"}), "invalid_utf8"),
    (value("text", "wrong envelope"), "invalid_command"),
])
def test_pre_admission_refusals_create_no_occurrence(graph, bad, expected):
    g, r = graph, graph.runtime
    reader = g.reader()
    before, source_files = rows(r), files(r)
    receipt = r.invoke(g.request(reader, inputs={"request": bad}))
    assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
    assert receipt["error"]["code"] == expected
    assert occurrences(r) == 0 and files(r) == source_files
    # Rejected admissible commands can retain a receipt, never an execution.
    retained(before, rows(r))


def test_reader_does_not_wait_cancel_or_upgrade_running_producer(graph, monkeypatch):
    g, r = graph, graph.runtime
    entered, finish = Event(), Event()
    boundary = ModuleType("saved_boundary_" + uuid.uuid4().hex)

    def pause():
        entered.set()
        assert finish.wait(10), "test producer release timed out"

    boundary.pause = pause
    monkeypatch.setitem(sys.modules, boundary.__name__, boundary)
    producer = g.place(g.leaf(('from ' + boundary.__name__ + ' import pause\n'
        'def execute(context, inputs):\n    pause()\n'
        '    return {"value":{"kind":"text","value":"settled"}}\n').encode()))
    reader = g.reader()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(g.run, producer, identity="pending")
        try:
            assert entered.wait(10)
            with closing(sqlite3.connect(r.workspace.database)) as db:
                ref = {"workspace": r.workspace.id, "object": db.execute(
                    "SELECT id FROM objects WHERE kind='execution'").fetchone()[0]}
            assert execution(r, ref)["status"] == "running"
            before = rows(r)
            failed = g.run(reader, inputs={"request": value("json", selection(ref))})
            old_failure = execution(r, failed)
            assert old_failure["error"]["code"] == "not_terminal" and old_failure["outputs"] is None
            retained(before, rows(r))
            assert not future.done()
            assert execution(r, ref)["status"] == "running"
        finally:
            finish.set()
        assert future.result(timeout=10) == ref
    fresh = g.run(reader, inputs={"request": value("json", selection(ref))})
    assert read(r, fresh)["value"] == value("text", "settled")
    assert execution(r, failed) == old_failure
    assert occurrences(r) == 3
    workspace, preimage = r.workspace.path, rows(r)
    r.close()
    with open_workspace(workspace) as reopened:
        assert execution(reopened, failed) == old_failure
        assert read(reopened, fresh)["value"] == value("text", "settled")
        assert rows(reopened) == preimage


@pytest.mark.parametrize("effects,source,error,status", [
    ([], b'from plaina.api import ApiError\ndef execute(context, inputs): raise ApiError("invalid_result", "failed")',
     "invalid_result", "failed"),
    ([], b'def execute(context, inputs): raise TimeoutError("interrupted")', "interrupted", "failed"),
    (["local_commit"], b'''from pathlib import Path
def execute(context, inputs):
    with (Path(context.runtime.workspace.path) / "attempt.bin").open("ab") as stream:
        stream.write(b"attempt\\n")
    raise TimeoutError("unknown dispatch")
''', "dispatch_unknown", "interrupted"),
])
def test_unsuccessful_producer_and_reader_failures_survive_reopen(graph, effects, source, error, status):
    g, r = graph, graph.runtime
    producer = g.place(g.leaf(source, effects=effects))
    first = g.run(producer)
    original = execution(r, first)
    assert original["status"] == status and original["error"]["code"] == error
    reader = g.reader()
    before, source_files = rows(r), files(r)
    effect = r.workspace.path / "attempt.bin"
    effect_bytes = effect.read_bytes() if effect.exists() else None
    failed = g.run(reader, inputs={"request": value("json", selection(first))})
    failure = execution(r, failed)
    assert failure["status"] == "failed" and failure["outputs"] is None
    assert failure["error"]["code"] == "execution_unsuccessful"
    retained(before, rows(r))
    assert files(r) == source_files and occurrences(r) == 2
    workspace, preimage = r.workspace.path, rows(r)
    r.close()
    with open_workspace(workspace) as reopened:
        assert execution(reopened, first) == original
        assert execution(reopened, failed) == failure
        assert rows(reopened) == preimage
        if effect_bytes is not None:
            assert effect.read_bytes() == effect_bytes == b"attempt\n"


@pytest.mark.parametrize("mismatch", ["sha256", "artifact_sha256"])
def test_reader_publication_preserves_native_digest_and_artifact_refusals(graph, mismatch):
    g, r = graph, graph.runtime
    code = g.code(saved)
    code[mismatch] = "f" * 64
    before = rows(r)
    receipt = r.invoke({"id": uuid.uuid4().hex, "op": "definition.put", "args": {
        "body": saved.saved_output_definition(code, "text")}})
    assert receipt["error"]["code"] == ("integrity_error" if mismatch == "sha256" else "invalid_version")
    retained(before, rows(r))
    assert occurrences(r) == 0


@pytest.mark.parametrize("damage,expected", [("bytes", "integrity_error"), ("missing", "capture_missing")])
def test_reader_preserves_native_retained_code_storage_refusals(graph, damage, expected):
    g, r = graph, graph.runtime
    reader = g.reader()
    definition = r.inspect(reader)["body"]["definition"]
    code = r.inspect(definition["ref"])["body"]["implementation"]["code"]
    # Inject actual damaged storage, rather than replacing the read/validation API.
    with closing(sqlite3.connect(r.workspace.database)) as db, db:
        if damage == "bytes":
            db.execute("UPDATE code SET source=? WHERE sha256=? AND artifact=?",
                (b"damaged", code["sha256"], code["artifact_sha256"]))
        else:
            db.execute("DELETE FROM code WHERE sha256=? AND artifact=?",
                (code["sha256"], code["artifact_sha256"]))
    before = rows(r)
    failed = g.run(reader, inputs={"request": value("json", selection({"workspace": r.workspace.id, "object": "absent"}))})
    assert execution(r, failed)["error"]["code"] == expected
    assert execution(r, failed)["outputs"] is None
    retained(before, rows(r))


def test_aggregate_runtime_output_budget_refuses_instead_of_truncating(graph):
    g, r = graph, graph.runtime
    # Each historical result is legal. Combining the reader's inherited selector
    # evidence with a near-budget result crosses the real cumulative Runtime cap.
    producer = g.place(g.leaf(b'''def execute(context, inputs):
    return {"value": {"kind": "text", "value": "x" * 1047500}}
'''))
    first = g.run(producer)
    assert execution(r, first)["status"] == "succeeded"
    reader = g.reader(key="reader")
    g.selector(selection(first))
    g.wire("selector", "reader")
    before = rows(r)
    failed = g.run(reader)
    assert execution(r, failed)["status"] == "failed"
    assert execution(r, failed)["error"]["code"] == "size_limit"
    assert execution(r, failed)["outputs"] is None
    assert len(read(r, first)["value"]["value"]) == 1047500
    retained(before, rows(r))


@pytest.mark.parametrize("payload,expected", [
    ({"execution": {"workspace": "w", "object": "e"}, "port": "\udfff"}, "invalid_utf8"),
    ({"execution": {"workspace": "w", "object": "e"}, "port": "x" * 65536}, "size_limit"),
    ({"execution": {"workspace": "w", "object": "e"}, "port": "x", "extra": 1}, "invalid_selection"),
])
def test_leaf_validates_entire_selection_before_delegation(payload, expected):
    class Unreadable:
        def read(self, request):
            pytest.fail("Invalid selection delegated to Runtime")

    with pytest.raises(ApiError) as caught:
        saved.execute_text(SimpleNamespace(runtime=Unreadable()), {"request": {"value": value("json", payload)}})
    assert caught.value.error["code"] == expected


def test_leaf_validates_complete_observation_and_detaches_nested_result():
    chosen = selection({"workspace": "w", "object": "e"})
    observation = {"value": value("json", {"nested": [None, False, -0.0]}), "sources": []}
    requests = []

    def boundary(request):
        requests.append(request)
        return observation

    result = saved.execute_json(SimpleNamespace(runtime=SimpleNamespace(read=boundary)),
        {"request": {"value": value("json", chosen)}})
    assert requests == [{"kind": "execution_output", **chosen}]
    requests[0]["execution"]["object"] = "detached"
    assert chosen["execution"]["object"] == "e"
    result["value"]["value"]["value"]["nested"][0] = "detached"
    assert observation["value"]["value"]["nested"][0] is None
    # Malformed Sources cannot be ignored just because Value is valid.
    observation["sources"] = [{"kind": "execution", "ref": chosen["execution"], "revision": "r"}]
    with pytest.raises(ApiError) as caught:
        saved.execute_json(SimpleNamespace(runtime=SimpleNamespace(read=boundary)),
            {"request": {"value": value("json", chosen)}})
    assert caught.value.error["code"] == "integrity_error"


def test_selector_can_change_the_port_without_rewriting_its_first_reader_result(graph):
    g, r = graph, graph.runtime
    producer = g.place(g.leaf(b'''def execute(context, inputs):
    return {"value": {"kind": "text", "value": "old"},
            "Run": {"kind": "text", "value": "other"}}
''', [port("run", "in", action=True), port("value"), port("Run")]))
    first = g.run(producer)
    selector = g.selector(selection(first))
    reader = g.reader(key="reader")
    g.wire("selector", "reader")
    chosen = g.run(reader)
    original = execution(r, chosen)
    assert original["outputs"]["value"]["value"] == value("text", "old")
    g.state(selector, selection(first, "Run"))
    before = rows(r)
    assert preview(r, reader)["value"] == value("text", "other")
    assert rows(r) == before
    fresh = g.run(reader)
    assert read(r, fresh)["value"] == value("text", "other")
    assert execution(r, chosen) == original
    assert original["inputs"]["request"]["value"] == value("json", selection(first))
    assert occurrences(r) == 3


@pytest.mark.parametrize("observation,expected", [
    ({"value": value("json", False), "sources": []}, "invalid_result"),
    ({"value": value("text", "\ud800"), "sources": []}, "invalid_utf8"),
    ({"value": value("text", "safe"), "sources": [], "extra": True}, "integrity_error"),
    ({"value": value("text", "x" * 600000), "sources": [{"kind": "state",
        "ref": {"workspace": "w", "object": "e"}, "revision": "r" * 600000}]}, "size_limit"),
])
def test_complete_result_validation_has_no_partial_success(observation, expected):
    calls = []

    def boundary(request):
        calls.append(deepcopy(request))
        return observation

    with pytest.raises(ApiError) as caught:
        saved.execute_text(SimpleNamespace(runtime=SimpleNamespace(read=boundary)),
            {"request": {"value": value("json", selection({"workspace": "w", "object": "e"}))}})
    assert caught.value.error["code"] == expected
    assert len(calls) == 1
    if expected == "invalid_result":
        assert caught.value.error["message"] == "Saved execution output has a different value kind"
