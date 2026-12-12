"""Contiguous splice semantics and installed retained workflow evidence."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import zipfile

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.json_splice as splice
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MESSAGE = "JSON splice request rejected"


def run_process(arguments, directory, environment=None):
    result = subprocess.run([sys.executable, "-B", *arguments], cwd=directory,
                            env=environment, capture_output=True, text=True,
                            encoding="utf-8", timeout=120,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="module", autouse=True)
def installed_candidate(tmp_path_factory):
    """Build only in scratch; never install into the shared dependency cache."""
    scratch = tmp_path_factory.mktemp("json-splice-wheel")
    source = scratch / "source"
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "MANIFEST.in"):
        shutil.copy2(ROOT / name, source / name)
    shutil.copytree(ROOT / "src", source / "src",
                    ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"))
    wheels = scratch / "wheels"
    run_process(["-m", "pip", "wheel", "--no-index", "--no-deps", "--no-build-isolation",
                 "--wheel-dir", str(wheels), str(source)], scratch)
    wheel, = wheels.glob("*.whl")
    target = scratch / "target"
    run_process(["-m", "pip", "install", "--no-index", "--no-deps", "--no-compile",
                 "--target", str(target), str(wheel)], scratch)
    with zipfile.ZipFile(wheel) as archive:
        for name in ("json_splice.py", "node_library.py", "text.py"):
            candidate = (ROOT / "src/plaina" / name).read_bytes()
            assert archive.read("plaina/" + name) == candidate
            assert (target / "plaina" / name).read_bytes() == candidate
            # All behavioral tests in this process must also use an installed
            # candidate, independently compared to the actual checkout bytes.
            imported = importlib.import_module("plaina." + name[:-3])
            assert Path(imported.__file__).resolve() != (ROOT / "src/plaina" / name).resolve()
            assert Path(imported.__file__).read_bytes() == candidate
        for candidate_path in (ROOT / "src/plaina").rglob("*.py"):
            relative = candidate_path.relative_to(ROOT / "src/plaina")
            assert (Path(splice.__file__).parent / relative).read_bytes() == candidate_path.read_bytes()
            assert (target / "plaina" / relative).read_bytes() == candidate_path.read_bytes()
    environment = {**os.environ, "PYTHONPATH": str(target), "PYTHONDONTWRITEBYTECODE": "1"}
    probe = run_process(["-c", """
import json
from pathlib import Path
import plaina.json_splice as splice
from plaina.runtime import open_workspace
with open_workspace('probe-workspace') as runtime:
    print(json.dumps({'artifact': runtime.describe()['artifact_sha256'],
                      'module': str(Path(splice.__file__).resolve())}))
"""], scratch, environment)
    identity = json.loads(probe)
    assert identity["artifact"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert Path(identity["module"]) == (target / "plaina/json_splice.py").resolve()
    with open_workspace(scratch / "outer-probe") as runtime:
        assert runtime.describe()["artifact_sha256"] is not None
    return {"wheel": wheel, "target": target, "artifact": identity["artifact"]}


def accepted(runtime, operation, args, identity=None):
    from uuid import uuid4
    receipt = runtime.invoke({"id": identity or uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def database_rows(runtime):
    """Independently read every table/row, including source BLOBs and receipts."""
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        schema = database.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: (sql, sorted(database.execute(
            'SELECT * FROM "' + name.replace('"', '""') + '"').fetchall(), key=repr))
                for name, sql in schema}


def execution_rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT id,body FROM objects WHERE kind='execution' ORDER BY id").fetchall()


def publish_code(runtime, root, path):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    data = path.read_bytes()
    file = accepted(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = accepted(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def put(runtime, body):
    ref = accepted(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return accepted(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def connect(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def tagged(value):
    return {"kind": "json", "value": value}


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def saved_request(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def set_state(runtime, node, value):
    return accepted(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": value})


ORIGINAL = ["system", {"role": "user", "text": "draft"}, None, False, "tail"]
ITEMS = [{"role": "user", "text": "final"}, {"role": "assistant", "text": "ok"}]
REVISED = ["system", {"role": "user", "text": "final"},
           {"role": "assistant", "text": "ok"}, False, "tail"]
DOCUMENT = '["system",{"role":"user","text":"draft"},null,false,"tail"]'
WIRE = '["system",{"role":"user","text":"final"},{"role":"assistant","text":"ok"},false,"tail"]'


def refuse(values, start, delete_count, items, code):
    with pytest.raises(ApiError) as caught:
        splice.splice_values(values, start, delete_count, items)
    assert caught.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


@pytest.mark.parametrize("values,start,count,items,expected", [
    (ORIGINAL, 1, 2, ITEMS, REVISED),
    (["a", "b"], 1, 0, ["x"], ["a", "x", "b"]),
    (["a", "b", "c"], 1, 1, [], ["a", "c"]),
    (["a"], 1, 0, [None, False], ["a", None, False]),
    ([], 0, 0, [], []),
    ([{"x": [1]}], 0, 0, [], [{"x": [1]}]),
    ([{"id": 1}, {"id": 1}], 1, 0, [{"id": 1}, [[], [2]]],
     [{"id": 1}, {"id": 1}, [[], [2]], {"id": 1}]),
])
def test_literal_splices_preserve_order_membership_and_detachment(values, start, count, items, expected):
    before = deepcopy((values, items))
    result = splice.splice_values(values, start, count, items)
    assert result == expected
    assert (values, items) == before
    assert result is not values and result is not items
    result.clear()
    assert (values, items) == before


def test_nested_aliases_opaque_refs_and_numeric_representations():
    shared = {"$ref": {"object": "absent"}, "numbers": [0, 0.0, -0.0, False, None]}
    values, items = [shared, "removed", shared], [[shared]]
    result = splice.splice_values(values, 1, 1, items)
    other = splice.splice_values(values, 1, 1, items)
    assert result == [shared, [shared], shared]
    for record in (result[0], result[1][0], result[2]):
        numbers = record["numbers"]
        assert [type(x) for x in numbers] == [int, float, float, bool, type(None)]
        assert [math.copysign(1, x) for x in numbers[:3]] == [1, 1, -1]
    result[0]["numbers"].append("caller")
    assert result[2] == shared and result[1][0] == shared
    shared["numbers"].append("upstream")
    items.clear()
    assert other == [{"$ref": {"object": "absent"}, "numbers": [0, 0.0, -0.0, False, None]},
                     [{"$ref": {"object": "absent"}, "numbers": [0, 0.0, -0.0, False, None]}],
                     {"$ref": {"object": "absent"}, "numbers": [0, 0.0, -0.0, False, None]}]


class Integer(int):
    pass


class Array(list):
    pass


def nested(levels):
    result = None
    for _ in range(levels):
        result = [result]
    return result


def test_invalid_operands_and_impossible_ranges_are_never_coerced():
    for selector in (True, False, Integer(0), -1, 1.0, "0", None):
        refuse([], selector, 0, [], "invalid_command")
        refuse([], 0, selector, [], "invalid_command")
    for operand in (None, {}, (), Array()):
        refuse(operand, 0, 0, [], "invalid_command")
        refuse([], 0, 0, operand, "invalid_command")
    for start, count in ((2, 0), (1, 1), (0, 2), ((1 << 256) - 1, 0), (0, (1 << 256) - 1)):
        refuse([0], start, count, [], "invalid_selection")
    refuse([], 1 << 256, 0, [], "size_limit")
    refuse([], 0, 1 << 256, [], "size_limit")


def test_removed_untouched_and_inserted_data_all_require_valid_json():
    cycle = []
    cycle.append(cycle)
    for bad, code in ((cycle, "invalid_command"), (object(), "invalid_command"),
                      (float("nan"), "invalid_command"), ({1: 0}, "invalid_command"),
                      (Array(), "invalid_command"), ("\ud800", "invalid_utf8"),
                      ({"\udfff": None}, "invalid_utf8"), (nested(15), "size_limit")):
        refuse(["good", bad], 0, 0, [], code)
        refuse(["good", bad], 0, 2, [], code)
        refuse([], 0, 0, [bad], code)


def test_member_combined_and_complete_tagged_result_limits():
    assert splice.splice_values([None] * 1024, 0, 1, [False]) == [False] + [None] * 1023
    assert splice.splice_values([], 0, 0, [None] * 1024) == [None] * 1024
    refuse([None] * 1024, 0, 0, [False], "size_limit")
    refuse([None] * 1025, 0, 1025, [], "size_limit")
    refuse([], 0, 0, [None] * 1025, "size_limit")
    envelope = {"input": [""], "start": 0, "delete_count": 0, "items": []}
    overhead = len(json.dumps(envelope, separators=(",", ":")).encode())
    text = "x" * (65536 - overhead)
    assert splice.splice_values([text], 0, 0, []) == [text]
    assert len(json.dumps({**envelope, "input": [text]}, separators=(",", ":")).encode()) == 65536
    encode_json({"kind": "json", "value": [text]}, limits=LIMITS)
    refuse([text + "x"], 0, 1, [], "size_limit")
    refuse(["x" * 33000], 0, 1, ["y" * 33000], "size_limit")
    # Combined request counts root + 4 keys + arrays + 2 selectors = 9,
    # then each nested array and every member occurrence, including removed ones.
    values = [[0] * 8000, [0] * 8373]
    assert splice.splice_values(values, 0, 2, []) == []  # 16384 occurrences
    refuse([values[0], values[1] + [0]], 0, 2, [], "size_limit")
    assert splice.splice_values([nested(14)], 0, 0, []) == [nested(14)]
    refuse([nested(15)], 0, 1, [], "size_limit")


def test_leaf_abi_rejects_wrong_envelopes_without_payloads():
    valid = {key: {"value": tagged(value), "sources": []} for key, value in
             (("input", []), ("start", 0), ("delete_count", 0), ("items", []))}
    for malformed in (None, {}, {**valid, "extra": {}},
                      {**valid, "items": {"value": {"kind": "text", "value": "private"}}},
                      {**valid, "start": None}):
        with pytest.raises(ApiError) as caught:
            splice.execute_splice(None, malformed)
        assert caught.value.error == {"code": "invalid_command", "message": MESSAGE,
                                      "refs": [], "evidence": []}


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = accepted(runtime, "composition.create", {"name": "Splice array"})["refs"]["composition"]
        yield runtime, root, publish_code(runtime, root, Path(splice.__file__))


def test_declaration_is_inert_detached_and_generic(host, monkeypatch):
    runtime, _, code = host
    before = database_rows(runtime)
    original = deepcopy(code)
    def unexpected(*args, **kwargs):
        pytest.fail("Construction accessed storage or evaluated code")
    with monkeypatch.context() as guard:
        for owner, names in ((runtime, ("read", "evaluate", "invoke")),
                             (runtime.sources, ("read", "retain", "inspect"))):
            for name in names:
                guard.setattr(owner, name, unexpected)
        body = splice.splice_definition(code)
    generic = library.node_definition(code, "select")["ports"][0]["type"]
    assert body == {
        "ports": [{"id": key, "direction": "in", "type": generic, "cardinality": "one", "mode": "value"}
                  for key in ("input", "start", "delete_count", "items")] + [
            {"id": "run", "direction": "in", "type": {"type": "null"}, "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": generic, "cardinality": "one", "mode": "value"}],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**original, "entrypoint": "execute_splice"}}}
    body["ports"][0]["type"]["properties"]["value"]["type"] = "null"
    assert body["ports"][1]["type"] == generic
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert code == original and database_rows(runtime) == before
    assert splice.splice_definition(code)["ports"][0]["type"] == generic


def assert_only_receipt_changes(runtime, before):
    after = database_rows(runtime)
    assert {k: v for k, v in after.items() if k not in ("commands", "receipts")} == {
        k: v for k, v in before.items() if k not in ("commands", "receipts")}


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_genuine_source_and_artifact_refusal(host, field, error):
    runtime, _, code = host
    body = splice.splice_definition(code)
    body["implementation"]["code"][field] = "b" * 64
    before = database_rows(runtime)
    receipt = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {"body": body}})
    assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
    assert receipt["refs"] == {} and execution_rows(runtime) == []
    assert_only_receipt_changes(runtime, before)


def authored_definitions(runtime, root, directory):
    producer = directory / "producer.py"
    producer.write_text('''from plaina.api import ApiError
def execute(context, inputs):
    observed = context.runtime.read({"kind": "state_current", "instance": context.instance})
    if "error" in observed:
        raise ApiError("invalid_state", "Producer state unavailable")
    return {"value": {"value": {"kind": "json", "value": observed["value"]["value"]["payload"]},
                      "sources": observed["sources"]}}
''', encoding="utf-8")
    code = publish_code(runtime, root, producer)
    code["entrypoint"] = "execute"
    body = splice.splice_definition(code)
    body["implementation"]["code"] = code
    body["ports"] = body["ports"][-2:]
    body["state"] = {"schema": {"type": "object", "required": ["payload"],
        "additionalProperties": False, "properties": {"payload": {}}}, "initial": {"payload": None}}
    producer_definition = put(runtime, body)
    # Select's unchanged structural path schema needs an ordinary typed producer.
    path_schema = library.node_definition(code, "select")["ports"][1]["type"]
    body["ports"][-1]["type"] = path_schema
    body["state"]["schema"]["properties"]["payload"] = path_schema["properties"]["value"]
    body["state"]["initial"] = {"payload": []}
    path_definition = put(runtime, body)
    sink = directory / "sink.py"
    sink.write_text('''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', encoding="utf-8")
    sink_code = publish_code(runtime, root, sink)
    sink_code["entrypoint"] = "execute"
    sink_body = library.node_definition(sink_code, "encode_json")
    sink_body["implementation"]["code"] = sink_code
    sink_body["ports"][0]["type"] = deepcopy(sink_body["ports"][-1]["type"])
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    return producer_definition, path_definition, put(runtime, sink_body)


def observe_leaves(runtime, monkeypatch):
    """Transparent counters delegate to the actual retained source implementation."""
    original = runtime._leaf
    calls = []
    def load(code):
        function = original(code)
        def execute(context, inputs):
            calls.append((code["entrypoint"], context.execution))
            return function(context, inputs)
        return execute
    monkeypatch.setattr(runtime, "_leaf", load)
    return calls


def assert_inactive(runtime, before, sink, sink_bytes):
    after = database_rows(runtime)
    assert after["executions"] == before["executions"]
    assert after["pending_executions"] == before["pending_executions"]
    assert execution_rows(runtime) == []
    assert sink.read_bytes() == sink_bytes
    return after


def state_source(runtime, node):
    return {"kind": "state", "ref": node,
            "revision": runtime.inspect(node)["body"]["state_revision"]}


def test_editable_pipeline_captures_exact_consumption_and_reopens(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "result.json"
    sink_bytes = b"existing scratch sink\r\n"
    sink.write_bytes(sink_bytes)
    with open_workspace(workspace) as runtime:
        limits = deepcopy(runtime.describe()["limits"])
        before = database_rows(runtime)
        root = accepted(runtime, "composition.create", {"name": "Revise message list"})["refs"]["composition"]
        codes = {key: publish_code(runtime, root, Path(module.__file__)) for key, module in (
            ("splice", splice), ("library", library), ("text", importlib.import_module("plaina.text")))}
        before = assert_inactive(runtime, before, sink, sink_bytes)
        body = splice.splice_definition(codes["splice"])
        assert database_rows(runtime) == before
        definitions = {"splice": put(runtime, body), "text": put(runtime, text_definition(codes["text"]))}
        for operation in ("decode_json", "select", "encode_json"):
            definitions[operation] = put(runtime, library.node_definition(codes["library"], operation))
        definitions["producer"], definitions["path"], definitions["sink"] = authored_definitions(runtime, root, tmp_path)
        before = assert_inactive(runtime, before, sink, sink_bytes)
        nodes = edit(runtime, root, [
            add("text", definitions["text"], state={"text": DOCUMENT}),
            add("decode", definitions["decode_json"]),
            add("start", definitions["producer"], state={"payload": 1}),
            add("delete_count", definitions["producer"], state={"payload": 2}),
            add("items", definitions["producer"], state={"payload": ITEMS}),
            add("path", definitions["path"], state={"payload": [1, "text"]}),
            add("splice", definitions["splice"]), add("select", definitions["select"]),
            add("encode", definitions["encode_json"]), add("sink", definitions["sink"], {"sink": str(sink)})])
        before = assert_inactive(runtime, before, sink, sink_bytes)
        edit(runtime, root, [connect("text", "decode"), connect("decode", "splice"),
            connect("start", "splice", "start"), connect("delete_count", "splice", "delete_count"),
            connect("items", "splice", "items"), connect("splice", "select"),
            connect("path", "select", "path"), connect("splice", "encode"), connect("encode", "sink")])
        before = assert_inactive(runtime, before, sink, sink_bytes)
        calls = observe_leaves(runtime, monkeypatch)

        def consumed(document, start, count, items):
            return {
                "input": {"value": tagged(document), "sources": [state_source(runtime, nodes["text"]),
                    {"kind": "definition", **definitions["text"]}, {"kind": "definition", **definitions["decode_json"]}]},
                **{key: {"value": tagged(value), "sources": [state_source(runtime, nodes[key]),
                    {"kind": "definition", **definitions["producer"]}]}
                   for key, value in (("start", start), ("delete_count", count), ("items", items))}}

        original_inputs = consumed(ORIGINAL, 1, 2, ITEMS)
        # Runtime deduplicates repeated immutable definition observations in order.
        sources = [*original_inputs["input"]["sources"], *original_inputs["start"]["sources"],
                   original_inputs["delete_count"]["sources"][0], original_inputs["items"]["sources"][0],
                   {"kind": "definition", **definitions["splice"]}]
        expected_preview = {"value": tagged(REVISED), "sources": sources}
        # Persisted port maps use Runtime's canonical JSON key order, so saved
        # provenance follows delete_count, input, items, start rather than port order.
        expected_saved = {"value": tagged(REVISED), "sources": [
            *original_inputs["delete_count"]["sources"], *original_inputs["input"]["sources"],
            original_inputs["items"]["sources"][0], original_inputs["start"]["sources"][0],
            {"kind": "definition", **definitions["splice"]}]}
        for _ in range(2):
            assert preview(runtime, nodes["splice"]) == expected_preview
            assert preview(runtime, nodes["select"])["value"] == tagged("final")
            assert preview(runtime, nodes["encode"])["value"] == {"kind": "text", "value": WIRE}
            assert preview(runtime, nodes["sink"])["error"]["code"] == "activation_required"
        assert database_rows(runtime) == before and execution_rows(runtime) == []
        assert sink.read_bytes() == sink_bytes and all(execution is None for _, execution in calls)
        original_command = request(runtime, nodes["splice"], "original-splice")
        receipt = runtime.invoke(original_command)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded" and execution["error"] is None
        assert execution["definition"] == definitions["splice"]
        assert execution["inputs"] == original_inputs
        assert execution["outputs"] == {"value": expected_saved}
        closure = runtime.inspect(execution["closure"])["body"]
        assert closure["nodes"][nodes["splice"]["object"]]["definition"]["implementation"]["code"] == {
            **codes["splice"], "entrypoint": "execute_splice"}
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            retained_limits, = database.execute("SELECT limits FROM executions WHERE id=?",
                (receipt["refs"]["execution"]["object"],)).fetchone()
            assert json.loads(retained_limits) == limits
        assert runtime.read(saved_request(receipt)) == expected_saved
        assert len(execution_rows(runtime)) == 1 and sink.read_bytes() == sink_bytes
        explicit_calls = [(name, ref) for name, ref in calls if ref is not None]
        assert explicit_calls == [("execute_splice", receipt["refs"]["execution"])]
        observed = runtime.read(saved_request(receipt))
        observed["value"]["value"][1]["text"] = "caller"
        observed["sources"].clear()
        execution_copy = runtime.inspect(receipt["refs"]["execution"])["body"]
        execution_copy["inputs"]["items"]["value"]["value"][0]["text"] = "caller"
        assert runtime.read(saved_request(receipt)) == expected_saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution

        # Each producer revision is changed independently and immediately observed.
        original_rows = execution_rows(runtime)
        set_state(runtime, nodes["items"], {"payload": [{"role": "user", "text": "revised"}]})
        after = database_rows(runtime)
        assert preview(runtime, nodes["splice"])["value"] == tagged([
            "system", {"role": "user", "text": "revised"}, False, "tail"])
        assert preview(runtime, nodes["select"])["value"] == tagged("revised")
        assert database_rows(runtime) == after and execution_rows(runtime) == original_rows
        set_state(runtime, nodes["delete_count"], {"payload": 1})
        after = database_rows(runtime)
        assert preview(runtime, nodes["splice"])["value"] == tagged([
            "system", {"role": "user", "text": "revised"}, None, False, "tail"])
        assert database_rows(runtime) == after
        set_state(runtime, nodes["start"], {"payload": 2})
        set_state(runtime, nodes["path"], {"payload": [2, "text"]})
        set_state(runtime, nodes["text"], {"text": '["system",{"role":"user","text":"new draft"},null,false,"tail"]'})
        changed = ["system", {"role": "user", "text": "new draft"},
                   {"role": "user", "text": "revised"}, False, "tail"]
        changed_wire = '["system",{"role":"user","text":"new draft"},{"role":"user","text":"revised"},false,"tail"]'
        after = database_rows(runtime)
        assert preview(runtime, nodes["splice"])["value"] == tagged(changed)
        assert preview(runtime, nodes["select"])["value"] == tagged("revised")
        assert preview(runtime, nodes["encode"])["value"] == {"kind": "text", "value": changed_wire}
        assert database_rows(runtime) == after and execution_rows(runtime) == original_rows
        assert sink.read_bytes() == sink_bytes
        revised_inputs = consumed(["system", {"role": "user", "text": "new draft"}, None, False, "tail"],
                                  2, 1, [{"role": "user", "text": "revised"}])
        revised_command = request(runtime, nodes["splice"], "revised-splice")
        revised = runtime.invoke(revised_command)
        assert revised["error"] is None
        revised_execution = runtime.inspect(revised["refs"]["execution"])["body"]
        assert revised_execution["status"] == "succeeded" and revised_execution["inputs"] == revised_inputs
        assert runtime.read(saved_request(revised))["value"] == tagged(changed)
        assert runtime.read(saved_request(receipt)) == expected_saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert len(execution_rows(runtime)) == 2 and sink.read_bytes() == sink_bytes
        for key, code in codes.items():
            observed = runtime.read({"kind": "capture", "capture": code["source"]})
            assert observed["sources"] == [{"kind": "capture", "ref": code["source"],
                "revision": code["sha256"], "sha256": code["sha256"], "encoding": "utf-8"}]
            assert runtime.inspect(code["source"])["revision"] == code["sha256"]
            assert observed["value"]["value"].encode() == Path({"splice": splice.__file__,
                "library": library.__file__, "text": importlib.import_module("plaina.text").__file__}[key]).read_bytes()
        assert runtime.inspect(definitions["splice"]["ref"])["body"]["implementation"]["code"] == {
            **codes["splice"], "entrypoint": "execute_splice"}
        assert runtime.describe()["limits"] == limits
        before_close = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        calls = observe_leaves(runtime, monkeypatch)
        assert database_rows(runtime) == before_close
        assert runtime.read(saved_request(receipt)) == expected_saved
        assert runtime.read(saved_request(revised))["value"] == tagged(changed)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.inspect(revised["refs"]["execution"])["body"] == revised_execution
        assert runtime.invoke(original_command) == receipt
        assert runtime.invoke(revised_command) == revised
        assert calls == [] and database_rows(runtime) == before_close
        conflict = deepcopy(original_command)
        conflict["args"]["inputs"] = {"items": tagged([])}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert calls == [] and len(execution_rows(runtime)) == 2 and sink.read_bytes() == sink_bytes
        # Verify that the connected real sink is capable of the observed effect.
        sink_receipt = runtime.invoke(request(runtime, nodes["sink"], "deliberate-sink"))
        assert runtime.inspect(sink_receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink.read_bytes() == sink_bytes + changed_wire.encode()
        assert len(execution_rows(runtime)) == 3


@pytest.mark.parametrize("port,operand,error", [
    ("input", None, "missing_port"), ("start", None, "missing_port"),
    ("delete_count", None, "missing_port"), ("items", None, "missing_port"),
    ("input", {"kind": "text", "value": "private"}, "invalid_command"),
    ("items", {"kind": "text", "value": "private"}, "invalid_command"),
    ("start", {"kind": "text", "value": "private"}, "invalid_command"),
    ("delete_count", {"kind": "text", "value": "private"}, "invalid_command"),
])
def test_missing_and_wrong_tags_are_refused_before_leaf_admission(host, monkeypatch, port, operand, error):
    runtime, root, code = host
    node = edit(runtime, root, [add("splice", put(runtime, splice.splice_definition(code)))])["splice"]
    inputs = {"input": tagged([]), "start": tagged(0), "delete_count": tagged(0), "items": tagged([])}
    if operand is None:
        del inputs[port]
    else:
        inputs[port] = operand
    before = database_rows(runtime)
    calls = observe_leaves(runtime, monkeypatch)
    receipt = runtime.invoke(request(runtime, node, "pre-admission", inputs))
    assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
    assert receipt["refs"] == {} and "private" not in str(receipt)
    assert calls == [] and execution_rows(runtime) == []
    assert_only_receipt_changes(runtime, before)


def test_stricter_runtime_unicode_and_nonfinite_admission_is_preserved(host, monkeypatch):
    runtime, root, code = host
    node = edit(runtime, root, [add("splice", put(runtime, splice.splice_definition(code)))])["splice"]
    calls = observe_leaves(runtime, monkeypatch)
    for identity, bad, error in (("unicode", "\ud800", "invalid_utf8"),
                                 ("nonfinite", float("inf"), "invalid_command")):
        before = database_rows(runtime)
        receipt = runtime.invoke(request(runtime, node, identity, {
            "input": tagged([None, bad]), "start": tagged(0), "delete_count": tagged(2), "items": tagged([])}))
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert receipt["refs"] == {} and calls == [] and execution_rows(runtime) == []
        assert_only_receipt_changes(runtime, before)


def test_installed_leaf_retains_exact_member_limit_and_numeric_types(host):
    runtime, root, code = host
    node = edit(runtime, root, [add("splice", put(runtime, splice.splice_definition(code)), {
        "input": tagged([None] * 1024), "start": tagged(0), "delete_count": tagged(1),
        "items": tagged([{"numbers": [0, 0.0, -0.0, False, None], "$ref": "opaque"}])})])["splice"]
    expected = [{"numbers": [0, 0.0, -0.0, False, None], "$ref": "opaque"}] + [None] * 1023
    before = database_rows(runtime)
    assert preview(runtime, node)["value"] == tagged(expected)
    assert database_rows(runtime) == before
    receipt = runtime.invoke(request(runtime, node, "limit-result"))
    assert receipt["error"] is None
    observed = runtime.read(saved_request(receipt))["value"]["value"]
    assert observed == expected and len(observed) == 1024
    assert [type(x) for x in observed[0]["numbers"]] == [int, float, float, bool, type(None)]
    assert math.copysign(1, observed[0]["numbers"][2]) == -1
    assert len(execution_rows(runtime)) == 1


def test_documented_literal_examples():
    guide = (ROOT / "docs/json-splice.md").read_text(encoding="utf-8")
    blocks = guide.split("```python\n")[1:]
    assert len(blocks) == 1
    exec(compile(blocks[0].split("```", 1)[0], "docs/json-splice.md", "exec"), {})


@pytest.mark.parametrize("values,start,count,items,error", [
    (["private"], 2, 0, [], "invalid_selection"),
    ([None], 1, 1, [], "invalid_selection"),
    ([], (1 << 256) - 1, 0, [], "invalid_selection"),
    ([], 0, (1 << 256) - 1, [], "invalid_selection"),
    ([], True, 0, [], "invalid_command"),
    ([], 0, -1, [], "invalid_command"),
    ([], 0, 0, {}, "invalid_command"),
    ({}, 0, 0, [], "invalid_command"),
    ([], 1 << 256, 0, [], "size_limit"),
    ([None] * 1024, 0, 0, [False], "size_limit"),
    ([None] * 1025, 0, 1025, [], "size_limit"),
    (["v" * 33000], 0, 1, ["i" * 33000], "size_limit"),
    (["v" * 65536], 0, 1, [], "size_limit"),
    ([nested(15)], 0, 1, [], "size_limit"),
    ([[0] * 16375], 0, 1, [], "size_limit"),
], ids=["start-range", "deletion-range", "huge-start", "huge-delete", "bool-start",
        "negative-delete", "object-items", "object-input", "selector-bits", "result-members",
        "input-members", "combined-bytes", "discarded-bytes", "discarded-depth", "discarded-values"])
def test_admissible_leaf_failures_are_retained_corrected_and_reopened(
        tmp_path, monkeypatch, values, start, count, items, error):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "result.json"
    sink.write_bytes(b"preimage")
    with open_workspace(workspace) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Correction"})["refs"]["composition"]
        target = put(runtime, splice.splice_definition(publish_code(runtime, root, Path(splice.__file__))))
        producer, _, sink_definition = authored_definitions(runtime, root, tmp_path)
        encoder = put(runtime, library.node_definition(publish_code(runtime, root, Path(library.__file__)), "encode_json"))
        nodes = edit(runtime, root, [
            *[add(key, producer, state={"payload": value}) for key, value in (
                ("input", values), ("start", start), ("delete_count", count), ("items", items))],
            add("splice", target), add("encode", encoder), add("sink", sink_definition, {"sink": str(sink)}),
            *[connect(key, "splice", key) for key in ("input", "start", "delete_count", "items")],
            connect("splice", "encode"), connect("encode", "sink")])
        calls = observe_leaves(runtime, monkeypatch)
        before = database_rows(runtime)
        for _ in range(2):
            assert preview(runtime, nodes["splice"])["error"] == {
                "code": error, "message": MESSAGE, "refs": [], "evidence": []}
        assert database_rows(runtime) == before and execution_rows(runtime) == []
        assert sink.read_bytes() == b"preimage"
        failed_command = request(runtime, nodes["splice"], "failed-splice")
        failed_receipt = runtime.invoke(failed_command)
        assert failed_receipt["disposition"] == "accepted" and failed_receipt["error"] is None
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": error, "message": MESSAGE, "refs": [], "evidence": []}
        for key, payload in (("input", values), ("start", start), ("delete_count", count), ("items", items)):
            assert failed["inputs"][key] == {"value": tagged(payload), "sources": [
                state_source(runtime, nodes[key]), {"kind": "definition", **producer}]}
        assert runtime.read(saved_request(failed_receipt))["error"]["code"] == "execution_unsuccessful"
        assert len(execution_rows(runtime)) == 1 and sink.read_bytes() == b"preimage"
        # Correct the same ordinary producers through revision-checked public writes.
        for key, payload in (("input", ["keep", None, False, "tail"]), ("start", 1),
                             ("delete_count", 1), ("items", [{"text": "corrected"}])):
            set_state(runtime, nodes[key], {"payload": payload})
        after = database_rows(runtime)
        expected = ["keep", {"text": "corrected"}, False, "tail"]
        assert preview(runtime, nodes["splice"])["value"] == tagged(expected)
        assert preview(runtime, nodes["encode"])["value"] == {
            "kind": "text", "value": '["keep",{"text":"corrected"},false,"tail"]'}
        assert database_rows(runtime) == after and len(execution_rows(runtime)) == 1
        call_count = len(calls)
        assert runtime.invoke(failed_command) == failed_receipt
        assert len(calls) == call_count
        corrected_command = request(runtime, nodes["splice"], "corrected-splice")
        corrected = runtime.invoke(corrected_command)
        assert corrected["disposition"] == "accepted" and corrected["error"] is None
        recovered = runtime.inspect(corrected["refs"]["execution"])["body"]
        assert recovered["status"] == "succeeded" and recovered["error"] is None
        assert runtime.read(saved_request(corrected))["value"] == tagged(expected)
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert len(execution_rows(runtime)) == 2 and sink.read_bytes() == b"preimage"
        before_close = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        calls = observe_leaves(runtime, monkeypatch)
        assert database_rows(runtime) == before_close
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert runtime.inspect(corrected["refs"]["execution"])["body"] == recovered
        assert runtime.read(saved_request(failed_receipt))["error"]["code"] == "execution_unsuccessful"
        assert runtime.read(saved_request(corrected))["value"] == tagged(expected)
        assert runtime.invoke(failed_command) == failed_receipt
        assert runtime.invoke(corrected_command) == corrected
        assert calls == [] and database_rows(runtime) == before_close and sink.read_bytes() == b"preimage"
