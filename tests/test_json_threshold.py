"""Literal oracles and installed-wheel workflows across real persistence boundaries."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import uuid

import pytest

from plaina import json_threshold, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
DOCUMENT = '[{"id":"a","n":2},{"id":"b","n":1},{"id":"a","n":2}]'
ROWS = [{"id": "a", "n": 2}, {"id": "b", "n": 1}, {"id": "a", "n": 2}]
SELECTED = [{"id": "a", "n": 2}, {"id": "a", "n": 2}]
ENCODED = '[{"id":"a","n":2},{"id":"a","n":2}]'
MESSAGE = "Literal JSON threshold rejected the request"


def run_process(args, cwd, env=None):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Build without mutating the checkout or installing into the shared cache."""
    scratch = tmp_path_factory.mktemp("threshold-wheel")
    source = scratch / "source"
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "MANIFEST.in"):
        shutil.copy2(ROOT / name, source / name)
    shutil.copytree(ROOT / "src", source / "src",
                    ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"))
    wheels, target = scratch / "wheels", scratch / "target"
    run_process([sys.executable, "-I", "-m", "pip", "wheel", "--no-index", "--no-deps",
        "--no-build-isolation", "--wheel-dir", wheels, source], scratch)
    wheel, = wheels.glob("*.whl")
    run_process([sys.executable, "-I", "-m", "pip", "install", "--no-index", "--no-deps",
                 "--no-compile", "--target", target, wheel], scratch)
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    env = {**os.environ, "PYTHONPATH": str(target), "PYTHONDONTWRITEBYTECODE": "1"}
    probe = run_process([sys.executable, "-B", "-c", '''
import hashlib, json
from pathlib import Path
from plaina import json_threshold, node_library, text
from plaina.runtime import open_workspace
with open_workspace("probe-workspace") as runtime:
    print(json.dumps({"artifact": runtime.describe()["artifact_sha256"], "modules": {
        module.__name__: {"file": module.__file__,
            "sha256": hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()}
        for module in (json_threshold, node_library, text)}}))
'''], scratch, env)
    evidence = json.loads(probe)
    assert evidence["artifact"] == artifact
    # Candidate bytes are read independently, not from wheel RECORD or build output.
    for name, module in evidence["modules"].items():
        candidate = ROOT / "src" / "plaina" / (name.rsplit(".", 1)[1] + ".py")
        assert Path(module["file"]).is_relative_to(target)
        assert module["sha256"] == hashlib.sha256(candidate.read_bytes()).hexdigest()
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    # Behavioral tests themselves must also consume an installed exact candidate.
    assert not Path(json_threshold.__file__).is_relative_to(ROOT / "src")
    for module in (json_threshold, node_library, importlib.import_module("plaina.text")):
        assert Path(module.__file__).read_bytes() == (
            ROOT / "src" / "plaina" / Path(module.__file__).name).read_bytes()
    with open_workspace(scratch / "current-host") as runtime:
        assert runtime.describe()["artifact_sha256"] is not None
    return evidence


def tagged(value):
    return {"kind": "json", "value": value}


def command(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None
    return receipt


def publish_code(runtime, root, module=None, *, name=None, content=None):
    data = Path(module.__file__).read_bytes() if module else content
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": name or Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}, file, data


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": edits})["refs"]


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def submit_args(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": inputs or {}, "parent": None}


def output_request(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM executions").fetchone()[0]


def database_image(runtime):
    """Read every table, schema and cell via an independent SQLite connection."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return tuple(db.iterdump())


def preserve_preimage(runtime, before):
    # Authored edits append/change owned records. Every original immutable revision,
    # code body, source capture and receipt must remain byte-for-byte readable.
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        after = {table: db.execute('SELECT * FROM "' + table + '"').fetchall()
                 for table in before}
    for table, rows in before.items():
        assert all(row in after[table] for row in rows), table


def immutable_preimage(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return {table: db.execute('SELECT * FROM "' + table + '"').fetchall()
                for table in ("revisions", "code", "source_bodies", "source_captures", "receipts")}


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Literal records"})["refs"]["composition"]
        captured, _, _ = publish_code(runtime, root, json_threshold)
        yield runtime, root, captured


def text(value):
    return {"kind": "text", "value": value}


def operands(values, path, threshold, relation):
    return {"input": tagged(values), "path": tagged(path),
            "threshold": tagged(threshold), "relation": text(relation)}


def captured_text_sources(runtime, observation, literal):
    """Check a generated capture identity against independently known bytes."""
    assert len(observation["sources"]) == 1
    ref = observation["sources"][0]["ref"]
    digest = hashlib.sha256(literal.encode("utf-8")).hexdigest()
    expected = {"kind": "capture", "ref": ref, "revision": digest,
                "sha256": digest, "encoding": "utf-8"}
    assert observation == {"value": text(literal), "sources": [expected]}
    assert runtime.inspect(ref)["revision"] == digest
    assert runtime.read({"kind": "capture", "capture": ref}) == observation
    return [expected]


def expected_consumed_inputs(runtime, execution, inputs):
    relation_sources = captured_text_sources(runtime, execution["inputs"]["relation"],
                                             inputs["relation"]["value"])
    return {name: {"value": value, "sources": relation_sources if name == "relation" else []}
            for name, value in inputs.items()}


def refuses(values, path, threshold, relation, code):
    with pytest.raises(ApiError) as failure:
        json_threshold.threshold_values(values, path, threshold, relation)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


@pytest.mark.parametrize("values,path,threshold,relation,expected", [
    ([{"n": 2}, {"n": 1}, {"n": 2}], ["n"], 2, "ge", [{"n": 2}, {"n": 2}]),
    (ROWS, ["n"], 2, "lt", [{"id": "b", "n": 1}]),
    (ROWS, ["n"], 2, "le", ROWS),
    (ROWS, ["n"], 2, "gt", []),
    (ROWS, ["n"], 2, "ge", SELECTED),
    ([], ["absent", 0], 1, "ge", []),
    ([2, 1.0, 2.0, -1], [], 2.0, "le", [2, 1.0, 2.0, -1]),
    ([0.0, -0.0, 0, 1], [], -0.0, "ge", [0.0, -0.0, 0, 1]),
    ([0.0, -0.0, 0, 1], [], 0, "gt", [1]),
    ([0.0, -0.0, 0, -1], [], 0.0, "lt", [-1]),
    ([0.0, -0.0, 0, 1], [], -0.0, "le", [0.0, -0.0, 0]),
    ([2**200 - 1, 2**200, 2**200 + 1], [], 2**200, "lt", [2**200 - 1]),
    ([2**200 - 1, 2**200, 2**200 + 1], [], 2**200, "gt", [2**200 + 1]),
    ([2**200 - 1, 2**200, 2**200 + 1], [], float(2**200), "gt", [2**200 + 1]),
    ([1e308, 10**400], [], 1e308, "gt", [10**400]),
    (["\u00e9", "a", "\U0001f680", "e\u0301", "A", ""], [], "e\u0301", "gt", ["\u00e9", "\U0001f680"]),
    (["\u00e9", "a", "\U0001f680", "e\u0301", "A", ""], [], "e\u0301", "le", ["a", "e\u0301", "A", ""]),
    (["\U00010000", "\ue000"], [], "\ue000", "gt", ["\U00010000"]),
    (["", "a", "A"], [], "", "ge", ["", "a", "A"]),
    ([{"__proto__": {"a.b/c": [{"": 2}]}, "keep": [None, False]}],
     ["__proto__", "a.b/c", 0, ""], 1, "gt",
     [{"__proto__": {"a.b/c": [{"": 2}]}, "keep": [None, False]}]),
    ([{"0": 3}, {"0": 1}], ["0"], 2, "gt", [{"0": 3}]),
    ([["b", 2], ["a", 1]], [1], 1, "ge", [["b", 2], ["a", 1]]),
])
def test_literal_results_and_detachment(values, path, threshold, relation, expected):
    before = encode_json([values, path, threshold, relation])
    result = json_threshold.threshold_values(values, path, threshold, relation)
    # Encoding distinguishes int/float and both signs of floating zero.
    assert encode_json(result) == encode_json(expected)
    assert encode_json([values, path, threshold, relation]) == before
    if result and type(result[0]) is dict:
        result[0]["extra"] = "changed"
        assert encode_json([values, path, threshold, relation]) == before


def test_duplicate_nested_rows_are_independently_detached():
    row = {"n": 2, "data": [{"kind": "ref", "value": {"object": "absent"}}]}
    result = json_threshold.threshold_values([row, row], ["n"], 2, "ge")
    assert result == [
        {"n": 2, "data": [{"kind": "ref", "value": {"object": "absent"}}]},
        {"n": 2, "data": [{"kind": "ref", "value": {"object": "absent"}}]},
    ]
    result[0]["data"][0]["value"]["object"] = "edited"
    assert result[1]["data"][0]["value"]["object"] == "absent"
    assert row["data"][0]["value"]["object"] == "absent"


@pytest.mark.parametrize("values,path,threshold,relation,code", [
    ((), [], 1, "ge", "invalid_command"), ([], (), 1, "ge", "invalid_command"),
    *[([], [part], 1, "ge", "invalid_command") for part in (True, False, -1, 0.0, None, [], {})],
    *[([], [], value, "ge", "invalid_command") for value in (None, True, False, [], {}, b"1")],
    *[([], [], 1, relation, "invalid_command") for relation in (None, 1, True, [], {}, "eq", "GE", ">=", "ge ", "")],
    *[([{"n": 2}, {"n": key}], ["n"], 2, "ge", "invalid_selection")
      for key in (None, True, False, "2", [], {})],
    ([{"n": "b"}, {"n": 2}], ["n"], "a", "ge", "invalid_selection"),
    ([{"n": 2}, {}], ["n"], 2, "ge", "invalid_selection"),
    ([[2], []], [0], 2, "ge", "invalid_selection"),
    ([[2]], ["0"], 2, "ge", "invalid_selection"),
    ([{"0": 2}], [0], 2, "ge", "invalid_selection"),
    ([{"n": None}], ["n", "x"], 2, "ge", "invalid_selection"),
    ([{"n": 2}, {"n": 2, "unused": float("nan")}], ["n"], 2, "ge", "invalid_command"),
    *[([], [], value, "ge", "invalid_command") for value in (float("nan"), float("inf"), -float("inf"))],
    ([{1: 2}], [], 1, "lt", "invalid_command"),
    ([{"n": 2, "unused": b"private"}], ["n"], 1, "lt", "invalid_command"),
    ([], ["\ud800"], 1, "ge", "invalid_utf8"),
    ([], [], "\udfff", "ge", "invalid_utf8"),
    ([], [], 1, "\ud800", "invalid_utf8"),
    ([{}, {"unused": "\ud800"}], ["missing"], 1, "ge", "invalid_utf8"),
    ([{"n": 2, "\ud800": "unused"}], ["n"], 1, "lt", "invalid_utf8"),
    ([1] * 1025, [], 1, "ge", "size_limit"),
    ([], [0] * 33, 1, "ge", "size_limit"),
    ([], [2**256], 1, "ge", "size_limit"),
    pytest.param([], [], 10**5000, "ge", "size_limit", id="integer-conversion-limit"),
])
def test_atomic_payload_free_refusals(values, path, threshold, relation, code):
    refuses(values, path, threshold, relation, code)


@pytest.mark.parametrize("kind,value", [(list, []), (dict, {}), (str, "x"), (int, 1), (float, 1.0)])
def test_subclasses_refused_in_every_applicable_role(kind, value):
    subclass = type("Subclass", (kind,), {})
    operand = subclass(value)
    refuses([{"n": 2, "unused": operand}], ["n"], 1, "lt", "invalid_command")
    if kind is list:
        refuses(operand, [], 1, "ge", "invalid_command")
        refuses([], operand, 1, "ge", "invalid_command")
    if kind in (str, int, float):
        refuses([], [], operand, "ge", "invalid_command")
        refuses([], [operand], 1, "ge", "invalid_command")
    if kind is str:
        refuses([], [], 1, subclass("ge"), "invalid_command")
        refuses([{operand: 2}], [], 1, "ge", "invalid_command")


def test_cycles_and_combined_budget_precede_selection():
    cycle = []
    cycle.append(cycle)
    refuses([{}, {"unused": cycle}], ["missing"], 1, "ge", "invalid_command")
    refuses(["x" * 32768], [], "x" * 32768, "ge", "size_limit")
    refuses([{}, {"unused": "x" * 65536}], ["missing"], 1, "ge", "size_limit")


def test_inclusive_row_path_integer_and_byte_limits():
    assert json_threshold.threshold_values([1] * 1024, [], 1, "ge") == [1] * 1024
    assert json_threshold.threshold_values([], [0] * 32, 1, "ge") == []
    assert json_threshold.threshold_values([], [2**256 - 1], 1, "ge") == []
    refuses([[1]], [2**256 - 1], 1, "ge", "invalid_selection")
    base = len(encode_json({"values": [""], "path": [], "threshold": "", "relation": "ge"}))
    values = ["\u00e9" + "x" * (65536 - base - 2)]
    assert len(encode_json({"values": values, "path": [], "threshold": "", "relation": "ge"})) == 65536
    assert json_threshold.threshold_values(values, [], "", "ge") == values
    refuses([values[0] + "x"], [], "", "ge", "size_limit")


def test_inclusive_depth_and_value_limits():
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert json_threshold.threshold_values([nested], [0] * 14, 0, "ge") == [nested]
    refuses([[nested]], [0] * 15, 0, "ge", "size_limit")
    # Combined request: root + four keys + two arrays + two scalars + row + index.
    values = [[0] * 16373]
    assert json_threshold.threshold_values(values, [0], 0, "ge") == values
    refuses([[0] * 16374], [0], 0, "ge", "size_limit")


def test_definition_is_detached_and_uses_existing_ports_without_work(host):
    runtime, _, captured = host
    before = database_image(runtime)
    original = deepcopy(captured)
    body = json_threshold.threshold_definition(captured)
    generic = node_library.node_definition(captured, "encode_json")
    json_schema, text_schema = generic["ports"][0]["type"], generic["ports"][-1]["type"]
    assert body["ports"] == [
        *[{"id": name, "direction": "in", "type": schema, "cardinality": "one", "mode": "value"}
          for name, schema in (("input", json_schema), ("path", json_schema),
                               ("threshold", json_schema), ("relation", text_schema))],
        generic["ports"][-2], {**generic["ports"][-1], "type": json_schema}]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**captured, "entrypoint": "execute_threshold"}}
    untouched = deepcopy(body)
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert json_threshold.threshold_definition(captured) == untouched
    assert captured == original
    assert database_image(runtime) == before


def set_text(runtime, node, document):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": document}})


def build_workflow(runtime, root, sink_path):
    records = {name: publish_code(runtime, root, module) for name, module in (
        ("threshold", json_threshold), ("library", node_library),
        ("text", importlib.import_module("plaina.text")))}
    definitions = {
        "text": put(runtime, text_definition(records["text"][0])),
        "decode": put(runtime, node_library.node_definition(records["library"][0], "decode_json")),
        "threshold": put(runtime, json_threshold.threshold_definition(records["threshold"][0])),
        "encode": put(runtime, node_library.node_definition(records["library"][0], "encode_json")),
    }
    sink_code, sink_file, sink_data = publish_code(runtime, root, name="sink.py", content=b'''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''')
    sink = node_library.node_definition(sink_code, "encode_json")
    sink["ports"][0]["type"] = deepcopy(sink["ports"][-1]["type"])
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink["implementation"]["code"]["entrypoint"] = "execute"
    definitions["sink"] = put(runtime, sink)
    records["sink"] = sink_code, sink_file, sink_data
    refs = edit(runtime, root, [
        add("text", definitions["text"], state={"text": DOCUMENT}),
        add("decode", definitions["decode"]),
        add("threshold", definitions["threshold"], {"path": tagged(["n"]), "threshold": tagged(2), "relation": text("ge")}),
        add("encode", definitions["encode"]), add("sink", definitions["sink"], {"sink": str(sink_path)}),
        wire("text", "decode"), wire("decode", "threshold"),
        wire("threshold", "encode"), wire("encode", "sink")])
    return refs, definitions, records


def assert_source_bytes(runtime, records):
    for code, file, data in records.values():
        metadata = runtime.inspect(file)["body"]
        current_path = runtime.workspace.path / ".plaina" / "files" / metadata["path"]
        assert current_path.read_bytes() == data
        retained = runtime.read({"kind": "capture", "capture": code["source"]})
        assert retained["value"] == {"kind": "text", "value": data.decode("utf-8")}
        assert hashlib.sha256(retained["value"]["value"].encode("utf-8")).hexdigest() == code["sha256"]
        assert retained["sources"][0]["revision"] == runtime.inspect(code["source"])["revision"]


def test_editable_workflow_retains_exact_evidence_across_reopen(tmp_path, monkeypatch):
    workspace, sink_path = tmp_path / "workspace", tmp_path / "sink.json"
    sink_path.write_bytes(b"scratch-preimage\n")
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Select records"})["refs"]["composition"]
        original_db = database_image(runtime)
        original_rows = immutable_preimage(runtime)
        refs, definitions, records = build_workflow(runtime, root, sink_path)
        assert original_db
        preserve_preimage(runtime, original_rows)
        assert execution_count(runtime) == 0
        assert_source_bytes(runtime, records)
        before = database_image(runtime)
        state_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        sources = [{"kind": "state", "ref": refs["text"], "revision": state_revision},
                   {"kind": "definition", **definitions["text"]},
                   {"kind": "definition", **definitions["decode"]}]
        for _ in range(2):
            assert runtime.evaluate({"node": refs["threshold"], "port": "value"}) == {
                "value": tagged(SELECTED), "sources": sources + [{"kind": "definition", **definitions["threshold"]}]}
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
                "kind": "text", "value": ENCODED}
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert database_image(runtime) == before
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        args = submit_args(runtime, refs["threshold"])
        receipt = command(runtime, "execution.submit", args, "original-threshold")
        request = output_request(receipt)
        saved = runtime.read(request)
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["dispatch"] == "not_dispatched"
        assert execution["definition"] == definitions["threshold"]
        relation_sources = captured_text_sources(runtime, execution["inputs"]["relation"], "ge")
        assert execution["inputs"] == {
            "input": {"value": tagged(ROWS), "sources": sources},
            "path": {"value": tagged(["n"]), "sources": []},
            "threshold": {"value": tagged(2), "sources": []},
            "relation": {"value": text("ge"), "sources": relation_sources}}
        assert execution["outputs"] == {"value": saved}
        assert saved == {"value": tagged(SELECTED),
                         "sources": sources + relation_sources + [{"kind": "definition", **definitions["threshold"]}]}
        assert execution_count(runtime) == 1
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        for key in ("text", "decode", "threshold", "encode"):
            body = runtime.inspect(definitions[key]["ref"])
            assert body["revision"] == definitions[key]["revision"]
            record = records["library" if key in ("decode", "encode") else key]
            assert body["body"]["implementation"]["code"]["source"] == record[0]["source"]
        retained_rows = immutable_preimage(runtime)
        set_text(runtime, refs["text"], '[{"id":"b","n":3,"extra":[null,{"n":3}]}]')
        new_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        assert new_revision != state_revision
        edited = database_image(runtime)
        fresh = runtime.evaluate({"node": refs["threshold"], "port": "value"})
        assert fresh["value"] == tagged([{"id": "b", "n": 3, "extra": [None, {"n": 3}]}])
        assert fresh["sources"][0] == {"kind": "state", "ref": refs["text"], "revision": new_revision}
        assert database_image(runtime) == edited
        second = command(runtime, "execution.submit", args, "changed-threshold")
        second_execution = runtime.inspect(second["refs"]["execution"])["body"]
        second_sources = captured_text_sources(runtime, second_execution["inputs"]["relation"], "ge")
        assert runtime.read(output_request(second)) == {
            "value": fresh["value"], "sources": fresh["sources"][:-1] + second_sources + fresh["sources"][-1:]}
        assert execution_count(runtime) == 2
        assert runtime.read(request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        preserve_preimage(runtime, retained_rows)
        assert_source_bytes(runtime, records)
    with open_workspace(workspace) as runtime:
        before = database_image(runtime)
        calls = []
        original_leaf = runtime._leaf
        original_read = runtime.sources.read

        def counted_leaf(*args, **kwargs):
            calls.append("leaf")
            return original_leaf(*args, **kwargs)

        def counted_read(*args, **kwargs):
            calls.append("source")
            return original_read(*args, **kwargs)

        monkeypatch.setattr(runtime, "_leaf", counted_leaf)
        monkeypatch.setattr(runtime.sources, "read", counted_read)
        for _ in range(2):
            assert runtime.read(request) == saved
            assert command(runtime, "execution.submit", args, "original-threshold") == receipt
        conflict = runtime.invoke({"id": "original-threshold", "op": "execution.submit",
            "args": {**args, "inputs": {"threshold": tagged(1)}}})
        assert conflict["error"]["code"] == "command_conflict"
        assert calls == []
        assert database_image(runtime) == before
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert execution_count(runtime) == 2
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        assert_source_bytes(runtime, records)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '[{"extra":[null,{"n":3}],"id":"b","n":3}]'}
        assert "leaf" in calls
        # Only an explicit consumer action may change the scratch sink.
        command(runtime, "execution.submit", submit_args(runtime, refs["sink"]), "write-sink")
        assert sink_path.read_bytes() == b'scratch-preimage\n[{"extra":[null,{"n":3}],"id":"b","n":3}]'
        assert execution_count(runtime) == 3


@pytest.mark.parametrize("values,path,threshold,relation,expected", [
    ([2**200 - 1, 2**200, 2**200 + 1], [], 2**200, "gt", [2**200 + 1]),
    ([2, 1.0, 2.0], [], 2, "ge", [2, 2.0]),
    ([0.0, -0.0, 0, 1], [], 0.0, "le", [0.0, -0.0, 0]),
    (["\u00e9", "e\u0301", "A"], [], "\u00e9", "lt", ["e\u0301", "A"]),
])
def test_retained_literal_comparison_results(host, values, path, threshold, relation, expected):
    runtime, root, captured = host
    definition = put(runtime, json_threshold.threshold_definition(captured))
    node = edit(runtime, root, [add("threshold", definition)])["threshold"]
    inputs = operands(values, path, threshold, relation)
    receipt = command(runtime, "execution.submit", submit_args(runtime, node, inputs))
    assert encode_json(runtime.read(output_request(receipt))["value"]) == encode_json(tagged(expected))
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["definition"] == definition
    assert json.dumps(execution["inputs"], sort_keys=True) == json.dumps(
        expected_consumed_inputs(runtime, execution, inputs), sort_keys=True)
    assert execution_count(runtime) == 1


@pytest.mark.parametrize("inputs,code", [
    ({}, "missing_port"),
    ({"input": tagged([]), "path": tagged([]), "threshold": tagged(1)}, "missing_port"),
    ({**operands([], [], 1, "ge"), "input": text("[]")}, "invalid_command"),
    ({**operands([], [], 1, "ge"), "path": text("[]")}, "invalid_command"),
    ({**operands([], [], 1, "ge"), "threshold": text("1")}, "invalid_command"),
    ({**operands([], [], 1, "ge"), "relation": tagged("ge")}, "invalid_command"),
])
def test_missing_or_wrongly_tagged_inputs_are_not_admitted(host, inputs, code):
    runtime, root, captured = host
    definition = put(runtime, json_threshold.threshold_definition(captured))
    node = edit(runtime, root, [add("threshold", definition)])["threshold"]
    before = immutable_preimage(runtime)
    receipt = runtime.invoke({"id": "refused", "op": "execution.submit",
                              "args": submit_args(runtime, node, inputs)})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == code
    assert receipt["refs"] == {}
    assert execution_count(runtime) == 0
    preserve_preimage(runtime, before)


@pytest.mark.parametrize("values,path,threshold,relation,code", [
    ([], [True], 1, "ge", "invalid_command"),
    ([], [], True, "ge", "invalid_command"),
    ([], [], 1, "eq", "invalid_command"),
    ([{"n": 2}, {}], ["n"], 2, "ge", "invalid_selection"),
    ([{"n": 2}, {"n": "3"}], ["n"], 2, "ge", "invalid_selection"),
    ([{"n": 2}, {"n": []}], ["n"], 2, "ge", "invalid_selection"),
    ([{"n": 2, "unused": "x" * 65536}], ["n"], 2, "ge", "size_limit"),
    ([1] * 1025, [], 1, "ge", "size_limit"),
    ([[0] * 16374], [0], 0, "ge", "size_limit"),
])
def test_leaf_failures_are_retained_and_corrected_by_fresh_commands(host, values, path, threshold, relation, code):
    runtime, root, captured = host
    definition = put(runtime, json_threshold.threshold_definition(captured))
    node = edit(runtime, root, [add("threshold", definition)])["threshold"]
    inputs = operands(values, path, threshold, relation)
    receipt = command(runtime, "execution.submit", submit_args(runtime, node, inputs), "failed-threshold")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
    assert failed["inputs"] == expected_consumed_inputs(runtime, failed, inputs)
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    recovered = command(runtime, "execution.submit", submit_args(
        runtime, node, operands(ROWS, ["n"], 2, "ge")), "recovered-threshold")
    assert runtime.read(output_request(recovered))["value"] == tagged(SELECTED)
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert reopened.read(output_request(recovered))["value"] == tagged(SELECTED)
        assert execution_count(reopened) == 2


def test_edit_producer_and_path_to_correct_failure_without_rewriting_history(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink"
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Correct selection"})["refs"]["composition"]
        refs, _, _ = build_workflow(runtime, root, sink)
        set_text(runtime, refs["text"], '[{"n":2},{}]')
        args = submit_args(runtime, refs["threshold"])
        receipt = command(runtime, "execution.submit", args, "bad-later-record")
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_selection"
        assert failed["inputs"]["input"]["value"] == tagged([{"n": 2}, {}])
        set_text(runtime, refs["text"], '[{"score":3,"id":"fixed"}]')
        edit(runtime, root, [{"kind": "settings", "child": "threshold", "settings": {
            "path": tagged(["score"]), "threshold": tagged(2), "relation": text("ge")}}])
        recovered = command(runtime, "execution.submit", args, "fixed-producer-path")
        assert runtime.read(output_request(recovered))["value"] == tagged([{"score": 3, "id": "fixed"}])
    with open_workspace(workspace) as runtime:
        before = database_image(runtime)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert command(runtime, "execution.submit", args, "bad-later-record") == receipt
        assert runtime.read(output_request(recovered))["value"] == tagged([{"score": 3, "id": "fixed"}])
        assert database_image(runtime) == before
        assert execution_count(runtime) == 2
        assert not sink.exists()


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_source_and_artifact_validation_remain_enforced(host, field, code):
    runtime, _, captured = host
    body = json_threshold.threshold_definition(captured)
    body["implementation"]["code"][field] = "b" * 64
    receipt = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {"body": body}})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == code
    assert execution_count(runtime) == 0


def test_documented_composition_and_correction_is_executable(tmp_path):
    section = (ROOT / "docs" / "json-threshold.md").read_text(encoding="utf-8").split(
        "<!-- threshold-example -->")[1]
    example = section.split("```python\n")[1].split("```")[0]
    env = {**os.environ, "PYTHONPATH": str(Path(json_threshold.__file__).parent.parent)}
    run_process([sys.executable, "-B", "-c", example], tmp_path, env)
