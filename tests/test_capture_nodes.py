"""Installed retained leaves exercised through real commands, files and SQLite."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from plaina.api import ApiError
import plaina.capture_nodes as nodes
from plaina.archives import archive_definition
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore, SourceError
from test_runtime import (
    EMPTY_STATE, JSON, TEXT, add, binding, command, definition, edit, page,
    port, put, saved, submit,
)


BODY = b"alpha\xf0\x9f\xa7\xad\r\nbeta\n"
CHANGED = b"alpha\xf0\x9f\x9a\x80\r\nzeta\n"
SELECTION = {"start": 5, "end": 8}
SELECTED = {"kind": "text", "value": "\U0001f9ed\r\n"}
OCTETS = {"kind": "json", "value": [240, 159, 167, 173, 13, 10]}
ROOT = Path(__file__).resolve().parents[1]


def json_value(value):
    return {"kind": "json", "value": value}


def observation(value):
    return {"value": value, "sources": []}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def rows(runtime):
    """Independent complete SQLite readback, including receipts and evidence."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        names = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in names}


def counts(runtime):
    data = rows(runtime)
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        executions = db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]
    return len(data["source_captures"]), executions


def installed_code(runtime, owner, module):
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an isolated installed wheel on PYTHONPATH"
    path = Path(importlib.import_module(module).__file__).resolve()
    candidate = ROOT / "src" / "plaina" / path.name
    assert path != candidate.resolve(), "Must exercise installed candidate bytes"
    data = path.read_bytes()
    assert data == candidate.read_bytes()
    file = command(runtime, "file.reference", {"owner": owner, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "chosen_by_factory"}


class Trace:
    """Transparent delegation; separate path I/O, code reads and public requests."""

    def __init__(self, runtime, monkeypatch):
        self.paths, self.reads, self.source_reads = [], [], []
        actual_path, actual_read, actual_source = runtime.sources._read_path, runtime.read, runtime.sources.read

        def read_path(path):
            self.paths.append(Path(path).resolve())
            return actual_path(path)

        def read(request):
            result = actual_read(request)
            self.reads.append((deepcopy(request), deepcopy(result)))
            return result

        def source_read(request):
            self.source_reads.append(deepcopy(request))
            return actual_source(request)

        monkeypatch.setattr(runtime.sources, "_read_path", read_path)
        monkeypatch.setattr(runtime, "read", read)
        monkeypatch.setattr(runtime.sources, "read", source_read)

    def clear(self):
        self.paths.clear()
        self.reads.clear()
        self.source_reads.clear()


@pytest.fixture
def world(tmp_path, monkeypatch):
    path = tmp_path / "original.txt"
    path.write_bytes(BODY)
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        owner = page(runtime)
        file = command(runtime, "file.reference", {"owner": owner, "path": str(path)})["refs"]["file"]
        trace = Trace(runtime, monkeypatch)
        code = installed_code(runtime, owner, "plaina.capture_nodes")
        declarations = {op: put(runtime, nodes.capture_definition(code, op)) for op in ("capture", "text")}
        refs = edit(runtime, owner, [add("capture", declarations["capture"]),
                                     add("text", declarations["text"])])["refs"]
        assert path.resolve() not in trace.paths
        assert counts(runtime) == (1, 0)  # Code retention only.
        trace.clear()
        yield SimpleNamespace(runtime=runtime, owner=owner, file=file, path=path, refs=refs,
                              declarations=declarations, code=code, trace=trace, tmp=tmp_path,
                              patches=monkeypatch)


def capture_request(world, selection=SELECTION):
    payload = {"file": world.file}
    if selection is not None:
        payload["selection"] = deepcopy(selection)
    return {"request": json_value(payload)}


def execution(runtime, receipt):
    assert receipt["disposition"] == "accepted" and receipt["error"] is None
    return runtime.inspect(receipt["refs"]["execution"])["body"]


def fail(runtime, receipt, code):
    body = execution(runtime, receipt)
    assert body["status"] == "failed" and body["outputs"] is None
    assert body["error"]["code"] == code
    assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
    return body


def capture_failure(world, inputs, code, identity):
    """Prove sanitized refusals both directly and in accepted saved evidence."""
    with pytest.raises(ApiError) as failure:
        nodes.execute_capture(SimpleNamespace(runtime=world.runtime),
                              {key: observation(value) for key, value in inputs.items()})
    assert failure.value.error == {"code": code, "message": "Capture adapter rejected: " + code,
                                   "refs": [], "evidence": []}
    world.trace.clear()
    receipt = world.runtime.invoke(request(world.runtime, world.refs["capture"], identity, inputs))
    body = fail(world.runtime, receipt, code)
    assert body["dispatch"] == "not_dispatched"
    assert body["error"] == failure.value.error
    return receipt, body


def source(kind, ref, digest, selection=SELECTION):
    result = {"kind": kind, "ref": ref, "revision": digest, "sha256": digest, "encoding": "utf-8"}
    if selection is not None:
        result["selection"] = selection
    return result


def test_declarations_are_detached_and_match_existing_consumers(world):
    original = deepcopy(world.code)
    capture = nodes.capture_definition(world.code, "capture")
    text = nodes.capture_definition(world.code, "text")
    archive_code = {**world.code, "entrypoint": "execute_text"}
    assert capture["ports"][-1]["type"] == archive_definition(archive_code)["ports"][0]["type"]
    assert text["ports"][0]["type"] == capture["ports"][-1]["type"]
    assert text["ports"][-1]["type"] == TEXT
    assert capture["ports"][0] == port("request", "in", JSON)
    for op, body in (("capture", capture), ("text", text)):
        assert body["defaults"] == {} and body["state"] == EMPTY_STATE
        assert body["ports"][1] == port("run", "in", action=True)
        assert body["implementation"]["code"]["entrypoint"] == "execute_" + op
    assert capture["execution"] == {"behavior": "explicit", "effects": ["local_read", "local_commit"]}
    assert text["execution"] == {"behavior": "read", "effects": ["local_read"]}
    capture["ports"][0]["type"].clear()
    capture["implementation"]["code"]["source"].clear()
    text["state"]["initial"]["bad"] = True
    assert world.code == original
    assert nodes.capture_definition(world.code, "text")["state"] == EMPTY_STATE
    for operation in (None, [], "join", "file_current"):
        with pytest.raises(ApiError, match="Unsupported capture operation"):
            nodes.capture_definition(world.code, operation)
    assert counts(world.runtime) == (1, 0) and world.trace.paths == []


def build_composition(world):
    runtime = world.runtime
    text_code = installed_code(runtime, world.owner, "plaina.text")
    library_code = installed_code(runtime, world.owner, "plaina.node_library")
    join = put(runtime, text_definition(text_code, "join"))
    encode = put(runtime, node_definition(library_code, "encode_text"))
    bytes_type = node_definition(library_code, "encode_text")["ports"][-1]["type"]
    sink_path = world.tmp / "sink.bin"
    sink_path.write_bytes(b"untouched")
    sink = definition(runtime, runtime.sources, '''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    Path(path).write_bytes(bytes(inputs["input"]["value"]["value"]))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in", bytes_type), port("value", schema=bytes_type)],
        behavior="explicit", effects=["local_commit"])
    children = [add("capture", world.declarations["capture"], capture_request(world)),
                add("text", world.declarations["text"]), add("join", join), add("encode", encode),
                add("sink", sink, {"path": str(sink_path)})]
    edges = [binding(("capture", "value"), ("text", "capture"), read="result"),
             binding(("text", "value"), ("join", "parts"), read="result"),
             binding(("join", "value"), ("encode", "input")),
             binding(("encode", "value"), ("sink", "input"))]
    capture_type = nodes.capture_definition(world.code, "capture")["ports"][-1]["type"]
    body = {"ports": [port("run", "in", action=True), port("value", schema=bytes_type),
                      port("retained", schema=capture_type), port("text")],
        "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit", "effects": ["local_read", "local_commit"]},
        "implementation": {"kind": "composition", "children": [c["child"] for c in children],
            "bindings": [e["binding"] for e in edges], "actions": [
                {"edge": "capture", "source": {"child": "$entry", "port": "run"},
                 "target": {"child": "capture", "port": "run"}, "gate": None},
                {"edge": "text", "source": {"child": "capture", "port": "$succeeded"},
                 "target": {"child": "text", "port": "run"}, "gate": None}],
            "exposed": {key: [{"source": {"child": child, "port": "value"}, "read": read, "gate": None}]
                        for key, child, read in (("value", "encode", "current"),
                                                ("retained", "capture", "result"), ("text", "text", "result"))}}}
    declaration = put(runtime, body)
    parent = edit(runtime, world.owner, [add("pipeline", declaration)])["refs"]["pipeline"]
    children = runtime.inspect(parent)["body"]["children"]
    world.trace.clear()
    return parent, children, {**world.declarations, "join": join, "encode": encode,
                              "parent": declaration}, sink_path


def children_executions(runtime, parent_receipt):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        slots = db.execute("SELECT edge, child FROM slots WHERE parent=? ORDER BY edge",
                           (parent_receipt["refs"]["execution"]["object"],)).fetchall()
    return {edge: {"workspace": parent_receipt["refs"]["execution"]["workspace"], "object": child}
            for edge, child in slots}


def test_composition_retains_exact_selected_bytes_and_ordered_evidence(world):
    runtime = world.runtime
    parent, children, declarations, sink = build_composition(world)
    before_captures, before_exec = counts(runtime)
    before = rows(runtime)
    for _ in range(3):
        assert runtime.evaluate({"node": children["capture"], "port": "value"})["error"]["code"] == "activation_required"
        assert runtime.evaluate({"node": children["text"], "port": "value"})["error"]["code"] == "activation_required"
    assert rows(runtime) == before and world.trace.paths == []
    receipt = submit(runtime, parent, "pipeline-first")
    assert execution(runtime, receipt)["status"] == "succeeded"
    assert saved(runtime, receipt)["value"] == OCTETS
    assert saved(runtime, receipt, "text")["value"] == SELECTED
    capture = saved(runtime, receipt, "retained")["value"]["value"]
    digest = hashlib.sha256(BODY).hexdigest()
    assert runtime.inspect(capture)["body"] == {"kind": "capture", "file": world.file,
        "sha256": digest, "encoding": "utf-8", "selection": SELECTION,
        "parent": None, "derived_from": []}
    retained = {"value": SELECTED, "sources": [source("capture", capture, digest)]}
    assert runtime.read({"kind": "capture", "capture": capture}) == retained
    slots = children_executions(runtime, receipt)
    assert set(slots) == {"capture", "text"}
    capture_execution = runtime.inspect(slots["capture"])["body"]
    text_execution = runtime.inspect(slots["text"])["body"]
    assert capture_execution["inputs"] == {"request": observation(capture_request(world)["request"])}
    file_sources = [source("file", world.file, digest), {"kind": "definition", **declarations["capture"]}]
    capture_output = {"value": {"kind": "capture", "value": capture}, "sources": file_sources}
    assert capture_execution["outputs"] == {"value": capture_output}
    assert text_execution["inputs"] == {"capture": capture_output}
    text_sources = retained["sources"] + file_sources + [{"kind": "definition", **declarations["text"]}]
    assert text_execution["outputs"] == {"value": {"value": SELECTED, "sources": text_sources}}
    assert saved(runtime, receipt)["sources"] == text_sources + [
        {"kind": "definition", **declarations[key]} for key in ("join", "encode", "parent")]
    for key in ("capture", "text"):
        body = runtime.inspect(slots[key])["body"]
        assert body["target"]["node"] == children[key]
        assert body["parent"] == {"execution": receipt["refs"]["execution"], "edge": key, "iteration": 0}
        closure = runtime.inspect(body["closure"])["body"]
        # Captured closure pins the genuine installed candidate Code record.
        captured_code = closure["nodes"][children[key]["object"]]["definition"]["implementation"]["code"]
        assert captured_code == {**world.code, "entrypoint": "execute_" + key}
    assert counts(runtime) == (before_captures + 1, before_exec + 3)
    assert world.trace.paths == [world.path.resolve()]
    current_reads = [q for q, _ in world.trace.reads if q["kind"] == "file_current"]
    assert current_reads == [{"kind": "file_current", **capture_request(world)["request"]["value"]}]
    assert sink.read_bytes() == b"untouched" and world.path.read_bytes() == BODY


def test_direct_capture_preview_mutation_reopen_and_replay(world):
    runtime = world.runtime
    parent, children, declarations, sink = build_composition(world)
    initial = counts(runtime)
    first_command = request(runtime, parent, "original")
    first = runtime.invoke(first_command)
    first_output = saved(runtime, first)
    assert first_output["value"] == OCTETS
    first_capture = saved(runtime, first, "retained")["value"]["value"]
    first_metadata = runtime.inspect(first_capture)
    first_evidence = {key: runtime.inspect(ref)["body"]
                      for key, ref in children_executions(runtime, first).items()}
    assert counts(runtime) == (initial[0] + 1, initial[1] + 3)
    # Preview a separately placed Text supplied with the saved identity.
    edit(runtime, world.owner, [{"kind": "settings", "child": "text", "settings": {
        "capture": {"kind": "capture", "value": first_capture}}}])
    before = rows(runtime)
    world.trace.clear()
    for _ in range(3):
        preview = runtime.evaluate({"node": world.refs["text"], "port": "value"})
        assert preview == {"value": SELECTED, "sources": [
            source("capture", first_capture, hashlib.sha256(BODY).hexdigest()),
            {"kind": "definition", **world.declarations["text"]}]}
    assert rows(runtime) == before and world.trace.paths == []
    assert len([q for q, _ in world.trace.reads if q["kind"] == "capture" and q["capture"] == first_capture]) == 3
    assert sink.read_bytes() == b"untouched" and world.path.read_bytes() == BODY
    # A direct Capture occurrence does exactly its own read and retention.
    world.trace.clear()
    before_count = counts(runtime)
    direct = submit(runtime, world.refs["capture"], "direct", capture_request(world))
    second_capture = saved(runtime, direct)["value"]["value"]
    assert second_capture != first_capture  # Equal bytes are distinct deliberate identities.
    assert runtime.inspect(second_capture)["body"] == first_metadata["body"]
    assert counts(runtime) == (before_count[0] + 1, before_count[1] + 1)
    assert world.trace.paths == [world.path.resolve()]
    assert [q["kind"] for q, _ in world.trace.reads if q["kind"] in ("capture", "file_current")] == ["file_current"]
    assert children_executions(runtime, direct) == {}
    assert sink.read_bytes() == b"untouched"
    timestamp = world.path.stat()
    assert len(CHANGED) == len(BODY)
    world.path.write_bytes(CHANGED)
    os.utime(world.path, ns=(timestamp.st_atime_ns, timestamp.st_mtime_ns))
    assert world.path.stat().st_mtime_ns == timestamp.st_mtime_ns
    later = submit(runtime, parent, "changed")
    later_capture = saved(runtime, later, "retained")["value"]["value"]
    assert later_capture not in (first_capture, second_capture)
    assert saved(runtime, later)["value"] == json_value([240, 159, 154, 128, 13, 10])
    assert saved(runtime, later, "text")["value"] == {"kind": "text", "value": "\U0001f680\r\n"}
    assert runtime.inspect(later_capture)["body"]["sha256"] == hashlib.sha256(CHANGED).hexdigest()
    assert runtime.inspect(first_capture)["body"] == first_metadata["body"]
    assert saved(runtime, first) == first_output
    assert {key: runtime.inspect(ref)["body"] for key, ref in children_executions(runtime, first).items()} == first_evidence
    world.path.unlink()
    database = runtime.workspace.path
    runtime.close()
    with open_workspace(database) as reopened:
        trace = Trace(reopened, world.patches)
        # Reopened Text remains a read, even though its original locator is gone.
        before = rows(reopened)
        assert reopened.evaluate({"node": world.refs["text"], "port": "value"})["value"] == SELECTED
        assert saved(reopened, first) == first_output
        assert reopened.inspect(first_capture)["body"] == first_metadata["body"]
        assert {key: reopened.inspect(ref)["body"] for key, ref in children_executions(reopened, first).items()} == first_evidence
        assert rows(reopened) == before and trace.paths == []
        trace.clear()
        assert reopened.invoke(first_command) == first
        assert rows(reopened) == before and trace.paths == [] and trace.source_reads == []
        conflicting = deepcopy(first_command)
        conflicting["args"]["target"]["node"] = world.refs["capture"]
        assert reopened.invoke(conflicting)["error"]["code"] == "command_conflict"
        assert rows(reopened) == before
        assert counts(reopened) == (initial[0] + 3, initial[1] + 7)
        assert not world.path.exists() and sink.read_bytes() == b"untouched"


@pytest.mark.parametrize("operation,inputs,code", [
    ("capture", {}, "missing_port"),
    ("text", {}, "missing_port"),
    ("capture", {"request": {"kind": "text", "value": "private"}}, "invalid_command"),
    ("capture", {"request": {"kind": "ref", "value": {"workspace": "w", "object": "x"}}}, "invalid_command"),
    ("text", {"capture": json_value({"workspace": "w", "object": "x"})}, "invalid_command"),
    ("text", {"capture": {"kind": "capture", "value": {"workspace": "w"}}}, "invalid_command"),
])
def test_pre_admission_refusals_have_no_execution_or_selected_read(world, operation, inputs, code):
    before = counts(world.runtime)
    receipt = world.runtime.invoke(request(world.runtime, world.refs[operation], "invalid", inputs))
    assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
    assert receipt["error"]["code"] == code
    assert counts(world.runtime) == before and world.trace.paths == []


@pytest.mark.parametrize("payload", [
    None, [], {}, {"selection": SELECTION}, {"file": None},
    {"file": {"workspace": "private", "object": "x", "extra": True}},
    {"file": {"workspace": "private"}},
    {"file": "private"},
    {"file": "replace", "extra": "private"},
    *[{"file": "replace", "selection": selection} for selection in (
        None, {}, {"start": 0}, {"start": 0, "end": 1, "extra": 0},
        {"start": True, "end": 1}, {"start": 0.0, "end": 1},
        {"start": -1, "end": 1}, {"start": 9, "end": 2})],
])
def test_invalid_complete_requests_fail_after_admission_before_source_access(world, payload):
    payload = deepcopy(payload)
    if type(payload) is dict and payload.get("file") == "replace":
        payload["file"] = world.file
    before = counts(world.runtime)
    capture_failure(world, {"request": json_value(payload)}, "invalid_selection", "invalid-payload")
    assert counts(world.runtime) == (before[0], before[1] + 1)
    assert world.trace.paths == []
    assert not [q for q, _ in world.trace.reads if q["kind"] == "file_current"]


@pytest.mark.parametrize("offsets,expected", [({"start": 0, "end": 0}, ""),
                                            ({"start": 13, "end": 13}, ""),
                                            (None, "alpha\U0001f9ed\r\nbeta\n")])
def test_empty_and_whole_selections(world, offsets, expected):
    capture = saved(world.runtime, submit(world.runtime, world.refs["capture"], "selected",
                                         capture_request(world, offsets)))["value"]
    text = submit(world.runtime, world.refs["text"], "read", {"capture": capture})
    assert saved(world.runtime, text)["value"] == {"kind": "text", "value": expected}
    assert world.runtime.inspect(capture["value"])["body"]["selection"] == offsets
    assert world.trace.paths == [world.path.resolve()]


@pytest.mark.parametrize("ref_kind,expected", [("foreign", "missing_reference"),
                                             ("missing", "missing_reference"),
                                             ("wrong", "missing_reference")])
def test_file_reference_refusals_remain_visible(world, ref_kind, expected):
    ref = {"workspace": "foreign", "object": "private"} if ref_kind == "foreign" else (
        world.owner if ref_kind == "wrong" else {**world.file, "object": "file-missing"})
    before = counts(world.runtime)
    capture_failure(world, {"request": json_value({"file": ref})}, expected, "bad-ref")
    assert world.trace.paths == [] and counts(world.runtime) == (before[0], before[1] + 1)


@pytest.mark.parametrize("condition,expected", [("missing", "missing_reference"),
    ("directory", "conflict" if os.name == "nt" else "invalid_command"),
    ("binary", "invalid_utf8"), ("range", "invalid_selection"), ("large", "size_limit")])
def test_real_source_failures_correct_explicitly_and_reopen(world, condition, expected):
    runtime = world.runtime
    if condition == "missing":
        world.path.unlink()
    elif condition == "directory":
        world.path.unlink()
        world.path.mkdir()
    elif condition == "binary":
        world.path.write_bytes(b"private\xff")
    elif condition == "large":
        world.path.write_bytes(b"x" * (1048576 + 1))
    inputs = capture_request(world, {"start": 0, "end": 999} if condition == "range" else SELECTION)
    before = counts(runtime)
    failed_command = request(runtime, world.refs["capture"], "bad-source", inputs)
    receipt, evidence = capture_failure(world, inputs, expected, "bad-source")
    assert counts(runtime) == (before[0], before[1] + 1)
    assert world.trace.paths == [world.path.resolve()]
    if world.path.is_dir():
        world.path.rmdir()
    world.path.write_bytes(BODY)
    corrected = submit(runtime, world.refs["capture"], "corrected-source", capture_request(world))
    capture = saved(runtime, corrected)["value"]
    assert runtime.read({"kind": "capture", "capture": capture["value"]})["value"] == SELECTED
    assert counts(runtime) == (before[0] + 1, before[1] + 2)
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert saved(reopened, corrected)["value"] == capture
        before_rows = rows(reopened)
        assert reopened.invoke(failed_command) == receipt
        assert rows(reopened) == before_rows


@pytest.mark.parametrize("condition,expected", [("missing", "capture_missing"),
    ("wrong", "capture_missing"), ("foreign", "missing_reference"),
    ("corrupt", "integrity_error"), ("missing_body", "capture_missing")])
def test_retained_refusals_never_fall_back_to_original(world, condition, expected):
    runtime = world.runtime
    receipt = submit(runtime, world.refs["capture"], "retain", capture_request(world))
    capture = saved(runtime, receipt)["value"]["value"]
    original_output = saved(runtime, receipt)
    digest = hashlib.sha256(BODY).hexdigest()
    if condition == "missing":
        capture = {**capture, "object": "capture-missing"}
    elif condition == "foreign":
        capture = {**capture, "workspace": "foreign"}
    elif condition == "wrong":
        capture = world.file
    else:
        # Simulate actual storage damage beyond the immutable SQL guards.
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            if condition == "corrupt":
                db.execute("DROP TRIGGER source_bodies_no_update")
                db.execute("UPDATE source_bodies SET body=? WHERE digest=?", (CHANGED, digest))
            else:
                db.execute("DROP TRIGGER source_bodies_no_delete")
                db.execute("DELETE FROM source_bodies WHERE digest=?", (digest,))
            db.commit()
    before = counts(runtime)
    world.trace.clear()
    failed = submit(runtime, world.refs["text"], "retained-refusal", {
        "capture": {"kind": "capture", "value": capture}})
    evidence = fail(runtime, failed, expected)
    assert evidence["error"]["message"] == "Capture adapter rejected: " + expected
    assert counts(runtime) == (before[0], before[1] + 1)
    assert world.trace.paths == [] and world.path.read_bytes() == BODY
    assert saved(runtime, receipt) == original_output
    path = runtime.workspace.path
    runtime.close()
    with open_workspace(path) as reopened:
        assert reopened.inspect(failed["refs"]["execution"])["body"] == evidence
        assert reopened.evaluate({"node": world.refs["capture"], "port": "value"})["error"]["code"] == "activation_required"
        assert saved(reopened, receipt) == original_output


def test_missing_file_support_remains_a_public_refusal(world, monkeypatch):
    before = counts(world.runtime)
    monkeypatch.setattr(world.runtime, "sources", None)
    with pytest.raises(ApiError) as failure:
        nodes.execute_capture(SimpleNamespace(runtime=world.runtime), {
            "request": observation(capture_request(world)["request"])})
    assert failure.value.error["code"] == "unsupported_operation"
    assert counts(world.runtime) == before
    assert world.trace.paths == []
    receipt = submit(world.runtime, world.refs["capture"], "no-file-support", capture_request(world))
    body = fail(world.runtime, receipt, "unsupported_operation")
    assert body["dispatch"] == "not_dispatched"
    assert counts(world.runtime) == (before[0], before[1] + 1)
    assert world.trace.paths == []


def test_source_change_is_a_genuine_delegated_refusal(world, monkeypatch):
    actual = world.runtime.sources._barrier
    barriers = []

    def change_after_read(stage):
        actual(stage)
        barriers.append(stage)
        if stage == "source_read":
            world.path.write_bytes(BODY + b"changed")

    monkeypatch.setattr(world.runtime.sources, "_barrier", change_after_read)
    before = counts(world.runtime)
    with pytest.raises(ApiError) as failure:
        nodes.execute_capture(SimpleNamespace(runtime=world.runtime), {
            "request": observation(capture_request(world)["request"])})
    assert failure.value.error == {"code": "source_changed", "message": "Capture adapter rejected: source_changed",
                                   "refs": [], "evidence": []}
    assert "source_read" in barriers and world.trace.paths == [world.path.resolve()]
    assert counts(world.runtime) == before
    assert world.trace.reads[-1][1]["error"]["code"] == "source_changed"
    world.path.write_bytes(BODY)
    world.trace.clear()
    receipt = submit(world.runtime, world.refs["capture"], "changed-source", capture_request(world))
    body = fail(world.runtime, receipt, "source_changed")
    assert body["dispatch"] == "not_dispatched"
    assert counts(world.runtime) == (before[0], before[1] + 1)
    assert world.trace.paths == [world.path.resolve()]


def nested(depth):
    value = None
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize("payload,code", [
    ({"file": {"workspace": "private\ud800", "object": "x"}}, "invalid_utf8"),
    ({"file": {"workspace": "w", "object": "private" * 10000}}, "size_limit"),
    ({"file": "replace", "extra": nested(20)}, "size_limit"),
    ({"file": "replace", "extra": [None] * 16384}, "size_limit"),
    ({"file": "replace", "extra": float("nan")}, "invalid_selection"),
])
def test_complete_input_codec_rejects_before_delegation(world, payload, code):
    before = rows(world.runtime)
    with pytest.raises(ApiError) as failure:
        nodes.execute_capture(SimpleNamespace(runtime=world.runtime), {"request": observation(json_value(payload))})
    assert failure.value.error == {"code": code, "message": "Capture adapter rejected: " + code,
                                  "refs": [], "evidence": []}
    assert rows(world.runtime) == before and world.trace.reads == []


def test_codec_limits_reach_installed_leaf_after_real_admission(world):
    payload = {"file": world.file, "extra": nested(20)}
    before = counts(world.runtime)
    capture_failure(world, {"request": json_value(payload)}, "size_limit", "over-depth")
    assert counts(world.runtime) == (before[0], before[1] + 1) and world.trace.paths == []


def test_complete_output_budget_rejects_text_without_truncation(world):
    world.path.write_bytes(b"\x00" * 11000)
    retained = saved(world.runtime, submit(world.runtime, world.refs["capture"], "large-text",
        capture_request(world, None)))["value"]
    # Retention is genuine; JSON escaping of the complete Text Observation makes
    # it larger than 65536 even though source bytes are much smaller.
    before = counts(world.runtime)
    world.trace.clear()
    failed = submit(world.runtime, world.refs["text"], "read-large", {"capture": retained})
    fail(world.runtime, failed, "size_limit")
    assert counts(world.runtime) == (before[0], before[1] + 1) and world.trace.paths == []
    read = [r for q, r in world.trace.reads if q == {"kind": "capture", "capture": retained["value"]}]
    assert read == [{"value": {"kind": "text", "value": "\x00" * 11000}, "sources": [
        source("capture", retained["value"], hashlib.sha256(b"\x00" * 11000).hexdigest(), None)]}]


@pytest.mark.parametrize("condition", [
    "acknowledgement", "output", "output_budget", "runtime_output",
    "source_api_error", "source_error", "source_timeout", "source_failure",
])
def test_retention_survives_outer_failure_without_retry_or_rollback(world, monkeypatch, condition):
    actual = world.runtime.read
    retained = []

    def fail_after_genuine_read(request):
        result = actual(request)
        if request["kind"] == "file_current":
            retained.append(deepcopy(result))
            if condition == "acknowledgement":
                raise ApiError("conflict", "private path and payload")
            if condition == "output_budget":
                return {**result, "sources": result["sources"] * 1000}
            # A damaged acknowledgement is not permission to recapture.
            return {**result, "extra": "private"}
        return result

    if condition == "runtime_output" or condition.startswith("source_"):
        actual_source_read = world.runtime.sources.read

        def damage_source_acknowledgement(request):
            result = actual_source_read(request)
            if request["kind"] == "file_current":
                retained.append(deepcopy(result))
                if condition == "source_api_error":
                    raise ApiError("conflict", "private path and payload")
                if condition == "source_error":
                    raise SourceError("conflict", "private path and payload")
                if condition == "source_timeout":
                    raise TimeoutError("private path and payload")
                if condition == "source_failure":
                    return {"error": ApiError("conflict", "private path and payload").error}
                return {**result, "extra": "private"}
            return result

        monkeypatch.setattr(world.runtime.sources, "read", damage_source_acknowledgement)
    else:
        monkeypatch.setattr(world.runtime, "read", fail_after_genuine_read)
    before = counts(world.runtime)
    submitted = request(world.runtime, world.refs["capture"], "retained-but-no-output", capture_request(world))
    receipt = world.runtime.invoke(submitted)
    body = execution(world.runtime, receipt)
    assert body["status"] == "interrupted" and body["error"]["code"] == "dispatch_unknown"
    assert body["outputs"] is None and body["dispatch"] == "unknown"
    assert "private" not in repr(body)
    assert len(retained) == 1 and world.trace.paths == [world.path.resolve()]
    capture = retained[0]["value"]["value"]
    metadata = world.runtime.inspect(capture)["body"]
    assert metadata["sha256"] == hashlib.sha256(BODY).hexdigest()
    assert metadata["selection"] == SELECTION
    assert counts(world.runtime) == (before[0] + 1, before[1] + 1)
    retained_rows = rows(world.runtime)["source_captures"]
    assert len(retained_rows) == before[0] + 1
    edit(world.runtime, world.owner, [{"kind": "settings", "child": "text", "settings": {
        "capture": retained[0]["value"]}}])
    path = world.runtime.workspace.path
    world.path.unlink()
    world.runtime.close()
    with open_workspace(path) as reopened:
        trace = Trace(reopened, monkeypatch)
        assert rows(reopened)["source_captures"] == retained_rows
        before_rows = rows(reopened)
        assert reopened.evaluate({"node": world.refs["text"], "port": "value"})["value"] == SELECTED
        assert reopened.read({"kind": "capture", "capture": capture})["value"] == SELECTED
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == body
        assert rows(reopened) == before_rows and trace.paths == []
        trace.clear()
        assert reopened.invoke(submitted) == receipt
        assert rows(reopened) == before_rows and trace.source_reads == [] and trace.paths == []
        conflicting = deepcopy(submitted)
        conflicting["args"]["inputs"] = capture_request(world, None)
        assert reopened.invoke(conflicting)["error"]["code"] == "command_conflict"
        assert rows(reopened) == before_rows and trace.source_reads == []


def test_documented_installed_public_api_example(tmp_path, monkeypatch):
    document = ROOT / "docs" / "capture-nodes.md"
    example = document.read_text(encoding="utf-8").split("<!-- installed-example -->")[1].split("```python\n", 1)[1].split("```", 1)[0]
    monkeypatch.chdir(tmp_path)
    exec(compile(example, str(document), "exec"), {})


def test_accepted_capture_refusal_preserves_required_failed_evidence(world):
    """A pre-read refusal is definite even though Capture declares local_commit."""
    receipt = submit(world.runtime, world.refs["capture"], "required-refusal", {
        "request": json_value({"file": world.file, "selection": {"start": 8, "end": 5}})})
    body = execution(world.runtime, receipt)
    assert body["outputs"] is None and world.trace.paths == []
    assert body["status"] == "failed", body["error"]
    assert body["error"] == {"code": "invalid_selection",
        "message": "Capture adapter rejected: invalid_selection", "refs": [], "evidence": []}


@pytest.mark.parametrize("exception,status,dispatch,code", [
    ("DispatchRefused", "failed", "not_dispatched", "conflict"),
    ("ApiError", "interrupted", "unknown", "dispatch_unknown"),
    ("TimeoutError", "interrupted", "unknown", "dispatch_unknown"),
])
def test_runtime_distinguishes_explicit_refusal_from_possible_dispatch(
        world, exception, status, dispatch, code):
    """An ordinary public error cannot accidentally assert no effect occurred."""
    sink = world.tmp / "dispatch.txt"
    source = '''
from pathlib import Path
from plaina.api import ApiError, DispatchRefused

def execute(context, inputs):
    exception = EXCEPTION
    if exception is DispatchRefused:
        raise DispatchRefused("conflict", "Definite refusal")
    Path(SINK).write_bytes(b"effect")
    if exception is ApiError:
        raise ApiError("conflict", "private diagnostic")
    raise TimeoutError("private diagnostic")
'''.replace("EXCEPTION", exception).replace("SINK", repr(str(sink)))
    leaf = definition(world.runtime, world.runtime.sources, source,
                      [port("run", "in", action=True), port("value")],
                      "explicit", ["local_commit"])
    node = edit(world.runtime, world.owner, [add("dispatch", leaf)])["refs"]["dispatch"]
    submitted = request(world.runtime, node, "dispatch-boundary")
    receipt = world.runtime.invoke(submitted)
    body = execution(world.runtime, receipt)
    assert (body["status"], body["dispatch"], body["error"]["code"]) == (status, dispatch, code)
    assert body["outputs"] is None
    if exception == "DispatchRefused":
        assert not sink.exists()
    else:
        assert sink.read_bytes() == b"effect"
        assert "private" not in repr(body)
    path = world.runtime.workspace.path
    world.runtime.close()
    with open_workspace(path) as reopened:
        before = rows(reopened)
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == body
        assert reopened.invoke(submitted) == receipt
        assert rows(reopened) == before
