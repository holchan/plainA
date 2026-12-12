"""Selection leaves through installed source, ordinary composition and durable evidence."""

from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3

import pytest

from plaina import graph_clipboard as clipboard, layout, node_library
from plaina.api import ApiError
from plaina.definitions import load_leaf
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore
from test_runtime import (TEXT, add, binding, command, definition, edit, page,
                          port, put, saved, submit)


OBJECT = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
          "properties": {"kind": {"const": "json"}, "value": {"type": "object"}}}

# Independent fixtures: source order differs from both topology and selection.
PORTS = [{"id": "out", "label": "Sa\u00edda", "direction": "out", "hint": None},
         {"id": "in", "label": "\u5165\u529b", "direction": "in", "hint": False}]
C = {"id": "c", "label": "\u6771\u4eac", "x": -8.5, "y": 0, "ports": PORTS,
     "metadata": {"unused": [None, False, 0]}}
A = {"id": "a", "label": "Caf\u00e9", "x": -2.25, "y": 3.5, "ports": PORTS,
     "value": {"$ref": "missing/opaque.json", "node": "c", "flags": [None, False, 0]}}
B = {"id": "b", "label": "\U0001f9ed", "x": 11, "y": -0.5, "ports": PORTS,
     "value": {"file": "literal://never-read", "edge": "enter"}}
AB = {"id": "a", "source": {"node": "a", "port": "out", "opaque": {"node": "c"}},
      "target": {"node": "b", "port": "in", "hint": False},
      "style": ["curved", None, False, 0], "reference": {"$ref": "missing/edge"}}
ENTER = {"id": "enter", "source": {"node": "c", "port": "out"},
         "target": {"node": "a", "port": "in"}}
LEAVE = {"id": "leave", "source": {"node": "b", "port": "out"},
         "target": {"node": "c", "port": "in"}}
SELF = {"id": "self", "source": {"node": "c", "port": "out"},
        "target": {"node": "c", "port": "in"}}
GRAPH = {"nodes": [C, A, B], "edges": [ENTER, AB, SELF, LEAVE],
         "view": {"zoom": 1.5, "title": "Omitted \u6771\u4eac"}}
EXTRACTED = {"nodes": [A, B], "edges": [AB]}
EXPECTED = {"graph": EXTRACTED, "excluded_edge_ids": ["enter", "leave"]}
ARRANGED = {"nodes": [{**A, "x": 0.0, "y": 0.0}, {**B, "x": 280.0, "y": 0.0}],
            "edges": [AB]}


def tagged(value):
    return {"kind": "json", "value": value}


def request(graph=GRAPH, selected=None):
    return deepcopy({"graph": graph, "selected_node_ids": ["b", "a"] if selected is None else selected})


def retained(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run against the candidate wheel in an isolated target"
    path = Path(module.__file__).resolve()
    data = path.read_bytes()
    assert data == (Path(__file__).resolve().parents[1] / "src/plaina" / path.name).read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    observed = runtime.read({"kind": "capture", "capture": capture})
    assert observed["value"]["value"].encode("utf-8") == data
    digest = hashlib.sha256(data).hexdigest()
    assert observed["sources"][0]["sha256"] == digest
    return {"source": capture, "sha256": digest, "artifact_sha256": artifact, "entrypoint": "untouched"}


def records(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return {json.loads(row[0])["command_id"]: json.loads(row[0]) for row in db.execute(
            "SELECT body FROM objects WHERE kind='execution' ORDER BY id")}


def databases(workspace):
    # Independent complete logical snapshots, including FileStore's database.
    result = {}
    for path in Path(workspace).rglob("*.sqlite3"):
        with closing(sqlite3.connect(path)) as db:
            result[str(path.relative_to(workspace))] = tuple(db.iterdump())
    assert result
    return result


def standalone(runtime):
    root = page(runtime)
    code = retained(runtime, root, clipboard)
    declared = put(runtime, clipboard.selection_definition(code))
    target = edit(runtime, root, [add("selection", declared)])["refs"]["selection"]
    assert records(runtime) == {}
    return root, target, code, declared


def request_producer(runtime, value):
    return definition(runtime, runtime.sources, '''
def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": state["value"]["value"]["request"]},
                      "sources": state["sources"]}}
''', [port("value", schema=OBJECT)], state={
        "schema": {"type": "object", "required": ["request"], "additionalProperties": False,
                   "properties": {"request": {"type": "object"}}}, "initial": {"request": value}})


def selection_with_sink(runtime, sink, value):
    """Keep failure/recovery tests at the producer/selection/effect boundary."""
    root, target, _, _ = standalone(runtime)
    producer = request_producer(runtime, {})
    output = definition(runtime, runtime.sources, '''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(b"unexpected selection effect")
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in", schema=OBJECT),
      port("value", schema=OBJECT)], behavior="explicit", effects=["local_commit"])
    refs = edit(runtime, root, [add("producer", producer),
                               add("sink", output, {"sink": str(sink)})])["refs"]
    refs["selection"] = target
    edit(runtime, root, [binding(("producer", "value"), ("selection", "request")),
                         binding(("selection", "value"), ("sink", "input"))])
    # Publish large invalid requests once, through their actual state owner.
    # They need not be copied into definitions or repeated during graph edits.
    change(runtime, refs["producer"], value)
    assert records(runtime) == {}
    assert sink.read_bytes() == b"effect sentinel\n"
    return refs


def compose(runtime, sink, value):
    root, target, code, declared = standalone(runtime)
    producer = request_producer(runtime, value)
    library = retained(runtime, root, node_library)

    def ordinary(operation, schemas=()):
        body = node_library.node_definition(library, operation)
        # Exact schemas are required for bindings. Narrow declarations only;
        # all Select/Object/Merge implementations remain the retained library.
        for key in schemas:
            next(p for p in body["ports"] if p["id"] == key)["type"] = deepcopy(OBJECT)
        return put(runtime, body)

    select = ordinary("select", ["input"])
    obj = ordinary("object", ["value"])
    merge = ordinary("merge", ["items", "value"])
    encoder = ordinary("encode_json")
    proposal = put(runtime, layout.layout_definition(retained(runtime, root, layout)))
    sink_definition = definition(runtime, runtime.sources, '''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in", schema=TEXT), port("value")],
        behavior="explicit", effects=["local_commit"])
    assert records(runtime) == {}
    refs = edit(runtime, root, [add("producer", producer),
        add("graph", select, {"path": tagged(["graph"])}),
        add("graph_object", obj, {"key": {"kind": "text", "value": "graph"}}),
        add("options_object", obj, {"key": {"kind": "text", "value": "options"}, "input": tagged({})}),
        add("merge", merge), add("layout", proposal), add("layout_graph", select, {"path": tagged([])}),
        add("encode", encoder), add("extract_encode", encoder),
        add("sink", sink_definition, {"sink": str(sink)})])["refs"]
    refs["selection"] = target
    assert records(runtime) == {}
    edit(runtime, root, [binding(("producer", "value"), ("selection", "request")),
        binding(("selection", "value"), ("graph", "input")),
        binding(("graph", "value"), ("graph_object", "input")),
        binding(("graph", "value"), ("extract_encode", "input")),
        binding(("options_object", "value"), ("merge", "items"), 20),
        binding(("graph_object", "value"), ("merge", "items"), 10),
        binding(("merge", "value"), ("layout", "request")),
        binding(("layout", "value"), ("layout_graph", "input")),
        binding(("layout_graph", "value"), ("encode", "input")),
        binding(("encode", "value"), ("sink", "input"))])
    assert records(runtime) == {}
    assert sink.read_bytes() == b"effect sentinel\n"
    return root, refs, code, declared


def change(runtime, producer, value):
    return command(runtime, "state.compare_set", {"instance": producer,
        "expected_revision": runtime.inspect(producer)["body"]["state_revision"],
        "value": {"request": value}})


def submission(runtime, target, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": target, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(target)["body"]["definition"]["revision"]}}


def count_extractions(monkeypatch, code):
    leaf = load_leaf({**code, "entrypoint": "execute_selection"}, Path(clipboard.__file__).read_bytes())
    delegated = leaf.__globals__["copy_selection"]
    calls = []

    def extract(*args, **kwargs):
        calls.append(True)
        return delegated(*args, **kwargs)

    monkeypatch.setitem(leaf.__globals__, "copy_selection", extract)
    return calls


def test_ordinary_composition_capture_edit_reopen_and_replay(tmp_path, monkeypatch):
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"effect sentinel\n")
    reference = tmp_path / "opaque.json"
    reference.write_bytes(b"reference sentinel\x00\xff")
    supplied = request()
    supplied["graph"]["nodes"][0]["metadata"]["file"] = str(reference)
    original = deepcopy(supplied)
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, refs, code, declared = compose(runtime, sink, supplied)
        topology = runtime.inspect(root)["body"]
        body = runtime.inspect(declared["ref"])["body"]
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["ports"] == [port("run", "in", action=True),
                                  port("request", "in", schema=OBJECT), port("value", schema=OBJECT)]
        assert body["defaults"] == {}
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_selection"}
        before = databases(workspace)
        reads = []
        actual_open = Path.open

        def observed_open(path, *args, **kwargs):
            if path == reference:
                reads.append((args, kwargs))
            return actual_open(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", observed_open)
            # Complete unselected records are validated without reading references.
            for _ in range(2):
                result = runtime.evaluate({"node": refs["selection"], "port": "value"})
                assert result["value"] == tagged(EXPECTED)
                assert runtime.evaluate({"node": refs["layout"], "port": "value"})["value"] == tagged(ARRANGED)
                for key, expected in [("extract_encode", EXTRACTED), ("encode", ARRANGED)]:
                    assert runtime.evaluate({"node": refs[key], "port": "value"})["value"] == {
                        "kind": "text", "value": json.dumps(expected, ensure_ascii=False,
                                                              sort_keys=True, separators=(",", ":"))}
                result["value"]["value"]["graph"]["nodes"][0]["value"]["flags"].append("caller edit")
            assert reads == []
        assert databases(workspace) == before
        assert records(runtime) == {}
        assert supplied == original
        calls = count_extractions(monkeypatch, code)
        accepted_command = submission(runtime, refs["selection"], "original")
        receipt = runtime.invoke(accepted_command)
        assert receipt["disposition"] == "accepted"
        assert calls == [True]
        evidence = records(runtime)["original"]
        assert set(records(runtime)) == {"original"}
        assert evidence["status"] == "succeeded"
        assert evidence["dispatch"] == "not_dispatched"
        assert evidence["definition"] == declared
        assert evidence["inputs"]["request"]["value"] == tagged(original)
        sources = [{"kind": "state", "ref": refs["producer"], "revision": "s0"},
                   {"kind": "definition", **runtime.inspect(refs["producer"])["body"]["definition"]}]
        assert evidence["inputs"]["request"]["sources"] == sources
        first = {"value": tagged(EXPECTED), "sources": [*sources, {"kind": "definition", **declared}]}
        assert evidence["outputs"] == {"value": first}
        observed = saved(runtime, receipt)
        assert observed == first
        observed["value"]["value"]["excluded_edge_ids"].append("caller edit")
        assert saved(runtime, receipt) == first
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            stored = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                                (code["sha256"], code["artifact_sha256"])).fetchone()[0]
        assert stored == Path(clipboard.__file__).read_bytes()
        revised = request(selected=["b"])
        revised["graph"]["nodes"][2]["label"] = "Edited \u6771\u4eac"
        expected_revision = {"graph": {"nodes": [{**B, "label": "Edited \u6771\u4eac"}], "edges": []},
                             "excluded_edge_ids": ["a", "leave"]}
        change(runtime, refs["producer"], revised)
        revision = runtime.inspect(refs["producer"])["body"]["state_revision"]
        assert revision != "s0"
        assert set(records(runtime)) == {"original"}
        after_edit = databases(workspace)
        assert runtime.evaluate({"node": refs["selection"], "port": "value"})["value"] == tagged(expected_revision)
        assert databases(workspace) == after_edit
        second = submit(runtime, refs["selection"], "revised")
        assert saved(runtime, second)["value"] == tagged(expected_revision)
        revised_evidence = records(runtime)["revised"]
        assert revised_evidence["inputs"]["request"] == {
            "value": tagged(revised), "sources": [{**sources[0], "revision": revision}, sources[1]]}
        assert saved(runtime, receipt) == first
        assert records(runtime)["original"] == evidence
        assert runtime.inspect(root)["body"] == topology
    with open_workspace(workspace) as runtime:
        calls.clear()
        before = databases(workspace)
        assert saved(runtime, receipt) == first
        assert records(runtime) == {"original": evidence, "revised": revised_evidence}
        assert runtime.invoke(accepted_command) == receipt
        conflict = deepcopy(accepted_command)
        conflict["args"]["inputs"] = {"request": tagged(request(selected=[]))}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert calls == []
        assert databases(workspace) == before
        assert runtime.evaluate({"node": refs["selection"], "port": "value"})["value"] == tagged(expected_revision)
        assert calls == [True]
        assert runtime.inspect(root)["body"] == topology
    assert sink.read_bytes() == b"effect sentinel\n"
    assert reference.read_bytes() == b"reference sentinel\x00\xff"


@pytest.mark.parametrize("selected,expected", [
    ([], {"graph": {"nodes": [], "edges": []}, "excluded_edge_ids": []}),
    (["b", "a"], EXPECTED), (["a", "b"], EXPECTED),
    (["b", "a", "c"], {"graph": {"nodes": [C, A, B], "edges": [ENTER, AB, SELF, LEAVE]},
                       "excluded_edge_ids": []}),
])
def test_selection_order_and_empty_all_captures(tmp_path, selected, expected):
    with open_workspace(tmp_path / "workspace") as runtime:
        _, target, _, _ = standalone(runtime)
        receipt = submit(runtime, target, "capture", {"request": tagged(request(selected=selected))})
        assert records(runtime)["capture"]["status"] == "succeeded"
        assert saved(runtime, receipt)["value"] == tagged(expected)


def test_parallel_self_cycles_and_shared_identity_namespaces(tmp_path):
    parallel = {**AB, "id": "parallel"}
    cycle = {"id": "cycle", "source": {"node": "b", "port": "out"},
             "target": {"node": "a", "port": "in"}}
    self_edge = {"id": "b", "source": {"node": "a", "port": "out"},
                 "target": {"node": "a", "port": "in"}}
    graph = {"nodes": [B, A], "edges": [parallel, self_edge, AB, cycle]}
    with open_workspace(tmp_path / "workspace") as runtime:
        _, target, _, _ = standalone(runtime)
        receipt = submit(runtime, target, "capture", {"request": tagged(request(graph))})
        assert saved(runtime, receipt)["value"] == tagged({"graph": graph, "excluded_edge_ids": []})


@pytest.mark.parametrize("bad", [None, {"kind": "text", "value": "private-marker"}, tagged([]),
                                    {**tagged({}), "extra": "private-marker"}, {"kind": "json"}])
def test_pre_admission_refusal_and_fresh_command_recovery(tmp_path, monkeypatch, bad):
    with open_workspace(tmp_path / "workspace") as runtime:
        _, target, code, _ = standalone(runtime)
        calls = count_extractions(monkeypatch, code)
        inputs = {} if bad is None else {"request": bad}
        refused = runtime.invoke(submission(runtime, target, "refused", inputs))
        assert refused["disposition"] == "rejected"
        assert refused["error"]["code"] in {"missing_port", "invalid_command"}
        assert refused["refs"] == {}
        assert "private-marker" not in json.dumps(refused)
        assert calls == []
        assert records(runtime) == {}
        receipt = submit(runtime, target, "corrected", {"request": tagged(request())})
        assert saved(runtime, receipt)["value"] == tagged(EXPECTED)
        assert calls == [True]


def malformed(case):
    value = request()
    if case == "graph":
        value["graph"] = []
    elif case == "extra":
        value["private-marker"] = True
    elif case == "duplicate":
        value["selected_node_ids"] = ["a", "a"]
    elif case == "unknown":
        value["selected_node_ids"] = ["private-marker"]
    elif case == "selection-type":
        value["selected_node_ids"] = None
    elif case == "endpoint":
        value["graph"]["edges"][2]["target"]["port"] = "private-marker"
    elif case == "values":
        value["graph"]["metadata"] = [None] * 100000
    elif case == "depth":
        nested = []
        for _ in range(32):
            nested = [nested]
        value["graph"]["metadata"] = nested
    elif case == "retention":
        value["graph"]["nodes"][1]["padding"] = "x" * 530000
    return value


@pytest.mark.parametrize("case,code,detail", [
    ("graph", "invalid_result", "invalid_graph"),
    ("extra", "invalid_result", "exactly graph and selected_node_ids"),
    ("duplicate", "invalid_result", "duplicate_selection"),
    ("unknown", "invalid_result", "unknown_selection"),
    ("selection-type", "invalid_result", "invalid_selection"),
    ("endpoint", "invalid_result", "invalid_endpoint"),
    ("values", "size_limit", "value_limit"), ("depth", "size_limit", "depth_limit"),
    ("retention", "size_limit", "Retained output"),
])
def test_transformation_failures_are_visible_retained_and_correctable(tmp_path, case, code, detail):
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"effect sentinel\n")
    invalid = malformed(case)
    with open_workspace(tmp_path / "workspace") as runtime:
        refs = selection_with_sink(runtime, sink, invalid)
        before = databases(runtime.workspace.path)
        preview = runtime.evaluate({"node": refs["selection"], "port": "value"})
        assert preview["error"]["code"] == code
        assert records(runtime) == {}
        assert databases(runtime.workspace.path) == before
        receipt = submit(runtime, refs["selection"], "failed")
        failed = records(runtime)["failed"]
        assert failed["status"] == "failed"
        assert failed["outputs"] is None
        assert failed["error"]["code"] == code
        assert detail in failed["error"]["message"]
        assert "private-marker" not in json.dumps(failed["error"])
        assert failed["inputs"]["request"]["value"] == tagged(invalid)
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change(runtime, refs["producer"], request(selected=[]))
        empty = tagged({"graph": {"nodes": [], "edges": []}, "excluded_edge_ids": []})
        assert runtime.evaluate({"node": refs["selection"], "port": "value"})["value"] == empty
        recovered = submit(runtime, refs["selection"], "corrected")
        assert saved(runtime, recovered)["value"] == empty
        assert records(runtime)["failed"] == failed
        assert set(records(runtime)) == {"failed", "corrected"}
        assert sink.read_bytes() == b"effect sentinel\n"
    with open_workspace(tmp_path / "workspace") as runtime:
        before = databases(runtime.workspace.path)
        assert records(runtime)["failed"] == failed
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, recovered)["value"] == empty
        assert databases(runtime.workspace.path) == before
    assert sink.read_bytes() == b"effect sentinel\n"


def test_complete_tagged_request_budget_includes_unselected_graph_metadata(tmp_path, monkeypatch):
    # Each direct helper argument fits. Only the complete tagged request is
    # oversized, so checking graph/selection separately would accept this input.
    value = request(selected=[])
    value["graph"]["padding"] = ""
    available = clipboard.GRAPH_LIMITS.max_bytes - len(encode_json(tagged(value)))
    value["graph"]["padding"] = "x" * (available + 1)
    assert len(encode_json(value["graph"], limits=clipboard.GRAPH_LIMITS)) < 1048576
    assert len(encode_json(value["selected_node_ids"], limits=clipboard.GRAPH_LIMITS)) < 1048576
    original = deepcopy(value)
    with open_workspace(tmp_path / "workspace") as runtime:
        _, _, code, _ = standalone(runtime)
        leaf = load_leaf({**code, "entrypoint": "execute_selection"}, Path(clipboard.__file__).read_bytes())
        calls = count_extractions(monkeypatch, code)
        with pytest.raises(ApiError) as error:
            leaf(None, {"request": {"value": tagged(value), "sources": []}})
        assert error.value.error["code"] == "size_limit"
        assert error.value.error["message"] == "Graph selection rejected: byte_limit"
        assert calls == []
        assert records(runtime) == {}
    assert value == original


@pytest.mark.parametrize("case,detail", [
    ("unicode", "invalid_unicode"), ("bytes", "byte_limit"),
    ("nonfinite", "non_finite_number"), ("tuple", "unsupported_type"),
])
def test_complete_codec_rejects_unselected_metadata_at_leaf_boundary(monkeypatch, case, detail):
    value = request(selected=[])
    value["graph"]["metadata"] = {"unicode": "\ud800", "bytes": "x" * 1048576,
                                  "nonfinite": float("inf"), "tuple": (1, 2)}[case]
    calls = []
    delegated = clipboard.copy_selection

    def extract(*args, **kwargs):
        calls.append(True)
        return delegated(*args, **kwargs)

    monkeypatch.setattr(clipboard, "copy_selection", extract)
    with pytest.raises(ApiError) as error:
        clipboard.execute_selection(None, {"request": {"value": tagged(value), "sources": []}})
    assert error.value.error["message"] == "Graph selection rejected: " + detail
    assert error.value.error["code"] == ("size_limit" if case == "bytes" else "invalid_result")
    assert calls == []


def test_factory_and_results_do_not_share_mutable_data():
    code = {"source": {"workspace": "w", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "original"}
    original = deepcopy(code)
    first = clipboard.selection_definition(code)
    second = clipboard.selection_definition(code)
    first["implementation"]["code"]["source"]["object"] = "changed"
    first["ports"][1]["type"]["properties"]["value"]["type"] = "array"
    assert code == original
    assert second["implementation"]["code"] == {**original, "entrypoint": "execute_selection"}
    assert second["ports"][1]["type"] == OBJECT
    inputs = {"request": {"value": tagged(request()), "sources": []}}
    before = deepcopy(inputs)
    result = clipboard.execute_selection(None, inputs)
    assert result == {"value": tagged(EXPECTED)}
    result["value"]["value"]["graph"]["edges"][0]["source"]["opaque"]["node"] = "changed"
    assert inputs == before
    independent = clipboard.execute_selection(None, inputs)
    inputs["request"]["value"]["value"]["graph"]["nodes"][1]["label"] = "changed"
    assert independent == {"value": tagged(EXPECTED)}
    assert clipboard.execute_selection(None, {"request": before["request"]}) == {"value": tagged(EXPECTED)}


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"),
                                        ("artifact_sha256", "invalid_version"),
                                        ("source", "capture_missing")])
def test_publication_refuses_invalid_source_digest_and_artifact(tmp_path, field, code):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        pin = retained(runtime, root, clipboard)
        body = clipboard.selection_definition(pin)
        body["implementation"]["code"][field] = (
            {"workspace": runtime.workspace.id, "object": "missing"} if field == "source" else "0" * 64)
        refused = runtime.invoke({"id": "invalid-source", "op": "definition.put", "args": {"body": body}})
        assert refused["disposition"] == "rejected"
        assert refused["error"]["code"] == code
        assert records(runtime) == {}


def test_documented_envelopes_through_retained_runtime(tmp_path):
    guide = (Path(__file__).resolve().parents[1] / "docs/graph-clipboard.md").read_text(encoding="utf-8")
    supplied, expected = [json.loads(block.split("```", 1)[0])
                          for block in guide.split("```json\n")[1:]]
    original = deepcopy(supplied)
    with open_workspace(tmp_path / "workspace") as runtime:
        _, target, _, _ = standalone(runtime)
        receipt = submit(runtime, target, "documented", {"request": supplied})
        assert records(runtime)["documented"]["status"] == "succeeded"
        assert saved(runtime, receipt)["value"] == expected
        assert supplied == original
