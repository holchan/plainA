"""Translation proposals through installed leaves and real retained occurrences."""

import builtins
from contextlib import closing
from copy import deepcopy
import io
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import uuid

import pytest

from plaina import graph_clipboard as clipboard, node_library
from plaina.api import ApiError
from plaina.definitions import load_leaf
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from test_graph_selection_node import (OBJECT, change, databases, records, request_producer,
                                       retained, submission, tagged)
from test_runtime import TEXT, add, binding, definition, edit, page, port, put, saved, submit


PORTS = [{"id": "out", "label": "Out", "direction": "out"},
         {"id": "in", "label": "In", "direction": "in"}]
A = {"id": "a", "label": "Caf\u00e9", "x": 1, "y": 2, "ports": PORTS,
     "metadata": {"flags": [None, False, 0], "$ref": "missing/opaque.json"}}
B = {"id": "b", "label": "B", "x": 10, "y": 20, "ports": PORTS}
C = {"id": "c", "label": "\u6771\u4eac", "x": 30, "y": 40, "ports": PORTS,
     "metadata": {"file": "literal://never-read"}}
EDGES = [{"id": "a", "source": {"node": "a", "port": "out", "hint": False},
          "target": {"node": "b", "port": "in"}, "metadata": [None, 0]},
         {"id": "boundary", "source": {"node": "b", "port": "out"},
          "target": {"node": "c", "port": "in"}}]
GRAPH = {"nodes": [A, B, C], "edges": EDGES, "view": {"zoom": 1.5}}
EXPECTED = {"nodes": [{**A, "x": 4, "y": 0}, {**B, "x": 13, "y": 18}, C],
            "edges": EDGES, "view": {"zoom": 1.5}}


def request():
    return deepcopy({"graph": GRAPH, "selected_node_ids": ["b", "a"], "offset": {"x": 3, "y": -2}})


def published(runtime):
    root = page(runtime)
    code = retained(runtime, root, clipboard)
    declared = put(runtime, clipboard.translation_definition(code))
    target = edit(runtime, root, [add("translation", declared)])["refs"]["translation"]
    return root, target, code, declared


def compose(runtime, value, sink=None):
    root, target, code, declared = published(runtime)
    producer = request_producer(runtime, {})
    refs = edit(runtime, root, [add("producer", producer)])["refs"]
    refs["translation"] = target
    edit(runtime, root, [binding(("producer", "value"), ("translation", "request"))])
    change(runtime, refs["producer"], value)
    if sink is not None:
        library = retained(runtime, root, node_library)
        select = node_library.node_definition(library, "select")
        next(p for p in select["ports"] if p["id"] == "input")["type"] = deepcopy(OBJECT)
        encoder = put(runtime, node_library.node_definition(library, "encode_json"))
        output = definition(runtime, runtime.sources, '''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in", schema=TEXT), port("value")],
            behavior="explicit", effects=["local_commit"])
        refs.update(edit(runtime, root, [add("select", put(runtime, select), {"path": tagged([])}),
            add("encode", encoder), add("sink", output, {"sink": str(sink)})])["refs"])
        edit(runtime, root, [binding(("translation", "value"), ("select", "input")),
            binding(("select", "value"), ("encode", "input")),
            binding(("encode", "value"), ("sink", "input"))])
    assert records(runtime) == {}
    return root, refs, code, declared


def count_translations(monkeypatch, code):
    leaf = load_leaf({**code, "entrypoint": "execute_translation"}, Path(clipboard.__file__).read_bytes())
    delegated = leaf.__globals__["translate_selection"]
    calls = []

    def translate(*args, **kwargs):
        calls.append(True)
        return delegated(*args, **kwargs)

    monkeypatch.setitem(leaf.__globals__, "translate_selection", translate)
    return calls


def test_composed_preview_capture_edit_reopen_and_replay(tmp_path, monkeypatch):
    workspace, sink, reference = tmp_path / "workspace", tmp_path / "sink", tmp_path / "opaque"
    sink.write_bytes(b"effect sentinel\n")
    reference.write_bytes(b"reference sentinel\x00\xff")
    supplied = request()
    supplied["graph"]["nodes"][2]["metadata"]["file"] = str(reference)
    original = deepcopy(supplied)
    expected = deepcopy(EXPECTED)
    expected["nodes"][2]["metadata"]["file"] = str(reference)
    with open_workspace(workspace) as runtime:
        root, refs, code, declared = compose(runtime, supplied, sink)
        topology = runtime.inspect(root)["body"]
        body = runtime.inspect(declared["ref"])["body"]
        assert body["ports"] == [port("run", "in", action=True),
                                  port("request", "in", schema=OBJECT), port("value", schema=OBJECT)]
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_translation"}
        before = databases(workspace)

        def forbidden(*args, **kwargs):
            pytest.fail("Preview allocated an ID or invoked an external effect")

        def guarded(opener):
            def check(path, *args, **kwargs):
                assert str(path) not in {str(reference), str(sink), "missing/opaque.json"}
                return opener(path, *args, **kwargs)
            return check

        with monkeypatch.context() as patch:
            patch.setattr(builtins, "open", guarded(builtins.open))
            patch.setattr(io, "open", guarded(io.open))
            patch.setattr(uuid, "uuid4", forbidden)
            patch.setattr(subprocess, "Popen", forbidden)
            for _ in range(2):
                result = runtime.evaluate({"node": refs["translation"], "port": "value"})
                assert result["value"] == tagged(expected)
                encoded = runtime.evaluate({"node": refs["encode"], "port": "value"})
                assert encoded["value"] == {"kind": "text", "value": json.dumps(
                    expected, ensure_ascii=False, sort_keys=True, separators=(",", ":"))}
                result["value"]["value"]["nodes"][0]["metadata"]["flags"].append("caller edit")
        assert databases(workspace) == before
        assert supplied == original
        calls = count_translations(monkeypatch, code)
        accepted_command = submission(runtime, refs["translation"], "original")
        receipt = runtime.invoke(accepted_command)
        assert receipt["disposition"] == "accepted"
        assert calls == [True]
        evidence = records(runtime)["original"]
        assert evidence["status"] == "succeeded"
        assert evidence["dispatch"] == "not_dispatched"
        assert evidence["definition"] == declared
        sources = [{"kind": "state", "ref": refs["producer"],
                    "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]},
                   {"kind": "definition", **runtime.inspect(refs["producer"])["body"]["definition"]}]
        assert evidence["inputs"] == {"request": {"value": tagged(original), "sources": sources}}
        first = {"value": tagged(expected), "sources": [*sources, {"kind": "definition", **declared}]}
        assert evidence["outputs"] == {"value": first}
        assert saved(runtime, receipt) == first
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            stored = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                                (code["sha256"], code["artifact_sha256"])).fetchone()[0]
        assert stored == Path(clipboard.__file__).read_bytes()
        revised = request()
        revised["offset"] = {"x": -1, "y": 0}
        revised["selected_node_ids"] = ["b"]
        revised["graph"]["nodes"][0]["label"] = "Edited draft"
        expected_revision = {**GRAPH, "nodes": [{**A, "label": "Edited draft"}, {**B, "x": 9}, C]}
        change(runtime, refs["producer"], revised)
        revision = runtime.inspect(refs["producer"])["body"]["state_revision"]
        assert revision != sources[0]["revision"]
        before = databases(workspace)
        assert runtime.evaluate({"node": refs["translation"], "port": "value"})["value"] == tagged(expected_revision)
        assert databases(workspace) == before
        second = submit(runtime, refs["translation"], "revised")
        assert saved(runtime, second)["value"] == tagged(expected_revision)
        revised_evidence = records(runtime)["revised"]
        assert revised_evidence["inputs"]["request"] == {
            "value": tagged(revised), "sources": [{**sources[0], "revision": revision}, sources[1]]}
        assert records(runtime)["original"] == evidence
        assert saved(runtime, receipt) == first
        assert runtime.inspect(root)["body"] == topology
    with open_workspace(workspace) as runtime:
        calls.clear()
        before = databases(workspace)
        assert records(runtime) == {"original": evidence, "revised": revised_evidence}
        observed = saved(runtime, receipt)
        assert observed == first
        observed["value"]["value"]["edges"].clear()
        assert saved(runtime, receipt) == first
        assert saved(runtime, second)["value"] == tagged(expected_revision)
        assert runtime.invoke(accepted_command) == receipt
        conflict = deepcopy(accepted_command)
        conflict["args"]["inputs"] = {"request": tagged(revised)}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert calls == []
        assert databases(workspace) == before
        assert runtime.evaluate({"node": refs["translation"], "port": "value"})["value"] == tagged(expected_revision)
        assert calls == [True]
        assert runtime.inspect(root)["body"] == topology
    assert sink.read_bytes() == b"effect sentinel\n"
    assert reference.read_bytes() == b"reference sentinel\x00\xff"


def test_empty_selection_and_zero_axes_preserve_representation_and_detach(tmp_path):
    value = request()
    value["graph"]["nodes"][0]["x"] = -0.0
    value["graph"]["nodes"][1]["x"] = 0.0
    value["offset"] = {"x": -0.0, "y": 0.0}
    with open_workspace(tmp_path / "workspace") as runtime:
        _, target, _, _ = published(runtime)
        for identity, selection in [("empty", []), ("zero", ["c", "b", "a"])]:
            value["selected_node_ids"] = selection
            receipt = submit(runtime, target, identity, {"request": tagged(value)})
            output = saved(runtime, receipt)["value"]["value"]
            assert output == value["graph"]
            for node, kind, sign in zip(output["nodes"], (float, float, int), (-1, 1, 1)):
                assert type(node["x"]) is kind
                assert math.copysign(1, node["x"]) == sign
                assert type(node["y"]) is int
            output["nodes"][0]["metadata"]["flags"].clear()
            assert saved(runtime, receipt)["value"]["value"] == value["graph"]
    assert value["graph"]["nodes"][0]["metadata"]["flags"] == [None, False, 0]


def malformed(case):
    value = request()
    if case == "unknown":
        value["selected_node_ids"] = ["private-marker"]
    elif case == "duplicate":
        value["selected_node_ids"] = ["b", "b"]
    elif case == "unselected":
        value["graph"]["nodes"][2]["ports"][0]["direction"] = "private-marker"
    elif case == "offset":
        value["offset"] = {"x": 1, "private-marker": 2}
    elif case == "overflow":
        value["graph"]["nodes"][1]["x"] = 999_999_999
    elif case == "extra":
        value["private-marker"] = True
    elif case == "retention":
        value["graph"]["padding"] = "x" * 530_000
    return value


@pytest.mark.parametrize("case,code,detail", [
    ("unknown", "invalid_result", "unknown_selection"),
    ("duplicate", "invalid_result", "duplicate_selection"),
    ("unselected", "invalid_result", "invalid_ports"),
    ("offset", "invalid_result", "invalid_offset"),
    ("overflow", "invalid_result", "invalid_position"),
    ("extra", "invalid_result", "exactly graph, selected_node_ids and offset"),
    ("retention", "size_limit", "Retained output"),
])
def test_failed_occurrence_is_retained_and_correctable(tmp_path, case, code, detail):
    workspace = tmp_path / "workspace"
    invalid = malformed(case)
    original = deepcopy(invalid)
    with open_workspace(workspace) as runtime:
        _, refs, _, _ = compose(runtime, invalid)
        before = databases(workspace)
        preview = runtime.evaluate({"node": refs["translation"], "port": "value"})
        assert preview["error"]["code"] == code
        assert records(runtime) == {}
        assert databases(workspace) == before
        receipt = submit(runtime, refs["translation"], "failed")
        failed = records(runtime)["failed"]
        assert failed["status"] == "failed"
        assert failed["outputs"] is None
        assert failed["error"]["code"] == code
        assert detail in failed["error"]["message"]
        assert "private-marker" not in json.dumps(failed["error"])
        assert failed["inputs"]["request"]["value"] == tagged(original)
        assert invalid == original
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change(runtime, refs["producer"], request())
        assert runtime.evaluate({"node": refs["translation"], "port": "value"})["value"] == tagged(EXPECTED)
        recovered = submit(runtime, refs["translation"], "corrected")
        assert saved(runtime, recovered)["value"] == tagged(EXPECTED)
        assert records(runtime)["failed"] == failed
    with open_workspace(workspace) as runtime:
        assert set(records(runtime)) == {"failed", "corrected"}
        assert records(runtime)["failed"] == failed
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, recovered)["value"] == tagged(EXPECTED)


@pytest.mark.parametrize("metadata,detail", [
    ("\ud800", "invalid_unicode"), (float("inf"), "non_finite_number"),
    ((1, 2), "unsupported_type"), ([None] * 100_000, "value_limit"),
])
def test_unselected_metadata_is_validated_before_translation(monkeypatch, metadata, detail):
    value = request()
    value["graph"]["nodes"][2]["metadata"] = metadata

    def forbidden(*args, **kwargs):
        pytest.fail("Incomplete request validation allowed translation")

    monkeypatch.setattr(clipboard, "translate_selection", forbidden)
    with pytest.raises(ApiError) as error:
        clipboard.execute_translation(None, {"request": {"value": tagged(value), "sources": []}})
    assert error.value.error["message"] == "Graph translation rejected: " + detail
    assert error.value.error["code"] == ("size_limit" if detail == "value_limit" else "invalid_result")


def test_complete_tagged_request_budget_precedes_translation(monkeypatch):
    value = request()
    value["graph"]["padding"] = ""
    value["graph"]["padding"] = "x" * (clipboard.GRAPH_LIMITS.max_bytes - len(encode_json(tagged(value))) + 1)
    for item in (value["graph"], value["selected_node_ids"], value["offset"]):
        encode_json(item, limits=clipboard.GRAPH_LIMITS)

    def forbidden(*args, **kwargs):
        pytest.fail("Oversized complete request reached translation")

    monkeypatch.setattr(clipboard, "translate_selection", forbidden)
    with pytest.raises(ApiError) as error:
        clipboard.execute_translation(None, {"request": {"value": tagged(value), "sources": []}})
    assert error.value.error["code"] == "size_limit"
    assert error.value.error["message"] == "Graph translation rejected: byte_limit"


def test_complete_tagged_output_budget_includes_envelope():
    # Many short coordinates grow enough to outweigh the request/selection envelope.
    nodes = [{"id": str(i), "label": "N", "x": 0, "y": 0, "ports": []} for i in range(1000)]
    graph = {"nodes": nodes, "edges": [], "padding": ""}
    proposed = {**graph, "nodes": [{**node, "x": 1_000_000_000, "y": 1_000_000_000} for node in nodes]}
    padding = "x" * (clipboard.GRAPH_LIMITS.max_bytes - len(encode_json(proposed)) - 1)
    graph["padding"] = proposed["padding"] = padding
    value = {"graph": graph, "selected_node_ids": [node["id"] for node in nodes],
             "offset": {"x": 1_000_000_000, "y": 1_000_000_000}}
    encode_json(tagged(value), limits=clipboard.GRAPH_LIMITS)
    encode_json(proposed, limits=clipboard.GRAPH_LIMITS)
    assert clipboard.translate_selection(graph, value["selected_node_ids"], offset=value["offset"]) == proposed
    with pytest.raises(ApiError) as error:
        clipboard.execute_translation(None, {"request": {"value": tagged(value), "sources": []}})
    assert error.value.error["code"] == "size_limit"
    assert error.value.error["message"] == "Graph translation rejected: byte_limit"
    assert all(node["x"] == node["y"] == 0 for node in graph["nodes"])


def test_factory_and_direct_results_are_independent():
    code = {"source": {"workspace": "w", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "original"}
    original = deepcopy(code)
    first = clipboard.translation_definition(code)
    second = clipboard.translation_definition(code)
    first["implementation"]["code"]["source"]["object"] = "changed"
    first["ports"][1]["type"]["properties"]["value"]["type"] = "array"
    assert code == original
    assert second["implementation"]["code"] == {**original, "entrypoint": "execute_translation"}
    assert second["ports"][1]["type"] == OBJECT
    inputs = {"request": {"value": tagged(request()), "sources": []}}
    before = deepcopy(inputs)
    result = clipboard.execute_translation(None, inputs)
    assert result == {"value": tagged(EXPECTED)}
    result["value"]["value"]["nodes"][0]["metadata"]["flags"].clear()
    assert inputs == before
    independent = clipboard.execute_translation(None, inputs)
    inputs["request"]["value"]["value"]["graph"]["nodes"][0]["metadata"]["flags"].clear()
    assert independent == {"value": tagged(EXPECTED)}
