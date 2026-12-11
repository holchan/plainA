"""Retained layout proposals across real source, Runtime, SQLite and file boundaries."""

from contextlib import closing
from copy import deepcopy
import hashlib
from itertools import combinations
import json
from pathlib import Path
import sqlite3

import pytest

from plaina import layout, node_library
from plaina.api import ApiError
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore
from test_runtime import (TEXT, add, binding, command, definition, edit, page,
                          port, put, saved, submit)


OBJECT = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
          "properties": {"kind": {"const": "json"}, "value": {"type": "object"}}}


def tagged(value):
    return {"kind": "json", "value": value}


def node(identity, x=-7, y=13):
    return {"id": identity, "label": identity.upper(), "x": x, "y": y,
            "ports": [{"id": "out", "label": "Output", "direction": "out"},
                      {"id": "in", "label": "Input", "direction": "in"}],
            "metadata": {"tags": [identity, None, True]}}


def edge(identity, source, target):
    return {"id": identity, "source": {"node": source, "port": "out"},
            "target": {"node": target, "port": "in"}, "style": ["curved", 2]}


# Deliberately retain non-topological array order and unrelated nested metadata.
FORK = {"nodes": [node("d"), node("b"), node("a"), node("c")],
        "edges": [edge("cd", "c", "d"), edge("ab", "a", "b"),
                  edge("bd", "b", "d"), edge("ac", "a", "c")],
        "view": {"zoom": 1.25, "title": "Fork / join \u6771\u4eac"}}
FORK_EXPECTED = {
    "nodes": [node("d", 560.0, 0.0), node("b", 280.0, 0.0),
              node("a", 0.0, 0.0), node("c", 280.0, 160.0)],
    "edges": [edge("cd", "c", "d"), edge("ab", "a", "b"),
              edge("bd", "b", "d"), edge("ac", "a", "c")],
    "view": {"zoom": 1.25, "title": "Fork / join \u6771\u4eac"}}
VERTICAL_OPTIONS = {"direction": "top_to_bottom", "node_width": 10, "node_height": 6,
                    "horizontal_spacing": 3, "vertical_spacing": 4, "bounds": [0, 0, 23, 26]}
VERTICAL_EXPECTED = {
    "nodes": [node("d", 0.0, 20.0), node("b", 0.0, 10.0),
              node("a", 0.0, 0.0), node("c", 13.0, 10.0)],
    "edges": [edge("cd", "c", "d"), edge("ab", "a", "b"),
              edge("bd", "b", "d"), edge("ac", "a", "c")],
    "view": {"zoom": 1.25, "title": "Fork / join \u6771\u4eac"}}
PINNED = {"nodes": [node("b"), node("p", 0, 0), node("a")],
          "edges": [edge("ab", "a", "b")], "note": ["obstacle", {}]}
PIN_OPTIONS = {"node_width": 10, "node_height": 10, "horizontal_spacing": 5,
               "vertical_spacing": 2, "node_dimensions": {"p": [30, 20]},
               "pinned_node_ids": ["p"], "bounds": [0, 0, 45, 32]}
PIN_EXPECTED = {"nodes": [node("b", 35.0, 0.0), node("p", 0, 0), node("a", 0.0, 22.0)],
                "edges": [edge("ab", "a", "b")], "note": ["obstacle", {}]}
FORK_SERIALIZED = (
    '{"edges":[{"id":"cd","source":{"node":"c","port":"out"},"style":["curved",2],"target":{"node":"d","port":"in"}},'
    '{"id":"ab","source":{"node":"a","port":"out"},"style":["curved",2],"target":{"node":"b","port":"in"}},'
    '{"id":"bd","source":{"node":"b","port":"out"},"style":["curved",2],"target":{"node":"d","port":"in"}},'
    '{"id":"ac","source":{"node":"a","port":"out"},"style":["curved",2],"target":{"node":"c","port":"in"}}],'
    '"nodes":[{"id":"d","label":"D","metadata":{"tags":["d",null,true]},"ports":[{"direction":"out","id":"out","label":"Output"},{"direction":"in","id":"in","label":"Input"}],"x":560.0,"y":0.0},'
    '{"id":"b","label":"B","metadata":{"tags":["b",null,true]},"ports":[{"direction":"out","id":"out","label":"Output"},{"direction":"in","id":"in","label":"Input"}],"x":280.0,"y":0.0},'
    '{"id":"a","label":"A","metadata":{"tags":["a",null,true]},"ports":[{"direction":"out","id":"out","label":"Output"},{"direction":"in","id":"in","label":"Input"}],"x":0.0,"y":0.0},'
    '{"id":"c","label":"C","metadata":{"tags":["c",null,true]},"ports":[{"direction":"out","id":"out","label":"Output"},{"direction":"in","id":"in","label":"Input"}],"x":280.0,"y":160.0}],'
    '"view":{"title":"Fork / join \u6771\u4eac","zoom":1.25}}'
)
PIN_SERIALIZED = (
    '{"edges":[{"id":"ab","source":{"node":"a","port":"out"},"style":["curved",2],"target":{"node":"b","port":"in"}}],'
    '"nodes":[{"id":"b","label":"B","metadata":{"tags":["b",null,true]},"ports":[{"direction":"out","id":"out","label":"Output"},{"direction":"in","id":"in","label":"Input"}],"x":35.0,"y":0.0},'
    '{"id":"p","label":"P","metadata":{"tags":["p",null,true]},"ports":[{"direction":"out","id":"out","label":"Output"},{"direction":"in","id":"in","label":"Input"}],"x":0,"y":0},'
    '{"id":"a","label":"A","metadata":{"tags":["a",null,true]},"ports":[{"direction":"out","id":"out","label":"Output"},{"direction":"in","id":"in","label":"Input"}],"x":0.0,"y":22.0}],'
    '"note":["obstacle",{}]}'
)


def request(graph=FORK, options=None):
    return deepcopy({"graph": graph, "options": {} if options is None else options})


def retained(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Install the candidate wheel into an isolated target"
    path = Path(module.__file__).resolve()
    data = path.read_bytes()
    assert data == (Path(__file__).resolve().parents[1] / "src/plaina" / path.name).read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    observation = runtime.read({"kind": "capture", "capture": capture})
    assert observation["value"]["value"].encode("utf-8") == data
    assert observation["sources"][0]["sha256"] == hashlib.sha256(data).hexdigest()
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "replaced"}


def records(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return {json.loads(row[0])["command_id"]: json.loads(row[0]) for row in db.execute(
            "SELECT body FROM objects WHERE kind='execution' ORDER BY id")}


def canonical_rows(runtime):
    """Read canonical objects, authored state and history independently of Runtime."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return {table: db.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
                for table in ("objects", "cells", "revisions", "code")}


def setup(runtime, sink, value):
    root = page(runtime)
    code = retained(runtime, root, layout)
    declared = put(runtime, layout.layout_definition(code))
    producer = definition(runtime, runtime.sources, '''
def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": state["value"]["value"]["request"]},
                      "sources": state["sources"]}}
''', [port("value", schema=OBJECT)], state={
        "schema": {"type": "object", "required": ["request"], "additionalProperties": False,
                   "properties": {"request": {"type": "object"}}}, "initial": {"request": value}})
    library = retained(runtime, root, node_library)
    select = node_library.node_definition(library, "select")
    # Runtime requires exact binding schemas. Narrow this ordinary consumer's
    # generic JSON input to the known object; retain its actual implementation.
    select["ports"][0]["type"] = deepcopy(OBJECT)
    select = put(runtime, select)
    encoder = put(runtime, node_library.node_definition(library, "encode_json"))
    output = definition(runtime, runtime.sources, '''
from pathlib import Path
def execute(context, inputs):
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    with Path(settings["sink"]).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in", schema=TEXT), port("value")],
        behavior="explicit", effects=["local_commit"])
    assert records(runtime) == {}
    assert sink.read_bytes() == b"sentinel\n"
    refs = edit(runtime, root, [add("producer", producer), add("layout", declared),
        add("select", select, {"path": tagged([])}), add("encode", encoder),
        add("sink", output, {"sink": str(sink)})])["refs"]
    assert records(runtime) == {}
    edit(runtime, root, [binding(("producer", "value"), ("layout", "request")),
        binding(("layout", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
        binding(("encode", "value"), ("sink", "input"))])
    assert records(runtime) == {}
    assert sink.read_bytes() == b"sentinel\n"
    return root, refs, code, declared


def change(runtime, producer, value):
    revision = runtime.inspect(producer)["body"]["state_revision"]
    return command(runtime, "state.compare_set", {"instance": producer,
        "expected_revision": revision, "value": {"request": value}})


def submission(runtime, target, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": target, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(target)["body"]["definition"]["revision"]}}


def check_rectangles(graph, sizes, bounds):
    left, top, width, height = bounds
    rectangles = []
    for item in graph["nodes"]:
        x, y = item["x"], item["y"]
        w, h = sizes[item["id"]]
        assert left <= x < x + w <= left + width
        assert top <= y < y + h <= top + height
        rectangles.append((x, y, x + w, y + h))
    for (x, y, r, b), (xx, yy, rr, bb) in combinations(rectangles, 2):
        assert r <= xx or rr <= x or b <= yy or bb <= y


@pytest.mark.parametrize("graph,options,expected,serialized", [
    (FORK, {}, FORK_EXPECTED, FORK_SERIALIZED), (PINNED, PIN_OPTIONS, PIN_EXPECTED, PIN_SERIALIZED),
    (FORK, VERTICAL_OPTIONS, VERTICAL_EXPECTED,
     json.dumps(VERTICAL_EXPECTED, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
])
def test_compose_preview_capture_then_separately_write(tmp_path, graph, options, expected, serialized):
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"sentinel\n")
    supplied = request(graph, options)
    original = deepcopy(supplied)
    presentation = tmp_path / "presentation.json"
    presentation.write_bytes(encode_json(graph))
    original_file = presentation.read_bytes()
    with open_workspace(tmp_path / "workspace") as runtime:
        root, refs, code, declared = setup(runtime, sink, supplied)
        topology = runtime.inspect(root)["body"]
        body = runtime.inspect(declared["ref"])["body"]
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["defaults"] == {}
        assert body["ports"] == [port("run", "in", action=True),
                                  port("request", "in", schema=OBJECT), port("value", schema=OBJECT)]
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_layout"}
        # A request edit is available state, never an execution or sink effect.
        change(runtime, refs["producer"], supplied)
        canonical = canonical_rows(runtime)
        for _ in range(2):
            preview = runtime.evaluate({"node": refs["layout"], "port": "value"})
            assert preview["value"] == tagged(expected)
            assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged(expected)
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
                "kind": "text", "value": serialized}
            preview["value"]["value"]["nodes"][0]["metadata"]["tags"].append("local edit")
        assert records(runtime) == {}
        assert canonical_rows(runtime) == canonical
        assert sink.read_bytes() == b"sentinel\n"
        receipt = submit(runtime, refs["layout"], "capture")
        rows = records(runtime)
        assert set(rows) == {"capture"}
        execution = rows["capture"]
        assert execution == runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["dispatch"] == "not_dispatched"
        assert execution["outputs"]["value"]["value"] == tagged(expected)
        assert execution["inputs"]["request"]["value"] == tagged(original)
        input_sources = [{"kind": "state", "ref": refs["producer"], "revision":
                          runtime.inspect(refs["producer"])["body"]["state_revision"]},
                         {"kind": "definition", **runtime.inspect(refs["producer"])["body"]["definition"]}]
        assert execution["inputs"]["request"]["sources"] == input_sources
        assert saved(runtime, receipt) == {"value": tagged(expected),
                                           "sources": [*input_sources, {"kind": "definition", **declared}]}
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            stored_source = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                                       (code["sha256"], code["artifact_sha256"])).fetchone()[0]
        assert stored_source == Path(layout.__file__).read_bytes()
        assert sink.read_bytes() == b"sentinel\n"
        assert runtime.inspect(root)["body"] == topology
        assert presentation.read_bytes() == original_file
        assert supplied == original
        written = submit(runtime, refs["sink"], "write")
        assert records(runtime)["write"]["status"] == "succeeded"
        assert saved(runtime, written)["value"] == {"kind": "text", "value": serialized}
        assert set(records(runtime)) == {"capture", "write"}
        assert sink.read_bytes() == b"sentinel\n" + serialized.encode("utf-8")
        assert runtime.inspect(root)["body"] == topology
        assert presentation.read_bytes() == original_file


@pytest.mark.parametrize("initial,expected,current,current_expected", [
    (request(), FORK_EXPECTED, request(PINNED, PIN_OPTIONS), PIN_EXPECTED),
    (request(FORK, VERTICAL_OPTIONS), VERTICAL_EXPECTED,
     request(FORK, {"direction": "left_to_right"}), FORK_EXPECTED),
])
def test_current_state_new_capture_and_reopened_original_replay(
        tmp_path, monkeypatch, initial, expected, current, current_expected):
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"sentinel\n")
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, refs, code, _ = setup(runtime, sink, initial)
        original_command = submission(runtime, refs["layout"], "original")
        receipt = runtime.invoke(original_command)
        original = saved(runtime, receipt)
        assert original["value"] == tagged(expected)
        evidence = records(runtime)["original"]
        topology = runtime.inspect(root)["body"]
        change(runtime, refs["producer"], current)
        stale = runtime.invoke({"id": "stale-edit", "op": "state.compare_set", "args": {
            "instance": refs["producer"], "expected_revision": "s0", "value": {"request": request()}}})
        assert stale["error"]["code"] == "conflict"
        canonical = canonical_rows(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["layout"], "port": "value"})["value"] == tagged(current_expected)
        assert canonical_rows(runtime) == canonical
        assert set(records(runtime)) == {"original"}
        second = submit(runtime, refs["layout"], "new")
        assert saved(runtime, second)["value"] == tagged(current_expected)
        assert records(runtime)["new"]["inputs"]["request"]["value"] == tagged(current)
        assert saved(runtime, receipt) == original
        assert records(runtime)["original"] == evidence
        assert runtime.inspect(root)["body"] == topology
        assert sink.read_bytes() == b"sentinel\n"
    with open_workspace(workspace) as runtime:
        assert saved(runtime, receipt) == original
        assert saved(runtime, second)["value"] == tagged(current_expected)
        assert records(runtime)["original"] == evidence
        retained_source = runtime.read({"kind": "capture", "capture": code["source"]})
        assert hashlib.sha256(retained_source["value"]["value"].encode("utf-8")).hexdigest() == code["sha256"]
        # Transparently count both retained leaves. Replay must not resolve the
        # producer or rerun geometry; source validation and storage remain real.
        import plaina.definitions as definitions
        leaf = definitions.load_leaf(layout.layout_definition(code)["implementation"]["code"],
            Path(layout.__file__).read_bytes())
        producer_ref = runtime.inspect(refs["producer"])["body"]["definition"]["ref"]
        producer_code = runtime.inspect(producer_ref)["body"]["implementation"]["code"]
        producer_source = runtime.read({"kind": "capture", "capture": producer_code["source"]})
        producer_leaf = definitions.load_leaf(producer_code,
            producer_source["value"]["value"].encode("utf-8"))
        producer_calls = []

        def producer(context, inputs):
            producer_calls.append(True)
            return producer_leaf(context, inputs)

        geometry_calls = []
        original_geometry = leaf.__globals__["layout_graph"]

        def geometry(*args, **kwargs):
            geometry_calls.append(True)
            return original_geometry(*args, **kwargs)

        monkeypatch.setitem(leaf.__globals__, "layout_graph", geometry)
        monkeypatch.setitem(producer_leaf.__globals__, "execute", producer)
        before = records(runtime)
        assert runtime.invoke(original_command) == receipt
        conflict = deepcopy(original_command)
        conflict["args"]["inputs"] = {"request": tagged(request(PINNED, PIN_OPTIONS))}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert records(runtime) == before
        assert producer_calls == geometry_calls == []
        assert sink.read_bytes() == b"sentinel\n"
        assert runtime.evaluate({"node": refs["layout"], "port": "value"})["value"] == tagged(current_expected)
        assert producer_calls == geometry_calls == [True]


@pytest.mark.parametrize("case", ["missing", "text", "array", "extra-envelope", "missing-value"])
def test_real_pre_admission_refusal_does_not_evaluate_geometry(tmp_path, monkeypatch, case):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = retained(runtime, root, layout)
        declared = put(runtime, layout.layout_definition(code))
        target = edit(runtime, root, [add("layout", declared)])["refs"]["layout"]
        from plaina.definitions import load_leaf
        leaf = load_leaf(layout.layout_definition(code)["implementation"]["code"], Path(layout.__file__).read_bytes())
        calls = []
        delegated = leaf.__globals__["layout_graph"]

        def geometry(*args, **kwargs):
            calls.append(True)
            return delegated(*args, **kwargs)

        monkeypatch.setitem(leaf.__globals__, "layout_graph", geometry)
        invalid = {"text": {"kind": "text", "value": "private-marker"},
                   "array": tagged([]), "extra-envelope": {**tagged({}), "extra": "private-marker"},
                   "missing-value": {"kind": "json"}}
        inputs = {} if case == "missing" else {"request": invalid[case]}
        refused = runtime.invoke(submission(runtime, target, "refused", inputs))
        assert refused["disposition"] == "rejected"
        assert refused["refs"] == {}
        assert refused["error"]["code"] in {"missing_port", "invalid_command"}
        assert "private-marker" not in json.dumps(refused)
        assert records(runtime) == {}
        assert calls == []
        recovered = submit(runtime, target, "corrected", {"request": tagged(request())})
        assert saved(runtime, recovered)["value"] == tagged(FORK_EXPECTED)
        assert len(calls) == 1


def bad_request(case):
    value = request()
    if case == "dangling":
        value["graph"]["edges"][0]["target"]["node"] = "private-marker"
    elif case == "unknown-option":
        value["options"]["private-marker"] = True
    elif case == "overlap":
        value = request(PINNED, {**PIN_OPTIONS, "pinned_node_ids": ["a", "b"], "bounds": None})
    elif case == "bounds":
        value["options"] = {"bounds": [0, 0, 100, 100]}
    elif case == "nodes":
        value["graph"] = {"nodes": [node(str(i)) for i in range(1025)], "edges": []}
    elif case == "edges":
        value["graph"]["edges"] = [edge(str(i), "a", "b") for i in range(4097)]
    elif case == "values":
        value["graph"]["metadata"] = [None] * 100000
    elif case == "output":
        # Admitted input + proposal exceed Runtime's real cumulative retention
        # budget, although each individual JSON value fits the adapter budget.
        value["graph"]["metadata"] = "x" * 530000
    elif case == "extra-request":
        value["private-marker"] = 1
    elif case == "options-type":
        value["options"] = None
    elif case == "bad-pin":
        value["options"] = {"pinned_node_ids": ["private-marker"]}
    elif case == "geometry":
        value["options"] = {"origin": [True, 0]}
    elif case == "direction":
        value["options"] = {"direction": "private-marker"}
    elif case == "vertical-bounds":
        value["options"] = {**VERTICAL_OPTIONS, "bounds": [0, 0, 22, 26]}
    return value


@pytest.mark.parametrize("case,code,detail", [
    ("dangling", "invalid_result", "invalid_graph"),
    ("unknown-option", "invalid_result", "known options"),
    ("overlap", "invalid_result", "overlapping_pinned_nodes"),
    ("bounds", "invalid_result", "bounds_exceeded"),
    ("nodes", "size_limit", "graph_count_limit"),
    ("edges", "size_limit", "graph_count_limit"),
    ("values", "size_limit", "value_limit"),
    ("output", "size_limit", "Retained output"),
    ("extra-request", "invalid_result", "exactly graph and options"),
    ("options-type", "invalid_result", "known options"),
    ("bad-pin", "invalid_result", "unknown_pinned_node"),
    ("geometry", "invalid_result", "invalid_geometry"),
    ("direction", "invalid_result", "invalid_direction"),
    ("vertical-bounds", "invalid_result", "bounds_exceeded"),
])
def test_accepted_transformation_failure_retains_evidence_and_recovers(tmp_path, case, code, detail):
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"sentinel\n")
    invalid = bad_request(case)
    with open_workspace(tmp_path / "workspace") as runtime:
        root, refs, _, _ = setup(runtime, sink, invalid)
        topology = runtime.inspect(root)["body"]
        if case in {"direction", "vertical-bounds"}:
            canonical = canonical_rows(runtime)
            preview = runtime.evaluate({"node": refs["layout"], "port": "value"})
            assert preview["error"]["code"] == code
            assert preview["error"]["message"] == "Layout proposal rejected: " + detail
            assert canonical_rows(runtime) == canonical
            assert records(runtime) == {}
            assert sink.read_bytes() == b"sentinel\n"
        receipt = submit(runtime, refs["layout"], "failed")
        failed = records(runtime)["failed"]
        assert failed["status"] == "failed"
        assert failed["outputs"] is None
        assert failed["error"]["code"] == code
        assert detail in failed["error"]["message"]
        assert "private-marker" not in json.dumps(failed["error"])
        assert failed["inputs"]["request"]["value"] == tagged(invalid)
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert sink.read_bytes() == b"sentinel\n"
        refused_sink = runtime.invoke(submission(runtime, refs["sink"], "refused-sink"))
        assert refused_sink["disposition"] == "rejected"
        assert refused_sink["refs"] == {}
        assert set(records(runtime)) == {"failed"}
        assert sink.read_bytes() == b"sentinel\n"
        corrected = request(FORK, VERTICAL_OPTIONS) if case in {"direction", "vertical-bounds"} else request()
        expected = VERTICAL_EXPECTED if case in {"direction", "vertical-bounds"} else FORK_EXPECTED
        change(runtime, refs["producer"], corrected)
        assert runtime.evaluate({"node": refs["layout"], "port": "value"})["value"] == tagged(expected)
        recovered = submit(runtime, refs["layout"], "recovered")
        assert saved(runtime, recovered)["value"] == tagged(expected)
        assert records(runtime)["failed"] == failed
        assert set(records(runtime)) == {"failed", "recovered"}
        assert runtime.inspect(root)["body"] == topology
        assert sink.read_bytes() == b"sentinel\n"
    with open_workspace(tmp_path / "workspace") as runtime:
        assert records(runtime)["failed"] == failed
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, recovered)["value"] == tagged(expected)
        assert sink.read_bytes() == b"sentinel\n"


@pytest.mark.parametrize("case,detail", [
    ("unicode", "invalid_unicode"), ("nonfinite", "non_finite_number"),
    ("bytes", "byte_limit"), ("depth", "depth_limit"), ("tuple", "unsupported_type"),
])
def test_strict_codec_refuses_complete_metadata_before_placement(monkeypatch, case, detail):
    value = request()
    metadata = {"unicode": "\ud800", "nonfinite": float("nan"),
                "bytes": "x" * 1048576, "tuple": (1, 2)}
    nested = []
    for _ in range(64):
        nested = [nested]
    metadata["depth"] = nested
    value["graph"]["private-marker"] = metadata[case]
    calls = []
    delegated = layout.layout_graph

    def geometry(*args, **kwargs):
        calls.append(True)
        return delegated(*args, **kwargs)

    monkeypatch.setattr(layout, "layout_graph", geometry)
    with pytest.raises(ApiError) as error:
        layout.execute_layout(None, {"request": {"value": tagged(value), "sources": []}})
    assert error.value.error["message"] == "Layout proposal rejected: " + detail
    assert calls == []
    assert "private-marker" not in json.dumps(error.value.error)


@pytest.mark.parametrize("direction", ["left_to_right", "top_to_bottom"])
@pytest.mark.parametrize("scenario", ["cycle-disconnected", "negative-varied", "empty", "all-pins", "touching"])
def test_retained_geometry_invariants_at_runtime(tmp_path, scenario, direction):
    graph = {"nodes": [node("a"), node("b"), node("c"), node("island")],
             "edges": [edge("ab", "a", "b"), edge("ba", "b", "a"), edge("bc", "b", "c")]}
    sizes = {"a": [13, 17], "b": [11, 9], "c": [20, 7], "island": [4, 15]}
    options = {"node_dimensions": sizes, "origin": [-20, -30], "bounds": [-20, -30, 200, 200]}
    if scenario == "negative-varied":
        graph["edges"] = [edge("ac", "a", "c"), edge("bc", "b", "c")]
    elif scenario == "empty":
        graph, sizes = {"nodes": [], "edges": [], "empty": True}, {}
        options["node_dimensions"] = sizes
    elif scenario in {"all-pins", "touching"}:
        graph = {"nodes": [node("a", -20, -30), node("b", -7, -30)], "edges": []}
        sizes = {"a": [13, 17], "b": [11, 9]}
        options = {"node_dimensions": sizes, "pinned_node_ids": ["b", "a"], "bounds": [-20, -30, 24, 17]}
        if scenario == "touching":
            graph["edges"] = [edge("ab", "a", "b")]
            options.update(pinned_node_ids=["a"], origin=[-20, -30], horizontal_spacing=0, vertical_spacing=0)
            if direction == "top_to_bottom":
                graph["nodes"][1].update(x=-20, y=-13)
                options["bounds"] = [-20, -30, 13, 26]
    options["direction"] = direction
    snapshot = deepcopy(graph)
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        declared = put(runtime, layout.layout_definition(retained(runtime, root, layout)))
        target = edit(runtime, root, [add("layout", declared)])["refs"]["layout"]
        receipt = submit(runtime, target, "geometry", {"request": tagged(request(graph, options))})
        assert records(runtime)["geometry"]["status"] == "succeeded"
        result = saved(runtime, receipt)["value"]["value"]
        check_rectangles(result, sizes, options["bounds"])
        if scenario in {"empty", "all-pins", "touching"}:
            assert result == snapshot
        assert graph == snapshot


def test_declarations_and_successful_results_are_detached():
    code = {"source": {"workspace": "w", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "untouched"}
    original = deepcopy(code)
    first, second = layout.layout_definition(code), layout.layout_definition(code)
    first["implementation"]["code"]["source"]["object"] = "local"
    first["ports"][1]["type"]["properties"]["value"]["type"] = "array"
    assert second["implementation"]["code"]["source"] == code["source"]
    assert second["ports"][1]["type"] == OBJECT
    assert code == original
    value = request()
    inputs = {"request": {"value": tagged(value), "sources": []}}
    original_inputs = deepcopy(inputs)
    result = layout.execute_layout(None, inputs)
    assert inputs == original_inputs
    assert result["value"] == tagged(FORK_EXPECTED)
    result["value"]["value"]["edges"][0]["style"].append("changed")
    assert inputs == original_inputs


def test_complete_proposal_over_codec_budget_is_refused_after_real_geometry(monkeypatch):
    graph = {"nodes": [node(str(i), 0, 0) for i in range(100)], "edges": [], "padding": ""}
    value = request(graph, {"origin": [100000000000000, 100000000000000]})
    # Leave enough space for the Observation envelope but less than the growth
    # caused by replacing 200 short coordinates with large finite coordinates.
    available = 1048576 - 1000 - len(encode_json(tagged(value)))
    value["graph"]["padding"] = "x" * available
    assert len(encode_json(tagged(value))) == 1048576 - 1000
    calls = []
    delegated = layout.layout_graph

    def geometry(*args, **kwargs):
        calls.append(True)
        return delegated(*args, **kwargs)

    monkeypatch.setattr(layout, "layout_graph", geometry)
    with pytest.raises(ApiError) as error:
        layout.execute_layout(None, {"request": {"value": tagged(value), "sources": []}})
    assert error.value.error["code"] == "size_limit"
    assert error.value.error["message"] == "Layout proposal rejected: byte_limit"
    assert calls == [True]


@pytest.mark.parametrize("limit", ["nodes", "edges"])
def test_adapter_count_limits_are_inclusive(limit):
    if limit == "nodes":
        graph = {"nodes": [node(str(i)) for i in range(1024)], "edges": []}
    else:
        graph = {"nodes": [node("a"), node("b")],
                 "edges": [edge(str(i), "a", "b") for i in range(4096)]}
    inputs = {"request": {"value": tagged(request(graph)), "sources": []}}
    result = layout.execute_layout(None, inputs)["value"]["value"]
    assert len(result[limit]) == len(graph[limit])
    assert result["edges"] == graph["edges"]


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"),
                                        ("artifact_sha256", "invalid_version")])
def test_publication_validates_real_source_and_artifact_pins(tmp_path, field, code):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        pin = retained(runtime, root, layout)
        body = layout.layout_definition(pin)
        body["implementation"]["code"][field] = "0" * 64
        rejected = runtime.invoke({"id": "bad-pin", "op": "definition.put", "args": {"body": body}})
        assert rejected["disposition"] == "rejected"
        assert rejected["error"]["code"] == code
        assert records(runtime) == {}
        valid = put(runtime, layout.layout_definition(pin))
        target = edit(runtime, root, [add("layout", valid)])["refs"]["layout"]
        assert saved(runtime, submit(runtime, target, "valid", {"request": tagged(request())}))["value"] == tagged(FORK_EXPECTED)


def test_documented_tagged_request_and_result_through_retained_runtime(tmp_path):
    guide = (Path(__file__).resolve().parents[1] / "docs/layout.md").read_text(encoding="utf-8")
    examples = [json.loads(block.split("```", 1)[0]) for block in guide.split("```json\n")[1:]]
    assert len(examples) == 2
    supplied, expected = examples
    original = deepcopy(supplied)
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        declared = put(runtime, layout.layout_definition(retained(runtime, root, layout)))
        target = edit(runtime, root, [add("layout", declared)])["refs"]["layout"]
        receipt = submit(runtime, target, "documented", {"request": supplied})
        assert records(runtime)["documented"]["status"] == "succeeded"
        assert saved(runtime, receipt)["value"] == expected
        assert supplied == original
