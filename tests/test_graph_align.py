"""Literal alignment oracles and installed retained Runtime boundaries."""

from contextlib import closing
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import sqlite3

import pytest

from plaina import graph_align as alignment, graph_clipboard, node_library, text
from plaina.api import ApiError
from plaina.definitions import load_leaf, text_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore
from test_runtime import (TEXT, add, binding, command, definition, edit, page,
                          port, put, saved, submit)


OBJECT = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
          "properties": {"kind": {"const": "json"}, "value": {"type": "object"}}}
MESSAGES = {
    "invalid_command": "Alignment requires a valid graph, axis and coordinate",
    "invalid_selection": "Alignment requires unique existing node IDs",
    "invalid_utf8": "Alignment requires strict Unicode",
    "size_limit": "Alignment exceeds its resource limits",
}
PORTS = [{"id": "out", "label": "Saída", "direction": "out", "hint": [False, None]},
         {"id": "in", "label": "入力", "direction": "in"}]
C = {"id": "c", "label": "東京", "x": -3, "y": 8, "ports": PORTS,
     "metadata": {"literal": [None, False, "<script>never execute</script>"],
                  "$ref": "missing/never-read.json"}}
A = {"id": "a", "label": "Café", "x": 10, "y": 2, "ports": PORTS,
     "metadata": {"values": [0, 0.0, -0.0]}}
B = {"id": "b", "label": "🧭", "x": 4, "y": -1, "ports": PORTS}
ENTER = {"id": "enter", "source": {"node": "c", "port": "out", "opaque": ["a"]},
         "target": {"node": "a", "port": "in"}, "label": "crossing"}
AB = {"id": "a", "source": {"node": "a", "port": "out"},
      "target": {"node": "b", "port": "in"}, "style": [None, False, 0]}
SELF = {"id": "self", "source": {"node": "a", "port": "out"},
        "target": {"node": "a", "port": "in"}}
PARALLEL = {"id": "parallel", "source": {"node": "a", "port": "out"},
            "target": {"node": "b", "port": "in"}}
GRAPH = {"nodes": [C, A, B], "edges": [ENTER, AB, SELF, PARALLEL],
         "view": {"zoom": 1.25, "bookmarks": [{"node": "b"}]}}
X_ALIGNED = {"nodes": [C, {**A, "x": 7}, {**B, "x": 7}],
             "edges": [ENTER, AB, SELF, PARALLEL], "view": GRAPH["view"]}
Y_ALIGNED = {"nodes": [C, {**A, "y": -5}, {**B, "y": -5}],
             "edges": [ENTER, AB, SELF, PARALLEL], "view": GRAPH["view"]}


def tagged(value):
    return {"kind": "json", "value": value}


def request():
    return deepcopy({"graph": GRAPH, "selected_node_ids": ["b", "a"],
                     "axis": "x", "coordinate": 7})


def invoke_leaf(value):
    return alignment.execute_alignment(None, {"request": {"value": tagged(value), "sources": []}})


def rejected(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.error == {"code": code, "message": MESSAGES[code],
                                  "refs": [], "evidence": []}
    assert "private-marker" not in str(caught.value)


def test_literal_axes_preserve_complete_graph_source_order_and_input():
    supplied = request()
    original = deepcopy(supplied)
    assert alignment.align_selection(**supplied) == X_ALIGNED
    supplied.update(axis="y", coordinate=-5)
    assert alignment.align_selection(**supplied) == Y_ALIGNED
    assert supplied["graph"] == original["graph"]
    assert supplied["selected_node_ids"] == ["b", "a"]
    assert invoke_leaf(original) == {"value": tagged(X_ALIGNED)}


def test_empty_and_all_selections_and_empty_graph_are_validated():
    assert alignment.align_selection(GRAPH, [], axis="x", coordinate=7) == GRAPH
    expected = {**GRAPH, "nodes": [{**C, "y": -5}, {**A, "y": -5}, {**B, "y": -5}]}
    assert alignment.align_selection(GRAPH, ["b", "c", "a"], axis="y", coordinate=-5) == expected
    assert alignment.align_selection({"nodes": [], "edges": [], "meta": []}, [],
                                     axis="x", coordinate=0) == {"nodes": [], "edges": [], "meta": []}
    broken = deepcopy(GRAPH)
    broken["edges"][0]["target"]["port"] = "private-marker"
    rejected(lambda: alignment.align_selection(broken, [], axis="x", coordinate=7), "invalid_command")


@pytest.mark.parametrize("axis,coordinate", [("x", -0.0), ("y", 0.0), ("x", 0),
    ("x", -1_000_000_000), ("y", 1_000_000_000.0)])
def test_coordinate_representation_signed_zero_and_inclusive_bounds(axis, coordinate):
    graph = deepcopy(GRAPH)
    graph["nodes"][0].update(x=-0.0, y=-0.0)
    graph["nodes"][1].update(x=-0.0, y=-0.0)
    result = alignment.align_selection(graph, ["a", "b"], axis=axis, coordinate=coordinate)
    other = "y" if axis == "x" else "x"
    for node in result["nodes"][1:]:
        assert node[axis] == coordinate and type(node[axis]) is type(coordinate)
        assert math.copysign(1, node[axis]) == math.copysign(1, coordinate)
    assert type(result["nodes"][1][other]) is float
    assert math.copysign(1, result["nodes"][1][other]) == -1
    assert math.copysign(1, result["nodes"][0]["x"]) == -1
    assert math.copysign(1, result["nodes"][0]["y"]) == -1


def test_invalid_axes_coordinates_and_selection_have_payload_free_errors():
    class Integer(int):
        pass

    for axis in ("X", "private-marker", "", None, ["x"]):
        rejected(lambda: alignment.align_selection(GRAPH, [], axis=axis, coordinate=0), "invalid_command")
    for coordinate in (True, "private-marker", None, float("inf"), float("nan"),
                       -1_000_000_001, 1_000_000_001.0, Integer(7)):
        rejected(lambda: alignment.align_selection(GRAPH, [], axis="x", coordinate=coordinate),
                 "invalid_command")
    for selected in (None, "a", ("a",), ["a", "a"], ["a", "private-marker"],
                     [False], [""], ["control\n"], ["a" * 257], ["a"] * 1001):
        rejected(lambda: alignment.align_selection(GRAPH, selected, axis="x", coordinate=0),
                 "invalid_selection")


@pytest.mark.parametrize("value,code", [("\ud800", "invalid_utf8"),
    (float("inf"), "invalid_command"), ((1, 2), "invalid_command"),
    ([None] * 100_000, "size_limit"), ("x" * 1_048_576, "size_limit")],
    ids=["unicode", "nonfinite", "unsupported", "values", "bytes"])
def test_complete_unselected_metadata_is_admitted(value, code):
    supplied = request()
    supplied["selected_node_ids"] = []
    supplied["graph"]["nodes"][0]["metadata"]["hostile"] = value
    rejected(lambda: alignment.align_selection(**supplied), code)
    rejected(lambda: invoke_leaf(supplied), code)


def test_graph_and_selection_id_errors_are_distinct_and_unicode_is_rejected():
    malformed = deepcopy(GRAPH)
    malformed["nodes"][0]["id"] = ""
    rejected(lambda: alignment.align_selection(malformed, [], axis="x", coordinate=0), "invalid_command")
    rejected(lambda: alignment.align_selection(GRAPH, ["\udfff"], axis="y", coordinate=0), "invalid_utf8")
    too_many = {"nodes": [deepcopy(C) for _ in range(1001)], "edges": []}
    rejected(lambda: alignment.align_selection(too_many, [], axis="y", coordinate=0), "size_limit")
    port_excess = {"nodes": [{**C, "ports": [
        {"id": str(i), "label": "", "direction": "out"} for i in range(257)]}], "edges": []}
    rejected(lambda: alignment.align_selection(port_excess, [], axis="x", coordinate=0), "size_limit")
    malformed["nodes"][0] = {**C, "ports": None}
    rejected(lambda: alignment.align_selection(malformed, [], axis="x", coordinate=0), "invalid_command")


def test_combined_request_byte_depth_value_limits_and_output_growth():
    limits = graph_clipboard.GRAPH_LIMITS
    value = request()
    value["selected_node_ids"] = []
    value["graph"]["padding"] = ""
    remaining = limits.max_bytes - len(encode_json(tagged(value), limits=limits))
    value["graph"]["padding"] = "x" * remaining
    assert len(encode_json(tagged(value), limits=limits)) == limits.max_bytes
    assert alignment.align_selection(**value) == value["graph"]
    value["graph"]["padding"] += "x"
    assert len(encode_json(value["graph"], limits=limits)) < limits.max_bytes
    rejected(lambda: alignment.align_selection(**value), "size_limit")
    rejected(lambda: invoke_leaf(value), "size_limit")

    # The graph alone fits at depth 32; the complete envelope does not.
    nested = []
    for _ in range(30):
        nested = [nested]
    value = {"graph": {"nodes": [], "edges": [], "nested": nested},
             "selected_node_ids": [], "axis": "x", "coordinate": 0}
    encode_json(value["graph"], limits=limits)
    rejected(lambda: invoke_leaf(value), "size_limit")

    # Graph: 7 occurrences before padding's items; envelope adds 15 more.
    value["graph"] = {"nodes": [], "edges": [], "padding": [None] * 99_990}
    encode_json(value["graph"], limits=limits)
    rejected(lambda: alignment.align_selection(**value), "size_limit")

    nodes = [{"id": str(i), "label": "", "x": 0, "y": 0, "ports": []} for i in range(20)]
    value = {"graph": {"nodes": nodes, "edges": [], "padding": ""},
             "selected_node_ids": [str(i) for i in range(20)],
             "axis": "x", "coordinate": -1_000_000_000.0}
    remaining = limits.max_bytes - len(encode_json(tagged(value), limits=limits))
    value["graph"]["padding"] = "x" * remaining
    encode_json(tagged(value), limits=limits)
    original = deepcopy(value)
    rejected(lambda: alignment.align_selection(**value), "size_limit")
    assert value == original


def test_declaration_and_nested_results_are_independent():
    code = {"source": {"workspace": "w", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "original"}
    original = deepcopy(code)
    first = alignment.alignment_definition(code)
    second = alignment.alignment_definition(code)
    assert first["ports"] == [port("run", "in", action=True),
                              port("request", "in", schema=OBJECT), port("value", schema=OBJECT)]
    assert first["defaults"] == {}
    assert first["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert first["execution"] == {"behavior": "pure", "effects": []}
    first["implementation"]["code"]["source"]["object"] = "changed"
    first["ports"][1]["type"]["properties"]["value"]["type"] = "array"
    assert code == original
    assert second["implementation"]["code"] == {**original, "entrypoint": "execute_alignment"}
    assert second["ports"][1]["type"] == OBJECT
    value = request()
    untouched = deepcopy(value)
    result = invoke_leaf(value)
    result["value"]["value"]["nodes"][0]["ports"][0]["hint"].append("caller")
    result["value"]["value"]["view"]["bookmarks"][0]["node"] = "changed"
    assert value == untouched
    assert invoke_leaf(value) == {"value": tagged(X_ALIGNED)}
    detached = alignment.align_selection(GRAPH, [], axis="x", coordinate=7)
    detached["nodes"][0]["ports"][0]["hint"].append("independent alias")
    assert detached["nodes"][1]["ports"] == PORTS
    assert GRAPH == untouched["graph"]


def test_hostile_unselected_objects_never_invoke_conversion_hooks():
    calls = []

    class Hostile:
        def __deepcopy__(self, memo):
            calls.append("copy")
            raise AssertionError("Unexpected copying")

        def __str__(self):
            calls.append("string")
            raise AssertionError("Unexpected coercion")

    value = request()
    value["graph"]["nodes"][0]["metadata"]["hostile"] = Hostile()
    rejected(lambda: invoke_leaf(value), "invalid_command")
    assert calls == []


def retained(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run against an isolated installed candidate wheel"
    path = Path(module.__file__).resolve()
    data = path.read_bytes()
    assert data == (Path(__file__).resolve().parents[1] / "src/plaina" / path.name).read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    observation = runtime.read({"kind": "capture", "capture": capture})
    assert observation["value"]["value"].encode("utf-8") == data
    digest = hashlib.sha256(data).hexdigest()
    assert observation["sources"][0]["sha256"] == digest
    return {"source": capture, "sha256": digest, "artifact_sha256": artifact, "entrypoint": "original"}


def records(runtime):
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


def submission(runtime, target, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": target, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(target)["body"]["definition"]["revision"]}}


def count_alignments(monkeypatch, code):
    leaf = load_leaf({**code, "entrypoint": "execute_alignment"}, Path(alignment.__file__).read_bytes())
    delegated = leaf.__globals__["align_selection"]
    calls = []

    def observed(*args, **kwargs):
        calls.append(True)
        return delegated(*args, **kwargs)

    monkeypatch.setitem(leaf.__globals__, "align_selection", observed)
    return calls


def change(runtime, producer, value):
    command(runtime, "state.compare_set", {"instance": producer,
        "expected_revision": runtime.inspect(producer)["body"]["state_revision"],
        "value": {"text": json.dumps(value, ensure_ascii=False, separators=(",", ":"))}})


def compose(runtime, sink, value):
    root = page(runtime)
    code = retained(runtime, root, alignment)
    declared = put(runtime, alignment.alignment_definition(code))
    producer = put(runtime, text_definition(retained(runtime, root, text)))
    library = retained(runtime, root, node_library)

    def ordinary(operation, narrowed):
        body = node_library.node_definition(library, operation)
        # Runtime bindings require equal schemas. Narrow only the object ports;
        # implementations remain the actual retained Decode/Select/Encode leaves.
        for entry in body["ports"]:
            if entry["id"] in narrowed:
                entry["type"] = deepcopy(OBJECT)
        return put(runtime, body)

    decoder = ordinary("decode_json", {"value"})
    selector = ordinary("select", {"input"})
    encoder = ordinary("encode_json", set())
    output = definition(runtime, runtime.sources, '''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in", schema=TEXT), port("value")],
        behavior="explicit", effects=["local_commit"])
    refs = edit(runtime, root, [add("text", producer), add("decode", decoder), add("align", declared),
        add("select", selector, {"path": tagged([])}), add("encode", encoder),
        add("sink", output, {"sink": str(sink)})])["refs"]
    edit(runtime, root, [binding(("text", "value"), ("decode", "input")),
        binding(("decode", "value"), ("align", "request")),
        binding(("align", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
        binding(("encode", "value"), ("sink", "input"))])
    change(runtime, refs["text"], value)
    assert records(runtime) == {} and sink.read_bytes() == b"effect sentinel\n"
    return root, refs, code, {"align": declared, "text": producer, "decode": decoder}


def consumed(runtime, refs, definitions, value):
    return {"value": tagged(value), "sources": [
        {"kind": "state", "ref": refs["text"],
         "revision": runtime.inspect(refs["text"])["body"]["state_revision"]},
        {"kind": "definition", **definitions["text"]},
        {"kind": "definition", **definitions["decode"]}]}


def test_installed_composition_preview_capture_edit_reopen_and_replay(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"effect sentinel\n")
    reference = tmp_path / "opaque.json"
    reference.write_bytes(b"reference sentinel\x00\xff")
    value = request()
    value["graph"]["nodes"][0]["metadata"]["$ref"] = str(reference)
    expected = deepcopy(X_ALIGNED)
    expected["nodes"][0]["metadata"]["$ref"] = str(reference)
    with open_workspace(workspace) as runtime:
        root, refs, code, definitions = compose(runtime, sink, value)
        topology = runtime.inspect(root)["body"]
        calls = count_alignments(monkeypatch, code)
        before = databases(workspace)
        actual_open = Path.open
        reads = []

        def observed_open(path, *args, **kwargs):
            if path == reference:
                reads.append(True)
            return actual_open(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", observed_open)
            for _ in range(2):
                assert runtime.evaluate({"node": refs["align"], "port": "value"})["value"] == tagged(expected)
                assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged(expected)
                assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
                    "kind": "text", "value": json.dumps(expected, ensure_ascii=False,
                                                          sort_keys=True, separators=(",", ":"))}
            assert reads == []
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert len(calls) == 6 and records(runtime) == {} and databases(workspace) == before
        original_inputs = consumed(runtime, refs, definitions, value)
        original_command = submission(runtime, refs["align"], "original")
        receipt = runtime.invoke(original_command)
        assert receipt["error"] is None and len(calls) == 7
        original = records(runtime)["original"]
        assert original["status"] == "succeeded" and original["error"] is None
        assert original["definition"] == definitions["align"]
        assert original["inputs"] == {"request": original_inputs}
        expected_saved = {"value": tagged(expected), "sources": [
            *original_inputs["sources"], {"kind": "definition", **definitions["align"]}]}
        assert original["outputs"] == {"value": expected_saved}
        observed = saved(runtime, receipt)
        assert observed == expected_saved
        observed["value"]["value"]["nodes"][0]["metadata"]["literal"].append("caller")
        observed["sources"].clear()
        assert saved(runtime, receipt) == expected_saved and len(calls) == 7
        assert set(records(runtime)) == {"original"}

        revised = deepcopy(value)
        revised.update(axis="y", coordinate=-5)
        revised["graph"]["nodes"][1]["x"] = 99
        revised_expected = deepcopy(expected)
        revised_expected["nodes"][1].update(x=99, y=-5)
        revised_expected["nodes"][2].update(x=4, y=-5)
        change(runtime, refs["text"], revised)
        revised_inputs = consumed(runtime, refs, definitions, revised)
        assert revised_inputs["sources"][0]["revision"] != original_inputs["sources"][0]["revision"]
        after_edit = databases(workspace)
        assert runtime.evaluate({"node": refs["align"], "port": "value"})["value"] == tagged(revised_expected)
        assert databases(workspace) == after_edit and set(records(runtime)) == {"original"}
        revised_command = submission(runtime, refs["align"], "revised")
        second = runtime.invoke(revised_command)
        revised_record = records(runtime)["revised"]
        assert revised_record["status"] == "succeeded"
        assert revised_record["inputs"] == {"request": revised_inputs}
        assert saved(runtime, second)["value"] == tagged(revised_expected)
        assert saved(runtime, receipt) == expected_saved and records(runtime)["original"] == original
        assert runtime.inspect(root)["body"] == topology
        assert sink.read_bytes() == b"effect sentinel\n"
        before_close = databases(workspace)
    with open_workspace(workspace) as runtime:
        calls.clear()
        assert databases(workspace) == before_close
        assert saved(runtime, receipt) == expected_saved
        assert saved(runtime, second)["value"] == tagged(revised_expected)
        assert records(runtime) == {"original": original, "revised": revised_record}
        assert runtime.invoke(original_command) == receipt
        assert runtime.invoke(revised_command) == second
        assert calls == [] and databases(workspace) == before_close
        assert sink.read_bytes() == b"effect sentinel\n"
        # Establish that this connected sink really writes only on its own Run.
        explicit = submit(runtime, refs["sink"], "explicit-publication")
        assert records(runtime)["explicit-publication"]["status"] == "succeeded"
        assert saved(runtime, explicit)["value"]["kind"] == "text"
        wire = json.dumps(revised_expected, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        assert sink.read_bytes() == b"effect sentinel\n" + wire.encode("utf-8")
        assert len(records(runtime)) == 3 and calls == [True]
    assert reference.read_bytes() == b"reference sentinel\x00\xff"


@pytest.mark.parametrize("case,error", [("late-selection", "invalid_selection"),
                                       ("retained-budget", "size_limit")])
def test_failed_occurrence_correction_and_reopen_preserve_original(tmp_path, monkeypatch, case, error):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"effect sentinel\n")
    invalid = request()
    if case == "late-selection":
        invalid["selected_node_ids"] = ["a", "private-marker"]
    else:
        invalid["graph"]["nodes"][0]["metadata"]["padding"] = "x" * 530_000
    with open_workspace(workspace) as runtime:
        _, refs, code, definitions = compose(runtime, sink, invalid if case == "late-selection" else request())
        calls = count_alignments(monkeypatch, code)
        original_inputs = (consumed(runtime, refs, definitions, invalid) if case == "late-selection"
                           else {"value": tagged(invalid), "sources": []})
        # Submit a large operand directly: resolving both its serialized Text
        # and decoded object would first exceed Runtime's preview memo budget.
        failed_command = submission(runtime, refs["align"], "failed",
                                    None if case == "late-selection" else {"request": tagged(invalid)})
        receipt = runtime.invoke(failed_command)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = records(runtime)["failed"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == error
        assert "private-marker" not in str(failed["error"])
        assert failed["inputs"] == {"request": original_inputs}
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert calls == [True] and set(records(runtime)) == {"failed"}
        change(runtime, refs["text"], request())
        after_edit = databases(workspace)
        assert runtime.invoke(failed_command) == receipt and calls == [True]
        corrected_command = submission(runtime, refs["align"], "corrected")
        corrected = runtime.invoke(corrected_command)
        assert records(runtime)["corrected"]["status"] == "succeeded"
        assert saved(runtime, corrected)["value"] == tagged(X_ALIGNED)
        assert records(runtime)["failed"] == failed
        assert set(records(runtime)) == {"failed", "corrected"}
        assert sink.read_bytes() == b"effect sentinel\n" and calls == [True, True]
        assert after_edit != databases(workspace)
        before_close = databases(workspace)
    with open_workspace(workspace) as runtime:
        calls.clear()
        assert records(runtime)["failed"] == failed
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, corrected)["value"] == tagged(X_ALIGNED)
        assert runtime.invoke(failed_command) == receipt
        assert runtime.invoke(corrected_command) == corrected
        assert calls == [] and databases(workspace) == before_close
        assert sink.read_bytes() == b"effect sentinel\n"


def test_retained_leaf_combined_budget_and_invalid_requests(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        code = retained(runtime, page(runtime), alignment)
        leaf = load_leaf({**code, "entrypoint": "execute_alignment"}, Path(alignment.__file__).read_bytes())
        value = request()
        value["graph"]["padding"] = ""
        available = graph_clipboard.GRAPH_LIMITS.max_bytes - len(encode_json(tagged(value)))
        value["graph"]["padding"] = "x" * (available + 1)
        encode_json(value["graph"], limits=graph_clipboard.GRAPH_LIMITS)
        with pytest.raises(ApiError) as caught:
            leaf(None, {"request": {"value": tagged(value), "sources": []}})
        assert caught.value.error["code"] == "size_limit"
        assert records(runtime) == {}
        for malformed in ({}, {"request": None}, {"request": {"value": tagged([]), "sources": []}},
                          {"request": {"value": tagged({**request(), "extra": "private-marker"}), "sources": []}}):
            with pytest.raises(ApiError) as caught:
                leaf(None, malformed)
            assert caught.value.error["code"] == "invalid_command"
            assert "private-marker" not in str(caught.value)


def test_runtime_required_request_and_signed_zero_survive_saved_read(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        code = retained(runtime, root, alignment)
        declared = put(runtime, alignment.alignment_definition(code))
        node = edit(runtime, root, [add("align", declared)])["refs"]["align"]
        calls = count_alignments(monkeypatch, code)
        for identity, inputs, error in (
                ("missing", {}, "missing_port"),
                ("bad-envelope", {"request": {"kind": "text", "value": "private-marker"}}, "invalid_command")):
            refused = runtime.invoke(submission(runtime, node, identity, inputs))
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
            assert refused["refs"] == {} and "private-marker" not in str(refused)
            assert calls == [] and records(runtime) == {}
        value = request()
        value["coordinate"] = -0.0
        value["graph"]["nodes"][1]["y"] = -0.0
        receipt = submit(runtime, node, "zero", {"request": tagged(value)})
        expected = deepcopy(X_ALIGNED)
        expected["nodes"][1].update(x=-0.0, y=-0.0)
        expected["nodes"][2]["x"] = -0.0
        assert saved(runtime, receipt)["value"] == tagged(expected)
        assert calls == [True]
    with open_workspace(workspace) as runtime:
        before = databases(workspace)
        result = saved(runtime, receipt)["value"]["value"]
        assert result == expected
        assert type(result["nodes"][0]["x"]) is int
        for value in (result["nodes"][1]["x"], result["nodes"][1]["y"], result["nodes"][2]["x"]):
            assert type(value) is float and math.copysign(1, value) == -1
        assert calls == [True] and databases(workspace) == before


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"),
    ("artifact_sha256", "invalid_version"), ("source", "capture_missing")])
def test_real_publication_refuses_invalid_source_and_digest(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        code = retained(runtime, page(runtime), alignment)
        body = alignment.alignment_definition(code)
        body["implementation"]["code"][field] = (
            {"workspace": runtime.workspace.id, "object": "missing"} if field == "source" else "0" * 64)
        refused = runtime.invoke({"id": "bad-pin", "op": "definition.put", "args": {"body": body}})
        assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
        assert refused["refs"] == {} and records(runtime) == {}


def test_documented_literal_example_uses_installed_candidate():
    guide = (Path(__file__).resolve().parents[1] / "docs/graph-alignment.md").read_text(encoding="utf-8")
    blocks = guide.split("```python\n")[1:]
    assert len(blocks) == 1
    exec(compile(blocks[0].split("```", 1)[0], "docs/graph-alignment.md", "exec"), {})
