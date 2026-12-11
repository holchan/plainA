"""Existing-member deletion, source pins and installed retained recovery."""

from copy import deepcopy
import importlib
import json
import math
from pathlib import Path

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.json_update as update
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import encode_json

# Reuse the JSON editing suite's real wheel/FileStore/command infrastructure.
# The imported autouse fixture compares every installed Python module to this
# checkout and installs only into its own temporary wheel target.
from test_json_update import (
    Array, Integer, LIMITS, MESSAGES, Number, Object, String,
    accepted, add, connect, database_rows, edit, execution_rows,
    installed_candidate, nested_array, preview, publish_code, put, request,
    saved_request, set_state, tagged,
)


def refuse(document, path, code):
    with pytest.raises(ApiError) as caught:
        update.remove_value(document, path)
    assert caught.value.error == {"code": code, "message": MESSAGES[code],
                                  "refs": [], "evidence": []}


@pytest.mark.parametrize("path,expected", [
    (["request", "optional"], {"request": {"keep": False}, "tail": [1, 2, 3]}),
    (["tail", 1], {"request": {"optional": None, "keep": False}, "tail": [1, 3]}),
])
def test_complete_literal_request_and_array_shift(path, expected):
    document = {"request": {"optional": None, "keep": False}, "tail": [1, 2, 3]}
    result = update.remove_value(document, path)
    assert result == expected
    assert document == {"request": {"optional": None, "keep": False}, "tail": [1, 2, 3]}
    encode_json(tagged(result), limits=LIMITS)


@pytest.mark.parametrize("document,path,expected", [
    ({"": {"a.b": {"a/b": {"__proto__": None, "keep": False}}}},
     ["", "a.b", "a/b", "__proto__"], {"": {"a.b": {"a/b": {"keep": False}}}}),
    ({"0": 1, "keep": 0}, ["0"], {"keep": 0}),
    ([0, False, None, 0], [0], [False, None, 0]),
    ([1, 2, 3], [2], [1, 2]),
    ([None], [0], []),
    ({"x": []}, ["x"], {}),
    ({"x": {}}, ["x"], {}),
    ({"rows": [{"x": 1, "keep": 0}, {"x": 1, "keep": 0}]}, ["rows", 0, "x"],
     {"rows": [{"keep": 0}, {"x": 1, "keep": 0}]}),
    ({"\r\n\x00\U0001f680e\u0301": 1, "\u00e9": 2},
     ["\r\n\x00\U0001f680e\u0301"], {"\u00e9": 2}),
])
def test_literal_keys_empty_results_duplicates_and_unicode(document, path, expected):
    before = deepcopy(document)
    assert update.remove_value(document, path) == expected
    assert document == before


def test_detachment_surviving_order_aliases_and_number_identity():
    shared = {"numbers": [0, 0.0, -0.0, 5, 5.0]}
    document = {"z": shared, "remove": shared, "a": shared}
    path = ["remove"]
    result = update.remove_value(document, path)
    another = update.remove_value(document, path)
    assert list(result) == ["z", "a"]
    assert list(document) == ["z", "remove", "a"]
    for key in ("z", "a"):
        numbers = result[key]["numbers"]
        assert [type(value) for value in numbers] == [int, float, float, int, float]
        assert [math.copysign(1, value) for value in numbers[:3]] == [1, 1, -1]
    result["z"]["numbers"].clear()
    assert result["a"] == {"numbers": [0, 0.0, -0.0, 5, 5.0]}
    shared["numbers"].append("later")
    path.clear()
    assert another == {"z": {"numbers": [0, 0.0, -0.0, 5, 5.0]},
                       "a": {"numbers": [0, 0.0, -0.0, 5, 5.0]}}


@pytest.mark.parametrize("path", [None, "a.b", ("a",), Array(["a"]), [True], [False],
                                  [-1], [1.0], [None], [{}], [[]], [String("a")], [Integer(0)]])
def test_paths_require_exact_builtin_types(path):
    refuse({"a": [None]}, path, "invalid_command")


@pytest.mark.parametrize("document,path", [
    ({}, []), ([], []), (None, []), (False, []), (7, []),
    ({}, ["missing"]), ({"a": None}, ["a", "missing"]),
    ({"a": []}, ["a", 0]), ({"a": [{}]}, ["a", 0, "later"]),
    ({"a": [None]}, ["a", 1]), ({"a": [None]}, ["a", "0"]),
    ({"a": {"0": None}}, ["a", 0]), ([None], [1]), (None, ["x"]),
    (False, [0]), ({"a.b": None}, ["a", "b"]), ({"a/b": None}, ["a", "b"]),
    ({"x": {"$ref": "elsewhere"}}, ["x", "not-dereferenced"]),
])
def test_empty_root_missing_paths_and_wrong_containers_fail_without_mutation(document, path):
    before = deepcopy(document)
    refuse(document, path, "invalid_selection")
    assert document == before


@pytest.mark.parametrize("invalid,code", [
    (float("nan"), "invalid_command"), (float("inf"), "invalid_command"),
    (float("-inf"), "invalid_command"), (b"bytes", "invalid_command"),
    ((1,), "invalid_command"), ({1: "key"}, "invalid_command"),
    (String("subclass"), "invalid_command"), (Integer(1), "invalid_command"),
    (Array(), "invalid_command"), (Object(), "invalid_command"),
    (Number(1.0), "invalid_command"), (object(), "invalid_command"),
    ({String("key"): 0}, "invalid_command"), ({"key": "\ud800"}, "invalid_utf8"),
    ({"\udfff": 0}, "invalid_utf8"), ("\ud800", "invalid_utf8"),
])
def test_removed_and_later_values_are_validated_before_traversal(invalid, code):
    for document, path in (({"remove": invalid, "later": 1}, ["remove"]),
                           ({"remove": None, "later": invalid}, ["remove"]),
                           ([None, invalid], [0]), ([invalid, None], [0]),
                           ({"later": invalid}, ["missing"])):
        before = repr(document)
        refuse(document, path, code)
        assert repr(document) == before


def test_cycles_removed_or_later_invalid_path_unicode_and_root_validation():
    cyclic = []
    cyclic.append(cyclic)
    recursive = {}
    recursive["self"] = recursive
    for value in (cyclic, recursive):
        refuse({"remove": value}, ["remove"], "invalid_command")
        refuse({"remove": 0, "later": value}, ["remove"], "invalid_command")
    refuse({"x": 0}, ["\ud800"], "invalid_utf8")
    # Even a root refusal validates the entire document first.
    refuse({"bad": "\udfff"}, [], "invalid_utf8")


def test_inclusive_combined_byte_value_and_depth_limits():
    envelope = {"document": {"remove": "", "keep": False}, "path": ["remove"]}
    overhead = len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode())
    removed = "x" * (65536 - overhead)
    document = {"remove": removed, "keep": False}
    assert len(encode_json({"document": document, "path": ["remove"]}, limits=LIMITS)) == 65536
    assert update.remove_value(document, ["remove"]) == {"keep": False}
    refuse({"remove": removed + "x", "keep": False}, ["remove"], "size_limit")
    # root + two keys + document list + path list/index = n+6 occurrences.
    document = [0] * (16384 - 6)
    result = update.remove_value(document, [0])
    assert result == [0] * (16384 - 7)
    encode_json(tagged(result), limits=LIMITS)
    refuse(document + [0], [0], "size_limit")
    document = {"remove": None, "later": nested_array(14)}
    result = update.remove_value(document, ["remove"])
    assert result == {"later": nested_array(14)}
    encode_json(tagged(result), limits=LIMITS)
    refuse({"remove": None, "later": nested_array(15)}, ["remove"], "size_limit")
    # Removed deep/large subtrees cannot evade validation.
    refuse({"remove": nested_array(15)}, ["remove"], "size_limit")
    refuse({"remove": [0] * 16384}, ["remove"], "size_limit")
    refuse({"remove": 10 ** 5000}, ["remove"], "size_limit")
    refuse({"remove": 1 << (65536 * 4)}, ["remove"], "size_limit")


def test_selector_bounds_are_distinct_from_selection_and_wire_limits():
    refuse({}, [""] * 32, "invalid_selection")
    refuse({}, [""] * 33, "size_limit")
    refuse([], [(1 << 256) - 1], "invalid_selection")
    refuse([], [1 << 256], "size_limit")


def observe_removals(runtime, monkeypatch):
    """Count real leaf delegations, retaining validation and persistence."""
    original = runtime._leaf
    calls = []

    def load(code):
        function = original(code)
        if code["entrypoint"] != "execute_remove":
            return function

        def execute(context, inputs):
            calls.append(context.execution)
            return function(context, inputs)
        return execute

    monkeypatch.setattr(runtime, "_leaf", load)
    return calls


def test_detached_declaration_and_observation_abi_have_no_storage_activity(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = accepted(runtime, "composition.create", {"name": "Remove"})["refs"]["composition"]
        code = publish_code(runtime, root, Path(update.__file__))
        before = database_rows(runtime)
        activity = []
        for owner, name in ((runtime.sources, "read"), (runtime, "invoke"), (runtime, "evaluate")):
            function = getattr(owner, name)

            def observe(*args, _name=name, _function=function, **kwargs):
                activity.append(_name)
                return _function(*args, **kwargs)

            monkeypatch.setattr(owner, name, observe)
        original = deepcopy(code)
        body = update.removal_definition(code)
        another = update.removal_definition(code)
        assert code == original
        assert body["implementation"]["code"] == {**original, "entrypoint": "execute_remove"}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["defaults"] == {}
        assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
            ("input", "in", "value", "one"), ("path", "in", "value", "one"),
            ("run", "in", "action", "one"), ("value", "out", "value", "one")]
        select = library.node_definition(code, "select")
        assert body["ports"][1]["type"] == select["ports"][1]["type"]
        assert body["ports"][0]["type"] == body["ports"][-1]["type"] == select["ports"][-1]["type"]
        assert body["ports"][2]["type"] == {"type": "null"}
        body["ports"][0]["type"]["properties"]["value"]["type"] = "null"
        body["implementation"]["code"]["source"]["object"] = "changed"
        code["source"]["object"] = "later"
        assert another["implementation"]["code"] == {**original, "entrypoint": "execute_remove"}
        assert another["ports"][0]["type"] == select["ports"][-1]["type"]
        inputs = {"input": {"value": tagged({"remove": None, "keep": False}), "sources": []},
                  "path": {"value": tagged(["remove"]), "sources": []}}
        assert update.execute_remove(None, inputs) == {"value": tagged({"keep": False})}
        assert inputs["input"]["value"]["value"] == {"remove": None, "keep": False}
        assert database_rows(runtime) == before and activity == []


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"),
                                         ("artifact_sha256", "invalid_version")])
def test_real_source_pins_reject_publication_without_occurrences(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = accepted(runtime, "composition.create", {"name": "Pins"})["refs"]["composition"]
        code = publish_code(runtime, root, Path(update.__file__))
        body = update.removal_definition(code)
        body["implementation"]["code"][field] = "b" * 64
        before = database_rows(runtime)
        receipt = runtime.invoke({"id": "bad-pin", "op": "definition.put", "args": {"body": body}})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert receipt["refs"] == {} and not execution_rows(runtime)
        after = database_rows(runtime)
        assert {k: v for k, v in after.items() if k not in ("commands", "receipts")} == {
            k: v for k, v in before.items() if k not in ("commands", "receipts")}


@pytest.mark.parametrize("path,first,second,selection", [
    (["request", "optional"], {"request": {"keep": False}, "tail": [1, 2, 3]},
     {"request": {"keep": True}, "tail": [4, 5, 6]}, ["request", "keep"]),
    (["tail", 1], {"request": {"optional": None, "keep": False}, "tail": [1, 3]},
     {"request": {"optional": "changed", "keep": True}, "tail": [4, 6]}, ["tail", 1]),
])
def test_installed_editable_workflow_failure_correction_replay_and_reopen(
        tmp_path, monkeypatch, installed_candidate, path, first, second, selection):
    workspace = tmp_path / "workspace"
    original_document = {"request": {"optional": None, "keep": False}, "tail": [1, 2, 3]}
    revised_document = {"request": {"optional": "changed", "keep": True}, "tail": [4, 5, 6]}
    with open_workspace(workspace) as runtime:
        assert runtime.describe()["artifact_sha256"] is not None
        root = accepted(runtime, "composition.create", {"name": "Optional request member"})["refs"]["composition"]
        codes = {name: publish_code(runtime, root, Path(module.__file__)) for name, module in (
            ("remove", update), ("library", library), ("text", importlib.import_module("plaina.text")))}
        definitions = {"remove": put(runtime, update.removal_definition(codes["remove"])),
                       "text": put(runtime, text_definition(codes["text"]))}
        for operation in ("decode_json", "select", "encode_json"):
            definitions[operation] = put(runtime, library.node_definition(codes["library"], operation))
        assert not execution_rows(runtime)
        nodes = edit(runtime, root, [
            add("document", definitions["text"], state={"text": ' {\r\n"request":{"optional":null,"keep":false},"tail":[1,2,3]}\r\n'}),
            add("decode", definitions["decode_json"]),
            add("remove", definitions["remove"], {"path": tagged(["request", "missing"])}),
            add("select", definitions["select"], {"path": tagged(selection)}),
            add("encode", definitions["encode_json"])])
        edit(runtime, root, [connect("document", "decode"), connect("decode", "remove"),
                             connect("remove", "select"), connect("remove", "encode")])
        assert not execution_rows(runtime)
        calls = observe_removals(runtime, monkeypatch)
        before = database_rows(runtime)
        assert preview(runtime, nodes["remove"])["error"]["code"] == "invalid_selection"
        assert database_rows(runtime) == before and not execution_rows(runtime)
        failed_command = request(runtime, nodes["remove"], "missing-path")
        failed_receipt = runtime.invoke(failed_command)
        assert failed_receipt["error"] is None and failed_receipt["disposition"] == "accepted"
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": "invalid_selection", "message": MESSAGES["invalid_selection"],
                                    "refs": [], "evidence": []}
        assert failed["inputs"]["input"]["value"] == tagged(original_document)
        assert failed["inputs"]["path"]["value"] == tagged(["request", "missing"])
        assert runtime.read(saved_request(failed_receipt))["error"]["code"] == "execution_unsuccessful"
        assert len(execution_rows(runtime)) == 1

        edit(runtime, root, [{"kind": "settings", "child": "remove", "settings": {"path": tagged(path)}}])
        before = database_rows(runtime)
        state_revision = runtime.inspect(nodes["document"])["body"]["state_revision"]
        receipts, commands, executions, closures, observations = [], [], [], [], []
        for index, (document, expected) in enumerate(((original_document, first), (revised_document, second))):
            if index:
                set_state(runtime, nodes["document"], {"text": json.dumps(revised_document)})
                assert len(execution_rows(runtime)) == 2
                assert runtime.inspect(nodes["document"])["body"]["state_revision"] != state_revision
                before = database_rows(runtime)
            assert preview(runtime, nodes["remove"])["value"] == tagged(expected)
            assert preview(runtime, nodes["select"])["value"] == tagged(
                expected["request"]["keep"] if selection[0] == "request" else expected["tail"][1])
            assert preview(runtime, nodes["encode"])["value"] == {
                "kind": "text", "value": json.dumps(expected, sort_keys=True, separators=(",", ":"))}
            assert database_rows(runtime) == before
            command = request(runtime, nodes["remove"], "first-removal" if not index else "edited-removal")
            receipt = runtime.invoke(command)
            assert receipt["error"] is None
            execution = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert execution["status"] == "succeeded" and execution["error"] is None
            sources = [
                {"kind": "state", "ref": nodes["document"],
                 "revision": runtime.inspect(nodes["document"])["body"]["state_revision"]},
                {"kind": "definition", **definitions["text"]},
                {"kind": "definition", **definitions["decode_json"]}]
            assert execution["inputs"] == {
                "input": {"value": tagged(document), "sources": sources},
                "path": {"value": tagged(path), "sources": []}}
            observation = {"value": tagged(expected), "sources": [
                *sources, {"kind": "definition", **definitions["remove"]}]}
            assert execution["outputs"] == {"value": observation}
            assert runtime.read(saved_request(receipt)) == observation
            closure = runtime.inspect(execution["closure"])["body"]
            for name, operation in (("document", "text"), ("decode", "decode_json"),
                                    ("remove", "remove"), ("select", "select"), ("encode", "encode_json")):
                captured = closure["nodes"][nodes[name]["object"]]
                assert captured["instance"]["definition"] == definitions[operation]
                assert captured["definition"] == runtime.inspect(definitions[operation]["ref"])["body"]
            # The captured parent owns the actual bindings executed by this graph.
            assert closure["nodes"][root["object"]]["definition"]["implementation"]["bindings"] == [
                connect("document", "decode")["binding"], connect("decode", "remove")["binding"],
                connect("remove", "select")["binding"], connect("remove", "encode")["binding"]]
            commands.append(command)
            receipts.append(receipt)
            executions.append(execution)
            closures.append(closure)
            observations.append(observation)
        count = len(calls)
        assert runtime.invoke(failed_command) == failed_receipt
        assert runtime.invoke(commands[0]) == receipts[0]
        assert len(calls) == count and len(execution_rows(runtime)) == 3
        for code in codes.values():
            capture = runtime.read({"kind": "capture", "capture": code["source"]})
            assert capture["sources"] == [{"kind": "capture", "ref": code["source"],
                "revision": code["sha256"], "sha256": code["sha256"], "encoding": "utf-8"}]
            assert runtime.inspect(code["source"])["revision"] == code["sha256"]
        before_close = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        calls = observe_removals(runtime, monkeypatch)
        assert database_rows(runtime) == before_close
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert runtime.invoke(failed_command) == failed_receipt
        assert runtime.read(saved_request(failed_receipt))["error"]["code"] == "execution_unsuccessful"
        for command, receipt, execution, closure, observation in zip(
                commands, receipts, executions, closures, observations):
            assert runtime.invoke(command) == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
            assert runtime.inspect(execution["closure"])["body"] == closure
            assert runtime.read(saved_request(receipt)) == observation
        assert calls == [] and database_rows(runtime) == before_close


@pytest.mark.parametrize("document,path,error", [
    ({"x": 0}, [1.0], "invalid_command"),
    ({"x": None}, [], "invalid_selection"),
    ({"x": [1]}, ["x", 2], "invalid_selection"),
    ({"x": None, "later": "v" * 65536}, ["x"], "size_limit"),
    ({"x": nested_array(15)}, ["x"], "size_limit"),
    ({"x": None}, [""] * 33, "size_limit"),
    ([], [1 << 256], "size_limit"),
])
def test_well_tagged_invalid_payload_retains_direct_failure_and_requires_fresh_command(
        tmp_path, monkeypatch, document, path, error):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Invalid removal"})["refs"]["composition"]
        code = publish_code(runtime, root, Path(update.__file__))
        definition = put(runtime, update.removal_definition(code))
        node = edit(runtime, root, [add("remove", definition,
                    {"input": tagged(document), "path": tagged(path)})])["remove"]
        calls = observe_removals(runtime, monkeypatch)
        failed_command = request(runtime, node, "invalid-removal")
        receipt = runtime.invoke(failed_command)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": error, "message": MESSAGES[error], "refs": [], "evidence": []}
        assert failed["inputs"]["input"]["value"] == tagged(document)
        assert failed["inputs"]["path"]["value"] == tagged(path)
        assert len(calls) == 1
        edit(runtime, root, [{"kind": "settings", "child": "remove", "settings": {
            "input": tagged({"x": None, "keep": False}), "path": tagged(["x"])}}])
        assert runtime.invoke(failed_command) == receipt and len(calls) == 1
        corrected_command = request(runtime, node, "corrected-removal")
        corrected = runtime.invoke(corrected_command)
        assert corrected["error"] is None and len(calls) == 2
        output = runtime.read(saved_request(corrected))
        assert output["value"] == tagged({"keep": False})
        assert len(execution_rows(runtime)) == 2
        before_close = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        calls = observe_removals(runtime, monkeypatch)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert runtime.read(saved_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert runtime.read(saved_request(corrected)) == output
        assert runtime.invoke(failed_command) == receipt
        assert runtime.invoke(corrected_command) == corrected
        assert calls == [] and database_rows(runtime) == before_close
