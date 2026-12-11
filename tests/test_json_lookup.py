"""Literal lookup oracles and retained workflows against an installed wheel."""

from contextlib import closing
from copy import deepcopy
from decimal import Decimal
import hashlib
import importlib
import importlib.metadata
import json
import math
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit
from urllib.request import url2pathname
import uuid
import zipfile

import pytest

from plaina import json_exists, json_lookup, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
MESSAGE = "Literal JSON lookup rejected the request"
DOCUMENT = '{"options":{"ready":false,"note":null}}'
FALLBACK = {"mode": "manual", "limits": [None, False, -0.0]}


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Require real wheel provenance and independently compare shipped bytes."""
    distribution = importlib.metadata.distribution("plaina")
    origin = json.loads(distribution.read_text("direct_url.json"))
    url = urlsplit(origin["url"])
    assert url.scheme == "file" and not url.netloc
    wheel = Path(url2pathname(url.path))
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert origin["archive_info"]["hashes"]["sha256"] == artifact
    modules = (json_lookup, json_exists, node_library, importlib.import_module("plaina.text"))
    with zipfile.ZipFile(wheel) as archive:
        for module in modules:
            installed = Path(module.__file__)
            assert not installed.is_relative_to(ROOT)
            candidate = ROOT / "src" / "plaina" / installed.name
            assert installed.read_bytes() == candidate.read_bytes()
            assert archive.read("plaina/" + installed.name) == candidate.read_bytes()
    with open_workspace(tmp_path_factory.mktemp("lookup-provenance")) as runtime:
        assert runtime.describe()["artifact_sha256"] == artifact
    return artifact


def tagged(value):
    return {"kind": "json", "value": value}


def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None
    return receipt


def publish(runtime, root, module):
    data = Path(module.__file__).read_bytes()
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    retained = runtime.read({"kind": "capture", "capture": capture})
    assert retained["value"] == {"kind": "text", "value": data.decode("utf-8")}
    assert retained["sources"][0]["revision"] == runtime.inspect(capture)["revision"]
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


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
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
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
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return tuple(db.iterdump())


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Optional configuration"})["refs"]["composition"]
        code = publish(runtime, root, json_lookup)
        definition = put(runtime, json_lookup.lookup_definition(code))
        node = edit(runtime, root, [add("lookup", definition)])["lookup"]
        yield runtime, root, node, definition, code


def test_presence_not_truthiness_and_empty_root():
    value = {"options": {"ready": False, "note": None, "zero": 0, "empty": "", "list": [], "object": {}}}
    for key, expected in value["options"].items():
        result = json_lookup.lookup_value(value, ["options", key], FALLBACK)
        assert type(result) is type(expected)
        assert result == expected
    assert json_lookup.lookup_value(value, ["options", "absent"], FALLBACK) == FALLBACK
    for scalar in (None, False, 0, 1.0, -0.0, ""):
        result = json_lookup.lookup_value(scalar, [], FALLBACK)
        assert type(result) is type(scalar) and result == scalar
    assert math.copysign(1, json_lookup.lookup_value(-0.0, [], None)) == -1


def test_literal_keys_arrays_mismatches_and_reference_shaped_data():
    value = {"": {"__proto__": {"a/b": [None, {"a.b": "caf\u00e9\U0001f680"}]}}}
    assert json_lookup.lookup_value(value, ["", "__proto__", "a/b", 1, "a.b"], 0) == "caf\u00e9\U0001f680"
    assert json_lookup.lookup_value([False], [0], True) is False
    for value, path in (([], [0]), ([1], [1]), ([1], ["0"]),
                        ({"0": 1}, [0]), ({"a/b": 1}, ["a", "b"]),
                        ({"x": None}, ["x", "later"]), (False, [0]),
                        ({}, ["absent", 2**256 - 1]), (None, [0] * 32)):
        assert json_lookup.lookup_value(value, path, FALLBACK) == FALLBACK
    reference = {"kind": "ref", "value": {"object": "unresolved", "$ref": "not-read"}}
    assert json_lookup.lookup_value(reference, [], None) == reference
    assert json_lookup.lookup_value({}, ["missing"], reference) == reference


def test_chosen_and_fallback_values_are_detached_from_callers_and_aliases():
    shared = {"items": [None, {"n": -0.0}]}
    value = {"chosen": {"first": shared, "second": shared}}
    result = json_lookup.lookup_value(value, ["chosen"], FALLBACK)
    result["first"]["items"][1]["n"] = 99
    assert result["second"] == shared == {"items": [None, {"n": -0.0}]}
    fallback = deepcopy(FALLBACK)
    result = json_lookup.lookup_value(value, ["absent"], fallback)
    result["limits"].append("new")
    assert fallback == FALLBACK
    assert math.copysign(1, result["limits"][2]) == -1


class ListSubclass(list):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


class DictSubclass(dict):
    pass


def assert_refused(value, path, fallback, code):
    with pytest.raises(ApiError) as failure:
        json_lookup.lookup_value(value, path, fallback)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_malformed_selectors_remain_errors_even_after_absence():
    for path in (None, (), ListSubclass(), [True], [-1], [1.0], [None],
                 [IntSubclass(0)], [StringSubclass("x")], ["absent", {}]):
        assert_refused({}, path, None, "invalid_command")
    assert_refused({}, [0] * 33, None, "size_limit")
    assert_refused({}, [2**256], None, "size_limit")
    assert_refused({}, ["absent", "\ud800"], None, "invalid_utf8")


def test_complete_input_and_unused_fallback_validation():
    cycle = []
    cycle.append(cycle)
    invalid = (ListSubclass(), DictSubclass(), IntSubclass(0), StringSubclass("x"),
               float("nan"), float("inf"), -float("inf"), Decimal("1"),
               object(), {1: "bad-key"}, (1,), cycle)
    for bad in invalid:
        assert_refused({"chosen": 1, "unselected": bad}, ["chosen"], None, "invalid_command")
        assert_refused({"chosen": 1}, ["chosen"], bad, "invalid_command")
        assert_refused({"unselected": bad}, ["absent"], None, "invalid_command")
    for bad in ("\ud800", {"\udfff": "unused"}):
        assert_refused({"chosen": 1, "later": bad}, ["chosen"], None, "invalid_utf8")
        assert_refused({"chosen": 1}, ["chosen"], bad, "invalid_utf8")
    assert_refused({"unused": 10**5000}, [], None, "size_limit")


def test_combined_request_byte_depth_and_value_limits_are_inclusive():
    # The wrapper, its keys and the three operands contribute seven values.
    assert json_lookup.lookup_value([0] * 16377, [], None) == [0] * 16377
    assert_refused([0] * 16378, [], None, "size_limit")
    nested = 0
    for _ in range(15):
        nested = [nested]
    assert json_lookup.lookup_value(nested, [], None) == nested
    assert_refused([nested], [], None, "size_limit")
    base = len(b'{"input":"","path":[],"fallback":null}')
    exact = "\u00e9" * ((65536 - base) // 2) + "x" * ((65536 - base) % 2)
    assert json_lookup.lookup_value(exact, [], None) == exact
    assert_refused(exact + "x", [], None, "size_limit")
    # Individually admitted operands exceed the combined request budget.
    assert_refused("x" * 32760, [], "y" * 32760, "size_limit")
    assert_refused(None, ["absent"], "x" * 65536, "size_limit")
    assert_refused({"unselected": [0] * 16384}, ["absent"], None, "size_limit")
    # Both branches return a complete tagged value within the same envelope budget.
    for value, path, fallback in ((exact, [], None), (None, [0], exact[:-4])):
        output = json_lookup.execute_lookup(None, {name: {"value": tagged(item)}
            for name, item in (("input", value), ("path", path), ("fallback", fallback))})
        assert len(encode_json(output["value"])) <= 65536


def test_declaration_is_detached_generic_required_and_pure(host):
    runtime, _, _, _, code = host
    before, original = database_image(runtime), deepcopy(code)
    body = json_lookup.lookup_definition(code)
    schema = node_library.node_definition(code, "encode_json")["ports"][0]["type"]
    assert body["ports"] == [
        *[{"id": name, "direction": "in", "type": schema, "mode": "value", "cardinality": "one"}
          for name in ("input", "path", "fallback")],
        {"id": "run", "direction": "in", "type": {"type": "null"}, "mode": "action", "cardinality": "one"},
        {"id": "value", "direction": "out", "type": schema, "mode": "value", "cardinality": "one"}]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_lookup"}}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
    assert code == original
    assert json_lookup.lookup_definition(code)["ports"][0]["type"] == schema
    assert database_image(runtime) == before


def workflow(runtime, root):
    codes = {name: publish(runtime, root, module) for name, module in (
        ("lookup", json_lookup), ("library", node_library),
        ("text", importlib.import_module("plaina.text")))}
    definitions = {"text": put(runtime, text_definition(codes["text"])),
        "lookup": put(runtime, json_lookup.lookup_definition(codes["lookup"])),
        **{name: put(runtime, node_library.node_definition(codes["library"], name + "_json"))
           for name in ("decode", "encode")}}
    nodes = edit(runtime, root, [
        add("text", definitions["text"], state={"text": DOCUMENT}),
        add("decode", definitions["decode"]),
        add("lookup", definitions["lookup"], {"path": tagged(["options", "ready"]), "fallback": tagged(FALLBACK)}),
        add("encode", definitions["encode"]),
        wire("text", "decode"), wire("decode", "lookup"), wire("lookup", "encode")])
    return nodes, definitions, codes


def set_text(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})


def test_editable_workflow_retains_chosen_fallback_revisions_and_replay(tmp_path, monkeypatch, installed_candidate):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
            "retained_bytes": 1048576, "deadline_ms": 30000}
        root = command(runtime, "composition.create", {"name": "Optional configuration"})["refs"]["composition"]
        nodes, definitions, codes = workflow(runtime, root)
        assert execution_count(runtime) == 0
        before = database_image(runtime)
        assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {"kind": "text", "value": "false"}
        assert database_image(runtime) == before
        args = submit_args(runtime, nodes["lookup"])
        receipt = command(runtime, "execution.submit", args, "chosen-lookup")
        saved = runtime.inspect(receipt["refs"]["execution"])["body"]
        state_revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        sources = [{"kind": "state", "ref": nodes["text"], "revision": state_revision},
                   {"kind": "definition", **definitions["text"]}, {"kind": "definition", **definitions["decode"]}]
        assert saved["status"] == "succeeded" and saved["dispatch"] == "not_dispatched"
        assert saved["definition"] == definitions["lookup"]
        assert saved["inputs"] == {
            "input": {"value": tagged(json.loads(DOCUMENT)), "sources": sources},
            "path": {"value": tagged(["options", "ready"]), "sources": []},
            "fallback": {"value": tagged(FALLBACK), "sources": []}}
        assert saved["outputs"] == {"value": {"value": tagged(False),
            "sources": sources + [{"kind": "definition", **definitions["lookup"]}]}}
        for name, definition in definitions.items():
            code = runtime.inspect(definition["ref"])["body"]["implementation"]["code"]
            original = codes["library" if name in ("decode", "encode") else name]
            assert code["source"] == original["source"] and code["sha256"] == original["sha256"]
            assert code["artifact_sha256"] == installed_candidate
        set_text(runtime, nodes["text"], '{"options":{}}')
        before = database_image(runtime)
        assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '{"limits":[null,false,-0.0],"mode":"manual"}'}
        assert database_image(runtime) == before and execution_count(runtime) == 1
        fresh = command(runtime, "execution.submit", args, "fallback-lookup")
        fallback = runtime.inspect(fresh["refs"]["execution"])["body"]
        assert fallback["inputs"]["input"]["value"] == tagged({"options": {}})
        assert fallback["inputs"]["input"]["sources"][0]["revision"] != state_revision
        assert fallback["outputs"]["value"]["value"] == tagged(FALLBACK)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == saved
        detached = runtime.read(output_request(fresh))
        detached["value"]["value"]["limits"].append("changed")
        assert runtime.read(output_request(fresh)) == fallback["outputs"]["value"]
    with open_workspace(workspace) as runtime:
        before = database_image(runtime)
        calls = []
        original = runtime._leaf

        def counted(*args, **kwargs):
            calls.append("evaluation")
            return original(*args, **kwargs)

        monkeypatch.setattr(runtime, "_leaf", counted)
        assert command(runtime, "execution.submit", args, "chosen-lookup") == receipt
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == saved
        assert runtime.inspect(fresh["refs"]["execution"])["body"] == fallback
        assert runtime.read(output_request(receipt)) == saved["outputs"]["value"]
        assert runtime.read(output_request(fresh)) == fallback["outputs"]["value"]
        assert calls == [] and database_image(runtime) == before
        assert execution_count(runtime) == 2


def test_semantic_failure_correction_and_failed_evidence_survive_reopen(host):
    runtime, _, node, _, _ = host
    inputs = {"input": tagged(json.loads(DOCUMENT)), "path": tagged(["options", True]), "fallback": tagged(FALLBACK)}
    args = submit_args(runtime, node, inputs)
    receipt = command(runtime, "execution.submit", args, "malformed-path")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}
    assert failed["inputs"] == {name: {"value": value, "sources": []} for name, value in inputs.items()}
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    corrected = {**inputs, "path": tagged(["options", "note"])}
    recovered = command(runtime, "execution.submit", submit_args(runtime, node, corrected), "corrected-path")
    assert runtime.read(output_request(recovered))["value"] == tagged(None)
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert command(reopened, "execution.submit", args, "malformed-path") == receipt
        assert reopened.read(output_request(recovered))["value"] == tagged(None)
        assert execution_count(reopened) == 2


def test_wrong_tags_and_missing_required_inputs_refuse_admission(host):
    runtime, _, node, _, _ = host
    complete = {"input": tagged({}), "path": tagged([]), "fallback": tagged(None)}
    for name in complete:
        for wrong in (None, {"kind": "text", "value": "wrong"}):
            inputs = deepcopy(complete)
            if wrong is None:
                del inputs[name]
            else:
                inputs[name] = wrong
            receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": "execution.submit",
                                      "args": submit_args(runtime, node, inputs)})
            assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
            assert receipt["error"]["code"] == ("missing_port" if wrong is None else "invalid_command")
            assert execution_count(runtime) == 0


def test_real_captured_source_and_artifact_digests_are_enforced(host):
    runtime, _, _, _, code = host
    for field, expected in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
        body = json_lookup.lookup_definition(code)
        body["implementation"]["code"][field] = "b" * 64
        receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": "definition.put", "args": {"body": body}})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == expected
        assert execution_count(runtime) == 0
