"""Exact sequence oracles and installed-source composition across persistence."""

from contextlib import closing
import hashlib
import importlib
from pathlib import Path
import sqlite3
import uuid

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.integer_sequence as sequence
import plaina.json_window as window
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


class IntSubclass(int):
    pass


class StringSubclass(str):
    pass


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


MAXIMUM = (1 << 256) - 1
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


@pytest.mark.parametrize("start,count,step,expected", [
    (5, 4, -2, [5, 3, 1, -1]), (7, 0, 1, []), (0, 1, -1, [0]),
    (-5, 4, 2, [-5, -3, -1, 1]), (0, 5, 3, [0, 3, 6, 9, 12]),
    (MAXIMUM, 1, MAXIMUM, [MAXIMUM]),
    (-MAXIMUM, 1, -MAXIMUM, [-MAXIMUM]),
    (0, 2, MAXIMUM, [0, MAXIMUM]), (0, 2, -MAXIMUM, [0, -MAXIMUM]),
    (MAXIMUM - 1, 2, 1, [MAXIMUM - 1, MAXIMUM]),
    (-MAXIMUM + 1, 2, -1, [-MAXIMUM + 1, -MAXIMUM]),
    (MAXIMUM, 0, -MAXIMUM, []),
    (9007199254740993, 3, 1, [9007199254740993, 9007199254740994, 9007199254740995]),
])
def test_literal_exact_sequences(start, count, step, expected):
    result = sequence.sequence_values(start, count, step)
    assert result == expected
    assert type(result) is list and all(type(item) is int for item in result)


@pytest.mark.parametrize("parameter", ["start", "count", "step"])
@pytest.mark.parametrize("bad", [True, False, 1.0, "private-payload", None,
                                 IntSubclass(1), [], {}, (1,), b"1"])
def test_only_exact_builtin_integers(parameter, bad):
    request = {"start": 5, "count": 0, "step": -2}
    request[parameter] = bad
    with pytest.raises(ApiError) as caught:
        sequence.sequence_values(**request)
    assert caught.value.error == {"code": "invalid_command",
        "message": "Integer sequence request rejected", "refs": [], "evidence": []}
    assert request[parameter] is bad


@pytest.mark.parametrize("start,count,step,code", [
    (0, -1, 1, "invalid_command"), (0, 0, 0, "invalid_command"),
    (0, 1025, 1, "size_limit"), (0, 10 ** 5000, 1, "size_limit"),
    (1 << 256, 0, 1, "size_limit"), (-(1 << 256), 0, 1, "size_limit"),
    (0, 0, 1 << 256, "size_limit"), (0, 0, -(1 << 256), "size_limit"),
    (MAXIMUM, 2, 1, "size_limit"), (-MAXIMUM, 2, -1, "size_limit"),
    (0, 3, MAXIMUM, "size_limit"), (0, 3, -MAXIMUM, "size_limit"),
], ids=["negative-count", "zero-step", "count-over", "huge-count", "start-over",
        "negative-start-over", "step-over", "negative-step-over", "endpoint-over",
        "negative-endpoint-over", "stride-endpoint-over", "negative-stride-endpoint-over"])
def test_bounds_refuse_before_sequence_allocation(monkeypatch, start, count, step, code):
    previous = sequence.sequence_values(5, 4, -2)

    def unexpected(*args):
        pytest.fail("Rejected count or endpoint reached sequence allocation")

    monkeypatch.setattr(sequence, "range", unexpected, raising=False)
    with pytest.raises(ApiError) as caught:
        sequence.sequence_values(start, count, step)
    assert caught.value.error["code"] == code
    assert previous == [5, 3, 1, -1]


def tagged(value):
    return {"kind": "json", "value": value}


def observations(start=5, count=4, step=-2):
    return {key: {"value": tagged(value), "sources": []}
            for key, value in (("start", start), ("count", count), ("step", step))}


def test_count_limit_detachment_and_complete_tagged_result_byte_limit():
    result = sequence.sequence_values(0, 1024, 1)
    assert result == list(range(1024))
    result.append("changed")
    assert sequence.sequence_values(0, 1024, 1) == list(range(1024))
    # 25 values have 62 digits, 999 have 63; include punctuation and JSON tag.
    start = 10 ** 62 - 25
    result = sequence.sequence_values(start, 1024, 1)
    assert len(result) == 1024 and result[0] == start and result[-1] == 10 ** 62 + 998
    assert len(encode_json(tagged(result), limits=LIMITS)) == 65536
    # Increasing start by one replaces a 62-digit member with a 63-digit member.
    # The bare list still fits, but its complete tagged result is one byte over.
    with pytest.raises(ApiError) as caught:
        sequence.sequence_values(start + 1, 1024, 1)
    assert caught.value.error["code"] == "size_limit"
    assert len(result) == 1024 and result[0] == start


@pytest.mark.parametrize("bad,code", [
    (object(), "invalid_command"), ((1,), "invalid_command"),
    ({1: "private-payload"}, "invalid_command"),
    (StringSubclass("private-payload"), "invalid_command"),
    (IntSubclass(1), "invalid_command"), (ListSubclass([]), "invalid_command"),
    (DictSubclass(a=1), "invalid_command"),
    (float("nan"), "invalid_command"), (float("inf"), "invalid_command"),
    (-float("inf"), "invalid_command"),
    ({"private-payload": "\ud800"}, "invalid_utf8"),
    ({"\udfff": "private-payload"}, "invalid_utf8"),
    ("x" * 65536, "size_limit"), (10 ** 5000, "size_limit"),
], ids=["object", "tuple", "key", "string-subclass", "int-subclass", "list-subclass",
        "dict-subclass", "nan", "infinity", "negative-infinity", "surrogate-value",
        "surrogate-key", "bytes", "number-conversion"])
@pytest.mark.parametrize("count", [0, 4])
def test_unused_later_observation_data_is_validated(bad, code, count):
    inputs = observations(count=count)
    inputs["step"]["unused"] = ["private-payload", bad]
    previous = sequence.execute_sequence(None, observations())
    with pytest.raises(ApiError) as caught:
        sequence.execute_sequence(None, inputs)
    assert caught.value.error["code"] == code
    assert "private-payload" not in str(caught.value.error)
    assert inputs["step"]["unused"][1] is bad
    assert previous == {"value": tagged([5, 3, 1, -1])}


def test_cycles_and_malformed_envelopes_are_refused():
    cycle = []
    cycle.append(cycle)
    inputs = observations(count=0)
    inputs["step"]["sources"] = cycle
    invalid = [inputs, {}, ListSubclass([]), DictSubclass(observations())]
    for observation in (None, [], {"value": {}}, {"value": {"kind": "text", "value": "1"}},
                        {"value": {"kind": "json", "value": 1, "extra": 1}}):
        malformed = observations()
        malformed["step"] = observation
        invalid.append(malformed)
    for request in invalid:
        with pytest.raises(ApiError) as caught:
            sequence.execute_sequence(None, request)
        assert caught.value.error["code"] == "invalid_command"
    assert cycle[0] is cycle


def test_complete_combined_observation_inclusive_budgets():
    inputs = observations(count=0)
    inputs["step"]["unused"] = ""
    overhead = len(encode_json(inputs, limits=LIMITS))
    inputs["step"]["unused"] = "x" * (65536 - overhead)
    assert sequence.execute_sequence(None, inputs) == {"value": tagged([])}
    inputs["step"]["unused"] += "x"
    with pytest.raises(ApiError) as caught:
        sequence.execute_sequence(None, inputs)
    assert caught.value.error["code"] == "size_limit"
    inputs = observations(count=0)
    nested = 0
    for _ in range(14):
        nested = [nested]
    inputs["step"]["unused"] = nested  # request + observation + 14 lists
    assert sequence.execute_sequence(None, inputs) == {"value": tagged([])}
    inputs["step"]["unused"] = [nested]
    with pytest.raises(ApiError) as caught:
        sequence.execute_sequence(None, inputs)
    assert caught.value.error["code"] == "size_limit"
    inputs = observations(count=0)
    inputs["step"]["unused"] = []
    overhead = 1 + 3 * 10 + 2  # root, three keyed observations, extra key/list
    inputs["step"]["unused"] = [0] * (16384 - overhead)
    assert sequence.execute_sequence(None, inputs) == {"value": tagged([])}
    inputs["step"]["unused"].append(0)
    with pytest.raises(ApiError) as caught:
        sequence.execute_sequence(None, inputs)
    assert caught.value.error["code"] == "size_limit"


def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def code(runtime, module):
    data = Path(module.__file__).read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run against an isolated installed candidate wheel"
    assert isinstance(runtime.sources, FileStore)
    return {"source": runtime.sources.retain(data), "sha256": hashlib.sha256(data).hexdigest(),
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


def connect(source, target, port="input"):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def submission(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": inputs or {}, "parent": None}


def output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def snapshot(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return tuple(database.iterdump())


def execution_ids(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        rows = database.execute("SELECT id FROM objects WHERE kind='execution'").fetchall()
        assert set(rows) == set(database.execute("SELECT id FROM executions").fetchall())
        assert database.execute("SELECT * FROM slots").fetchall() == []
        assert database.execute("SELECT * FROM pending_executions").fetchall() == []
        return {row[0] for row in rows}


@pytest.fixture
def graph(tmp_path):
    candidate = Path(__file__).resolve().parents[1] / "src/plaina/integer_sequence.py"
    assert Path(sequence.__file__).read_bytes() == candidate.read_bytes()
    assert Path(sequence.__file__).resolve() != candidate.resolve()
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Batch indices"})["refs"]["composition"]
        yield runtime, root, code(runtime, sequence)


def test_detached_definition_and_inert_construction(graph, monkeypatch):
    runtime, _, captured = graph
    before = snapshot(runtime)
    original = {**captured, "source": dict(captured["source"])}

    def unexpected(*args, **kwargs):
        pytest.fail("Construction touched storage or execution")

    with monkeypatch.context() as guard:
        for name in ("read", "evaluate", "invoke"):
            guard.setattr(runtime, name, unexpected)
        for name in ("read", "retain", "inspect"):
            guard.setattr(runtime.sources, name, unexpected)
        body = sequence.sequence_definition(captured)
    generic = library.node_definition(captured, "encode_json")["ports"][0]["type"]
    assert body == {
        "ports": [{"id": key, "direction": direction, "type": schema,
                   "cardinality": "one", "mode": mode}
                  for key, direction, schema, mode in (
                      ("start", "in", generic, "value"), ("count", "in", generic, "value"),
                      ("step", "in", generic, "value"),
                      ("run", "in", {"type": "null"}, "action"),
                      ("value", "out", generic, "value"))],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False},
                                    "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**captured, "entrypoint": "execute_sequence"}}}
    body["ports"][0]["type"]["properties"]["value"]["type"] = "string"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert captured == original and snapshot(runtime) == before
    assert sequence.sequence_definition(captured)["ports"][0]["type"] == generic


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"),
                                          ("artifact_sha256", "invalid_version")])
def test_publication_checks_actual_source_identity(graph, field, error):
    runtime, _, captured = graph
    body = sequence.sequence_definition(captured)
    body["implementation"]["code"][field] = "b" * 64
    result = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {"body": body}})
    assert result["error"]["code"] == error and result["refs"] == {}
    assert execution_ids(runtime) == set()


@pytest.mark.parametrize("inputs,error", [({}, "missing_port"),
    ({"start": tagged(1), "count": tagged(1)}, "missing_port"),
    ({"start": tagged(1), "count": tagged(1), "step": {"kind": "text", "value": "1"}},
     "invalid_command")])
def test_required_inputs_reject_before_occurrence(graph, inputs, error):
    runtime, root, captured = graph
    node = edit(runtime, root, [add("sequence", put(runtime, sequence.sequence_definition(captured)))])["sequence"]
    result = runtime.invoke({"id": "missing-input", "op": "execution.submit",
                             "args": submission(runtime, node, inputs)})
    assert result["error"]["code"] == error and result["refs"] == {}
    assert execution_ids(runtime) == set()


def test_editable_pipeline_retains_exact_inputs_code_and_saved_results(graph, monkeypatch):
    runtime, root, captured = graph
    definitions = {op: put(runtime, library.node_definition(code(runtime, library), op))
                   for op in ("decode_json", "encode_json")}
    definitions["text"] = put(runtime, text_definition(code(runtime, importlib.import_module("plaina.text"))))
    definitions["sequence"] = put(runtime, sequence.sequence_definition(captured))
    definitions["window"] = put(runtime, window.window_definition(code(runtime, window)))
    refs = edit(runtime, root, [add("text", definitions["text"], state={"text": "5"}),
        add("decode", definitions["decode_json"]),
        add("sequence", definitions["sequence"], {"count": tagged(4), "step": tagged(-2)}),
        add("window", definitions["window"], {"start": tagged(1), "count": tagged(2)}),
        add("encode", definitions["encode_json"])])
    assert execution_ids(runtime) == set()
    edit(runtime, root, [connect("text", "decode"), connect("decode", "sequence", "start"),
                         connect("sequence", "window"), connect("window", "encode")])
    edit(runtime, root, [{"kind": "settings", "child": "sequence",
                          "settings": {"count": tagged(4), "step": tagged(-2)}}])
    before = snapshot(runtime)
    state = runtime.inspect(refs["text"])["body"]["state_revision"]
    provenance = [{"kind": "state", "ref": refs["text"], "revision": state},
                  {"kind": "definition", **definitions["text"]},
                  {"kind": "definition", **definitions["decode_json"]}]
    for _ in range(2):
        assert preview(runtime, refs["decode"]) == {"value": tagged(5), "sources": provenance}
        assert preview(runtime, refs["sequence"]) == {"value": tagged([5, 3, 1, -1]),
            "sources": provenance + [{"kind": "definition", **definitions["sequence"]}]}
        assert preview(runtime, refs["window"])["value"] == tagged([3, 1])
        assert preview(runtime, refs["encode"])["value"] == {"kind": "text", "value": "[3,1]"}
    assert snapshot(runtime) == before and execution_ids(runtime) == set()
    args = submission(runtime, refs["sequence"])
    receipt = command(runtime, "execution.submit", args, "original-sequence")
    saved = runtime.read(output(receipt))
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded" and execution["error"] is None
    assert execution["definition"] == definitions["sequence"]
    assert execution["inputs"] == {
        "start": {"value": tagged(5), "sources": provenance},
        "count": {"value": tagged(4), "sources": []},
        "step": {"value": tagged(-2), "sources": []}}
    assert execution["outputs"] == {"value": saved}
    assert saved == {"value": tagged([5, 3, 1, -1]),
                     "sources": provenance + [{"kind": "definition", **definitions["sequence"]}]}
    assert execution_ids(runtime) == {receipt["refs"]["execution"]["object"]}
    captures = []
    for definition in definitions.values():
        declared = runtime.inspect(definition["ref"])["body"]["implementation"]["code"]
        observation = runtime.read({"kind": "capture", "capture": declared["source"]})
        raw = observation["value"]["value"].encode()
        assert hashlib.sha256(raw).hexdigest() == declared["sha256"]
        if definition == definitions["sequence"]:
            assert raw == Path(sequence.__file__).read_bytes()
        captures.append((declared, observation))
    command(runtime, "state.compare_set", {"instance": refs["text"], "expected_revision": state,
                                          "value": {"text": "7"}})
    edit(runtime, root, [{"kind": "settings", "child": "sequence",
                          "settings": {"count": tagged(3), "step": tagged(2)}}])
    assert execution_ids(runtime) == {receipt["refs"]["execution"]["object"]}
    fresh = command(runtime, "execution.submit", args, "fresh-sequence")
    assert runtime.read(output(fresh))["value"] == tagged([7, 9, 11])
    assert runtime.read(output(receipt)) == saved
    # Returned containers cannot mutate retained evidence.
    runtime.read(output(receipt))["value"]["value"].append("changed")
    assert runtime.read(output(receipt)) == saved
    before = snapshot(runtime)
    path = runtime.workspace.path
    runtime.close()
    with open_workspace(path) as reopened:
        assert snapshot(reopened) == before

        def unexpected(*args, **kwargs):
            pytest.fail("Saved read or replay reevaluated code or accessed source")

        with monkeypatch.context() as guard:
            for name in ("evaluate", "_leaf"):
                guard.setattr(reopened, name, unexpected)
            for name in ("read", "retain"):
                guard.setattr(reopened.sources, name, unexpected)
            assert reopened.read(output(receipt)) == saved
            assert command(reopened, "execution.submit", args, "original-sequence") == receipt
            assert command(reopened, "execution.submit", args, "fresh-sequence") == fresh
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        for declared, observation in captures:
            assert reopened.read({"kind": "capture", "capture": declared["source"]}) == observation
        assert snapshot(reopened) == before
        assert execution_ids(reopened) == {receipt["refs"]["execution"]["object"],
                                           fresh["refs"]["execution"]["object"]}


@pytest.mark.parametrize("start,count,step,error", [
    (5, 4, 0, "invalid_command"), (5, 1025, 1, "size_limit"),
    (MAXIMUM, 2, 1, "size_limit"), (False, 0, 1, "invalid_command"),
    (1.0, 0, 1, "invalid_command"), (7, 1024, 10 ** 62, "size_limit"),
])
def test_failure_correction_keeps_original_failure_across_reopen(graph, start, count, step, error):
    runtime, root, captured = graph
    definition = put(runtime, sequence.sequence_definition(captured))
    refs = edit(runtime, root, [add("sequence", definition,
        {"start": tagged(start), "count": tagged(count), "step": tagged(step)})])
    before = snapshot(runtime)
    assert preview(runtime, refs["sequence"])["error"]["code"] == error
    assert snapshot(runtime) == before
    args = submission(runtime, refs["sequence"])
    failed = command(runtime, "execution.submit", args, "failed-sequence")
    failure = runtime.inspect(failed["refs"]["execution"])["body"]
    assert failure["status"] == "failed" and failure["outputs"] is None
    assert failure["error"]["code"] == error
    assert failure["inputs"] == observations(start, count, step)
    assert runtime.read(output(failed))["error"]["code"] == "execution_unsuccessful"
    edit(runtime, root, [{"kind": "settings", "child": "sequence",
        "settings": {"start": tagged(5), "count": tagged(4), "step": tagged(-2)}}])
    assert command(runtime, "execution.submit", args, "failed-sequence") == failed
    fresh = command(runtime, "execution.submit", args, "corrected-sequence")
    assert runtime.read(output(fresh))["value"] == tagged([5, 3, 1, -1])
    path = runtime.workspace.path
    runtime.close()
    with open_workspace(path) as reopened:
        assert reopened.inspect(failed["refs"]["execution"])["body"] == failure
        assert reopened.read(output(failed))["error"]["code"] == "execution_unsuccessful"
        assert reopened.read(output(fresh))["value"] == tagged([5, 3, 1, -1])
        assert command(reopened, "execution.submit", args, "failed-sequence") == failed
        assert execution_ids(reopened) == {failed["refs"]["execution"]["object"],
                                           fresh["refs"]["execution"]["object"]}
