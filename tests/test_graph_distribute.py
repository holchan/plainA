"""Selected-origin spacing and installed retained workflow evidence."""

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
import plaina.graph_distribute as distribution
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.graph_clipboard import GRAPH_LIMITS, MAX_NODES, MAX_EDGES, MAX_PORTS
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
MESSAGE = "Graph distribution request rejected"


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
    scratch = tmp_path_factory.mktemp("graph-distribute-wheel")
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
        for name in ("graph_distribute.py", "node_library.py", "graph_clipboard.py"):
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
            assert (Path(distribution.__file__).parent / relative).read_bytes() == candidate_path.read_bytes()
            assert (target / "plaina" / relative).read_bytes() == candidate_path.read_bytes()
    environment = {**os.environ, "PYTHONPATH": str(target), "PYTHONDONTWRITEBYTECODE": "1"}
    probe = run_process(["-c", """
import json
from pathlib import Path
import plaina.graph_distribute as distribution
from plaina.runtime import open_workspace
with open_workspace('probe-workspace') as runtime:
    print(json.dumps({'artifact': runtime.describe()['artifact_sha256'],
                      'module': str(Path(distribution.__file__).resolve())}))
"""], scratch, environment)
    identity = json.loads(probe)
    assert identity["artifact"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert Path(identity["module"]) == (target / "plaina/graph_distribute.py").resolve()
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
    digest = hashlib.sha256(data).hexdigest()
    assert runtime.read({"kind": "capture", "capture": capture}) == {
        "value": {"kind": "text", "value": data.decode("utf-8")},
        "sources": [{"kind": "capture", "ref": capture, "revision": digest,
                     "sha256": digest, "encoding": "utf-8"}]}
    assert runtime.inspect(capture)["revision"] == digest
    return {"source": capture, "sha256": digest,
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


def node(identity, x, y=7):
    return {"id": identity, "label": identity, "x": x, "y": y, "ports": [
        {"id": "in", "label": "Input", "direction": "in"},
        {"id": "out", "label": "Output", "direction": "out"}],
        "metadata": {"width": 100, "$ref": {"object": "never-read"}}}


def graph():
    return {"nodes": [node("c", 30, -0.0), node("a", 0, 1), node("b", 4, 2), node("u", 99, 3)],
            "edges": [{"id": "edge", "source": {"node": "c", "port": "out", "extra": [True]},
                       "target": {"node": "b", "port": "in"}, "metadata": [None, False]}],
            "name": "Saved presentation", "metadata": {"zoom": 1.25}}


def supplied(selected=None, axis="x"):
    return {"graph": graph(), "selected_node_ids": ["b", "c", "a"] if selected is None else selected,
            "axis": axis}


def expected_graph():
    # Literal oracle: all unrelated data, stored order, ports and edge endpoints.
    return {"nodes": [node("c", 30, -0.0), node("a", 0, 1), node("b", 15, 2), node("u", 99, 3)],
            "edges": [{"id": "edge", "source": {"node": "c", "port": "out", "extra": [True]},
                       "target": {"node": "b", "port": "in"}, "metadata": [None, False]}],
            "name": "Saved presentation", "metadata": {"zoom": 1.25}}


def call(value):
    return distribution.execute_distribute(None, {"request": {"value": tagged(value), "sources": []}})


def refuse(value, code):
    with pytest.raises(ApiError) as caught:
        call(value)
    assert caught.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_literal_spacing_preserves_every_other_field_and_detaches_aliases():
    original = graph()
    shared = {"values": [0, 0.0, -0.0, False, None], "$ref": "opaque"}
    original["metadata"] = [shared, shared]
    expected = expected_graph()
    expected["metadata"] = deepcopy(original["metadata"])
    before = deepcopy(original)
    result = distribution.distribute_origins(original, ["b", "c", "a"], "x")
    assert result == expected and original == before
    assert math.copysign(1, result["nodes"][0]["y"]) == -1
    assert [type(x) for x in result["metadata"][0]["values"]] == [int, float, float, bool, type(None)]
    result["metadata"][0]["values"].append("caller")
    result["nodes"][0]["ports"].clear()
    assert original == before and result["metadata"][1] == shared
    independent = distribution.distribute_origins(original, ["b", "c", "a"], "x")
    original["metadata"][0]["values"].clear()
    assert independent == expected


def test_y_spacing_stable_ties_endpoints_and_validated_noops():
    value = graph()
    value["nodes"] = [node("z", 6, 0.0), node("a", 4, -0.0), node("m", 8, 2), node("b", 9, 12)]
    value["edges"] = []
    result = distribution.distribute_origins(value, ["b", "m", "a", "z"], "y")
    assert result["nodes"] == [node("z", 6, 0.0), node("a", 4, 4), node("m", 8, 8), node("b", 9, 12)]
    assert type(result["nodes"][0]["y"]) is float
    assert type(result["nodes"][-1]["y"]) is int
    for selection in ([], ["a"], ["b", "c"]):
        result = distribution.distribute_origins(graph(), selection, "x")
        assert result == graph() and result is not value
    value = {"nodes": [node("a", -1e9), node("b", 0), node("c", 1e9)], "edges": []}
    assert distribution.distribute_origins(value, ["c", "a", "b"], "x") == value
    value["nodes"] = [node("a", 0), node("b", 0), node("c", 0), node("d", 1)]
    assert [n["x"] for n in distribution.distribute_origins(value, ["d", "c", "b", "a"], "x")["nodes"]] == [0, 1/3, 2/3, 1]


def test_complete_graph_axis_and_selection_validation():
    for selected in (["missing"], ["a", "a"], ["a", 1], [""], [True], {}, None, ["a"] * 1001):
        refuse({**supplied(), "selected_node_ids": selected}, "invalid_selection")
    for axis in ("X", "z", "", None, True, [], {}):
        refuse(supplied(axis=axis), "invalid_command")
    for value in (None, [], {}, {**supplied(), "extra": 1}, {"graph": graph(), "axis": "x"}):
        refuse(value, "invalid_command")
    invalid_graphs = []
    for key, value in (("x", True), ("x", 1_000_000_001), ("y", -1_000_000_001),
                       ("label", None), ("id", "bad\n"), ("id", "é" * 129),
                       ("ports", [{"id": "p", "label": "p", "direction": "both"}])):
        candidate = graph()
        candidate["nodes"][-1][key] = value
        invalid_graphs.append(candidate)
    candidate = graph()
    candidate["nodes"].append(node("a", 20))
    invalid_graphs.append(candidate)
    candidate = graph()
    candidate["edges"][0]["target"]["port"] = "out"
    invalid_graphs.append(candidate)
    for candidate in invalid_graphs:
        refuse({"graph": candidate, "selected_node_ids": [], "axis": "x"}, "invalid_command")


def nested(levels):
    value = None
    for _ in range(levels):
        value = [value]
    return value


def test_later_unselected_data_is_validated_before_selection():
    class Array(list):
        pass
    class Number(int):
        pass
    class Text(str):
        pass
    cycle = []
    cycle.append(cycle)
    for bad, code in ((cycle, "invalid_command"), (Array(), "invalid_command"),
                      (Number(2), "invalid_command"), (Text("x"), "invalid_command"),
                      (object(), "invalid_command"), ({1: 2}, "invalid_command"),
                      ((1, 2), "invalid_command"), (float("inf"), "invalid_command"),
                      (float("nan"), "invalid_command"), ("\udfff", "invalid_utf8"),
                      ({"\ud800": None}, "invalid_utf8")):
        value = supplied(selected=["unknown"])
        value["graph"]["nodes"][-1]["later"] = bad
        refuse(value, code)
    for inputs in (None, {}, {"request": None}, {"request": {"value": tagged(supplied()), "extra": 1}, "other": {}},
                   {"request": {"value": {"kind": "text", "value": "private"}}},
                   {"request": {"value": {**tagged(supplied()), "extra": "private"}}}):
        with pytest.raises(ApiError) as caught:
            distribution.execute_distribute(None, inputs)
        assert caught.value.error == {"code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}


def test_exact_graph_collection_limits_and_one_over():
    value = {"graph": {"nodes": [node(str(i), i) for i in range(MAX_NODES)], "edges": []},
             "selected_node_ids": [str(i) for i in range(MAX_NODES)], "axis": "x"}
    assert call(value)["value"]["value"] == value["graph"]
    value["graph"]["nodes"].append(node("extra", 0))
    refuse(value, "size_limit")
    value = supplied(selected=[])
    value["graph"]["nodes"][0]["ports"] = [
        {"id": str(i), "label": "", "direction": "out"} for i in range(MAX_PORTS)]
    value["graph"]["edges"][0]["source"]["port"] = "0"
    assert call(value)["value"]["value"] == value["graph"]
    value["graph"]["nodes"][0]["ports"].append({"id": "extra", "label": "", "direction": "out"})
    refuse(value, "invalid_command")
    # Minimal real endpoints keep 5000 edges within the independent 100000-value budget.
    value = {"graph": {"nodes": [node("a", 0)], "edges": [
        {"id": str(i), "source": {"node": "a", "port": "out"},
         "target": {"node": "a", "port": "in"}} for i in range(MAX_EDGES)]},
        "selected_node_ids": [], "axis": "x"}
    assert call(value)["value"]["value"] == value["graph"]
    value["graph"]["edges"].append({"id": "extra", "source": {"node": "a", "port": "out"},
                                    "target": {"node": "a", "port": "in"}})
    refuse(value, "size_limit")


def test_exact_complete_tagged_bytes_depth_and_value_occurrences():
    assert (GRAPH_LIMITS.max_bytes, GRAPH_LIMITS.max_depth, GRAPH_LIMITS.max_values) == (1048576, 32, 100000)
    value = {"graph": {"nodes": [], "edges": [], "padding": ""}, "selected_node_ids": [], "axis": "x"}
    overhead = len(json.dumps(tagged(value), ensure_ascii=False, separators=(",", ":")).encode())
    # Escaped quotes occupy two bytes, while é occupies two UTF-8 bytes.
    available = 1048576 - overhead
    value["graph"]["padding"] = '"é' * (available // 4) + "x" * (available % 4)
    assert len(json.dumps(tagged(value), ensure_ascii=False, separators=(",", ":")).encode()) == 1048576
    assert call(value)["value"] == tagged(value["graph"])
    value["graph"]["padding"] += "x"
    refuse(value, "size_limit")
    value = {"graph": {"nodes": [], "edges": [], "padding": nested(29)}, "selected_node_ids": [], "axis": "x"}
    assert call(value)["value"] == tagged(value["graph"])  # envelope/request/graph + 29 arrays = 32
    value["graph"]["padding"] = nested(30)
    refuse(value, "size_limit")
    # Envelope 5 + request keys 3/axis value 1 + graph 7 + selection list 1 = 17.
    value = {"graph": {"nodes": [], "edges": [], "padding": [None] * 99983}, "selected_node_ids": [], "axis": "x"}
    assert call(value)["value"] == tagged(value["graph"])
    value["graph"]["padding"].append(None)
    refuse(value, "size_limit")


def test_complete_tagged_result_budget_includes_coordinate_growth():
    value = {"graph": {"nodes": [node(str(i), 0 if i < 15 else 1) for i in range(16)],
                       "edges": [], "padding": ""},
             "selected_node_ids": [str(i) for i in range(16)], "axis": "x"}
    # Independent literal coordinates for 15 intervals; endpoints stay integers.
    expected = deepcopy(value["graph"])
    positions = [0, 1/15, 2/15, 3/15, 4/15, 5/15, 6/15, 7/15,
                 8/15, 9/15, 10/15, 11/15, 12/15, 13/15, 14/15, 1]
    for record, coordinate in zip(expected["nodes"], positions, strict=True):
        record["x"] = coordinate
    def size(payload):
        return len(json.dumps(tagged(payload), ensure_ascii=False, separators=(",", ":")).encode())
    assert size(expected) > size(value)
    padding = "x" * (1048576 - size(expected))
    value["graph"]["padding"] = expected["padding"] = padding
    assert size(expected) == 1048576 and size(value) < 1048576
    assert call(value)["value"] == tagged(expected)
    value["graph"]["padding"] += "x"
    assert size(value) < 1048576
    refuse(value, "size_limit")


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = accepted(runtime, "composition.create", {"name": "Distribution"})["refs"]["composition"]
        yield runtime, root, publish_code(runtime, root, Path(distribution.__file__))


def test_definition_is_inert_generic_and_independently_detached(host, monkeypatch):
    runtime, _, code = host
    before = database_rows(runtime)
    original = deepcopy(code)
    def unexpected(*args, **kwargs):
        pytest.fail("Definition construction accessed Runtime")
    with monkeypatch.context() as guard:
        for owner, names in ((runtime, ("read", "evaluate", "invoke")),
                             (runtime.sources, ("read", "retain", "inspect"))):
            for name in names:
                guard.setattr(owner, name, unexpected)
        body = distribution.distribution_definition(code)
    generic = library.node_definition(code, "select")["ports"][0]["type"]
    assert body == {
        "ports": [{"id": "request", "direction": "in", "mode": "value", "cardinality": "one", "type": generic},
                  {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}},
                  {"id": "value", "direction": "out", "mode": "value", "cardinality": "one", "type": generic}],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**original, "entrypoint": "execute_distribute"}}}
    body["ports"][0]["type"]["properties"]["value"]["type"] = "null"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert body["ports"][-1]["type"] == generic
    assert code == original and database_rows(runtime) == before
    assert distribution.distribution_definition(code)["ports"][0]["type"] == generic


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_source_digest_and_artifact_refusal(host, field, error):
    runtime, _, code = host
    body = distribution.distribution_definition(code)
    body["implementation"]["code"][field] = "b" * 64
    before = database_rows(runtime)
    receipt = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {"body": body}})
    assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
    assert receipt["refs"] == {} and execution_rows(runtime) == []
    assert {k: v for k, v in database_rows(runtime).items() if k not in ("commands", "receipts")} == {
        k: v for k, v in before.items() if k not in ("commands", "receipts")}


def authored_definitions(runtime, root, directory):
    producer = directory / "producer.py"
    producer.write_text('''from pathlib import Path
def execute(context, inputs):
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    with Path(settings["counter"]).open("ab") as stream:
        stream.write(b"read\\n")
    observed = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observed["value"]["value"]["payload"]},
                      "sources": observed["sources"]}}
''', encoding="utf-8")
    code = publish_code(runtime, root, producer)
    body = distribution.distribution_definition(code)
    body["implementation"]["code"]["entrypoint"] = "execute"
    body["ports"] = body["ports"][1:]
    body["state"] = {"schema": {"type": "object", "required": ["payload"],
        "additionalProperties": False, "properties": {"payload": {}}}, "initial": {"payload": None}}
    producer_definition = put(runtime, body)
    sink = directory / "sink.py"
    sink.write_text('''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', encoding="utf-8")
    body = library.node_definition(publish_code(runtime, root, sink), "encode_json")
    body["implementation"]["code"]["entrypoint"] = "execute"
    body["ports"][0]["type"] = deepcopy(body["ports"][-1]["type"])
    body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    return producer_definition, put(runtime, body)


def test_installed_composition_retention_correction_reopen_and_real_effect(tmp_path, installed_candidate):
    workspace = tmp_path / "workspace"
    sink, counter = tmp_path / "sink.txt", tmp_path / "producer-reads.txt"
    sink.write_bytes(b"preimage\n")
    counter.write_bytes(b"")
    with open_workspace(workspace) as runtime:
        limits = deepcopy(runtime.describe()["limits"])
        root = accepted(runtime, "composition.create", {"name": "Space origins"})["refs"]["composition"]
        code = publish_code(runtime, root, Path(distribution.__file__))
        distribution_definition = put(runtime, distribution.distribution_definition(code))
        library_code = publish_code(runtime, root, Path(library.__file__))
        select = put(runtime, library.node_definition(library_code, "select"))
        encode = put(runtime, library.node_definition(library_code, "encode_json"))
        producer, effect = authored_definitions(runtime, root, tmp_path)
        # Save a separate presentation object through the real canonical state owner.
        nodes = edit(runtime, root, [
            add("producer", producer, {"counter": str(counter)}, {"payload": supplied()}),
            add("presentation", producer, {"counter": str(counter)}, {"payload": graph()}),
            add("distribution", distribution_definition), add("select", select, {"path": tagged(["nodes", 2, "x"])}),
            add("encode", encode), add("sink", effect, {"sink": str(sink)})])
        assert execution_rows(runtime) == [] and sink.read_bytes() == b"preimage\n" and counter.read_bytes() == b""
        edit(runtime, root, [connect("producer", "distribution", "request"),
            connect("distribution", "select"), connect("select", "encode"), connect("encode", "sink")])
        topology = runtime.inspect(root)["body"]
        presentation = runtime.inspect(nodes["presentation"])["body"]
        presentation_revision = runtime.inspect(nodes["presentation"])["revision"]
        assert execution_rows(runtime) == [] and counter.read_bytes() == b""
        before = database_rows(runtime)
        state = {"kind": "state", "ref": nodes["producer"],
                 "revision": runtime.inspect(nodes["producer"])["body"]["state_revision"]}
        sources = [state, {"kind": "definition", **producer}, {"kind": "definition", **distribution_definition}]
        expected = {"value": tagged(expected_graph()), "sources": sources}
        for _ in range(2):
            assert preview(runtime, nodes["distribution"]) == expected
            assert preview(runtime, nodes["select"])["value"] == tagged(15)
            assert preview(runtime, nodes["encode"])["value"] == {"kind": "text", "value": "15"}
            assert preview(runtime, nodes["sink"])["error"]["code"] == "activation_required"
        assert database_rows(runtime) == before and execution_rows(runtime) == []
        assert sink.read_bytes() == b"preimage\n"
        command = request(runtime, nodes["distribution"], "original")
        receipt = runtime.invoke(command)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded" and execution["error"] is None
        assert execution["definition"] == distribution_definition
        assert execution["inputs"] == {"request": {"value": tagged(supplied()), "sources": sources[:2]}}
        assert execution["outputs"] == {"value": expected}
        assert runtime.read(saved_request(receipt)) == expected and len(execution_rows(runtime)) == 1
        closure = runtime.inspect(execution["closure"])["body"]
        assert closure["nodes"][nodes["distribution"]["object"]]["definition"]["implementation"]["code"] == {
            **code, "entrypoint": "execute_distribute"}
        assert runtime.inspect(distribution_definition["ref"])["body"]["implementation"]["code"] == {
            **code, "entrypoint": "execute_distribute"}
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            retained_limits, = database.execute("SELECT limits FROM executions WHERE id=?",
                (receipt["refs"]["execution"]["object"],)).fetchone()
        assert json.loads(retained_limits) == limits
        observed = runtime.read(saved_request(receipt))
        observed["value"]["value"]["nodes"].clear()
        observed["sources"].clear()
        assert runtime.read(saved_request(receipt)) == expected

        set_state(runtime, nodes["producer"], {"payload": supplied(["unknown"])})
        before = database_rows(runtime)
        assert preview(runtime, nodes["distribution"])["error"]["code"] == "invalid_selection"
        assert database_rows(runtime) == before and len(execution_rows(runtime)) == 1
        failed_command = request(runtime, nodes["distribution"], "failed")
        failed = runtime.invoke(failed_command)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["error"]["code"] == "invalid_selection"
        assert failure["outputs"] is None
        assert failure["inputs"]["request"]["value"] == tagged(supplied(["unknown"]))

        set_state(runtime, nodes["producer"], {"payload": supplied()})
        corrected_state = runtime.inspect(nodes["producer"])["body"]["state_revision"]
        assert corrected_state != state["revision"]
        corrected_command = request(runtime, nodes["distribution"], "corrected")
        corrected = runtime.invoke(corrected_command)
        corrected_execution = runtime.inspect(corrected["refs"]["execution"])["body"]
        assert corrected_execution["status"] == "succeeded"
        assert corrected_execution["inputs"] == {"request": {"value": tagged(supplied()), "sources": [
            {**state, "revision": corrected_state}, {"kind": "definition", **producer}]}}
        assert runtime.read(saved_request(corrected))["value"] == tagged(expected_graph())
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert runtime.inspect(root)["body"] == topology
        assert runtime.inspect(nodes["presentation"])["body"] == presentation
        assert runtime.inspect(nodes["presentation"])["revision"] == presentation_revision
        assert runtime.describe()["limits"] == limits and len(execution_rows(runtime)) == 3
        assert sink.read_bytes() == b"preimage\n"
        before_close, reads = database_rows(runtime), counter.read_bytes()
    with open_workspace(workspace) as runtime:
        assert database_rows(runtime) == before_close
        for original, result in ((command, receipt), (failed_command, failed), (corrected_command, corrected)):
            assert runtime.invoke(original) == result
        assert runtime.read(saved_request(receipt)) == expected
        assert runtime.read(saved_request(corrected))["value"] == tagged(expected_graph())
        assert runtime.read(saved_request(failed))["error"]["code"] == "execution_unsuccessful"
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert database_rows(runtime) == before_close and counter.read_bytes() == reads
        assert runtime.inspect(root)["body"] == topology
        assert runtime.inspect(nodes["presentation"])["body"] == presentation
        assert runtime.inspect(nodes["presentation"])["revision"] == presentation_revision
        assert sink.read_bytes() == b"preimage\n" and len(execution_rows(runtime)) == 3
        # A deliberate sink Run establishes the connected real effect boundary.
        sent = runtime.invoke(request(runtime, nodes["sink"], "deliberate-effect"))
        assert runtime.inspect(sent["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink.read_bytes() == b"preimage\n15" and counter.read_bytes() != reads
        assert len(execution_rows(runtime)) == 4


def test_admission_refusals_create_no_occurrence(host):
    runtime, root, code = host
    target = put(runtime, distribution.distribution_definition(code))
    target = edit(runtime, root, [add("distribution", target)])["distribution"]
    cases = [({}, "missing_port"), ({"request": {"kind": "text", "value": "private"}}, "invalid_command"),
             ({"request": tagged({**supplied(), "later": "\ud800"})}, "invalid_utf8"),
             ({"request": tagged({**supplied(), "later": float("inf")})}, "invalid_command")]
    for index, (inputs, error) in enumerate(cases):
        before = database_rows(runtime)
        refused = runtime.invoke(request(runtime, target, str(index), inputs))
        assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
        assert refused["refs"] == {} and execution_rows(runtime) == []
        assert "private" not in str(refused)
        assert {k: v for k, v in database_rows(runtime).items() if k not in ("commands", "receipts")} == {
            k: v for k, v in before.items() if k not in ("commands", "receipts")}


def test_documented_example_and_public_request_envelope():
    guide = (ROOT / "docs/graph-distribute.md").read_text(encoding="utf-8")
    example, = guide.split("```python\n")[1:]
    exec(compile(example.split("```", 1)[0], "docs/graph-distribute.md", "exec"), {})
    envelope, = guide.split("```json\n")[1:]
    inputs = {"request": {"value": json.loads(envelope.split("```", 1)[0]), "sources": []}}
    result = distribution.execute_distribute(None, inputs)
    assert [record["x"] for record in result["value"]["value"]["nodes"]] == [30, 0, 15, 99]
