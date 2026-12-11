"""Structural set semantics and retained workflows against the installed wheel."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
from urllib.parse import unquote, urlparse
import uuid
import zipfile

import pytest

from plaina import json_sets as sets, node_library
from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore

ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MESSAGE = "Structural JSON set operation rejected the request"
OPERATIONS = [("intersection", sets.intersect_values), ("difference", sets.difference_values)]


@pytest.fixture(scope="module", autouse=True)
def installed_candidate():
    """Require actual wheel bytes, matching installed modules and artifact hash."""
    receipt = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    parsed = urlparse(receipt["url"])
    wheel_path = unquote(parsed.path)
    if len(wheel_path) > 2 and wheel_path[0] == "/" and wheel_path[2] == ":":
        wheel_path = wheel_path[1:]
    wheel = Path(wheel_path)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == digest
    installed = Path(sets.__file__).resolve().parent
    assert not installed.is_relative_to(ROOT / "src")
    with zipfile.ZipFile(wheel) as archive:
        for source in (ROOT / "src/plaina").rglob("*.py"):
            relative = source.relative_to(ROOT / "src/plaina")
            assert (installed / relative).read_bytes() == source.read_bytes()
            assert archive.read("plaina/" + relative.as_posix()) == source.read_bytes()
    return digest


def tag(value):
    return {"kind": "json", "value": value}


def assert_error(error, code):
    assert error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def refuse(function, left, right, code):
    with pytest.raises(ApiError) as failure:
        function(left, right)
    assert_error(failure.value.error, code)


def test_strict_scalars_and_acceptance_example():
    left = [1, True, 1, 1.0, None, {"x": 1}]
    right = [True, None, {"x": 1}]
    assert encode_json(sets.intersect_values(left, right)) == b'[true,null,{"x":1}]'
    assert encode_json(sets.difference_values(left, right)) == b'[1,1.0]'
    zeros = [False, 0, 0.0, -0.0, False, 0, 0.0, -0.0]
    assert encode_json(sets.intersect_values(zeros, [-0.0, False, -0.0])) == b'[false,-0.0]'
    assert encode_json(sets.difference_values(zeros, [-0.0, False])) == b'[0,0.0]'


def test_nested_records_key_order_duplicates_array_order_and_detachment():
    record = {"id": 1, "meta": {"__proto__": [None, False], "a/b.": 0.0}}
    reordered = {"meta": {"a/b.": 0.0, "__proto__": [None, False]}, "id": 1}
    other = {"id": 1, "meta": {"__proto__": [False, None], "a/b.": 0.0}}
    left = [record, [1, 2], reordered, [2, 1], other, [2, 1]]
    right = [reordered, reordered, [1, 2], [1, 2]]
    before = encode_json([left, right])
    common = sets.intersect_values(left, right)
    remaining = sets.difference_values(left, right)
    assert encode_json(common) == b'[{"id":1,"meta":{"__proto__":[null,false],"a/b.":0.0}},[1,2]]'
    assert remaining == [[2, 1], other]
    common[0]["meta"]["__proto__"].append("changed")
    remaining[1]["meta"]["__proto__"].clear()
    assert encode_json([left, right]) == before
    reference = {"workspace": "literal", "object": "not-dereferenced"}
    assert sets.intersect_values([reference], [dict(reversed(list(reference.items())))]) == [reference]


@pytest.mark.parametrize("operation,function", OPERATIONS)
def test_empty_sides_and_maximum_operand_length(operation, function):
    assert function([], []) == []
    assert function([], [1, 1]) == []
    assert function([1, 1], []) == ([] if operation == "intersection" else [1])
    assert function([0] * 1024, [0] * 1024) == ([0] if operation == "intersection" else [])
    refuse(function, [], [0] * 1025, "size_limit")
    refuse(function, [0] * 1025, [], "size_limit")


@pytest.mark.parametrize("operation,function", OPERATIONS)
def test_invalid_unselected_and_later_data_is_always_rejected(operation, function):
    class List(list):
        pass

    class Number(int):
        pass

    class Text(str):
        pass

    cycle = []
    cycle.append(cycle)
    invalid = [object(), float("nan"), float("inf"), float("-inf"),
               {1: "payload"}, (1,), b"payload", Number(1), Text("payload"),
               {Text("key"): 1}, List([1]), cycle]
    for value in invalid:
        refuse(function, [], ["duplicate", "duplicate", value], "invalid_command")
        refuse(function, ["duplicate", "duplicate", value], [], "invalid_command")
    for value in (None, {}, (), List([])):
        refuse(function, [], value, "invalid_command")
        refuse(function, value, [], "invalid_command")
    for value in ("private\ud800", {"private\udfff": 1}):
        refuse(function, [], [0, value], "invalid_utf8")
        refuse(function, [0, value], [], "invalid_utf8")
    assert cycle[0] is cycle


def test_combined_bytes_and_complete_tagged_result_budgets():
    # Two individually legal operands must still fit a single request budget.
    left, right = ["a" * 32760], ["b" * 32760]
    assert len(encode_json(left)) < 65536 and len(encode_json(right)) < 65536
    for _, function in OPERATIONS:
        refuse(function, left, right, "size_limit")
    overhead = len(encode_json(tag([""])))
    exact = ["x" * (65536 - overhead)]
    assert len(encode_json(tag(exact), limits=LIMITS)) == 65536
    assert sets.difference_values(exact, []) == exact
    # The request fits; the complete output tag no longer fits.
    too_large = [exact[0] + "x"]
    assert len(encode_json({"left": too_large, "right": []}, limits=LIMITS)) <= 65536
    refuse(sets.difference_values, too_large, [], "size_limit")
    # An empty intersection still validates the complete oversized request.
    refuse(sets.intersect_values, [], ["x" * 65536], "size_limit")


def test_inclusive_combined_depth_and_value_count_budgets():
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert sets.difference_values([nested], []) == [nested]
    refuse(sets.difference_values, [[nested]], [], "size_limit")
    refuse(sets.intersect_values, [], [[nested]], "size_limit")
    # Envelope: object + two keys + two arrays = five occurrences.
    exact = [[0] * 15 for _ in range(1023)] + [[0] * 10]
    assert sets.difference_values(exact, []) == [[0] * 15, [0] * 10]
    refuse(sets.difference_values, exact, [0], "size_limit")
    refuse(sets.intersect_values, [], exact[:-1] + [[0] * 11], "size_limit")


@pytest.mark.parametrize("operation,function", OPERATIONS)
def test_declarations_are_detached_generic_pure_leaves(operation, function):
    code = {"source": {"workspace": "w", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = sets.set_definition(code, operation)
    validate_record("Definition", body)
    assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
        ("left", "in", "value", "one"), ("right", "in", "value", "one"),
        ("run", "in", "action", "one"), ("value", "out", "value", "one")]
    generic = node_library.node_definition(code, "decode_json")["ports"][-1]["type"]
    assert all(body["ports"][i]["type"] == generic for i in (0, 1, 3))
    assert body["ports"][2]["type"] == {"type": "null"}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["implementation"]["code"] == {**original, "entrypoint": "execute_" + operation}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["value"]["type"] = "null"
    assert code == original
    assert body["ports"][1]["type"] == generic
    assert sets.set_definition(code, operation)["ports"][0]["type"] == generic


def test_only_exact_operation_names_are_accepted():
    for operation in ("union", "Intersection", "intersect", "", None, [], True):
        with pytest.raises(ApiError) as failure:
            sets.set_definition({}, operation)
        assert_error(failure.value.error, "invalid_selection")


def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None, receipt
    return receipt


def publish(runtime, root, module, artifact):
    assert isinstance(runtime.sources, FileStore)
    assert runtime.describe()["artifact_sha256"] == artifact
    data = Path(module.__file__).read_bytes()
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def add(key, definition, state=None):
    child = {"key": key, "definition": definition, "settings": {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def connect(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as connection:
        return connection.execute("SELECT count(*) FROM executions").fetchone()[0]


def submit(node, definition, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "expected_definition": definition["revision"],
        "inputs": inputs or {}, "parent": None}}


def output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def change_text(runtime, node, document):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": document}})


@pytest.mark.parametrize("operation,function", OPERATIONS)
def test_decoded_reconciliation_retains_original_observations_and_replays(
        tmp_path, monkeypatch, installed_candidate, operation, function):
    workspace = tmp_path / "workspace"
    left = [1, True, 1, 1.0, None, {"x": 1}]
    right = [True, None, {"x": 1}]
    expected = [True, None, {"x": 1}] if operation == "intersection" else [1, 1.0]
    literal = '[true,null,{"x":1}]' if operation == "intersection" else '[1,1.0]'
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Reconcile collections"})["refs"]["composition"]
        set_code = publish(runtime, root, sets, installed_candidate)
        library_code = publish(runtime, root, node_library, installed_candidate)
        text_code = publish(runtime, root, importlib.import_module("plaina.text"), installed_candidate)
        definitions = {"text": put(runtime, text_definition(text_code)),
            "decode": put(runtime, node_library.node_definition(library_code, "decode_json")),
            "set": put(runtime, sets.set_definition(set_code, operation)),
            "encode": put(runtime, node_library.node_definition(library_code, "encode_json"))}
        refs = edit(runtime, root, [add("left_text", definitions["text"], {"text": encode_json(left).decode()}),
            add("right_text", definitions["text"], {"text": encode_json(right).decode()}),
            add("left_decode", definitions["decode"]), add("right_decode", definitions["decode"]),
            add("set", definitions["set"]), add("encode", definitions["encode"])])
        assert count(runtime) == 0
        edit(runtime, root, [connect("left_text", "left_decode"), connect("right_text", "right_decode"),
            connect("left_decode", "set", "left"), connect("right_decode", "set", "right"),
            connect("set", "encode")])
        # Edit the authored state before any deliberate execution.
        change_text(runtime, refs["right_text"], '[true,null,{"x":1},true]')
        right.append(True)

        def sources(side):
            return [{"kind": "state", "ref": refs[side + "_text"],
                "revision": runtime.inspect(refs[side + "_text"])["body"]["state_revision"]},
                {"kind": "definition", **definitions["text"]},
                {"kind": "definition", **definitions["decode"]}]

        original_inputs = {"left": {"value": tag(left), "sources": sources("left")},
                           "right": {"value": tag(right), "sources": sources("right")}}
        merged_sources = [*sources("left"), sources("right")[0],
                          {"kind": "definition", **definitions["set"]}]
        assert runtime.evaluate({"node": refs["encode"], "port": "value"}) == {
            "value": {"kind": "text", "value": literal},
            "sources": merged_sources + [{"kind": "definition", **definitions["encode"]}]}
        assert count(runtime) == 0
        accepted = submit(refs["set"], definitions["set"], "original")
        receipt = runtime.invoke(accepted)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        saved = runtime.read(output(receipt))
        assert encode_json(saved["value"]) == encode_json(tag(expected))
        assert saved["sources"] == merged_sources
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["inputs"] == original_inputs
        for side in ("left", "right"):
            # Runtime normalizes record key order; scalar types and array order
            # must still match the original decoded values exactly.
            assert encode_json(execution["inputs"][side]["value"]) == encode_json(original_inputs[side]["value"])
        assert execution["definition"] == definitions["set"]
        assert execution["outputs"] == {"value": saved}
        pinned = runtime.inspect(definitions["set"]["ref"])["body"]["implementation"]["code"]
        assert pinned == {**set_code, "entrypoint": "execute_" + operation}
        change_text(runtime, refs["left_text"], '["fresh","fresh",true]')
        assert count(runtime) == 1
        fresh = [True] if operation == "intersection" else ["fresh"]
        later = runtime.invoke(submit(refs["set"], definitions["set"], "fresh"))
        assert later["error"] is None
        later_saved = runtime.read(output(later))
        assert later_saved["value"] == tag(fresh)
        later_body = runtime.inspect(later["refs"]["execution"])["body"]
        assert later_body["inputs"]["left"] == {
            "value": tag(["fresh", "fresh", True]), "sources": sources("left")}
        assert later_body["inputs"]["right"] == original_inputs["right"]
        assert later_body["inputs"]["left"]["sources"][0] != original_inputs["left"]["sources"][0]
        assert runtime.read(output(receipt)) == saved
        assert count(runtime) == 2
    with open_workspace(workspace) as runtime:
        def forbidden(*args, **kwargs):
            pytest.fail("Receipt replay must not evaluate code or read source captures")

        with monkeypatch.context() as replay:
            replay.setattr(runtime, "_leaf", forbidden)
            replay.setattr(runtime.sources, "read", forbidden)
            assert runtime.invoke(accepted) == receipt
            assert runtime.read(output(receipt)) == saved
            assert runtime.read(output(later)) == later_saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.inspect(later["refs"]["execution"])["body"] == later_body
        assert count(runtime) == 2


@pytest.mark.parametrize("operation,function", OPERATIONS)
def test_refusals_admitted_failure_fresh_correction_and_durable_evidence(
        tmp_path, installed_candidate, operation, function):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Recover comparison"})["refs"]["composition"]
        definition = put(runtime, sets.set_definition(publish(runtime, root, sets, installed_candidate), operation))
        node = edit(runtime, root, [add("set", definition)])["set"]
        for identity, inputs, code in [
            ("missing", {"left": tag([])}, "missing_port"),
            ("wrong-tag", {"left": tag([]), "right": {"kind": "text", "value": "[]"}}, "invalid_command"),
        ]:
            rejected = runtime.invoke(submit(node, definition, identity, inputs))
            assert rejected["disposition"] == "rejected"
            assert rejected["error"]["code"] == code
            assert rejected["refs"] == {}
            assert count(runtime) == 0
        bad = submit(node, definition, "semantic-failure", {"left": tag([]), "right": tag({"private": "not-array"})})
        receipt = runtime.invoke(bad)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["dispatch"] == "not_dispatched"
        assert_error(failed["error"], "invalid_command")
        assert failed["inputs"] == {name: {"value": value, "sources": []}
                                    for name, value in bad["args"]["inputs"].items()}
        assert runtime.read(output(receipt))["error"]["code"] == "execution_unsuccessful"
        corrected = submit(node, definition, "corrected", {"left": tag([1, True, 1]), "right": tag([True])})
        recovered = runtime.invoke(corrected)
        assert recovered["error"] is None
        expected = [True] if operation == "intersection" else [1]
        assert encode_json(runtime.read(output(recovered))["value"]) == encode_json(tag(expected))
        assert count(runtime) == 2
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert runtime.read(output(receipt))["error"]["code"] == "execution_unsuccessful"
        assert runtime.invoke(bad) == receipt
        assert runtime.invoke(corrected) == recovered
        assert runtime.read(output(recovered))["value"] == tag(expected)
        assert count(runtime) == 2
