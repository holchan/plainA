"""Required-path reports through literal oracles and installed Runtime storage."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import sqlite3
import uuid

import pytest

from plaina import json_exists, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore


MESSAGE = "Literal JSON required paths report rejected the request"
DOCUMENT = {"items": [{"ready": False, "note": None}]}
PATHS = [[], ["items", 0, "ready"], ["items", 0, "note"],
         ["items", 1], ["items", 0, "absent"], ["items", 1]]
MISSING = [["items", 1], ["items", 0, "absent"], ["items", 1]]
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session", autouse=True)
def installed_candidate():
    """Require behavioral tests to consume the actual installed candidate bytes."""
    for module in (json_exists, node_library, importlib.import_module("plaina.text")):
        assert not Path(module.__file__).is_relative_to(ROOT / "src")
        assert Path(module.__file__).read_bytes() == (
            ROOT / "src" / "plaina" / Path(module.__file__).name).read_bytes()


def rejected(value, paths, code):
    with pytest.raises(ApiError) as failure:
        json_exists.missing_paths(value, paths)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_order_duplicates_presence_and_detached_path_arrays():
    paths = deepcopy(PATHS)
    paths[-1] = paths[-3]  # An aliased duplicate must become independent output arrays.
    original = deepcopy(paths)
    result = json_exists.missing_paths(DOCUMENT, paths)
    assert result == MISSING
    assert paths == original
    result[0].append("changed")
    assert result[-1] == ["items", 1]
    paths[-1].append("caller edit")
    assert result[-1] == ["items", 1]
    assert json_exists.missing_paths(DOCUMENT, []) == []
    present = {"null": None, "false": False, "zero": 0, "text": "", "array": [], "object": {}}
    assert json_exists.missing_paths(present, [[], *[[key] for key in present]]) == []


def test_literal_unicode_keys_and_wrong_containers():
    value = {"__proto__": {"a.b": {"a/b": {"": "caf\u00e9\U0001f680"}}}, "0": None}
    paths = [["__proto__", "a.b", "a/b", ""], ["__proto__", "a", "b"],
             [0], ["0", "child"], ["__proto__", 0]]
    assert json_exists.missing_paths(value, paths) == paths[1:]
    assert json_exists.missing_paths([None], [[0], [1], ["0"], [0, "x"]]) == [
        [1], ["0"], [0, "x"]]
    assert json_exists.missing_paths(None, [[], ["x"], [0]]) == [["x"], [0]]


def test_every_later_path_is_validated_before_any_absence_report():
    for base, instance in ((list, []), (str, "x"), (int, 0)):
        subclass = type("Subclass", (base,), {})
        bad = subclass(instance)
        paths = bad if base is list else [["absent"], [bad]]
        rejected({}, paths, "invalid_command")
    for bad in (None, (), {}, "x", True):
        rejected({}, bad, "invalid_command")
    for bad in (None, (), "x", [True], [-1], [1.0], [None], [{}], [[]]):
        rejected({}, [["absent"], bad], "invalid_command")
    rejected({}, [["absent"], type("PathList", (list,), {})([])], "invalid_command")
    rejected({}, [["absent"], ["\ud800"]], "invalid_utf8")


def test_complete_input_is_validated_even_with_empty_or_missing_checklists():
    cycle = []
    cycle.append(cycle)
    object_cycle = {}
    object_cycle["self"] = object_cycle
    for value, code in (
        ({"unused": float("nan")}, "invalid_command"),
        ({"unused": float("inf")}, "invalid_command"),
        ({"unused": object()}, "invalid_command"),
        ({"unused": (1, 2)}, "invalid_command"),
        ({1: "bad key"}, "invalid_command"),
        (type("Object", (dict,), {})(), "invalid_command"),
        (type("Array", (list,), {})(), "invalid_command"),
        ({"unused": "\ud800"}, "invalid_utf8"),
        ({"\udfff": None}, "invalid_utf8"),
        (cycle, "invalid_command"), (object_cycle, "invalid_command"),
    ):
        rejected(value, [], code)
        rejected(value, [["absent"]], code)


def test_checklist_segment_and_integer_bounds():
    assert json_exists.missing_paths(None, [[0] * 32] * 128) == [[0] * 32] * 128
    assert json_exists.missing_paths([], [[2**256 - 1]]) == [[2**256 - 1]]
    rejected(None, [[]] * 129, "size_limit")
    rejected(None, [["absent"], [0] * 33], "size_limit")
    rejected(None, [["absent"], [2**256]], "size_limit")


def test_complete_combined_depth_value_and_byte_limits():
    value = 0
    for _ in range(15):
        value = [value]
    assert json_exists.missing_paths(value, []) == []
    rejected([value], [], "size_limit")
    assert json_exists.missing_paths([0] * 16379, []) == []
    rejected([0] * 16380, [], "size_limit")
    # Checklist and data each fit separately but together exceed the value budget.
    rejected([0] * 16378, [[0]], "size_limit")
    overhead = len(b'{"value":"","paths":[]}')
    assert json_exists.missing_paths("x" * (65536 - overhead), []) == []
    rejected("x" * (65537 - overhead), [], "size_limit")
    rejected("x" * 32760, [["y" * 32760]], "size_limit")


def test_tagged_output_has_its_own_complete_byte_budget():
    overhead = len(b'{"kind":"json","value":[[""]]}')
    path = ["\u00e9" * ((65536 - overhead) // 2)]
    assert json_exists.missing_paths(0, [path]) == [path]
    too_large = [path[0] + "\u00e9"]
    # Independently establish that only the tagged output crosses the boundary.
    request = json.dumps({"value": 0, "paths": [too_large]},
                         ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(request) <= 65536
    rejected(0, [too_large], "size_limit")


def tagged(value):
    return {"kind": "json", "value": value}


def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None
    return receipt


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def publish(runtime, owner, module, suffix=""):
    data = Path(module.__file__).read_bytes() + suffix.encode("utf-8")
    file = command(runtime, "file.create", {"owner": owner,
        "relative_path": suffix and "revised.py" or Path(module.__file__).name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    assert runtime.read({"kind": "capture", "capture": capture})["value"]["value"].encode("utf-8") == data
    return code


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def set_text(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": value}})


def submit_args(runtime, node):
    return {"target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": {}, "parent": None}


def database_image(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return tuple(database.iterdump())


def workspace_files(workspace):
    # Windows locks the live host ownership file against reads.
    return {path.relative_to(workspace): path.read_bytes()
            for path in workspace.rglob("*") if path.is_file() and path.name != "host.lock"}


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT count(*) FROM executions").fetchone()[0]


def state_source(runtime, node):
    return {"kind": "state", "ref": node,
            "revision": runtime.inspect(node)["body"]["state_revision"]}


def build_workflow(runtime, paths=PATHS):
    assert isinstance(runtime.sources, FileStore)
    assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
        "retained_bytes": 1048576, "deadline_ms": 30000}
    root = command(runtime, "composition.create", {"name": "Required request paths"})["refs"]["composition"]
    records = {name: publish(runtime, root, module) for name, module in (
        ("report", json_exists), ("library", node_library), ("text", importlib.import_module("plaina.text")))}
    definitions = {"text": put(runtime, text_definition(records["text"])),
                   "report": put(runtime, json_exists.required_paths_definition(records["report"]))}
    definitions.update({name: put(runtime, node_library.node_definition(records["library"], operation))
                        for name, operation in (("decode", "decode_json"),
                                                ("length", "length"), ("encode", "encode_json"))})
    children = [("text", "text", {"text": json.dumps(DOCUMENT)}),
                ("paths_text", "text", {"text": json.dumps(paths)}),
                ("decode", "decode", None), ("paths_decode", "decode", None),
                ("report", "report", None), ("length", "length", None),
                ("encode", "encode", None)]
    refs = edit(runtime, root, [{"kind": "add", "child": {"key": key,
        "definition": definitions[definition], "settings": {},
        **({"initial_state": state} if state else {})}} for key, definition, state in children] + [
            wire("text", "decode"), wire("paths_text", "paths_decode"),
            wire("decode", "report"), wire("paths_decode", "report", "paths"),
            wire("report", "length"), wire("report", "encode")])
    return root, refs, definitions, records


def test_definition_is_detached_pure_empty_state_and_ordinary_tagged_array(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Definition"})["refs"]["composition"]
        code = publish(runtime, root, json_exists)
        original = deepcopy(code)
        body = json_exists.required_paths_definition(code)
        generic = json_exists.existence_definition(code)["ports"][0]["type"]
        assert body["ports"] == [
            *[{"id": name, "direction": "in", "type": generic, "cardinality": "one", "mode": "value"}
              for name in ("input", "paths")],
            {"id": "run", "direction": "in", "type": {"type": "null"}, "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": generic,
             "cardinality": "one", "mode": "value"}]
        assert body["defaults"] == {}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_required_paths"}}
        put(runtime, body)
        body["implementation"]["code"]["source"]["object"] = "changed"
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        assert code == original
        assert json_exists.required_paths_definition(code)["ports"][0]["type"] == generic


def test_preview_and_deliberate_reports_retain_consumed_revisions_across_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, refs, definitions, records = build_workflow(runtime)
        before = database_image(runtime)
        files_before = workspace_files(workspace)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '[["items",1],["items",0,"absent"],["items",1]]'}
        assert runtime.evaluate({"node": refs["length"], "port": "value"})["value"] == tagged(3)
        assert database_image(runtime) == before
        assert workspace_files(workspace) == files_before
        assert execution_count(runtime) == 0
        original_args = submit_args(runtime, refs["report"])
        old = command(runtime, "execution.submit", original_args, "original-report")
        old_body = runtime.inspect(old["refs"]["execution"])["body"]
        assert old_body["status"] == "succeeded"
        assert old_body["definition"] == definitions["report"]
        assert old_body["inputs"] == {
            "input": {"value": tagged(DOCUMENT), "sources": [state_source(runtime, refs["text"]),
                {"kind": "definition", **definitions["text"]}, {"kind": "definition", **definitions["decode"]}]},
            "paths": {"value": tagged(PATHS), "sources": [state_source(runtime, refs["paths_text"]),
                {"kind": "definition", **definitions["text"]}, {"kind": "definition", **definitions["decode"]}]}}
        assert old_body["outputs"]["value"]["value"] == tagged(MISSING)
        corrected = {"items": [{"ready": False, "note": None, "absent": 0}]}
        set_text(runtime, refs["text"], json.dumps(corrected))
        revised_code = publish(runtime, root, json_exists, "\n# retained revision\n")
        revised = put(runtime, json_exists.required_paths_definition(revised_code))
        edit(runtime, root, [{"kind": "adopt", "child": "report", "definition": revised}])
        fresh = command(runtime, "execution.submit", submit_args(runtime, refs["report"]), "corrected-report")
        fresh_body = runtime.inspect(fresh["refs"]["execution"])["body"]
        assert fresh_body["definition"] == revised
        assert fresh_body["inputs"]["input"]["value"] == tagged(corrected)
        assert fresh_body["inputs"]["input"]["sources"][0] != old_body["inputs"]["input"]["sources"][0]
        assert fresh_body["outputs"]["value"]["value"] == tagged([["items", 1], ["items", 1]])
        assert execution_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        def no_reexecution(*args, **kwargs):
            pytest.fail("Stored reports and accepted replay must not load or execute leaves")
        monkeypatch.setattr(runtime, "_leaf", no_reexecution)
        before = database_image(runtime)
        for receipt, expected in ((old, old_body), (fresh, fresh_body)):
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == expected
            result = runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})
            assert result == expected["outputs"]["value"]
        assert command(runtime, "execution.submit", original_args, "original-report") == old
        assert database_image(runtime) == before
        for code in (records["report"], revised_code):
            capture = runtime.read({"kind": "capture", "capture": code["source"]})
            assert hashlib.sha256(capture["value"]["value"].encode("utf-8")).hexdigest() == code["sha256"]
        assert runtime.inspect(definitions["report"]["ref"])["body"]["implementation"]["code"] == {
            **records["report"], "entrypoint": "execute_required_paths"}


def test_malformed_later_checklist_failure_survives_same_producer_correction(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    malformed = [["absent"], [True]]
    with open_workspace(workspace) as runtime:
        _, refs, _, _ = build_workflow(runtime, malformed)
        before = database_image(runtime)
        assert runtime.evaluate({"node": refs["report"], "port": "value"})["error"] == {
            "code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}
        assert database_image(runtime) == before
        args = submit_args(runtime, refs["report"])
        failed = command(runtime, "execution.submit", args, "malformed-checklist")
        failed_body = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failed_body["status"] == "failed"
        assert failed_body["outputs"] is None
        assert failed_body["error"] == {"code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}
        assert failed_body["inputs"]["paths"]["value"] == tagged(malformed)
        set_text(runtime, refs["paths_text"], json.dumps(PATHS))
        fresh = command(runtime, "execution.submit", args, "corrected-checklist")
        fresh_body = runtime.inspect(fresh["refs"]["execution"])["body"]
        assert fresh_body["status"] == "succeeded"
        assert fresh_body["outputs"]["value"]["value"] == tagged(MISSING)
        assert fresh_body["inputs"]["paths"]["sources"][0] != failed_body["inputs"]["paths"]["sources"][0]
    with open_workspace(workspace) as runtime:
        def no_reexecution(*args, **kwargs):
            pytest.fail("Replay of failed acceptance must preserve the original failure")
        monkeypatch.setattr(runtime, "_leaf", no_reexecution)
        before = database_image(runtime)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failed_body
        assert command(runtime, "execution.submit", args, "malformed-checklist") == failed
        assert runtime.inspect(fresh["refs"]["execution"])["body"] == fresh_body
        assert database_image(runtime) == before
        assert execution_count(runtime) == 2
