"""Literal nested-overlay oracles and real installed retained workflows."""

from contextlib import closing
from copy import deepcopy
from decimal import Decimal
import hashlib
import importlib
import json
import math
from pathlib import Path
import sqlite3
import uuid

import pytest

from plaina import json_deep_overlay as overlay, json_overlay, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
BASE = {"transport": {"timeout": 30, "retries": 2}, "tags": ["a"], "keep": True}
OVERRIDES = {"transport": {"timeout": 5}, "tags": [], "new": None}
RESULT = {"transport": {"timeout": 5, "retries": 2}, "tags": [], "keep": True, "new": None}
MESSAGE = "Nested JSON object overlay rejected the request"


def tagged(value):
    return {"kind": "json", "value": value}


def error(code):
    return {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def refuse(base, overrides, code="size_limit"):
    with pytest.raises(ApiError) as failure:
        overlay.overlay_nested(base, overrides)
    assert failure.value.error == error(code)


def test_recursive_results_literal_keys_replacements_and_alias_isolation():
    assert overlay.overlay_nested(BASE, OVERRIDES) == RESULT
    base = {"": {"a/b": {"__proto__": [1], "keep": False}}, "obj": {"x": 1},
            "array": [{"a": 1}], "scalar": 1, "null": None,
            "ref": {"$ref": "missing", "kind": "ref", "value": {"object": "absent"}}}
    overrides = {"": {"a/b": {"__proto__": []}}, "obj": {}, "array": [],
                 "scalar": {"x": None}, "null": False}
    expected = {"": {"a/b": {"__proto__": [], "keep": False}}, "obj": {"x": 1},
                "array": [], "scalar": {"x": None}, "null": False,
                "ref": {"$ref": "missing", "kind": "ref", "value": {"object": "absent"}}}
    before = deepcopy((base, overrides))
    first = overlay.overlay_nested(base, overrides)
    second = overlay.overlay_nested(base, overrides)
    assert first == second == expected
    assert (base, overrides) == before
    first[""]["a/b"]["__proto__"].append(9)
    base["ref"]["value"]["object"] = "changed"
    overrides["scalar"]["x"] = 8
    assert second == expected
    assert first["ref"]["value"]["object"] == "absent"
    assert first["scalar"] == {"x": None}
    assert overlay.overlay_nested({"x": {"y": 1}}, {"x": None}) == {"x": None}
    assert overlay.overlay_nested({"x": [1]}, {"x": {}}) == {"x": {}}
    assert overlay.overlay_nested({}, {}) == {}
    # The existing shallow and literal path operations keep distinct semantics.
    assert json_overlay.overlay_objects(BASE, OVERRIDES) == {
        "transport": {"timeout": 5}, "tags": [], "keep": True, "new": None}
    from plaina.json_update import replace_value
    assert replace_value({"a/b": {"x": 1, "y": 2}}, ["a/b"], {}) == {"a/b": {}}


def test_complete_original_validation_and_payload_free_errors():
    class Object(dict):
        pass

    class Array(list):
        pass

    class String(str):
        pass

    class Integer(int):
        pass

    class Float(float):
        pass

    for value in (Object(), Array(), String("secret"), Integer(1), Float(1),
                  Decimal("1"), (), b"secret", set(), float("nan"), float("inf"), float("-inf")):
        refuse({"discarded": value}, {"discarded": None}, "invalid_command")
        refuse({}, {"first": 1, "later": value}, "invalid_command")
    for bad in (Object(), [], None, False, 1, 1.0, "{}"):
        refuse(bad, {}, "invalid_command")
        refuse({}, bad, "invalid_command")
    for bad, code in (({1: 2}, "invalid_command"), ({String("key"): 1}, "invalid_command"),
                      ({"secret": "\ud800"}, "invalid_utf8"), ({"\udfff": 1}, "invalid_utf8"),
                      ({"n": 10**5000}, "size_limit"), ({"n": 1 << 262145}, "size_limit")):
        refuse({"discarded": bad}, {"discarded": None}, code)
        refuse({}, {"later": bad}, code)
    cycle = {}
    cycle["self"] = cycle
    refuse({"discarded": cycle}, {"discarded": None}, "invalid_command")
    array_cycle = []
    array_cycle.append(array_cycle)
    refuse({}, {"x": array_cycle}, "invalid_command")


def test_documented_helper_example():
    guide = (ROOT / "docs/json-deep-overlay.md").read_text(encoding="utf-8")
    example = guide.split("```python\n", 1)[1].split("\n```", 1)[0]
    exec(compile(example, "docs/json-deep-overlay.md", "exec"), {})
    for target in ("json-overlay.md", "json-update.md"):
        assert (ROOT / "docs" / target).is_file()


def test_every_object_member_limit_including_arrays_discarded_data_and_merged_result():
    members = {str(i): None for i in range(1024)}
    excess = {**members, "extra": None}
    for base, overrides, expected in ((members, {}, members), ({}, members, members),
        (members, members, members), ({"nested": [members]}, {}, {"nested": [members]}),
        ({"nested": members}, {"nested": {}}, {"nested": members})):
        assert overlay.overlay_nested(base, overrides) == expected
    refuse(excess, {})
    refuse({}, excess)
    refuse({"nested": [excess]}, {"nested": None})
    refuse({}, {"nested": {"deeper": excess}})
    refuse({"nested": members}, {"nested": {"new": None}})
    refuse(members, {"new": None})
    assert overlay.overlay_nested({"nested": {str(i): None for i in range(512)}},
        {"nested": {str(i): None for i in range(512, 1024)}}) == {"nested": members}


def test_complete_combined_and_tagged_output_budget_boundaries():
    # Independent literal envelopes both occupy 32 bytes with an empty x.
    assert len(encode_json({"base": {"x": ""}, "overrides": {}})) == 32
    assert len(encode_json(tagged({"x": ""}))) == 32
    exact = {"x": "x" * 65504}
    assert overlay.overlay_nested(exact, {}) == exact
    assert overlay.overlay_nested({}, exact) == exact
    refuse({"x": "x" * 65505}, {})
    refuse({}, {"x": "x" * 65505})
    assert overlay.overlay_nested({"x": "x" * 32749}, {"x": "y" * 32749}) == {"x": "y" * 32749}
    refuse({"x": "x" * 32749}, {"x": "y" * 32750})
    assert overlay.overlay_nested({"x": "\u00e9" * 32752}, {}) == {"x": "\u00e9" * 32752}
    refuse({"x": "\u00e9" * 32753}, {})
    # Seven wrapper/key/container occurrences leave exactly 16377 array values.
    exact = {"x": [0] * 16377}
    assert overlay.overlay_nested(exact, {}) == exact
    refuse({"x": [0] * 16378}, {})
    assert overlay.overlay_nested({"x": [0] * 8187}, {"x": [1] * 8188}) == {"x": [1] * 8188}
    refuse({"x": [0] * 8188}, {"x": [1] * 8188})
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert overlay.overlay_nested({"x": nested}, {}) == {"x": nested}
    refuse({"x": [nested]}, {"x": None})
    refuse({}, {"x": [nested]})
    # Disjoint contributions add one byte in the tagged result: independently
    # test refusal after the complete combined request has fit its own budget.
    assert len(encode_json({"base": {"x": ""}, "overrides": {"y": 0}})) == 37
    assert len(encode_json(tagged({"x": "", "y": 0}))) == 38
    assert overlay.overlay_nested({"x": "x" * 65498}, {"y": 0}) == {"x": "x" * 65498, "y": 0}
    refuse({"x": "x" * 65499}, {"y": 0})


def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None
    return receipt


def database_image(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return tuple(database.iterdump())


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT count(*) FROM executions").fetchone()[0]


def publish(runtime, root, module):
    data = Path(module.__file__).read_bytes()
    file = command(runtime, "file.create", {"owner": root, "relative_path": Path(module.__file__).name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    observation = runtime.read({"kind": "capture", "capture": capture})
    assert observation["value"] == {"kind": "text", "value": data.decode("utf-8")}
    assert observation["sources"][0]["revision"] == runtime.inspect(capture)["revision"]
    metadata = runtime.inspect(file)["body"]
    assert (runtime.workspace.path / ".plaina/files" / metadata["path"]).read_bytes() == data
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def set_text(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": value}})


def submit_args(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}


def output_request(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


@pytest.fixture(autouse=True, scope="module")
def installed_bytes():
    assert not Path(overlay.__file__).resolve().is_relative_to(ROOT / "src")
    for candidate in (ROOT / "src/plaina").rglob("*.py"):
        assert (Path(overlay.__file__).parent / candidate.relative_to(ROOT / "src/plaina")).read_bytes() == candidate.read_bytes()


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        assert runtime.describe()["artifact_sha256"] is not None
        root = command(runtime, "composition.create", {"name": "Nested request"})["refs"]["composition"]
        code = publish(runtime, root, overlay)
        yield runtime, root, code


def test_declaration_is_detached_generic_and_does_no_work(host):
    runtime, _, code = host
    before, original = database_image(runtime), deepcopy(code)
    body = overlay.deep_overlay_definition(code)
    assert body["ports"] == json_overlay.overlay_definition(code)["ports"]
    for operation, index in (("decode_json", -1), ("select", 0), ("encode_json", 0)):
        assert body["ports"][0]["type"] == node_library.node_definition(code, operation)["ports"][index]["type"]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_overlay"}}
    code["source"]["object"] = "caller edit"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
    assert overlay.deep_overlay_definition(original)["ports"][0]["type"]["properties"]["kind"] == {"const": "json"}
    assert body["implementation"]["code"]["source"] == original["source"]
    assert database_image(runtime) == before


def workflow(runtime, root, code):
    text_code = publish(runtime, root, importlib.import_module("plaina.text"))
    library_code = publish(runtime, root, node_library)
    definitions = {"overlay": put(runtime, overlay.deep_overlay_definition(code)),
                   "text": put(runtime, text_definition(text_code)),
                   **{op: put(runtime, node_library.node_definition(library_code, op))
                      for op in ("decode_json", "select", "encode_json")}}
    nodes = edit(runtime, root, [
        add("base", definitions["text"], state={"text": json.dumps(BASE)}),
        add("overrides", definitions["text"], state={"text": json.dumps(OVERRIDES)}),
        add("base_decode", definitions["decode_json"]), add("override_decode", definitions["decode_json"]),
        add("overlay", definitions["overlay"]),
        add("select", definitions["select"], {"path": tagged(["transport", "retries"])}),
        add("encode", definitions["encode_json"]), wire("base", "base_decode"),
        wire("overrides", "override_decode"), wire("override_decode", "overlay", "overrides"),
        wire("base_decode", "overlay", "base"), wire("overlay", "select"), wire("select", "encode")])
    codes = {"text": {**text_code, "entrypoint": "plaina.text:text"},
             "overlay": {**code, "entrypoint": "execute_overlay"},
             **{op: {**library_code, "entrypoint": "execute_" + op}
                for op in ("decode_json", "select", "encode_json")}}
    return nodes, definitions, codes


def test_editable_composition_retains_complete_original_request_across_correction_reopen_and_replay(host, monkeypatch):
    runtime, root, code = host
    nodes, definitions, codes = workflow(runtime, root, code)
    state_sources = {key: {"kind": "state", "ref": nodes[key],
        "revision": runtime.inspect(nodes[key])["body"]["state_revision"]} for key in ("base", "overrides")}
    inputs = {key: {"value": tagged(value), "sources": [state_sources[key],
        {"kind": "definition", **definitions["text"]}, {"kind": "definition", **definitions["decode_json"]}]}
        for key, value in (("base", BASE), ("overrides", OVERRIDES))}
    sources = inputs["base"]["sources"] + [state_sources["overrides"], {"kind": "definition", **definitions["overlay"]}]
    before = database_image(runtime)
    assert runtime.evaluate({"node": nodes["overlay"], "port": "value"}) == {"value": tagged(RESULT), "sources": sources}
    assert runtime.evaluate({"node": nodes["select"], "port": "value"})["value"] == tagged(2)
    assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {"kind": "text", "value": "2"}
    assert database_image(runtime) == before
    assert execution_count(runtime) == 0
    args = submit_args(runtime, nodes["overlay"])
    receipt = command(runtime, "execution.submit", args, "original")
    request = output_request(receipt)
    saved = runtime.read(request)
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert saved == {"value": tagged(RESULT), "sources": sources}
    assert execution["inputs"] == inputs
    assert execution["outputs"] == {"value": saved}
    assert execution["definition"] == definitions["overlay"]
    assert execution["status"] == "succeeded" and execution["dispatch"] == "not_dispatched"
    closure = runtime.inspect(execution["closure"])["body"]
    for key, definition in definitions.items():
        assert runtime.inspect(definition["ref"])["revision"] == definition["revision"]
        assert runtime.inspect(definition["ref"])["body"]["implementation"]["code"] == codes[key]
    assert closure["nodes"][nodes["overlay"]["object"]]["definition"]["implementation"]["code"] == codes["overlay"]
    assert execution_count(runtime) == 1
    set_text(runtime, nodes["overrides"], '{"transport":{"retries":9},"tags":null}')
    assert runtime.inspect(nodes["overrides"])["body"]["state_revision"] != state_sources["overrides"]["revision"]
    edited = database_image(runtime)
    assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {"kind": "text", "value": "9"}
    assert database_image(runtime) == edited
    assert execution_count(runtime) == 1
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        before = database_image(reopened)

        def forbidden(*args, **kwargs):
            pytest.fail("Replaying a receipt must not evaluate or read source")

        with monkeypatch.context() as patch:
            patch.setattr(reopened, "_leaf", forbidden)
            patch.setattr(reopened.sources, "read", forbidden)
            assert reopened.read(request) == saved
            assert command(reopened, "execution.submit", args, "original") == receipt
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        assert database_image(reopened) == before
        assert execution_count(reopened) == 1
        assert reopened.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {"kind": "text", "value": "9"}


def test_missing_wrong_tags_and_source_artifact_refusals(host):
    runtime, root, code = host
    node = edit(runtime, root, [add("overlay", put(runtime, overlay.deep_overlay_definition(code)))])["overlay"]
    for inputs, category in (({}, "missing_port"), ({"base": tagged({})}, "missing_port"),
        ({"overrides": tagged({})}, "missing_port"),
        ({"base": {"kind": "text", "value": "{}"}, "overrides": tagged({})}, "invalid_command"),
        ({"base": tagged({}), "overrides": {"kind": "text", "value": "{}"}}, "invalid_command")):
        receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": "execution.submit", "args": submit_args(runtime, node, inputs)})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == category
        assert receipt["refs"] == {}
        assert execution_count(runtime) == 0
    for field, value, category in (("sha256", "b" * 64, "integrity_error"),
        ("artifact_sha256", "b" * 64, "invalid_version"),
        ("source", {**code["source"], "object": "absent"}, "capture_missing")):
        body = overlay.deep_overlay_definition(code)
        body["implementation"]["code"][field] = value
        receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": "definition.put", "args": {"body": body}})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == category
    assert execution_count(runtime) == 0


@pytest.mark.parametrize("base,overrides,category", [
    (42, OVERRIDES, "invalid_command"), (BASE, None, "invalid_command"),
    ({"x": "x" * 32768}, {"x": "y" * 32768}, "size_limit"),
    ({"nested": {str(i): None for i in range(1024)}}, {"nested": {"new": 1}}, "size_limit"),
], ids=["scalar-base", "null-overrides", "combined-bytes", "nested-result-members"])
def test_admitted_failure_retains_inputs_and_null_output_then_corrects_with_fresh_id(host, base, overrides, category):
    runtime, root, code = host
    nodes, _, _ = workflow(runtime, root, code)
    set_text(runtime, nodes["base"], json.dumps(base))
    set_text(runtime, nodes["overrides"], json.dumps(overrides))
    before = database_image(runtime)
    assert runtime.evaluate({"node": nodes["overlay"], "port": "value"}) == {"error": error(category)}
    assert database_image(runtime) == before
    assert execution_count(runtime) == 0
    args = submit_args(runtime, nodes["overlay"])
    receipt = command(runtime, "execution.submit", args, "failed")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == error(category)
    assert failed["inputs"]["base"]["value"] == tagged(base)
    assert failed["inputs"]["overrides"]["value"] == tagged(overrides)
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    set_text(runtime, nodes["base"], json.dumps(BASE))
    set_text(runtime, nodes["overrides"], json.dumps(OVERRIDES))
    assert command(runtime, "execution.submit", args, "failed") == receipt
    corrected = command(runtime, "execution.submit", args, "corrected")
    assert runtime.read(output_request(corrected))["value"] == tagged(RESULT)
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert command(reopened, "execution.submit", args, "failed") == receipt
        assert reopened.read(output_request(corrected))["value"] == tagged(RESULT)
        assert execution_count(reopened) == 2


def test_numeric_and_opaque_values_survive_retention_and_reopen(host):
    runtime, root, code = host
    node = edit(runtime, root, [add("overlay", put(runtime, overlay.deep_overlay_definition(code)))])["overlay"]
    base = {"nested": {"keep": [None, False, 9007199254740993, -0.0, 0.0], "n": 1},
            "ref": {"kind": "ref", "value": {"object": "missing"}}}
    overrides = {"nested": {"n": 1.0}, "a/b": {"": {"__proto__": "\u00e9\U0001f680\x00"}}}
    inputs = {"base": tagged(base), "overrides": tagged(overrides)}
    receipt = command(runtime, "execution.submit", submit_args(runtime, node, inputs))
    request = output_request(receipt)
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        result = reopened.read(request)["value"]["value"]
        assert result == {"nested": {"keep": [None, False, 9007199254740993, -0.0, 0.0], "n": 1.0},
            "ref": {"kind": "ref", "value": {"object": "missing"}}, "a/b": {"": {"__proto__": "\u00e9\U0001f680\x00"}}}
        assert type(result["nested"]["n"]) is float
        assert type(result["nested"]["keep"][2]) is int
        assert math.copysign(1, result["nested"]["keep"][3]) == -1
        assert math.copysign(1, result["nested"]["keep"][4]) == 1
        execution = reopened.inspect(receipt["refs"]["execution"])["body"]
        assert execution["inputs"] == {key: {"value": value, "sources": []} for key, value in inputs.items()}
