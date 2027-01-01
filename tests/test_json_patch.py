"""Literal RFC patch vectors and an installed retained request workflow."""

from copy import deepcopy
import importlib
from inspect import getsource
import json
from pathlib import Path
import sqlite3
from contextlib import closing
from textwrap import dedent

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.json_patch as patch
import plaina.node_library as library
from plaina.runtime import open_workspace

# Shared real wheel/FileStore/public-command infrastructure. The autouse fixture
# checks every imported installed module byte against this checkout's candidate.
from test_json_update import (
    Array, Integer, Number, Object, String,
    accepted, add, connect, database_rows, edit, execution_rows,
    installed_candidate, nested_array, preview, publish_code, put, request,
    saved_request, set_state, tagged,
)


DOCUMENT = {"a": [1, 2], "v": 1}
OPERATIONS = [
    {"op": "test", "path": "/v", "value": 1},
    {"op": "add", "path": "/a/1", "value": 9},
    {"op": "copy", "from": "/a/0", "path": "/b"},
    {"op": "move", "from": "/a/2", "path": "/a/0"},
    {"op": "replace", "path": "/v", "value": 2},
    {"op": "remove", "path": "/b"},
]
REVISED = {"a": [2, 1, 9], "v": 2}
MESSAGES = {
    "invalid_command": "JSON Patch requires valid JSON operands and operations",
    "invalid_selection": "JSON Patch requires satisfied tests and existing path preconditions",
    "invalid_utf8": "JSON Patch requires strict Unicode",
    "size_limit": "JSON Patch exceeds its resource limits",
}


def refuse(document, operations, code):
    before = repr((document, operations))
    with pytest.raises(ApiError) as caught:
        patch.apply_patch(document, operations)
    assert caught.value.error == {"code": code, "message": MESSAGES[code], "refs": [], "evidence": []}
    assert repr((document, operations)) == before


def test_ordered_supplied_vector_and_detached_empty_patch():
    document, operations = deepcopy(DOCUMENT), deepcopy(OPERATIONS)
    assert patch.apply_patch(document, operations) == REVISED
    assert document == DOCUMENT and operations == OPERATIONS
    unchanged = patch.apply_patch(document, [])
    unchanged["a"].append(99)
    assert document == DOCUMENT
    assert patch.apply_patch(None, []) is None


def test_copy_and_inserted_values_are_independent_nested_containers():
    document = {"a": {"rows": [1]}}
    operations = [{"op": "copy", "from": "/a", "path": "/b"},
                  {"op": "add", "path": "/a/rows/-", "value": {"x": []}},
                  {"op": "replace", "path": "/b/rows/0", "value": 7}]
    result = patch.apply_patch(document, operations)
    assert result == {"a": {"rows": [1, {"x": []}]}, "b": {"rows": [7]}}
    result["a"]["rows"][1]["x"].append(99)
    assert operations[1]["value"] == {"x": []}
    assert document == {"a": {"rows": [1]}}
    assert patch.apply_patch({"a": []}, [
        {"op": "copy", "from": "", "path": "/a/-"}]) == {"a": [{"a": []}]}


@pytest.mark.parametrize("document,operations,expected", [
    ({"a": [0, 1, 2, 3]}, [{"op": "move", "from": "/a/1", "path": "/a/3"}], {"a": [0, 2, 3, 1]}),
    ({"a": [0, 1, 2]}, [{"op": "move", "from": "/a/0", "path": "/a/-"}], {"a": [1, 2, 0]}),
    ({"a": [1]}, [{"op": "move", "from": "/a", "path": "/a"}], {"a": [1]}),
    (False, [{"op": "move", "from": "", "path": ""}], False),
    ({"a": [1]}, [{"op": "move", "from": "/a", "path": ""}], [1]),
    ({"a": [1]}, [{"op": "copy", "from": "/a", "path": ""}], [1]),
    (None, [{"op": "replace", "path": "", "value": False}], False),
    (1, [{"op": "add", "path": "", "value": {"x": None}}], {"x": None}),
    ({"a": 1}, [{"op": "add", "path": "/a", "value": 2, "extra": [None]}], {"a": 2}),
    ({"": {"a/b": {"~1": 0}}, "-": 1, "01": 2}, [
        {"op": "replace", "path": "//a~1b/~01", "value": "é\r\n\x00"},
        {"op": "remove", "path": "/-"}, {"op": "test", "path": "/01", "value": 2}],
     {"": {"a/b": {"~1": "é\r\n\x00"}}, "01": 2}),
])
def test_literal_pointer_root_and_move_vectors(document, operations, expected):
    assert patch.apply_patch(document, operations) == expected


def test_rfc_test_equality_is_recursive_numeric_and_order_aware():
    document = {"z": [1, {"b": -0.0, "a": True}], "a": None}
    assert patch.apply_patch(document, [{"op": "test", "path": "", "value": {
        "a": None, "z": [1.0, {"a": True, "b": 0}]}}]) == document
    for left, right in ((True, 1), (False, 0.0), ([1, 2], [2, 1]),
                        ({"x": True}, {"x": 1}), ([False], [0]), (1, "1"),
                        (9007199254740993, 9007199254740992.0)):
        refuse(left, [{"op": "test", "path": "", "value": right}], "invalid_selection")


def test_missing_targets_parents_indices_and_forbidden_moves_are_atomic():
    document = {"a": [1, 2], "o": {"x": 1}}
    invalid = [
        {"op": "test", "path": "/absent", "value": None},
        {"op": "add", "path": "/missing/x", "value": 1},
        {"op": "replace", "path": "/o/missing", "value": 1},
        {"op": "remove", "path": "/missing"},
        {"op": "remove", "path": ""},
        {"op": "copy", "from": "/missing", "path": "/b"},
        {"op": "move", "from": "/missing", "path": "/missing"},
        {"op": "move", "from": "/o", "path": "/o/new"},
        {"op": "move", "from": "", "path": "/b"},
        {"op": "move", "from": "/a/0", "path": "/a/2"},
    ]
    invalid += [{"op": op, "path": "/a/" + index, "value": 1}
                for op, index in (("add", "3"), ("add", "01"), ("remove", "-"),
                                  ("replace", "-"), ("test", "-"), ("remove", "-1"),
                                  ("add", "١"), ("add", "9" * 5000), ("remove", ""))]
    invalid += [{"op": "copy", "from": "/a/-", "path": "/b"},
                {"op": "add", "path": "/a/-/x", "value": 0}]
    for operation in invalid:
        refuse(document, [operation], "invalid_selection")
    # The first edit must never leak when a later guard fails.
    refuse(document, [{"op": "replace", "path": "/o/x", "value": 99},
                      {"op": "test", "path": "/a/0", "value": False}], "invalid_selection")


def test_malformed_and_later_operations_are_validated_before_transformation():
    malformed = [None, [], {}, {"op": "unknown", "path": ""},
                 {"op": True, "path": ""}, {"op": "remove"},
                 {"op": "add", "path": ""}, {"op": "test", "path": ""},
                 {"op": "replace", "path": ""}, {"op": "copy", "path": ""},
                 {"op": "move", "path": "", "from": None}]
    malformed += [{"op": "remove", "path": path} for path in (None, 0, [], "x", "/~", "/~2", "/a~01~x")]
    for operation in malformed:
        refuse({}, [{"op": "test", "path": "/missing", "value": 0}, operation], "invalid_command")
    for operations in ({}, None, (), "[]"):
        refuse({}, operations, "invalid_command")
    # Extra members have no protocol meaning, including an unused malformed from.
    assert patch.apply_patch({}, [{"op": "add", "path": "/x", "value": 1,
                                   "from": "/~bad", "unused": {"op": "nope"}}]) == {"x": 1}


def test_entire_request_checks_unused_later_values_subclasses_and_cycles():
    cycle = []
    cycle.append(cycle)
    bad_values = [float("nan"), float("inf"), b"bytes", (1,), {1: "key"},
                  String("text"), Integer(1), Number(1), Array(), Object(),
                  {String("key"): None}, object(), cycle]
    for bad in bad_values:
        refuse(bad, [{"op": "add", "path": "", "value": None}], "invalid_command")
        refuse({}, [{"op": "test", "path": "/missing", "value": None},
                    {"op": "remove", "path": "/missing", "unused": bad}], "invalid_command")
    for bad in ("\ud800", {"\udfff": None}):
        refuse(bad, [], "invalid_utf8")
        refuse({}, [{"op": "remove", "path": "/missing", "unused": bad}], "invalid_utf8")
    refuse({}, [{"op": "add", "path": "/\udfff", "value": None}], "invalid_utf8")


def test_inclusive_request_limits_pointer_and_operation_bounds_and_result_growth():
    assert patch.apply_patch(None, [{"op": "test", "path": "", "value": None}] * 128) is None
    refuse(None, [{"op": "test", "path": "", "value": None}] * 129, "size_limit")
    refuse({}, [{"op": "remove", "path": "/" * 32}], "invalid_selection")
    refuse({}, [{"op": "remove", "path": "/" * 33}], "size_limit")
    refuse({}, [{"op": "copy", "from": "/" * 33, "path": ""}], "size_limit")
    overhead = len(json.dumps({"document": "", "operations": []}, separators=(",", ":")).encode())
    value = "x" * (65536 - overhead)
    assert patch.apply_patch(value, []) == value
    refuse(value + "x", [], "size_limit")
    assert patch.apply_patch([0] * (16384 - 5), []) == [0] * (16384 - 5)
    refuse([0] * (16384 - 4), [], "size_limit")
    assert patch.apply_patch(nested_array(15), []) == nested_array(15)
    refuse(nested_array(16), [], "size_limit")
    huge = 10 ** 5000
    with pytest.raises(ApiError) as caught:
        patch.apply_patch(None, [{"op": "add", "path": "", "value": huge}])
    assert caught.value.error["code"] == "size_limit"
    assert huge == 10 ** 5000
    refuse("x" * 33000, [{"op": "add", "path": "", "value": "y" * 33000}], "size_limit")
    # Individually admitted copy expansions must also fit the complete tagged result.
    refuse({"a": "x" * 33000}, [{"op": "copy", "from": "/a", "path": "/b"}], "size_limit")
    refuse({"a": "x" * 33000}, [{"op": "copy", "from": "/a", "path": "/b"},
                                {"op": "remove", "path": "/b"}], "size_limit")
    refuse({"a": [0] * 8200}, [{"op": "copy", "from": "/a", "path": "/b"}], "size_limit")
    refuse({"a": nested_array(14), "b": {}}, [
        {"op": "copy", "from": "/a", "path": "/b/x"}], "size_limit")


def observe_leaves(runtime, monkeypatch):
    original = runtime._leaf
    calls = []

    def load(code):
        function = original(code)

        def execute(context, inputs):
            calls.append((code["entrypoint"], context.execution))
            return function(context, inputs)
        return execute

    monkeypatch.setattr(runtime, "_leaf", load)
    return calls


def test_declaration_is_detached_and_uses_existing_generic_schemas(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = accepted(runtime, "composition.create", {"name": "Patch"})["refs"]["composition"]
        code = publish_code(runtime, root, Path(patch.__file__))
        before = database_rows(runtime)
        calls = observe_leaves(runtime, monkeypatch)
        original = deepcopy(code)
        body = patch.patch_definition(code)
        other = patch.patch_definition(code)
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
            ("input", "in", "value", "one"), ("operations", "in", "value", "one"),
            ("run", "in", "action", "one"), ("value", "out", "value", "one")]
        generic = library.node_definition(code, "decode_json")["ports"][-1]["type"]
        assert all(body["ports"][i]["type"] == generic for i in (0, 1, 3))
        assert body["ports"][2]["type"] == {"type": "null"}
        assert body["implementation"]["code"] == {**original, "entrypoint": "execute_patch"}
        assert code == original
        body["ports"][0]["type"]["properties"]["value"]["type"] = "null"
        body["implementation"]["code"]["source"]["object"] = "caller"
        assert other == patch.patch_definition(code)
        assert calls == [] and database_rows(runtime) == before
        observed = {"input": {"value": tagged(DOCUMENT), "sources": []},
                    "operations": {"value": tagged(OPERATIONS), "sources": []}}
        assert patch.execute_patch(None, observed) == {"value": tagged(REVISED)}


def test_installed_text_decode_patch_encode_failure_correction_and_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "published.json"
    sink.write_bytes(b"preimage")
    failed_operations = [{"op": "add", "path": "/a/1", "value": 9},
                         {"op": "test", "path": "/v", "value": 2}]
    retained = []
    with open_workspace(workspace) as runtime:
        limits = runtime.describe()["limits"]
        root = accepted(runtime, "composition.create", {"name": "Guarded request"})["refs"]["composition"]
        codes = {name: publish_code(runtime, root, Path(module.__file__)) for name, module in (
            ("patch", patch), ("library", library), ("text", importlib.import_module("plaina.text")))}
        definitions = {"patch": put(runtime, patch.patch_definition(codes["patch"])),
                       "text": put(runtime, text_definition(codes["text"]))}
        for op in ("decode_json", "encode_json"):
            definitions[op] = put(runtime, library.node_definition(codes["library"], op))
        sink_source = tmp_path / "sink.py"
        sink_source.write_text('''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', encoding="utf-8")
        sink_code = publish_code(runtime, root, sink_source)
        sink_body = library.node_definition(sink_code, "encode_json")
        sink_body["implementation"]["code"]["entrypoint"] = "execute"
        sink_body["ports"][0]["type"] = deepcopy(sink_body["ports"][-1]["type"])
        sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
        definitions["sink"] = put(runtime, sink_body)
        calls = observe_leaves(runtime, monkeypatch)
        nodes = edit(runtime, root, [
            add("document", definitions["text"], state={"text": ' {"a":[1,2],"v":1}\r\n'}),
            add("operations", definitions["text"], state={"text": "[]"}),
            add("decode", definitions["decode_json"]),
            add("decode_operations", definitions["decode_json"]),
            add("patch", definitions["patch"]), add("encode", definitions["encode_json"]),
            add("sink", definitions["sink"], {"sink": str(sink)})])
        bindings = [connect("document", "decode"), connect("operations", "decode_operations"),
                    connect("decode", "patch"), connect("decode_operations", "patch", "operations"),
                    connect("patch", "encode"), connect("encode", "sink")]
        edit(runtime, root, bindings)
        assert execution_rows(runtime) == [] and sink.read_bytes() == b"preimage"
        set_state(runtime, nodes["operations"], {"text": json.dumps(failed_operations)})
        assert execution_rows(runtime) == [] and sink.read_bytes() == b"preimage"
        assert calls == []

        def consumed(document, operations):
            result = {}
            for port, node, value in (("input", "document", document), ("operations", "operations", operations)):
                result[port] = {"value": tagged(value), "sources": [
                    {"kind": "state", "ref": nodes[node],
                     "revision": runtime.inspect(nodes[node])["body"]["state_revision"]},
                    {"kind": "definition", **definitions["text"]},
                    {"kind": "definition", **definitions["decode_json"]}]}
            return result

        for index, (document, operations, expected) in enumerate((
            (DOCUMENT, failed_operations, None), (DOCUMENT, OPERATIONS, REVISED),
            ({"a": [4, 5], "v": 1}, OPERATIONS, {"a": [5, 4, 9], "v": 2}))):
            if index == 1:
                set_state(runtime, nodes["operations"], {"text": json.dumps(operations)})
            if index == 2:
                set_state(runtime, nodes["document"], {"text": '{"a":[4,5],"v":1}'})
            assert len(execution_rows(runtime)) == index
            before = database_rows(runtime)
            inputs = consumed(document, operations)
            observation = {"value": tagged(expected), "sources": [
                *inputs["input"]["sources"], inputs["operations"]["sources"][0],
                {"kind": "definition", **definitions["patch"]}]}
            for _ in range(2):
                if expected is None:
                    assert preview(runtime, nodes["patch"])["error"]["code"] == "invalid_selection"
                else:
                    assert preview(runtime, nodes["patch"]) == observation
                    assert preview(runtime, nodes["encode"])["value"] == {
                        "kind": "text", "value": json.dumps(expected, separators=(",", ":"), sort_keys=True)}
                assert preview(runtime, nodes["sink"])["error"]["code"] == "activation_required"
            assert database_rows(runtime) == before and sink.read_bytes() == b"preimage"
            if index == 1:
                failed_command, failed_receipt, failure, _, _ = retained[0]
                count = len(calls)
                assert runtime.invoke(failed_command) == failed_receipt
                assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failure
                conflict = request(runtime, nodes["patch"], failed_command["id"],
                                   {"operations": tagged(operations)})
                assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
                assert len(calls) == count and database_rows(runtime) == before
                assert sink.read_bytes() == b"preimage"
            topology = runtime.inspect(root)["body"]["definition"]
            command = request(runtime, nodes["patch"], "patch-" + str(index))
            receipt = runtime.invoke(command)
            assert receipt["disposition"] == "accepted" and receipt["error"] is None
            execution = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert execution["inputs"] == inputs and execution["definition"] == definitions["patch"]
            if expected is None:
                assert execution["status"] == "failed" and execution["outputs"] is None
                assert execution["error"] == {"code": "invalid_selection", "message": MESSAGES["invalid_selection"],
                                               "refs": [], "evidence": []}
                assert runtime.read(saved_request(receipt))["error"]["code"] == "execution_unsuccessful"
            else:
                assert execution["status"] == "succeeded" and execution["error"] is None
                assert execution["outputs"] == {"value": observation}
                assert runtime.read(saved_request(receipt)) == observation
            closure = runtime.inspect(execution["closure"])["body"]
            assert closure["nodes"][root["object"]]["instance"]["definition"] == topology
            assert closure["nodes"][root["object"]]["definition"]["implementation"]["bindings"] == [
                binding["binding"] for binding in bindings]
            for name, definition in (("patch", "patch"), ("document", "text"),
                                     ("operations", "text"), ("decode_operations", "decode_json"),
                                     ("decode", "decode_json"), ("encode", "encode_json")):
                captured = closure["nodes"][nodes[name]["object"]]
                assert captured["instance"]["definition"] == definitions[definition]
                assert captured["definition"] == runtime.inspect(definitions[definition]["ref"])["body"]
            assert closure["nodes"][nodes["patch"]["object"]]["definition"]["implementation"]["code"] == {
                **codes["patch"], "entrypoint": "execute_patch"}
            with closing(sqlite3.connect(runtime.workspace.database)) as database:
                stored_limits, = database.execute("SELECT limits FROM executions WHERE id=?",
                    (receipt["refs"]["execution"]["object"],)).fetchone()
                assert json.loads(stored_limits) == limits
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                database.execute("SELECT 1")
            retained.append((command, receipt, execution, closure, observation))
            count = len(calls)
            for old_command, old_receipt, old_execution, _, old_observation in retained:
                assert runtime.invoke(old_command) == old_receipt
                assert runtime.inspect(old_receipt["refs"]["execution"])["body"] == old_execution
                if old_execution["status"] == "succeeded":
                    assert runtime.read(saved_request(old_receipt)) == old_observation
            assert len(calls) == count and len(execution_rows(runtime)) == index + 1
        assert [(name, ref) for name, ref in calls if ref is not None] == [
            ("execute_patch", receipt["refs"]["execution"]) for _, receipt, _, _, _ in retained]
        for name, code in codes.items():
            observed = runtime.read({"kind": "capture", "capture": code["source"]})
            assert observed["sources"] == [{"kind": "capture", "ref": code["source"],
                "revision": code["sha256"], "sha256": code["sha256"], "encoding": "utf-8"}]
            module = {"patch": patch, "library": library, "text": importlib.import_module("plaina.text")}[name]
            assert observed["value"]["value"].encode("utf-8") == Path(module.__file__).read_bytes()
        assert runtime.describe()["limits"] == limits
        before_close = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        calls = observe_leaves(runtime, monkeypatch)
        assert database_rows(runtime) == before_close
        for command, receipt, execution, closure, observation in retained:
            assert runtime.invoke(command) == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
            assert runtime.inspect(execution["closure"])["body"] == closure
            if execution["status"] == "succeeded":
                assert runtime.read(saved_request(receipt)) == observation
            else:
                assert runtime.read(saved_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert calls == [] and database_rows(runtime) == before_close
        assert sink.read_bytes() == b"preimage"
        receipt = runtime.invoke(request(runtime, nodes["sink"], "explicit-publication"))
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink.read_bytes() == b'preimage{"a":[5,4,9],"v":2}'


def test_effectful_upstream_is_not_activated_by_preview_or_run(tmp_path, monkeypatch):
    effect = tmp_path / "producer.log"
    with open_workspace(tmp_path / "workspace") as runtime:
        root = accepted(runtime, "composition.create", {"name": "Effect boundary"})["refs"]["composition"]
        code = publish_code(runtime, root, Path(patch.__file__))
        source = tmp_path / "effectful_producer.py"
        source.write_text('''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["effect"]
    with Path(path).open("ab") as stream:
        stream.write(b"produced")
    return {"value": {"kind": "json", "value": {"a": [1, 2], "v": 1}}}
''', encoding="utf-8")
        body = patch.patch_definition(code)
        body["ports"] = body["ports"][-2:]
        body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
        body["implementation"]["code"] = {**publish_code(runtime, root, source), "entrypoint": "execute"}
        producer = put(runtime, body)
        target = put(runtime, patch.patch_definition(code))
        nodes = edit(runtime, root, [add("producer", producer, {"effect": str(effect)}),
                                   add("patch", target, {"operations": tagged([])}),
                                   connect("producer", "patch")])
        calls = observe_leaves(runtime, monkeypatch)
        before = database_rows(runtime)
        for _ in range(2):
            assert preview(runtime, nodes["patch"])["error"]["code"] == "activation_required"
        assert database_rows(runtime) == before
        receipt = runtime.invoke(request(runtime, nodes["patch"], "blocked"))
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == "activation_required"
        assert execution_rows(runtime) == [] and calls == [] and not effect.exists()
        receipt = runtime.invoke(request(runtime, nodes["producer"], "deliberate-producer"))
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert runtime.read(saved_request(receipt))["value"] == tagged(DOCUMENT)
        assert effect.read_bytes() == b"produced"


def test_required_generic_inputs_are_enforced_before_leaf_admission(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = accepted(runtime, "composition.create", {"name": "Patch admission"})["refs"]["composition"]
        definition = put(runtime, patch.patch_definition(publish_code(runtime, root, Path(patch.__file__))))
        node = edit(runtime, root, [add("patch", definition)])["patch"]
        calls = observe_leaves(runtime, monkeypatch)
        for index, (port, value, error) in enumerate((
            ("input", None, "missing_port"), ("operations", None, "missing_port"),
            ("input", {"kind": "text", "value": "private-payload"}, "invalid_command"),
            ("operations", {"kind": "text", "value": "private-payload"}, "invalid_command"))):
            inputs = {"input": tagged(DOCUMENT), "operations": tagged(OPERATIONS)}
            if value is None:
                del inputs[port]
            else:
                inputs[port] = value
            receipt = runtime.invoke(request(runtime, node, "admission-" + str(index), inputs))
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
            assert receipt["refs"] == {} and "private-payload" not in str(receipt)
        assert calls == [] and execution_rows(runtime) == []


def _documented_example():
    from plaina.json_patch import apply_patch

    document = {"a": [1, 2], "v": 1}
    operations = [
        {"op": "test", "path": "/v", "value": 1},
        {"op": "add", "path": "/a/1", "value": 9},
        {"op": "copy", "from": "/a/0", "path": "/b"},
        {"op": "move", "from": "/a/2", "path": "/a/0"},
        {"op": "replace", "path": "/v", "value": 2},
        {"op": "remove", "path": "/b"},
    ]
    assert apply_patch(document, operations) == {"a": [2, 1, 9], "v": 2}
    assert document == {"a": [1, 2], "v": 1}


def test_documented_example():
    guide = (Path(__file__).resolve().parents[1] / "docs/json-patch.md").read_text(encoding="utf-8")
    blocks = guide.split("```python\n")[1:]
    assert len(blocks) == 1
    example, fence, _ = blocks[0].partition("```")
    assert fence == "```"
    assert example == dedent(getsource(_documented_example).split("\n", 1)[1])
    _documented_example()
