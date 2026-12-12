"""Literal byte oracles and installed-source execution/recovery boundaries."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import math
from pathlib import Path
import sqlite3
import uuid

import pytest

from plaina import json_byte_batches as batches, node_library as library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore

LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MESSAGE = "JSON byte batches request rejected"


def tagged(value):
    return {"kind": "json", "value": value}


def rejected(values, max_bytes, code):
    with pytest.raises(ApiError) as caught:
        batches.batch_by_bytes(values, max_bytes)
    assert caught.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


@pytest.mark.parametrize("values,limit,expected", [
    ([], 2, []), ([], 65536, []),
    ([1, 22, 333], 6, [[1, 22], [333]]),
    ([1, 22, 333], 5, [[1], [22], [333]]),
    (["\u00e9", "a"], 6, [["\u00e9"], ["a"]]),
    ([1, 22], 6, [[1, 22]]), ([1, 22], 5, [[1], [22]]),
    ([None, False, [], {}], 12, [[None, False], [[], {}]]),
    ([{"x": [1]}, {"x": [1]}, []], 13, [[{"x": [1]}], [{"x": [1]}], [[]]]),
    (["\n", '"', "\\", "\x00"], 11, [["\n", '"'], ["\\"], ["\x00"]]),
    (["\x00"], 10, [["\x00"]]),
])
def test_literal_complete_maximal_batches(values, limit, expected):
    result = batches.batch_by_bytes(values, limit)
    assert result == expected
    assert [cell for batch in result for cell in batch] == values
    for index, batch in enumerate(result):
        assert batch and len(encode_json(batch, limits=LIMITS)) <= limit
        if index + 1 < len(result):
            assert len(encode_json(batch + result[index + 1][:1], limits=LIMITS)) > limit


@pytest.mark.parametrize("values,limit", [
    (["\u00e9"], 5), ([0, "\u00e9"], 5), (["\x00"], 9),
    ([1, 22, 333], 4), ([None], 5), ([False], 6), ([0], 2),
])
def test_oversized_singleton_rejects_everything_even_after_fitting_members(values, limit):
    rejected(values, limit, "size_limit")


def test_detachment_numeric_types_signed_zero_and_opaque_references():
    cell = {"kind": "ref", "value": {"object": "never-read"},
            "numbers": [None, False, 0, 0.0, -0.0, 1, 1.0]}
    result = batches.batch_by_bytes([cell, cell], 128)
    assert result == [[cell], [cell]]
    numbers = result[0][0]["numbers"]
    assert numbers[0] is None and numbers[1] is False
    assert [type(value) for value in numbers[2:]] == [int, float, float, int, float]
    assert math.copysign(1, numbers[3]) == 1 and math.copysign(1, numbers[4]) == -1
    result[0][0]["numbers"].append("changed output")
    assert result[1][0] == cell
    cell["value"]["object"] = "changed input"
    assert result[1][0]["value"]["object"] == "never-read"
    assert batches.batch_by_bytes([0, 0.0, -0.0], 7) == [[0, 0.0], [-0.0]]


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


def test_builtin_types_and_inclusive_argument_bounds():
    for values in (None, {}, (), "private-payload", ListSubclass([1])):
        rejected(values, 6, "invalid_command")
    for limit in (1, 0, -1, 65537, True, False, 6.0, "6", None, IntSubclass(6)):
        rejected([], limit, "invalid_command")
    assert batches.batch_by_bytes([0] * 1024, 3) == [[0]] * 1024
    rejected([0] * 1025, 65536, "size_limit")
    assert batches.batch_by_bytes([1, 22, 333], 65536) == [[1, 22, 333]]


@pytest.mark.parametrize("later,code", [
    (object(), "invalid_command"), ((1,), "invalid_command"),
    ({1: "private-payload"}, "invalid_command"),
    (ListSubclass([1]), "invalid_command"), (IntSubclass(1), "invalid_command"),
    (float("nan"), "invalid_command"), (float("inf"), "invalid_command"),
    ({"private-payload": "\ud800"}, "invalid_utf8"), ({"\udfff": 0}, "invalid_utf8"),
    (10 ** 5000, "size_limit"),
], ids=["object", "tuple", "key", "list-subclass", "int-subclass", "nan", "inf",
        "surrogate-value", "surrogate-key", "integer-conversion"])
def test_complete_request_validates_invalid_later_members(later, code):
    values = [0, later]
    rejected(values, 3, code)
    assert values[0] == 0 and values[1] is later


def test_cycles_are_refused_without_mutation():
    cycle = []
    cycle.append(cycle)
    rejected([0, cycle], 65536, "invalid_command")
    assert cycle[0] is cycle and len(cycle) == 1


def test_combined_request_and_complete_tagged_result_byte_budgets():
    # Request overhead is 33 bytes, while one tagged batch needs 30.
    payload = "x" * 65503
    assert len(encode_json({"values": [payload], "max_bytes": 65536}, limits=LIMITS)) == 65536
    assert batches.batch_by_bytes([payload], 65536) == [[payload]]
    with pytest.raises(SerializationError, match="byte_limit"):
        encode_json({"values": [payload + "x"], "max_bytes": 65536}, limits=LIMITS)
    rejected([payload + "x"], 65536, "size_limit")
    # All 1024 singleton arrays fit 64 bytes; their complete tagged collection
    # fits exactly 65536 bytes. One more byte still fits the individual batch.
    cells = ["x" * 59] * 1023 + ["x" * 34]
    assert len(encode_json(tagged([[cell] for cell in cells]), limits=LIMITS)) == 65536
    assert batches.batch_by_bytes(cells, 64) == [[cell] for cell in cells]
    cells[-1] += "x"
    encode_json({"values": cells, "max_bytes": 64}, limits=LIMITS)
    rejected(cells, 64, "size_limit")


def test_request_and_added_result_depth_and_value_budgets():
    nested = 0
    for _ in range(13):
        nested = [nested]
    assert batches.batch_by_bytes([nested], 65536) == [[nested]]
    encode_json({"values": [[nested]], "max_bytes": 65536}, limits=LIMITS)
    rejected([[nested]], 65536, "size_limit")
    with pytest.raises(SerializationError, match="depth_limit"):
        encode_json({"values": [[[nested]]], "max_bytes": 65536}, limits=LIMITS)
    rejected([[[nested]]], 65536, "size_limit")
    rows = [[0] * 14 for _ in range(1024)]
    rows[0].extend([0] * 1018)  # 16378 cell occurrences + six tagged result occurrences.
    assert batches.batch_by_bytes(rows, 65536) == [rows]
    rows[0].append(0)
    encode_json({"values": rows, "max_bytes": 65536}, limits=LIMITS)
    rejected(rows, 65536, "size_limit")
    rows[0].append(0)
    with pytest.raises(SerializationError, match="value_limit"):
        encode_json({"values": rows, "max_bytes": 65536}, limits=LIMITS)
    rejected(rows, 65536, "size_limit")


def test_leaf_abi_validates_tags_and_returns_generic_json():
    inputs = {"input": {"value": tagged([1, 22, 333]), "sources": []},
              "max_bytes": {"value": tagged(6), "sources": []}}
    assert batches.execute_batch(None, inputs) == {"value": tagged([[1, 22], [333]])}
    for malformed in ({}, {"input": inputs["input"]}, {**inputs, "extra": {}},
                      {**inputs, "max_bytes": None},
                      {**inputs, "input": {"value": {"kind": "text", "value": "private-payload"}}},
                      {**inputs, "input": {"value": {**tagged([]), "extra": 1}}}):
        with pytest.raises(ApiError) as caught:
            batches.execute_batch(None, malformed)
        assert caught.value.error["code"] == "invalid_command"
        assert "private-payload" not in str(caught.value.error)


def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def code(runtime, root, module=None, data=None):
    data = Path(module.__file__).read_bytes() if module else data
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run against an isolated installed candidate wheel"
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": Path(module.__file__).name if module else "sink.py",
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"]["value"].encode() == data
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def submission(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": inputs or {}, "parent": None}


def output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def snapshot(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return tuple(database.iterdump())


def execution_ids(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        records = database.execute("SELECT id FROM objects WHERE kind='execution' ORDER BY id").fetchall()
        assert records == database.execute("SELECT id FROM executions ORDER BY id").fetchall()
        assert database.execute("SELECT * FROM slots").fetchall() == []
        return {row[0] for row in records}


@pytest.fixture
def graph(tmp_path):
    candidate = Path(__file__).resolve().parents[1] / "src/plaina/json_byte_batches.py"
    assert Path(batches.__file__).resolve() != candidate.resolve()
    assert Path(batches.__file__).read_bytes() == candidate.read_bytes()
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Byte batches"})["refs"]["composition"]
        yield runtime, root, code(runtime, root, batches)


def test_detached_declaration_is_inert_and_has_no_defaults(graph, monkeypatch):
    runtime, _, captured = graph
    before, original = snapshot(runtime), deepcopy(captured)

    def unexpected(*args, **kwargs):
        pytest.fail("Declaration construction performed runtime or source I/O")

    with monkeypatch.context() as guard:
        for name in ("read", "evaluate", "invoke"):
            guard.setattr(runtime, name, unexpected)
        for name in ("read", "retain", "inspect"):
            guard.setattr(runtime.sources, name, unexpected)
        body = batches.byte_batches_definition(captured)
    generic = library.node_definition(captured, "select")["ports"][0]["type"]
    assert body == {
        "ports": [{"id": key, "direction": direction, "type": schema,
                   "cardinality": "one", "mode": mode}
                  for key, direction, schema, mode in (
                      ("input", "in", generic, "value"), ("max_bytes", "in", generic, "value"),
                      ("run", "in", {"type": "null"}, "action"), ("value", "out", generic, "value"))],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**original, "entrypoint": "execute_batch"}}}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert captured == original
    assert batches.byte_batches_definition(captured)["ports"][1]["type"] == generic
    assert snapshot(runtime) == before and execution_ids(runtime) == set()


@pytest.mark.parametrize("inputs,error", [
    ({}, "missing_port"), ({"input": tagged([])}, "missing_port"),
    ({"max_bytes": tagged(6)}, "missing_port"),
    ({"input": {"kind": "text", "value": "private-payload"}, "max_bytes": tagged(6)}, "invalid_command"),
    ({"input": tagged([]), "max_bytes": {"kind": "text", "value": "6"}}, "invalid_command"),
])
def test_missing_or_wrong_tagged_inputs_refuse_before_admission(graph, inputs, error):
    runtime, root, captured = graph
    node = edit(runtime, root, [add("batch", put(runtime, batches.byte_batches_definition(captured)))])["batch"]
    receipt = runtime.invoke({"id": "refused", "op": "execution.submit",
                              "args": submission(runtime, node, inputs)})
    assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
    assert receipt["error"]["code"] == error and "private-payload" not in str(receipt)
    assert execution_ids(runtime) == set()


def test_editable_installed_pipeline_retains_success_failure_correction_and_replay(graph, tmp_path, monkeypatch):
    runtime, root, captured = graph
    library_code = code(runtime, root, library)
    definitions = {op: put(runtime, library.node_definition(library_code, op))
                   for op in ("decode_json", "encode_json")}
    definitions["text"] = put(runtime, text_definition(code(runtime, root, importlib.import_module("plaina.text"))))
    definitions["batch"] = put(runtime, batches.byte_batches_definition(captured))
    marker = tmp_path / "consumer-effects"
    marker.write_bytes(b"preimage")
    sink_source = ("from pathlib import Path\n"
        f"with Path({str(marker)!r}).open('ab') as stream: stream.write(b'loaded')\n"
        "def execute(context, inputs):\n"
        f"    with Path({str(marker)!r}).open('ab') as stream: stream.write(b'called')\n"
        "    return {'value': inputs['input']}\n").encode()
    sink = library.node_definition(code(runtime, root, data=sink_source), "encode_json")
    sink["implementation"]["code"]["entrypoint"] = "execute"
    sink["ports"][0]["type"] = deepcopy(sink["ports"][-1]["type"])
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    definitions["sink"] = put(runtime, sink)
    refs = edit(runtime, root, [
        add("text", definitions["text"], state={"text": '[1,22,333]'}),
        add("limit_text", definitions["text"], state={"text": '6'}),
        add("decode", definitions["decode_json"]), add("limit_decode", definitions["decode_json"]),
        add("batch", definitions["batch"]), add("encode", definitions["encode_json"]),
        add("sink", definitions["sink"])])
    bindings = [wire("text", "decode"), wire("limit_text", "limit_decode"),
        wire("decode", "batch"), wire("limit_decode", "batch", "max_bytes"),
        wire("batch", "encode"), wire("encode", "sink")]
    edit(runtime, root, bindings)
    topology = runtime.inspect(root)["body"]
    assert topology["graph"]["bindings"] == [binding["binding"] for binding in bindings]
    assert execution_ids(runtime) == set() and marker.read_bytes() == b"preimage"

    retained_code = []
    for definition in definitions.values():
        declared = runtime.inspect(definition["ref"])["body"]["implementation"]["code"]
        observation = runtime.read({"kind": "capture", "capture": declared["source"]})
        assert hashlib.sha256(observation["value"]["value"].encode()).hexdigest() == declared["sha256"]
        assert observation["sources"][0]["revision"] == declared["sha256"]
        assert declared["artifact_sha256"] == runtime.describe()["artifact_sha256"]
        retained_code.append((declared, observation))
    assert runtime.inspect(definitions["batch"]["ref"])["body"]["implementation"]["code"] == {
        **captured, "entrypoint": "execute_batch"}

    args = submission(runtime, refs["batch"])
    limit_sources = [
        {"kind": "state", "ref": refs["limit_text"], "revision": "s0"},
        {"kind": "definition", **definitions["text"]},
        {"kind": "definition", **definitions["decode_json"]}]
    retained = []
    for identity, document, cells, expected, encoded in (
        ("original-batches", '[1,22,333]', [1, 22, 333], [[1, 22], [333]], '[[1,22],[333]]'),
        ("failed-batches", '[1,22,"abc"]', [1, 22, "abc"], None, None),
        ("corrected-batches", '[1,22,444]', [1, 22, 444], [[1, 22], [444]], '[[1,22],[444]]'),
    ):
        if retained:
            state = runtime.inspect(refs["text"])["body"]["state_revision"]
            command(runtime, "state.compare_set", {"instance": refs["text"],
                "expected_revision": state, "value": {"text": document}})
        state = runtime.inspect(refs["text"])["body"]["state_revision"]
        sources = [
            {"kind": "state", "ref": refs["text"], "revision": state},
            {"kind": "definition", **definitions["text"]},
            {"kind": "definition", **definitions["decode_json"]}]
        before = snapshot(runtime)
        preview = runtime.evaluate({"node": refs["batch"], "port": "value"})
        encoded_preview = runtime.evaluate({"node": refs["encode"], "port": "value"})
        if expected is None:
            assert preview["error"]["code"] == encoded_preview["error"]["code"] == "size_limit"
        else:
            assert preview["value"] == tagged(expected)
            assert encoded_preview["value"] == {"kind": "text", "value": encoded}
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert snapshot(runtime) == before
        assert execution_ids(runtime) == {item[1]["refs"]["execution"]["object"] for item in retained}
        receipt = command(runtime, "execution.submit", args, identity)
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["definition"] == definitions["batch"]
        assert evidence["inputs"] == {
            "input": {"value": tagged(cells), "sources": sources},
            "max_bytes": {"value": tagged(6), "sources": limit_sources}}
        assert evidence["dispatch"] == "not_dispatched"
        saved = runtime.read(output(receipt))
        if expected is None:
            assert evidence["status"] == "failed" and evidence["outputs"] is None
            assert evidence["error"] == {"code": "size_limit", "message": MESSAGE, "refs": [], "evidence": []}
            assert saved["error"]["code"] == "execution_unsuccessful"
        else:
            assert evidence["status"] == "succeeded" and evidence["error"] is None
            assert saved == {"value": tagged(expected), "sources": sources + [
                limit_sources[0], {"kind": "definition", **definitions["batch"]}]}
            assert evidence["outputs"] == {"value": saved}
        closure = runtime.inspect(evidence["closure"])["body"]
        root_node = closure["nodes"][root["object"]]
        assert root_node["instance"]["definition"] == topology["definition"]
        assert root_node["definition"]["implementation"] == topology["graph"]
        for name in ("decode", "batch", "encode", "text"):
            node = closure["nodes"][refs[name]["object"]]
            definition = definitions["decode_json" if name == "decode" else "encode_json" if name == "encode" else name]
            assert node["instance"]["definition"] == definition
            assert node["definition"] == runtime.inspect(definition["ref"])["body"]
        retained.append((identity, receipt, evidence, saved, closure))
        assert marker.read_bytes() == b"preimage"
        for _, earlier, body, observation, _ in retained:
            assert runtime.inspect(earlier["refs"]["execution"])["body"] == body
            assert runtime.read(output(earlier)) == observation
    assert len({body["inputs"]["input"]["sources"][0]["revision"] for _, _, body, _, _ in retained}) == 3
    assert runtime.inspect(root)["body"]["graph_revision"] == topology["graph_revision"]
    path, before = runtime.workspace.path, snapshot(runtime)
    runtime.close()
    with open_workspace(path) as reopened:
        assert snapshot(reopened) == before

        def unexpected(*args, **kwargs):
            pytest.fail("Historical read or replay evaluated code or accessed sources")

        with monkeypatch.context() as guard:
            guard.setattr(reopened, "evaluate", unexpected)
            guard.setattr(reopened, "_leaf", unexpected)
            guard.setattr(reopened.sources, "read", unexpected)
            guard.setattr(reopened.sources, "retain", unexpected)
            for identity, receipt, evidence, saved, closure in retained:
                assert command(reopened, "execution.submit", args, identity) == receipt
                assert reopened.inspect(receipt["refs"]["execution"])["body"] == evidence
                assert reopened.read(output(receipt)) == saved
                assert reopened.inspect(evidence["closure"])["body"] == closure
        for declared, observation in retained_code:
            assert reopened.read({"kind": "capture", "capture": declared["source"]}) == observation
        assert snapshot(reopened) == before
        assert execution_ids(reopened) == {item[1]["refs"]["execution"]["object"] for item in retained}
        assert marker.read_bytes() == b"preimage"
        # Positive control after batching/replay: the connected consumer really
        # does load and perform an effect when deliberately activated itself.
        receipt = command(reopened, "execution.submit", submission(reopened, refs["sink"]), "consumer-control")
        assert reopened.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert marker.read_bytes() == b"preimageloadedcalled"
