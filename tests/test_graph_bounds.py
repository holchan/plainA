"""Origin extents, strict boundary admission and installed retained workflows."""

from contextlib import closing
from copy import deepcopy
import hashlib
from importlib.metadata import distribution
from inspect import getsource
import json
from pathlib import Path
import sqlite3
from textwrap import dedent
from urllib.parse import urlparse
from urllib.request import url2pathname
import zipfile

import pytest

from plaina import graph_bounds as bounds, graph_clipboard, node_library, value_adapters
from plaina.api import ApiError
from plaina.definitions import load_leaf
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore
from test_runtime import (JSON, add, binding, command, edit, page, port, put, saved)


ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
EXPECTED = {"node_ids": ["c", "a", "b"], "bounds": {
    "min_x": 0, "min_y": -2, "max_x": 30, "max_y": 8, "width": 30, "height": 10}}


def tagged(value):
    return {"kind": "json", "value": value}


def graph():
    return {"nodes": [{"id": identity, "label": "Origin \u6771\u4eac", "x": x, "y": y,
        "ports": [{"id": "in", "label": "Input", "direction": "in"},
                  {"id": "out", "label": "Output", "direction": "out"}],
        "metadata": {"width": 999, "height": 888, "$ref": "never-read.json"}}
        for identity, x, y in (("c", 30, -2), ("a", 0, 8), ("b", 4, 3), ("u", 99, 99))],
        "edges": [{"id": "cb", "source": {"node": "c", "port": "out"},
                   "target": {"node": "b", "port": "in"}, "metadata": [None, False]}],
        "camera": {"zoom": 1.25, "x": 20, "y": -20}}


def request(selected=None):
    return {"graph": graph(), "selected_node_ids": ["b", "c", "a"] if selected is None else selected}


def execute(value, sources=None):
    return bounds.execute_bounds(None, {"request": {
        "value": tagged(value), "sources": [] if sources is None else sources}})


def rejected(function, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        function()
    assert caught.value.error == {"code": code, "message": "Graph bounds request rejected",
                                  "refs": [], "evidence": []}


def test_literal_origin_extents_order_detachment_and_no_input_mutation():
    supplied = request()
    original = deepcopy(supplied)
    assert bounds.selection_bounds(**supplied) == EXPECTED
    result = execute(supplied)
    assert result == {"value": tagged(EXPECTED)}
    result["value"]["value"]["node_ids"].clear()
    result["value"]["value"]["bounds"]["width"] = 999
    assert supplied == original and bounds.selection_bounds(**supplied) == EXPECTED
    assert bounds.selection_bounds(graph(), []) == {"node_ids": [], "bounds": None}
    assert bounds.selection_bounds({"nodes": [], "edges": []}, []) == {"node_ids": [], "bounds": None}
    assert bounds.selection_bounds(graph(), ["b"]) == {"node_ids": ["b"], "bounds": {
        "min_x": 4, "min_y": 3, "max_x": 4, "max_y": 3, "width": 0, "height": 0}}
    extreme = graph()
    extreme["nodes"][0].update(x=-1_000_000_000, y=-1.5)
    extreme["nodes"][1].update(x=1_000_000_000, y=0.5)
    assert bounds.selection_bounds(extreme, ["a", "c"])["bounds"] == {
        "min_x": -1_000_000_000, "max_x": 1_000_000_000, "min_y": -1.5,
        "max_y": 0.5, "width": 2_000_000_000, "height": 2.0}


def test_delegates_complete_graph_and_selection_admission(monkeypatch):
    actual = bounds.copy_selection
    calls = []

    def observe(g, selected):
        calls.append((deepcopy(g), deepcopy(selected)))
        assert g is not supplied["graph"]
        return actual(g, selected)

    supplied = request()
    monkeypatch.setattr(bounds, "copy_selection", observe)
    assert bounds.selection_bounds(**supplied) == EXPECTED
    assert calls == [(supplied["graph"], ["b", "c", "a"])]


def test_atomic_refusal_of_selection_and_unselected_graph_errors():
    for selection in (["a", "a"], ["missing"], None, "a"):
        rejected(lambda: bounds.selection_bounds(graph(), selection), "invalid_selection")
    rejected(lambda: bounds.selection_bounds(graph(), [False]))
    for key, value in (("x", True), ("y", -1_000_000_001), ("x", 1_000_000_001.0),
                       ("label", None), ("ports", None), ("id", "a")):
        supplied = request([])
        supplied["graph"]["nodes"][-1][key] = value
        original = deepcopy(supplied)
        rejected(lambda: bounds.selection_bounds(**supplied))
        rejected(lambda: execute(supplied))
        assert supplied == original
    supplied = request([])
    supplied["graph"]["edges"][0]["target"]["node"] = "missing"
    rejected(lambda: execute(supplied))
    for value in ({**request(), "extra": "private-marker"}, {"graph": graph()}, [], None):
        rejected(lambda: execute(value))


def test_invalid_unused_data_and_later_sources_are_never_normalized():
    class Number(int):
        pass

    class Text(str):
        pass

    class Array(list):
        pass

    class Mapping(dict):
        pass

    cyclic = []
    cyclic.append(cyclic)
    for bad in (Number(3), Text("private-marker"), Array(), Mapping(), (1, 2),
                cyclic, object(), {1: 2}, float("nan"), float("inf"), float("-inf")):
        supplied = request([])
        supplied["graph"]["nodes"][-1]["metadata"]["unused"] = bad
        rejected(lambda: bounds.selection_bounds(**supplied))
        rejected(lambda: execute(supplied))
    for bad in ("\ud800", {"\udfff": "private-marker"}):
        supplied = request([])
        supplied["graph"]["nodes"][-1]["metadata"]["unused"] = bad
        rejected(lambda: execute(supplied), "invalid_utf8")
    source = {"kind": "state", "ref": {"workspace": "w", "object": "n"}, "revision": "s0"}
    assert execute(request(), [source, deepcopy(source)]) == {"value": tagged(EXPECTED)}
    for bad in ({**source, "extra": "private-marker"}, {**source, "revision": False},
                {**source, "ref": {"workspace": "w"}}, {**source, "selection": {"start": True, "end": 2}},
                Mapping(source), {**source, "revision": Number(3)}):
        rejected(lambda: execute(request(), [source, bad]))
    rejected(lambda: execute(request(), [source, {**source, "revision": "\ud800"}]), "invalid_utf8")
    for inputs in (None, {}, {"request": None}, {"request": {"value": tagged(request())}},
                   {Text("request"): {"value": tagged(request()), "sources": []}},
                   {"request": {"value": tagged(request()), "sources": [], "extra": None}},
                   {"request": {"value": {"kind": "text", "value": "private-marker"}, "sources": []}},
                   {"request": {"value": tagged(request()), "sources": []}, "extra": None}):
        rejected(lambda: bounds.execute_bounds(None, inputs))


def nested(levels):
    value = None
    for _ in range(levels):
        value = [value]
    return value


@pytest.mark.parametrize("boundary", ["bytes", "depth", "values"])
@pytest.mark.parametrize("observation", [False, True], ids=["combined-request", "complete-observation"])
def test_inclusive_and_one_over_serialization_limits(boundary, observation, monkeypatch):
    supplied = request([])
    envelope = {"value": tagged(supplied), "sources": []} if observation else tagged(supplied)
    metadata = supplied["graph"]["nodes"][-1]["metadata"]
    metadata["padding"] = "" if boundary == "bytes" else []
    if boundary == "bytes":
        metadata["padding"] = "x" * (65536 - len(encode_json(envelope)))
        assert len(encode_json(envelope)) == 65536
        extra = lambda: metadata.__setitem__("padding", metadata["padding"] + "x")
    elif boundary == "depth":
        # Tag, request, graph, nodes, node, metadata: six containers before
        # padding, plus one when the complete Observation is the boundary.
        metadata["padding"] = nested(16 - 6 - int(observation))
        extra = lambda: metadata.__setitem__("padding", [metadata["padding"]])
    else:
        # Valid requests hit the byte ceiling before 32768 values. Isolate the
        # value constraint by raising only the competing byte ceiling in this
        # test; keep the real codec and the production value/depth budgets.
        monkeypatch.setattr(bounds, "_LIMITS", Limits(max_bytes=131072, max_depth=16, max_values=32768))
        # Count the deliberately small base fixture independently of the codec.
        def count(value):
            if type(value) is dict:
                return 1 + sum(1 + count(child) for child in value.values())
            if type(value) is list:
                return 1 + sum(count(child) for child in value)
            return 1
        # One-byte JSON integers keep the byte budget below the value boundary.
        metadata["padding"] = [0] * (32768 - count(envelope))
        assert count(envelope) == 32768
        extra = lambda: metadata["padding"].append(0)
    encode_json(envelope, limits=bounds._LIMITS)
    call = (lambda: bounds.execute_bounds(None, {"request": envelope})) if observation else (
        lambda: bounds.selection_bounds(**supplied))
    expected = {"node_ids": [], "bounds": None}
    assert call() == ({"value": tagged(expected)} if observation else expected)
    extra()
    with pytest.raises(SerializationError):
        encode_json(envelope, limits=bounds._LIMITS)
    rejected(call, "size_limit")


def test_complete_later_source_bytes_are_bounded():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "n"}, "revision": ""}
    observation = {"value": tagged(request()), "sources": [deepcopy(source), source]}
    observation["sources"][0]["revision"] = "s0"
    source["revision"] = "x" * (65536 - len(encode_json(observation)))
    assert len(encode_json(observation)) == 65536
    assert bounds.execute_bounds(None, {"request": observation}) == {"value": tagged(EXPECTED)}
    source["revision"] += "x"
    rejected(lambda: bounds.execute_bounds(None, {"request": observation}), "size_limit")


def test_invalid_later_data_is_refused_before_graph_computation(monkeypatch):
    def unexpected(*args):
        pytest.fail("Invalid complete input reached graph computation")

    monkeypatch.setattr(bounds, "copy_selection", unexpected)
    supplied = request()
    supplied["graph"]["nodes"][-1]["unused"] = "\ud800"
    rejected(lambda: bounds.selection_bounds(**supplied), "invalid_utf8")
    source = {"kind": "state", "ref": {"workspace": "w", "object": "n"}, "revision": "s0"}
    rejected(lambda: execute(request(), [source, {**source, "later": "private-marker"}]))


@pytest.fixture(scope="module")
def artifact():
    metadata = json.loads(distribution("plaina").read_text("direct_url.json"))
    wheel = Path(url2pathname(urlparse(metadata["url"]).path))
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert metadata["archive_info"]["hashes"]["sha256"] == digest
    with zipfile.ZipFile(wheel) as archive:
        for module in (bounds, graph_clipboard, node_library, value_adapters):
            path = Path(module.__file__).resolve()
            assert path != (ROOT / "src/plaina" / path.name).resolve()
            assert path.read_bytes() == (ROOT / "src/plaina" / path.name).read_bytes()
            assert path.read_bytes() == archive.read("plaina/" + path.name)
    return digest


def retained(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    path = Path(module.__file__).resolve()
    data = path.read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    observed = runtime.read({"kind": "capture", "capture": capture})
    digest = hashlib.sha256(data).hexdigest()
    assert observed["value"]["value"].encode("utf-8") == data
    assert observed["sources"][0]["sha256"] == digest
    return {"source": capture, "sha256": digest, "artifact_sha256": runtime.describe()["artifact_sha256"],
            "entrypoint": "unused"}


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return {json.loads(row[0])["command_id"]: json.loads(row[0]) for row in db.execute(
            "SELECT body FROM objects WHERE kind='execution' ORDER BY id")}


def databases(workspace):
    result = {}
    for path in Path(workspace).rglob("*.sqlite3"):
        with closing(sqlite3.connect(path)) as db:
            result[str(path.relative_to(workspace))] = tuple(db.iterdump())
    assert result
    return result


def submission(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "expected_definition":
        runtime.inspect(node)["body"]["definition"]["revision"], "inputs": inputs or {}, "parent": None}}


def test_installed_workflow_consumers_correction_failure_reopen_replay(tmp_path, artifact, monkeypatch):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.txt"
    sink.write_bytes(b"sentinel\n")
    with open_workspace(workspace) as runtime:
        assert runtime.describe()["artifact_sha256"] == artifact
        limits = runtime.describe()["limits"]
        root = page(runtime)
        code = retained(runtime, root, bounds)
        body = bounds.bounds_definition(code)
        original_code = deepcopy(code)
        generic = node_library.node_definition(code, "select")["ports"][0]["type"]
        assert body["ports"] == [port("request", "in", generic), port("run", "in", action=True),
                                 port("value", schema=generic)]
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
        body["ports"][0]["type"]["properties"]["value"]["type"] = "null"
        body["implementation"]["code"]["source"]["object"] = "changed"
        assert code == original_code and body["ports"][-1]["type"] == generic
        declared = put(runtime, bounds.bounds_definition(code))
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            bad = bounds.bounds_definition(code)
            bad["implementation"]["code"][field] = "b" * 64
            refusal = runtime.invoke({"id": field, "op": "definition.put", "args": {"body": bad}})
            assert refusal["disposition"] == "rejected" and refusal["error"]["code"] == error
        # Authored producer and sink use the same real FileStore publication path.
        producer_path = tmp_path / "producer.py"
        producer_path.write_text('''def execute(context, inputs):
    observed = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observed["value"]["value"]["request"]},
                      "sources": observed["sources"]}}
''', encoding="utf-8")
        producer_code = retained(runtime, root, type("Source", (), {"__file__": str(producer_path)}))
        producer_body = bounds.bounds_definition(producer_code)
        producer_body["implementation"]["code"]["entrypoint"] = "execute"
        producer_body["ports"] = [port("value", schema=JSON)]
        producer_body["state"] = {"schema": {"type": "object", "required": ["request"],
            "additionalProperties": False, "properties": {"request": {}}}, "initial": {"request": request()}}
        producer = put(runtime, producer_body)
        sink_path = tmp_path / "sink.py"
        sink_path.write_text('''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(str(inputs["input"]["value"]["value"]).encode("utf-8"))
    return {"value": inputs["input"]}
''', encoding="utf-8")
        sink_code = retained(runtime, root, type("Source", (), {"__file__": str(sink_path)}))
        adapter_code = retained(runtime, root, value_adapters)
        adapter_body = value_adapters.adapter_definition(adapter_code, "json_to_number")
        sink_body = deepcopy(adapter_body)
        sink_body["implementation"]["code"] = {**sink_code, "entrypoint": "execute"}
        sink_body["ports"][0]["type"] = deepcopy(adapter_body["ports"][-1]["type"])
        sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
        effect = put(runtime, sink_body)
        number = put(runtime, adapter_body)
        select = put(runtime, node_library.node_definition(retained(runtime, root, node_library), "select"))
        nodes = edit(runtime, root, [add("producer", producer), add("bounds", declared),
            add("width", select, {"path": tagged(["bounds", "width"])}),
            add("height", select, {"path": tagged(["bounds", "height"])}),
            add("width_number", number), add("height_number", number),
            add("sink", effect, {"path": str(sink)})])["refs"]
        edit(runtime, root, [binding(("producer", "value"), ("bounds", "request")),
            binding(("bounds", "value"), ("width", "input")),
            binding(("bounds", "value"), ("height", "input")),
            binding(("width", "value"), ("width_number", "input")),
            binding(("height", "value"), ("height_number", "input")),
            binding(("width_number", "value"), ("sink", "input"))])
        topology = runtime.inspect(root)["body"]
        before = databases(workspace)
        assert rows(runtime) == {}
        for name, expected in (("bounds", EXPECTED), ("width_number", 30), ("height_number", 10)):
            assert runtime.evaluate({"node": nodes[name], "port": "value"})["value"] == tagged(expected)
        assert runtime.evaluate({"node": nodes["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert databases(workspace) == before and rows(runtime) == {} and sink.read_bytes() == b"sentinel\n"
        # Count actual retained-leaf computation; replay must never enter it.
        leaf = load_leaf({**code, "entrypoint": "execute_bounds"}, Path(bounds.__file__).read_bytes())
        original = leaf.__globals__["copy_selection"]
        calls = []

        def observe(*args):
            calls.append(True)
            return original(*args)

        monkeypatch.setitem(leaf.__globals__, "copy_selection", observe)
        accepted_command = submission(runtime, nodes["bounds"], "original")
        receipt = runtime.invoke(accepted_command)
        assert receipt["error"] is None and calls == [True]
        source = {"kind": "state", "ref": nodes["producer"], "revision": "s0"}
        sources = [source, {"kind": "definition", **producer}]
        expected = {"value": tagged(EXPECTED), "sources": [*sources, {"kind": "definition", **declared}]}
        first = rows(runtime)["original"]
        assert first["inputs"] == {"request": {"value": tagged(request()), "sources": sources}}
        assert first["outputs"] == {"value": expected} and first["status"] == "succeeded"
        assert saved(runtime, receipt) == expected
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            assert db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                (code["sha256"], artifact)).fetchone()[0] == Path(bounds.__file__).read_bytes()
            stored_limits = db.execute("SELECT limits FROM executions WHERE id=?",
                (receipt["refs"]["execution"]["object"],)).fetchone()[0]
            assert json.loads(stored_limits) == limits
        width_command = submission(runtime, nodes["width_number"], "width-report")
        width_receipt = runtime.invoke(width_command)
        assert width_receipt["error"] is None
        width_output = {"value": tagged(30), "sources": [*expected["sources"],
            {"kind": "definition", **select}, {"kind": "definition", **number}]}
        assert saved(runtime, width_receipt) == width_output
        # A semantic failure is admitted and retained with exact consumed inputs.
        receipts = [(accepted_command, receipt), (width_command, width_receipt)]
        corrected_request = request(["b"])
        corrected_request["graph"]["nodes"][2].update(x=-7, y=12)
        for identity, supplied, result in (("failed", request(["missing"]), None),
                ("corrected", corrected_request, {"node_ids": ["b"], "bounds": {
                    "min_x": -7, "min_y": 12, "max_x": -7, "max_y": 12, "width": 0, "height": 0}}),
                ("empty", request([]), {"node_ids": [], "bounds": None})):
            command(runtime, "state.compare_set", {"instance": nodes["producer"],
                "expected_revision": runtime.inspect(nodes["producer"])["body"]["state_revision"],
                "value": {"request": supplied}})
            revision = runtime.inspect(nodes["producer"])["body"]["state_revision"]
            count = len(rows(runtime))
            assert runtime.inspect(root)["body"] == topology and sink.read_bytes() == b"sentinel\n"
            assert saved(runtime, width_receipt) == width_output
            req = submission(runtime, nodes["bounds"], identity)
            captured = runtime.invoke(req)
            assert captured["disposition"] == "accepted" and captured["error"] is None
            evidence = rows(runtime)[identity]
            assert len(rows(runtime)) == count + 1
            assert evidence["inputs"] == {"request": {"value": tagged(supplied), "sources": [
                {**source, "revision": revision}, sources[1]]}}
            if result is None:
                assert evidence["status"] == "failed" and evidence["outputs"] is None
                assert evidence["error"]["code"] == "invalid_selection"
                assert saved(runtime, captured)["error"]["code"] == "execution_unsuccessful"
            else:
                assert evidence["status"] == "succeeded" and saved(runtime, captured)["value"] == tagged(result)
            assert rows(runtime)["original"] == first and saved(runtime, receipt) == expected
            receipts.append((req, captured))
        # Required input/type refusal happens before admission on an unwired node.
        bare = edit(runtime, root, [add("bare", declared)])["refs"]["bare"]
        for identity, inputs, code_expected in (("missing", {}, "missing_port"),
                ("wrong-tag", {"request": {"kind": "text", "value": "private-marker"}}, "invalid_command")):
            previous = rows(runtime)
            refused = runtime.invoke(submission(runtime, bare, identity, inputs))
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == code_expected and rows(runtime) == previous
        # Only the explicit bare placement changes topology; observations and
        # captured runs never publish a presentation graph.
        assert runtime.inspect(root)["body"]["graph"]["bindings"] == topology["graph"]["bindings"]
        assert runtime.describe()["limits"] == limits and sink.read_bytes() == b"sentinel\n"
        retained_rows = rows(runtime)
        before_close = databases(workspace)
        call_count = len(calls)
    with open_workspace(workspace) as runtime:
        assert rows(runtime) == retained_rows and saved(runtime, receipt) == expected
        for req, captured in receipts:
            assert runtime.invoke(req) == captured
        assert databases(workspace) == before_close and len(calls) == call_count
        assert sink.read_bytes() == b"sentinel\n" and runtime.describe()["limits"] == limits
        assert saved(runtime, width_receipt) == width_output
        # Establish the real sink boundary with a deliberate action, after the
        # replay assertions have proved that reopening activates nothing.
        command(runtime, "state.compare_set", {"instance": nodes["producer"],
            "expected_revision": runtime.inspect(nodes["producer"])["body"]["state_revision"],
            "value": {"request": request()}})
        sent = runtime.invoke(submission(runtime, nodes["sink"], "deliberate-effect"))
        assert runtime.inspect(sent["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink.read_bytes() == b"sentinel\n30" and len(calls) == call_count + 1
        assert {key: value for key, value in rows(runtime).items() if key != "deliberate-effect"} == retained_rows


def documented_direct_example():
    from plaina.graph_bounds import selection_bounds

    graph = {"nodes": [
        {"id": identity, "label": identity, "x": origin_x, "y": origin_y, "ports": []}
        for identity, origin_x, origin_y in (("c", 30, -2), ("a", 0, 8), ("b", 4, 3), ("u", 99, 99))
    ], "edges": []}
    assert selection_bounds(graph, ["b", "c", "a"]) == {
        "node_ids": ["c", "a", "b"], "bounds": {
            "min_x": 0, "min_y": -2, "max_x": 30, "max_y": 8,
            "width": 30, "height": 10}}
    assert selection_bounds(graph, []) == {"node_ids": [], "bounds": None}


def test_documented_direct_example_and_request():
    guide = (ROOT / "docs/graph-bounds.md").read_text(encoding="utf-8")
    example = guide.split("```python\n", 1)[1].split("```", 1)[0]
    assert example == dedent(getsource(documented_direct_example).split("\n", 1)[1])
    documented_direct_example()
    value = json.loads(guide.split("```json\n", 1)[1].split("```", 1)[0])
    assert value == tagged(value["value"])
    assert execute(value["value"]) == {"value": tagged(EXPECTED)}
