"""Behavioral and retained-runtime checks for positional JSON array zip."""

from contextlib import closing
from copy import deepcopy
import hashlib
import math
from pathlib import Path
import sqlite3

import pytest

from plaina import json_zip, node_library, text
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore


MESSAGE = "Positional JSON zip rejected the request"


def command(runtime, op, args, identity):
    receipt = runtime.invoke({"id": identity, "op": op, "args": args})
    assert receipt["error"] is None, receipt
    assert receipt["disposition"] == "accepted", receipt
    return receipt


def publish_code(runtime, root, module, name, *, data=None):
    if data is None:
        data = Path(module.__file__).read_bytes()
    file = command(runtime, "file.create", {
        "owner": root, "relative_path": name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True,
    }, "file-" + name)["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file},
                      "capture-" + name)["refs"]["capture"]
    return {
        "source": capture,
        "sha256": hashlib.sha256(data).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"],
        "entrypoint": "unused",
    }


def put(runtime, body, identity):
    receipt = command(runtime, "definition.put", {"body": body}, identity)
    ref = receipt["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def add(key, definition, *, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port},
        "order": 0, "read": "current",
    }}


def edit(runtime, root, edits, identity="graph-edit"):
    return command(runtime, "graph.edit", {
        "composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": edits,
    }, identity)["refs"]


def tagged(value):
    return {"kind": "json", "value": value}


def submit(runtime, node, identity, inputs=None):
    return runtime.invoke({"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": inputs or {}, "parent": None,
    }})


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as connection:
        return connection.execute("SELECT count(*) FROM executions").fetchone()[0]


def output(runtime, receipt):
    return runtime.read({"kind": "execution_output",
                         "execution": receipt["refs"]["execution"], "port": "value"})


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


@pytest.mark.parametrize(("left", "right", "expected"), [
    ([], [], []),
    ([None, False, 0, -0.0, 1.25], ["n", True, 0.0, 4, {"x": [1]}],
     [[None, "n"], [False, True], [0, 0.0], [-0.0, 4], [1.25, {"x": [1]}]]),
    ([{"id": "a"}, {"id": "a"}], [{"kind": "ref", "value": {"object": "missing"}}] * 2,
     [[{"id": "a"}, {"kind": "ref", "value": {"object": "missing"}}]] * 2),
])
def test_zip_values_pairs_in_order_and_preserves_json_values(left, right, expected):
    original = encode_json({"left": left, "right": right})
    result = json_zip.zip_values(left, right)
    assert encode_json(result) == encode_json(expected)
    assert encode_json({"left": left, "right": right}) == original
    if result:
        result[0][0] = {"detached": True}
        assert encode_json({"left": left, "right": right}) == original
    if (len(left) >= 4 and type(left[3]) is float and left[3] == 0):
        assert math.copysign(1.0, result[3][0]) == -1.0


@pytest.mark.parametrize("left,right", [
    ([1], []), ([], [1]), ([1, 2], [3]),
])
def test_length_mismatch_is_invalid_selection(left, right):
    with pytest.raises(ApiError) as failure:
        json_zip.zip_values(left, right)
    assert failure.value.error == {
        "code": "invalid_selection", "message": MESSAGE, "refs": [], "evidence": []
    }


@pytest.mark.parametrize(("left", "right", "code"), [
    (None, [], "invalid_command"), (ListSubclass([1]), [2], "invalid_command"),
    ([1], DictSubclass({"0": 2}), "invalid_command"),
    ([float("nan")], [1], "invalid_command"),
    ([{"bad": {1: "key"}}], [{"ok": True}], "invalid_command"),
    ([1], [2, float("inf")], "invalid_command"),
    ([[ListSubclass([1])]], [[1]], "invalid_command"),
    (["\ud800"], ["ok"], "invalid_utf8"),
])
def test_complete_operands_are_validated_before_pairing(left, right, code):
    with pytest.raises(ApiError) as failure:
        json_zip.zip_values(left, right)
    assert failure.value.error["code"] == code
    assert failure.value.error["message"] == MESSAGE


def test_cycles_and_output_budget_are_visible_errors():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ApiError) as failure:
        json_zip.zip_values(cycle, cycle)
    assert failure.value.error["code"] == "invalid_command"

    # The two input arrays fit under the 65536-byte combined budget. Pair
    # framing for 1024 records pushes the complete detached result over it.
    left = ["a" * 28] * 1024
    right = ["b" * 28] * 1024
    assert len(encode_json({"left": left, "right": right})) < 65536
    with pytest.raises(ApiError) as failure:
        json_zip.zip_values(left, right)
    assert failure.value.error["code"] == "size_limit"

    # Input arrays pass the occurrence budget, but the required pair arrays
    # make the complete output exceed it.
    with pytest.raises(ApiError) as failure:
        json_zip.zip_values([None] * 6000, [None] * 6000)
    assert failure.value.error["code"] == "size_limit"

    nested = 0
    for _ in range(15):
        nested = [nested]
    with pytest.raises(ApiError) as failure:
        json_zip.zip_values([nested], [nested])
    assert failure.value.error["code"] == "size_limit"


def test_definition_is_detached_generic_and_pure(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "zip"}, "composition")["refs"]["composition"]
        code = publish_code(runtime, root, json_zip, "json_zip.py")
        original = deepcopy(code)
        body = json_zip.zip_definition(code)
        schema = {"type": "object", "required": ["kind", "value"],
                  "additionalProperties": False,
                  "properties": {"kind": {"const": "json"}, "value": {}}}
        assert body["ports"] == [
            *[{"id": name, "direction": "in", "type": schema,
               "cardinality": "one", "mode": "value"} for name in ("left", "right")],
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema,
             "cardinality": "one", "mode": "value"},
        ]
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"]["code"] == {**original, "entrypoint": "execute_zip"}
        body["implementation"]["code"]["source"]["object"] = "mutated"
        assert code == original
        assert execution_count(runtime) == 0


@pytest.fixture
def workflow(tmp_path):
    path = tmp_path / "workspace"
    runtime = open_workspace(path)
    root = command(runtime, "composition.create", {"name": "zip workflow"}, "composition")["refs"]["composition"]
    records = {
        "zip": publish_code(runtime, root, json_zip, "json_zip.py"),
        "library": publish_code(runtime, root, node_library, "node_library.py"),
        "text": publish_code(runtime, root, text, "text.py"),
    }
    definitions = {
        "text": put(runtime, text_definition(records["text"]), "definition-text"),
        "decode": put(runtime, node_library.node_definition(records["library"], "decode_json"), "definition-decode"),
        "zip": put(runtime, json_zip.zip_definition(records["zip"]), "definition-zip"),
        "encode": put(runtime, node_library.node_definition(records["library"], "encode_json"), "definition-encode"),
    }
    refs = edit(runtime, root, [
        add("left_text", definitions["text"], state={"text": '["a","b"]'}),
        add("right_text", definitions["text"], state={"text": "[1,2]"}),
        add("left_decode", definitions["decode"]),
        add("right_decode", definitions["decode"]),
        add("zip", definitions["zip"]),
        add("encode", definitions["encode"]),
        wire("left_text", "left_decode"),
        wire("right_text", "right_decode"),
        wire("left_decode", "zip", "left"),
        wire("right_decode", "zip", "right"),
        wire("zip", "encode"),
    ])
    try:
        yield runtime, path, root, refs, records, definitions
    finally:
        runtime.close()


def test_editable_text_decode_zip_encode_retains_inputs_and_keeps_value_consumers_inactive(workflow):
    runtime, _, _, refs, records, definitions = workflow
    assert isinstance(runtime.sources, FileStore)
    before = execution_count(runtime)

    # Previewing through the value-only Encode consumer does not activate a
    # leaf or create an execution occurrence.
    preview = runtime.evaluate({"node": refs["encode"], "port": "value"})
    assert preview["value"] == {"kind": "text", "value": '[["a",1],["b",2]]'}
    assert execution_count(runtime) == before

    first = submit(runtime, refs["zip"], "zip-first")
    assert first["disposition"] == "accepted"
    execution = runtime.inspect(first["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded"
    assert list(execution["inputs"]) == ["left", "right"]
    assert execution["inputs"]["left"]["value"] == tagged(["a", "b"])
    assert execution["inputs"]["right"]["value"] == tagged([1, 2])
    left_state = runtime.inspect(refs["left_text"])["body"]["state_revision"]
    right_state = runtime.inspect(refs["right_text"])["body"]["state_revision"]
    assert {"kind": "state", "ref": refs["left_text"], "revision": left_state} in execution["inputs"]["left"]["sources"]
    assert {"kind": "state", "ref": refs["right_text"], "revision": right_state} in execution["inputs"]["right"]["sources"]
    assert {"kind": "definition", **definitions["decode"]} in execution["inputs"]["left"]["sources"]
    assert {"kind": "definition", **definitions["decode"]} in execution["inputs"]["right"]["sources"]
    assert output(runtime, first)["value"] == tagged([["a", 1], ["b", 2]])
    assert execution["definition"] == definitions["zip"]
    assert runtime.inspect(refs["zip"])["body"]["definition"] == definitions["zip"]
    retained = runtime.inspect(execution["closure"])["body"]["nodes"][refs["zip"]["object"]]
    assert retained["definition"]["implementation"]["code"] == {
        **records["zip"], "entrypoint": "execute_zip"
    }
    source = runtime.read({"kind": "capture", "capture": records["zip"]["source"]})
    assert source["value"]["value"].encode("utf-8") == Path(json_zip.__file__).read_bytes()
    assert hashlib.sha256(source["value"]["value"].encode("utf-8")).hexdigest() == records["zip"]["sha256"]
    assert execution_count(runtime) == before + 1


def test_crlf_source_bytes_and_code_identity_survive_execution_and_reopen(tmp_path):
    data = Path(json_zip.__file__).read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    path = tmp_path / "workspace"
    with open_workspace(path) as runtime:
        root = command(runtime, "composition.create", {"name": "CRLF zip"}, "composition")["refs"]["composition"]
        record = publish_code(runtime, root, json_zip, "json_zip.py", data=data)
        definition = put(runtime, json_zip.zip_definition(record), "definition-zip")
        refs = edit(runtime, root, [add("zip", definition)])
        receipt = submit(runtime, refs["zip"], "zip-crlf", {
            "left": tagged(["a", "b"]), "right": tagged([1, 2]),
        })
        assert receipt["disposition"] == "accepted"
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["definition"] == definition
        assert output(runtime, receipt)["value"] == tagged([["a", 1], ["b", 2]])
        source = runtime.read({"kind": "capture", "capture": record["source"]})
        assert source["value"]["value"].encode("utf-8") == data
        assert hashlib.sha256(data).hexdigest() == record["sha256"]

    with open_workspace(path) as reopened:
        assert reopened.read({"kind": "capture", "capture": record["source"]}) == source
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        assert output(reopened, receipt)["value"] == tagged([["a", 1], ["b", 2]])


def test_revision_new_occurrence_close_reopen_and_replay_without_reexecution(workflow):
    runtime, path, _, refs, _, _ = workflow
    first = submit(runtime, refs["zip"], "zip-first")
    assert first["disposition"] == "accepted"
    left = runtime.inspect(refs["left_text"])["body"]
    revised = command(runtime, "state.compare_set", {
        "instance": refs["left_text"],
        "expected_revision": left["state_revision"],
        "value": {"text": '["changed","b"]'},
    }, "revise-left")
    assert revised["refs"]["instance"] == refs["left_text"]
    second = submit(runtime, refs["zip"], "zip-second")
    assert second["disposition"] == "accepted"
    assert output(runtime, first)["value"] == tagged([["a", 1], ["b", 2]])
    assert output(runtime, second)["value"] == tagged([["changed", 1], ["b", 2]])
    count = execution_count(runtime)
    runtime.close()

    reopened = open_workspace(path)
    try:
        replay = submit(reopened, refs["zip"], "zip-first")
        assert replay == first
        assert execution_count(reopened) == count
        assert output(reopened, first)["value"] == tagged([["a", 1], ["b", 2]])
    finally:
        reopened.close()


def test_pre_admission_type_refusal_length_failure_overflow_and_fresh_corrections(workflow):
    runtime, _, _, refs, _, _ = workflow
    malformed = submit(runtime, refs["zip"], "zip-malformed", {
        "left": {"kind": "text", "value": "[1]"},
        "right": tagged([2]),
    })
    assert malformed["disposition"] == "rejected"
    assert malformed["error"]["code"] == "invalid_command"
    assert execution_count(runtime) == 0

    mismatch = submit(runtime, refs["zip"], "zip-mismatch", {
        "left": tagged([1, 2]), "right": tagged([3]),
    })
    assert mismatch["disposition"] == "accepted"
    mismatch_body = runtime.inspect(mismatch["refs"]["execution"])["body"]
    assert mismatch_body["status"] == "failed"
    assert mismatch_body["error"]["code"] == "invalid_selection"

    corrected = submit(runtime, refs["zip"], "zip-mismatch-corrected", {
        "left": tagged([1, 2]), "right": tagged([3, 4]),
    })
    assert corrected["disposition"] == "accepted"
    assert output(runtime, corrected)["value"] == tagged([[1, 3], [2, 4]])

    left = ["a" * 28] * 1024
    right = ["b" * 28] * 1024
    overflow = submit(runtime, refs["zip"], "zip-overflow", {
        "left": tagged(left), "right": tagged(right),
    })
    assert overflow["disposition"] == "accepted"
    overflow_body = runtime.inspect(overflow["refs"]["execution"])["body"]
    assert overflow_body["status"] == "failed"
    assert overflow_body["error"]["code"] == "size_limit"

    recovered = submit(runtime, refs["zip"], "zip-overflow-corrected", {
        "left": tagged(["a"]), "right": tagged(["b"]),
    })
    assert recovered["disposition"] == "accepted"
    assert output(runtime, recovered)["value"] == tagged([["a", "b"]])
