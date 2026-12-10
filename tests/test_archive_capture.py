"""Explicit archive observations through installed code, real Files and SQLite."""

from contextlib import closing
from copy import deepcopy
import base64
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import zipfile
import zlib

import pytest

import plaina.archives as archives
import plaina.node_library as library
import plaina.text as text_module
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_archives import accepted, captured, database_records, execution_records, retained_leaf
from test_runtime import EMPTY_STATE, TEXT, add, binding, edit, port, put, saved


def fixture_zip(entries):
    """Author fixtures without any archive product helper, then verify with CRC."""
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as writer:
        for name, body in entries:
            writer.writestr(name, body)
    data = stream.getvalue()
    with zipfile.ZipFile(BytesIO(data)) as reader:
        assert reader.namelist() == [name for name, _ in entries]
        assert reader.testzip() is None
        expected = []
        for info, (name, body) in zip(reader.infolist(), entries):
            assert reader.read(info) == body
            assert info.CRC == zlib.crc32(body)
            expected.append({"name": name, "directory": name.endswith("/"),
                             "bytes": len(body), "crc32": zlib.crc32(body)})
    return data, expected


def legacy_declaration(code, operation):
    """Independently author the persisted value-only contract, including schemas."""
    ref = {"type": "object", "required": ["workspace", "object"], "additionalProperties": False,
           "properties": {"workspace": {"type": "string", "minLength": 1},
                          "object": {"type": "string", "minLength": 1}}}
    capture = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
               "properties": {"kind": {"const": "capture"}, "value": ref}}
    listing = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
               "properties": {"kind": {"const": "json"}, "value": {"type": "array"}}}
    ports = [port("archive", "in", schema=capture)]
    if operation == "text":
        ports.append(port("member", "in"))
    ports.append(port("value", schema=listing if operation == "list" else TEXT))
    return {"ports": ports, "defaults": {}, "state": deepcopy(EMPTY_STATE),
            "execution": {"behavior": "read", "effects": ["local_read"]},
            "implementation": {"kind": "python", "code": dict(code)}}


class CaptureWorkspace:
    def __init__(self, runtime, owner, tmp_path):
        self.runtime, self.owner, self.tmp_path = runtime, owner, tmp_path
        self.root = runtime.workspace.path
        self.serial = 0

    def identity(self, name):
        self.serial += 1
        return f"{name}-{self.serial}"

    def code(self, module, entrypoint):
        runtime = self.runtime
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None, "Requires an isolated installed candidate wheel"
        path = Path(module.__file__).resolve()
        source = path.read_bytes()
        candidate = Path(__file__).resolve().parents[1] / "src/plaina" / path.name
        assert source == candidate.read_bytes(), "Installed bytes must match this candidate"
        file = accepted(runtime, self.identity("code-file"), "file.reference", {
            "owner": self.owner, "path": str(path)})["refs"]["file"]
        capture = accepted(runtime, self.identity("code-capture"), "source.capture", {
            "file": file})["refs"]["capture"]
        return {"source": capture, "sha256": sha256(source).hexdigest(),
                "entrypoint": entrypoint, "artifact_sha256": artifact}

    def external_capture(self, data):
        path = self.tmp_path / (self.identity("original") + ".zip.b64")
        encoded = base64.b64encode(data)
        path.write_bytes(encoded)
        file = accepted(self.runtime, self.identity("reference"), "file.reference", {
            "owner": self.owner, "path": str(path)})["refs"]["file"]
        capture = accepted(self.runtime, self.identity("retain"), "source.capture", {
            "file": file})["refs"]["capture"]
        return capture, path, encoded

    def readers(self, capture, member, *, legacy=False):
        runtime = self.runtime
        bodies, definitions = {}, {}
        before = database_records(self.root)
        # Constructing a declaration is a detached operation.
        for operation in ("list", "text"):
            code = self.code(archives, "execute_" + operation)
            records = database_records(self.root)
            old = legacy_declaration(code, operation)
            body = archives.archive_definition(code, operation)
            assert body == {**old, "ports": old["ports"] + [port("run", "in", action=True)]}
            assert database_records(self.root) == records
            bodies[operation] = old if legacy else body
            definitions[operation] = put(runtime, bodies[operation])
        assert execution_records(self.root) == ([], [])
        producer_source = '''def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {key: {"value": value, "sources": state["sources"]}
            for key, value in state["value"]["value"].items()}
'''
        source = captured(runtime, self.owner, producer_source, self.identity("producer"))
        archive_type = bodies["list"]["ports"][0]["type"]
        producer = put(runtime, {"ports": [port("archive", schema=archive_type), port("member")],
            "defaults": {}, "execution": {"behavior": "pure", "effects": []},
            "state": {"schema": {"type": "object", "required": ["archive", "member"],
                "additionalProperties": False,
                "properties": {"archive": archive_type, "member": TEXT}},
                "initial": {"archive": {"kind": "capture", "value": capture},
                            "member": {"kind": "text", "value": member}}},
            "implementation": {"kind": "python", "code": {"source": source,
                "sha256": sha256(producer_source.encode()).hexdigest(), "entrypoint": "execute",
                "artifact_sha256": runtime.describe()["artifact_sha256"]}}})
        source_rows = database_records(self.root)
        source_bytes = stored_bytes(self.root)
        refs = edit(runtime, self.owner, [add("producer", producer),
            add("list", definitions["list"]), add("text", definitions["text"]),
            binding(("producer", "archive"), ("list", "archive")),
            binding(("producer", "archive"), ("text", "archive")),
            binding(("producer", "member"), ("text", "member"))])["refs"]
        assert execution_records(self.root) == ([], [])
        after = database_records(self.root)
        for table in source_rows:
            if table.startswith("source_"):
                assert after[table] == source_rows[table]
        assert before["executions"] == after["executions"]
        assert stored_bytes(self.root) == source_bytes
        return refs, bodies

    def change(self, producer, capture, member):
        return accepted(self.runtime, self.identity("state"), "state.compare_set", {
            "instance": producer,
            "expected_revision": self.runtime.inspect(producer)["body"]["state_revision"],
            "value": {"archive": {"kind": "capture", "value": capture},
                      "member": {"kind": "text", "value": member}}})


@pytest.fixture
def workspace(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        owner = accepted(runtime, "page", "composition.create", {"name": "Readings"})["refs"]["composition"]
        yield CaptureWorkspace(runtime, owner, tmp_path)


def request(runtime, node, command_id, inputs=None):
    return {"id": command_id, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": inputs or {}, "parent": None}}


def capture_read(runtime, node, command_id, expected):
    root = runtime.workspace.path
    with closing(sqlite3.connect(root / ".plaina/workspace.sqlite3")) as db:
        count = db.execute("SELECT count(*) FROM executions").fetchone()[0]
    command = request(runtime, node, command_id)
    receipt = runtime.invoke(command)
    assert receipt["disposition"] == "accepted", receipt
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded", execution
    assert execution["parent"] is None
    assert execution["target"] == {"node": node, "port": "run"}
    assert execution["outputs"]["value"] == saved(runtime, receipt)
    assert saved(runtime, receipt)["value"] == expected
    with closing(sqlite3.connect(root / ".plaina/workspace.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == count + 1
        row = db.execute("SELECT body FROM objects WHERE id=? AND kind='execution'",
                         (receipt["refs"]["execution"]["object"],)).fetchone()
        assert json.loads(row[0]) == execution
        assert db.execute("SELECT count(*) FROM slots").fetchone()[0] == 0
    return command, receipt, execution


def stored_bytes(root):
    return {p.relative_to(root): p.read_bytes() for p in (root / ".plaina").rglob("*")
             if p.is_file() and p.suffix not in {".sqlite3", ".lock"}
             and "sqlite3-" not in p.name}


def inert_preview(runtime, root, node, expected):
    before = database_records(root)
    files = stored_bytes(root)
    result = runtime.evaluate({"node": node, "port": "value"})
    assert result["value"] == expected, result
    assert database_records(root) == before
    assert stored_bytes(root) == files
    return result


def pipeline(ws, refs, bodies, sink):
    runtime = ws.runtime
    code = ws.code(library, "execute_select")
    select = library.node_definition(code, "select")
    # The graph requires structural schema equality. Narrow the ordinary Select
    # input to this array envelope; its installed implementation remains unchanged.
    select["ports"][0]["type"] = deepcopy(bodies["list"]["ports"][1]["type"])
    selector = put(runtime, select)
    encoder = put(runtime, library.node_definition(code, "encode_json"))
    join = put(runtime, text_definition(ws.code(text_module, "plaina.text:join"), "join"))
    writer = retained_leaf(runtime, ws.owner, '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    Path(path).write_bytes(inputs["input"]["value"]["value"].encode("utf-8"))
    with Path(path + ".effects").open("ab") as effects:
        effects.write(b"x")
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in"), port("value")],
        ws.identity("sink-code"), explicit=True)
    more = edit(runtime, ws.owner, [
        add("select", selector, {"path": {"kind": "json", "value": [1, "name"]}}),
        add("encode", encoder), add("join", join, {"separator": "\r\n"}),
        add("sink", writer, {"sink": str(sink)}),
        binding(("list", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
        binding(("encode", "value"), ("join", "parts"), order=0),
        binding(("text", "value"), ("join", "parts"), order=1),
        binding(("join", "value"), ("sink", "input"))])["refs"]
    assert runtime.inspect(ws.owner)["body"]["graph"]["actions"] == []
    return {**refs, **more}


def assert_capture_evidence(runtime, execution, capture, encoded, producer):
    inputs = execution["inputs"]
    assert list(inputs) == (["archive", "member"] if "member" in inputs else ["archive"])
    assert inputs["archive"]["value"] == {"kind": "capture", "value": capture}
    assert inputs["archive"]["sources"][0]["kind"] == "state"
    assert inputs["archive"]["sources"][0]["ref"] == producer
    if "member" in inputs:
        derived = [s for s in inputs["member"]["sources"] if s["kind"] == "capture"]
        assert len(derived) == 1
        assert runtime.read({"kind": "capture", "capture": derived[0]["ref"]})["value"] == inputs["member"]["value"]
    original = {"kind": "capture", "ref": capture, "revision": sha256(encoded).hexdigest(),
                "sha256": sha256(encoded).hexdigest(), "encoding": "utf-8"}
    sources = execution["outputs"]["value"]["sources"]
    assert sources[0] == original
    assert sha256(encoded).hexdigest() != sha256(base64.b64decode(encoded)).hexdigest()
    # No invented member/File provenance: only the original archive and the
    # Runtime's explicitly retained member-name text input can be captures.
    assert [s for s in sources if s["kind"] == "capture"] == [original] + (
        [s for s in inputs["member"]["sources"] if s["kind"] == "capture"] if "member" in inputs else [])
    assert all(s["kind"] in {"capture", "definition", "state"} for s in sources)


def test_independent_captures_compose_reopen_replace_and_replay(workspace, tmp_path, monkeypatch):
    ws = workspace
    runtime = ws.runtime
    contents = "a\U0001f600e\u0301\x00\r\n\u03b2eta\n"
    member = "\u7814\u7a76/\u7247\u6bb5.txt"
    raw, listing = fixture_zip([("\u7814\u7a76/", b""), (member, contents.encode()),
                               ("empty.txt", b""), ("binary.bin", b"\xff\x00")])
    capture, original, encoded = ws.external_capture(raw)
    refs, bodies = ws.readers(capture, member)
    sink = tmp_path / "sink.txt"
    sink.write_bytes(b"sentinel")
    refs = pipeline(ws, refs, bodies, sink)
    assert execution_records(ws.root) == ([], [])
    source_rows = database_records(ws.root)
    expected_sink = json.dumps(member, ensure_ascii=False) + "\r\n" + contents
    inert_preview(runtime, ws.root, refs["join"], {"kind": "text", "value": expected_sink})
    original.write_bytes(b"changed")
    original.unlink()
    commands, receipts, executions = [], [], []
    for operation, expected in [("list", {"kind": "json", "value": listing}),
                                ("text", {"kind": "text", "value": contents})]:
        inert_preview(runtime, ws.root, refs[operation], expected)
        command, receipt, execution = capture_read(runtime, refs[operation], "save-" + operation, expected)
        assert_capture_evidence(runtime, execution, capture, encoded, refs["producer"])
        commands.append(command)
        receipts.append(receipt)
        executions.append(execution)
    assert sink.read_bytes() == b"sentinel"
    effects = Path(str(sink) + ".effects")
    assert not effects.exists()
    assert database_records(ws.root)["source_files"] == source_rows["source_files"]
    sink_command, sink_receipt, sink_execution = capture_read(runtime, refs["sink"], "write-sink",
        {"kind": "text", "value": expected_sink})
    assert sink.read_bytes() == expected_sink.encode()
    assert effects.read_bytes() == b"x"
    replacement_text = "replacement\x00\r\n\u03a9"
    raw2, listing2 = fixture_zip([("next/", b""), ("next/new.txt", replacement_text.encode())])
    capture2, original2, encoded2 = ws.external_capture(raw2)
    ws.change(refs["producer"], capture2, "next/new.txt")
    original2.write_bytes(b"new external bytes")
    original2.unlink()
    runtime.close()
    with open_workspace(ws.root) as reopened:
        for receipt, execution in zip(receipts, executions):
            assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
            assert saved(reopened, receipt) == execution["outputs"]["value"]
        assert reopened.inspect(sink_receipt["refs"]["execution"])["body"] == sink_execution
        for operation, expected in [("list", {"kind": "json", "value": listing2}),
                                    ("text", {"kind": "text", "value": replacement_text})]:
            inert_preview(reopened, ws.root, refs[operation], expected)
            _, _, fresh = capture_read(reopened, refs[operation], "new-" + operation, expected)
            assert_capture_evidence(reopened, fresh, capture2, encoded2, refs["producer"])
        reads = []
        real_read = reopened.sources.read
        def counted_read(request):
            reads.append(request)
            return real_read(request)
        monkeypatch.setattr(reopened.sources, "read", counted_read)
        records = database_records(ws.root)
        occurrences = execution_records(ws.root)
        for command, receipt in zip(commands + [sink_command], receipts + [sink_receipt]):
            assert reopened.invoke(command) == receipt
        assert reads == []
        assert database_records(ws.root) == records
        conflict = deepcopy(commands[0])
        conflict["args"]["target"]["node"] = refs["text"]
        assert reopened.invoke(conflict)["error"]["code"] == "command_conflict"
        assert reads == []
        assert execution_records(ws.root) == occurrences
        for receipt, execution in zip(receipts, executions):
            assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        assert sink.read_bytes() == expected_sink.encode()
        assert effects.read_bytes() == b"x"


@pytest.mark.parametrize("empty_archive", [False, True])
def test_empty_zip_and_empty_text_are_saved_successfully(workspace, empty_archive):
    ws = workspace
    raw, listing = fixture_zip([] if empty_archive else [("empty.txt", b"")])
    capture, path, _ = ws.external_capture(raw)
    refs, _ = ws.readers(capture, "empty.txt")
    path.unlink()
    capture_read(ws.runtime, refs["list"], "empty-list", {"kind": "json", "value": listing})
    if not empty_archive:
        capture_read(ws.runtime, refs["text"], "empty-text", {"kind": "text", "value": ""})


@pytest.mark.parametrize("operation,damage", [
    ("list", "missing_archive"), ("list", "wrong_archive"),
    ("text", "missing_archive"), ("text", "wrong_archive"),
    ("text", "missing_member"), ("text", "wrong_member"),
])
def test_missing_and_wrong_tagged_inputs_refuse_before_admission(workspace, operation, damage):
    ws = workspace
    code = ws.code(archives, "execute_" + operation)
    definition = put(ws.runtime, archives.archive_definition(code, operation))
    node = edit(ws.runtime, ws.owner, [add("read", definition)])["refs"]["read"]
    raw, _ = fixture_zip([("a", b"ok")])
    capture, _, _ = ws.external_capture(raw)
    inputs = {"archive": {"kind": "capture", "value": capture}}
    if operation == "text":
        inputs["member"] = {"kind": "text", "value": "a"}
    key = "archive" if damage.endswith("archive") else "member"
    if damage.startswith("missing"):
        del inputs[key]
    else:
        inputs[key] = {"kind": "json", "value": "fake-private-payload"}
    before = database_records(ws.root)
    receipt = ws.runtime.invoke(request(ws.runtime, node, "bad", inputs))
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == ("missing_port" if damage.startswith("missing") else "invalid_command")
    assert "fake-private-payload" not in json.dumps(receipt["error"])
    assert execution_records(ws.root) == ([], [])
    after = database_records(ws.root)
    assert after["source_captures"] == before["source_captures"]


@pytest.mark.parametrize("operation,damage,category", [
    ("list", "base64", "unsupported_operation"), ("text", "base64", "unsupported_operation"),
    ("list", "corrupt", "invalid_command"), ("text", "corrupt", "invalid_command"),
    ("list", "nul_path", "invalid_command"), ("text", "missing", "invalid_selection"),
    ("text", "binary", "invalid_utf8"), ("text", "overflow", "size_limit"),
])
def test_transform_failure_is_saved_and_fresh_corrected_state_recovers(workspace, tmp_path, operation, damage, category):
    ws = workspace
    raw, listing = fixture_zip([("folder/", b""), ("a.txt", b"valid\r\n"), ("b.bin", b"\xff\x00")])
    member = "b.bin" if damage == "binary" else "missing-private-name" if damage == "missing" else "a.txt"
    if damage == "corrupt":
        raw = raw.replace(b"valid\r\n", b"broken!")  # Same length, wrong CRC.
    elif damage == "nul_path":
        raw = raw.replace(b"a.txt", b"a\x00txt")
    elif damage == "overflow":
        raw, _ = fixture_zip([("folder/", b""), ("a.txt", b"\x00" * 180_000)])
        assert len(base64.b64encode(raw)) < 1_048_576 < 6 * 180_000
    capture, _, _ = ws.external_capture(raw)
    if damage == "base64":
        capture = captured(ws.runtime, ws.owner, "fake-private-payload is not base64", "bad-transport")
    refs, bodies = ws.readers(capture, member)
    sink = tmp_path / "sink.txt"
    sink.write_bytes(b"sentinel")
    refs = pipeline(ws, refs, bodies, sink)
    before = database_records(ws.root)
    preview = ws.runtime.evaluate({"node": refs[operation], "port": "value"})
    assert set(preview) == {"error"}
    assert preview["error"]["code"] == category
    assert database_records(ws.root) == before
    command = request(ws.runtime, refs[operation], "bad-read")
    receipt = ws.runtime.invoke(command)
    assert receipt["disposition"] == "accepted"
    failed = ws.runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed"
    assert failed["outputs"] is None
    assert failed["error"]["code"] == category
    assert set(failed["error"]) == {"code", "message", "refs", "evidence"}
    assert "private" not in json.dumps(failed["error"])
    assert saved(ws.runtime, receipt)["error"]["code"] == "execution_unsuccessful"
    assert len(execution_records(ws.root)[1]) == 1
    assert database_records(ws.root)["source_files"] == before["source_files"]
    assert sink.read_bytes() == b"sentinel"
    assert not Path(str(sink) + ".effects").exists()
    valid, listing = fixture_zip([("folder/", b""), ("a.txt", b"valid\r\n")])
    corrected, path, _ = ws.external_capture(valid)
    ws.change(refs["producer"], corrected, "a.txt")
    path.unlink()
    expected = {"kind": "json", "value": listing} if operation == "list" else {"kind": "text", "value": "valid\r\n"}
    ws.runtime.close()
    with open_workspace(ws.root) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        inert_preview(reopened, ws.root, refs[operation], expected)
        capture_read(reopened, refs[operation], "corrected-read", expected)
        assert reopened.invoke(command) == receipt
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert len(execution_records(ws.root)[1]) == 2
        assert sink.read_bytes() == b"sentinel"
        assert not Path(str(sink) + ".effects").exists()


def test_legacy_declarations_reopen_unchanged_and_require_explicit_adoption(workspace):
    ws = workspace
    raw, listing = fixture_zip([("folder/", b""), ("a.txt", b"old\r\n")])
    capture, path, _ = ws.external_capture(raw)
    refs, bodies = ws.readers(capture, "a.txt", legacy=True)
    sink = ws.tmp_path / "legacy-sink.txt"
    sink.write_bytes(b"sentinel")
    refs = pipeline(ws, refs, bodies, sink)
    originals = {op: ws.runtime.inspect(refs[op]) for op in ("list", "text")}
    expectations = {"list": {"kind": "json", "value": listing},
                    "text": {"kind": "text", "value": "old\r\n"}}
    path.unlink()
    ws.runtime.close()
    with open_workspace(ws.root) as reopened:
        for op in ("list", "text"):
            assert reopened.inspect(refs[op]) == originals[op]
            definition = originals[op]["body"]["definition"]
            assert reopened.inspect(definition["ref"])["body"] == bodies[op]
            inert_preview(reopened, ws.root, refs[op], expectations[op])
            receipt = reopened.invoke(request(reopened, refs[op], "legacy-" + op))
            assert receipt["disposition"] == "rejected"
            assert receipt["error"]["code"] == "missing_port"
        assert execution_records(ws.root) == ([], [])
        _, historical_receipt, historical = capture_read(reopened, refs["sink"], "legacy-sink",
            {"kind": "text", "value": '"a.txt"\r\nold\r\n'})
        assert sink.read_bytes() == b'"a.txt"\r\nold\r\n'
        assert Path(str(sink) + ".effects").read_bytes() == b"x"
        records = database_records(ws.root)
        definitions = {op: put(reopened, archives.archive_definition(
            bodies[op]["implementation"]["code"], op)) for op in ("list", "text")}
        edits = [{"kind": "adopt", "child": op, "definition": definitions[op]} for op in ("list", "text")]
        stale = reopened.invoke({"id": "stale-adoption", "op": "graph.edit", "args": {
            "composition": ws.owner, "expected_revision": "stale", "edits": edits}})
        assert stale["error"]["code"] == "conflict"
        edit(reopened, ws.owner, edits)
        assert reopened.inspect(ws.owner)["body"]["children"] == {
            key: ref for key, ref in refs.items() if key != "composition"}
        for op in ("list", "text"):
            old = originals[op]["body"]["definition"]
            assert reopened.inspect(old["ref"])["body"] == bodies[op]
            capture_read(reopened, refs[op], "adopted-" + op, expectations[op])
        after = database_records(ws.root)
        assert set(records["revisions"]) <= set(after["revisions"])
        assert reopened.inspect(historical_receipt["refs"]["execution"])["body"] == historical
    with open_workspace(ws.root) as reopened:
        assert reopened.inspect(historical_receipt["refs"]["execution"])["body"] == historical
        assert saved(reopened, historical_receipt) == historical["outputs"]["value"]
        for op in ("list", "text"):
            assert reopened.inspect(refs[op])["body"]["definition"] == definitions[op]
        assert sink.read_bytes() == b'"a.txt"\r\nold\r\n'
        assert Path(str(sink) + ".effects").read_bytes() == b"x"
