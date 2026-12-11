"""Literal path oracles and retained-node workflows through real Runtime storage."""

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


MESSAGE = "Literal JSON existence check rejected the request"
ROOT = Path(__file__).resolve().parents[1]


def tagged(value):
    return {"kind": "json", "value": value}


def command(runtime, operation, args, identity=None):
    result = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert result["disposition"] == "accepted", result.get("error")
    assert result["error"] is None, result
    return result


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def connection(source, target, target_port="input"):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": target_port}, "order": 0, "read": "current"}}


def submit_args(runtime, node):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": {}, "parent": None}


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT count(*) FROM executions").fetchone()[0]


def code_record(runtime, module):
    data = Path(module.__file__).read_bytes()
    return {"source": runtime.sources.retain(data), "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64,
            "entrypoint": "unused"}


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


@pytest.mark.parametrize("value,path,expected", [
    (None, [], True), (False, [], True), (0, [], True), ("", [], True),
    ([], [0], False), ({}, ["missing"], False), ({"x": None}, ["x"], True),
    ({"x": False}, ["x"], True), ({"x": 0}, ["x"], True),
    ({"x": ""}, ["x"], True), ({"x": []}, ["x"], True),
    ({"__proto__": {"a.b": {"a/b": "caf\u00e9\U0001f680"}}},
     ["__proto__", "a.b", "a/b"], True),
    ({"a.b": 1, "a": {"b": 2}, "a/b": 3}, ["a.b"], True),
    ({"a/b": 3}, ["a", "b"], False),
    ({"items": [None, {"label": "caf\u00e9\U0001f680"}]}, ["items", 1, "label"], True),
    ({"items": [None]}, ["items", 1], False),
    ({"items": [None]}, ["items", "0"], False),
    ([{"x": 1}], [0, "x"], True), ({"0": "key"}, [0], False),
    ({"": {"": True}}, ["", ""], True),
])
def test_presence_is_literal_and_distinguishes_absent_from_present_json(value, path, expected):
    assert json_exists.path_exists(value, path) is expected
    assert type(json_exists.path_exists(value, path)) is bool


@pytest.mark.parametrize("value,path,code", [
    ({}, (), "invalid_command"), ({}, ListSubclass(), "invalid_command"),
    ({}, [True], "invalid_command"), ({}, [-1], "invalid_command"),
    ({}, [1.0], "invalid_command"), ({}, [None], "invalid_command"),
    ({}, [IntSubclass(0)], "invalid_command"), ({}, [StringSubclass("x")], "invalid_command"),
    (ListSubclass([1]), [], "invalid_command"), (DictSubclass({"x": 1}), [], "invalid_command"),
    ({1: "bad"}, [], "invalid_command"), ({"x": float("nan")}, ["absent"], "invalid_command"),
    ({"x": object()}, ["absent"], "invalid_command"),
    ({"x": "\ud800"}, ["absent"], "invalid_utf8"), ({"\udfff": 0}, [], "invalid_utf8"),
    ({"x": 1}, ["\ud800"], "invalid_utf8"),
    ({}, [0] * 33, "size_limit"),
])
def test_malformed_path_and_complete_value_are_refused(value, path, code):
    with pytest.raises(ApiError) as failure:
        json_exists.path_exists(value, path)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def _nested_lists(count):
    value = 0
    for _ in range(count):
        value = [value]
    return value


def test_complete_validation_enforces_combined_byte_depth_value_and_path_limits():
    assert json_exists.path_exists(_nested_lists(14), [0] * 14)
    assert json_exists.path_exists(None, [0] * 32) is False
    for value in (_nested_lists(16), list(range(16384)), "x" * 65535):
        with pytest.raises(ApiError) as failure:
            json_exists.path_exists(value, [])
        assert failure.value.error["code"] == "size_limit"
    # Every member is visited even when traversal would stop at an absent path.
    with pytest.raises(ApiError) as failure:
        json_exists.path_exists(["valid", "\ud800"], ["missing"])
    assert failure.value.error["code"] == "invalid_utf8"
    # Each operand fits in isolation; the combined serialized request does not.
    with pytest.raises(ApiError) as failure:
        json_exists.path_exists("x" * 32760, ["y" * 32760])
    assert failure.value.error["code"] == "size_limit"


def test_existence_definition_is_pure_generic_tagged_and_detached(tmp_path):
    library_module = importlib.import_module("plaina.node_library")
    with open_workspace(tmp_path / "workspace") as runtime:
        captured = code_record(runtime, json_exists)
        original = deepcopy(captured)
        body = json_exists.existence_definition(captured)
        generic = node_library.node_definition(code_record(runtime, library_module), "encode_json")["ports"][0]["type"]
        assert body["ports"] == [
            *[{"id": name, "direction": "in", "mode": "value", "type": generic,
               "cardinality": "one"} for name in ("input", "path")],
            {"id": "run", "direction": "in", "mode": "action", "type": {"type": "null"},
             "cardinality": "one"},
            {"id": "value", "direction": "out", "mode": "value", "type": generic,
             "cardinality": "one"}]
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"] == {"kind": "python", "code": {
            **original, "entrypoint": "execute_exists"}}
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        body["implementation"]["code"]["source"]["object"] = "changed"
        assert captured == original
        assert json_exists.existence_definition(captured)["ports"][0]["type"] == generic


def _workflow(runtime, document, path):
    modules = {"exists": json_exists, "library": node_library,
               "text": importlib.import_module("plaina.text")}
    records = {name: code_record(runtime, module) for name, module in modules.items()}
    definitions = {
        "text": put(runtime, text_definition(records["text"])),
        "decode": put(runtime, node_library.node_definition(records["library"], "decode_json")),
        "exists": put(runtime, json_exists.existence_definition(records["exists"])),
        "encode": put(runtime, node_library.node_definition(records["library"], "encode_json")),
    }
    text_schema = text_definition(records["text"])["ports"][0]["type"]
    body = {"ports": [
        {"id": "run", "direction": "in", "type": {"type": "null"},
         "cardinality": "one", "mode": "action"},
        {"id": "value", "direction": "out", "type": text_schema,
         "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "composition", "children": [
            {"key": "text", "definition": definitions["text"], "settings": {},
             "initial_state": {"text": document}},
            {"key": "decode", "definition": definitions["decode"], "settings": {}},
            {"key": "exists", "definition": definitions["exists"], "settings": {
                "path": tagged(path)}},
            {"key": "encode", "definition": definitions["encode"], "settings": {}}],
            "bindings": [
                {"source": {"child": "text", "port": "value"},
                 "target": {"child": "decode", "port": "input"}, "order": 0, "read": "current"},
                {"source": {"child": "decode", "port": "value"},
                 "target": {"child": "exists", "port": "input"}, "order": 0, "read": "current"},
                {"source": {"child": "exists", "port": "value"},
                 "target": {"child": "encode", "port": "input"}, "order": 0, "read": "current"}],
            "actions": [],
            # Both cases use Runtime's existing equality gate over the boolean.
            "exposed": {"value": [{"source": {"child": "encode", "port": "value"},
                "read": "current", "gate": {"source": {"child": "encode", "port": "value"},
                                              "equals": choice}}
                for choice in ("true", "false")]}}}
    definition = put(runtime, body)
    parent = command(runtime, "composition.create", {"name": "Literal path presence"})["refs"]["composition"]
    instance = command(runtime, "graph.edit", {"composition": parent,
        "expected_revision": runtime.inspect(parent)["body"]["graph_revision"],
        "edits": [add("decision", definition)]})["refs"]["decision"]
    children = runtime.inspect(instance)["body"]["children"]
    return instance, children, definitions, records


@pytest.mark.parametrize("document,path,expected", [
    ('{"present":null}', ["present"], "true"),
    ('{"present":false}', ["present"], "true"),
    ('{"present":0}', ["present"], "true"),
    ('{"":{}}', ["", "missing"], "false"),
    ('{"__proto__":{"a.b":[{"a/b":"\u00e9\U0001f680"}]}}',
     ["__proto__", "a.b", 0, "a/b"], "true"),
    ('{"items":[null]}', ["items", 1], "false"),
    ('{"x":1}', ["x", "missing"], "false"),
])
def test_text_decode_exists_encode_and_equality_gate_retain_exact_inputs(
        tmp_path, document, path, expected):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        instance, children, definitions, records = _workflow(runtime, document, path)
        before = runtime.evaluate({"node": instance, "port": "value"})
        assert before["value"] == {"kind": "text", "value": expected}
        assert execution_count(runtime) == 0
        receipt = command(runtime, "execution.submit", submit_args(runtime, children["exists"]),
                          "exists-" + uuid.uuid4().hex)
        execution_ref = receipt["refs"]["execution"]
        execution = runtime.inspect(execution_ref)["body"]
        assert execution["status"] == "succeeded"
        assert execution["definition"] == definitions["exists"]
        assert execution["inputs"] == {
            "input": {"value": tagged(json.loads(document)), "sources": [
                {"kind": "state", "ref": children["text"],
                 "revision": runtime.inspect(children["text"])["body"]["state_revision"]},
                {"kind": "definition", **definitions["text"]},
                {"kind": "definition", **definitions["decode"]}]},
            "path": {"value": tagged(path), "sources": []}}
        assert execution["outputs"]["value"]["value"] == tagged(expected == "true")
        assert execution_count(runtime) == 1
        assert runtime.inspect(definitions["exists"]["ref"])["body"]["implementation"]["code"]["sha256"] == \
            records["exists"]["sha256"]
    with open_workspace(workspace) as runtime:
        assert runtime.read({"kind": "execution_output", "execution": execution_ref,
                             "port": "value"}) == execution["outputs"]["value"]


def test_state_and_source_revisions_survive_reopen_and_replay_without_reevaluation(
        tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        instance, children, definitions, records = _workflow(runtime, '{"items":[null]}', ["items", 0])
        old_state_revision = runtime.inspect(children["text"])["body"]["state_revision"]
        old_args = submit_args(runtime, children["exists"])
        old = command(runtime, "execution.submit", old_args, "original-exists")
        old_execution = runtime.inspect(old["refs"]["execution"])["body"]
        command(runtime, "state.compare_set", {"instance": children["text"],
            "expected_revision": old_state_revision, "value": {"text": '{"items": []}'}})
        new_state_revision = runtime.inspect(children["text"])["body"]["state_revision"]
        assert new_state_revision != old_state_revision
        assert old_execution["inputs"]["input"]["value"] == tagged({"items": [None]})

        data = Path(json_exists.__file__).read_bytes() + b"\n# retained implementation revision\n"
        changed = {**records["exists"], "source": runtime.sources.retain(data),
                   "sha256": hashlib.sha256(data).hexdigest()}
        revised = put(runtime, json_exists.existence_definition(changed))
        command(runtime, "graph.edit", {"composition": instance,
            "expected_revision": runtime.inspect(instance)["body"]["graph_revision"],
            "edits": [{"kind": "adopt", "child": "exists", "definition": revised}]})
        assert runtime.evaluate({"node": instance, "port": "value"})["value"] == {
            "kind": "text", "value": "false"}
        fresh_args = submit_args(runtime, children["exists"])
        fresh = command(runtime, "execution.submit", fresh_args, "revised-exists")
        fresh_body = runtime.inspect(fresh["refs"]["execution"])["body"]
        assert fresh_body["definition"] == revised
        assert fresh_body["inputs"]["input"]["value"] == tagged({"items": []})
        assert fresh_body["outputs"]["value"]["value"] == tagged(False)
        assert execution_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        before = execution_count(runtime)
        calls = []
        original = runtime._leaf
        def counted(*args, **kwargs):
            calls.append("leaf")
            return original(*args, **kwargs)
        monkeypatch.setattr(runtime, "_leaf", counted)
        assert runtime.inspect(old["refs"]["execution"])["body"] == old_execution
        assert runtime.read({"kind": "execution_output", "execution": fresh["refs"]["execution"],
                             "port": "value"}) == fresh_body["outputs"]["value"]
        assert command(runtime, "execution.submit", old_args, "original-exists") == old
        assert calls == []
        assert execution_count(runtime) == before


def test_retained_definition_source_digest_validation_remains_enforced(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        captured = code_record(runtime, json_exists)
        body = json_exists.existence_definition(captured)
        body["implementation"]["code"]["sha256"] = "b" * 64
        receipt = runtime.invoke({"id": "bad-exists-code", "op": "definition.put", "args": {"body": body}})
        assert receipt["disposition"] == "rejected"
        assert receipt["error"]["code"] == "integrity_error"
        assert execution_count(runtime) == 0
