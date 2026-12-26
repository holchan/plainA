"""Independent numerical oracles and retained paired measurements in Runtime."""

from contextlib import closing, contextmanager
from copy import deepcopy
from decimal import Decimal, localcontext
from fractions import Fraction
import hashlib
import importlib
import inspect
import json
import math
from pathlib import Path
import sqlite3
import sys
from textwrap import dedent
from uuid import uuid4

import pytest

from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
from plaina import math_nodes, node_library, numeric_covariance as covariance
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MAX_FLOAT_INTEGER = int(sys.float_info.max)


def tagged(value):
    return {"kind": "json", "value": value}


def observations(left, right):
    return {name: {"value": tagged(value), "sources": []}
            for name, value in (("left", left), ("right", right))}


def refuses(function, args, code):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code, "message": "Numeric covariance rejected: " + code,
                                 "refs": [], "evidence": []}


@pytest.mark.parametrize("left,right,expected", [
    ([1, 2, 3], [2, 4, 6], 1.3333333333333333),
    ([1, 2, 3], [6, 4, 2], -1.3333333333333333),
    ([1, 2], [3, 5], 0.5), ([1, 2], [5, 3], -0.5),
    ([42], [-7.0], 0), ([1e308, 1e308], [1, 2], 0),
    ([10**400, 10**400 + 2], [10**400, 10**400 + 4], 2),
    ([1.0, 3.0], [2.0, 6.0], 2), ([-0.0, 0], [5, -5], 0),
])
def test_literal_covariance_preserves_types_and_inputs(left, right, expected):
    original = deepcopy((left, right))
    result = covariance.population_covariance(left, right)
    assert result == expected and type(result) is type(expected)
    assert covariance.execute_covariance(None, observations(left, right)) == {"value": tagged(expected)}
    assert (left, right) == original


@pytest.mark.parametrize("sign", [1, -1])
def test_nonintegral_range_is_checked_before_rounding(sign):
    left = [0, sign * (4 * MAX_FLOAT_INTEGER + 1)]
    right = [0, 1]
    refuses(covariance.population_covariance, (left, right), "invalid_result")
    refuses(covariance.execute_covariance, (None, observations(left, right)), "invalid_result")


def test_independent_pairwise_rational_and_decimal_oracles():
    fixtures = [
        ([0.1, 0.2, 0.7], [0.3, -0.2, 0.9]),
        ([10**400, 10**400 + 2, 10**400 + 4], [4, 0, 3]),
        ([10**400, -10**400, 3], [1, 1, 2]),
        ([10**308, 1e308, 10**308 + 1], [1, -1, 0]),
        ([1, math.nextafter(1.0, math.inf), 1.0], [3, 1, 2]),
        ([0, 5e-324], [0, 1]), ([0, 5e-324], [1, 0]),
        ([0, 10**400], [0, 1e308]),
        ([0, 4 * MAX_FLOAT_INTEGER - 1], [0, 1]),
        ([0, 4 * (MAX_FLOAT_INTEGER + 1)], [0, 1]),
    ]
    for left, right in fixtures:
        # Independent pairwise identity avoids the leaf's mean-centered algorithm.
        x, y = list(map(Fraction, left)), list(map(Fraction, right))
        oracle = sum((x[i] - x[j]) * (y[i] - y[j])
                     for i in range(len(x)) for j in range(i + 1, len(x))) / len(x)**2
        if oracle.denominator == 1:
            expected = oracle.numerator
        else:
            try:
                expected = float(oracle)
            except OverflowError:
                refuses(covariance.population_covariance, (left, right), "invalid_result")
                continue
        with localcontext() as context:
            context.prec = 2500
            dx = [Decimal(v) if type(v) is int else Decimal.from_float(v) for v in left]
            dy = [Decimal(v) if type(v) is int else Decimal.from_float(v) for v in right]
            decimal_oracle = sum(a * b for a, b in zip(dx, dy)) / len(dx) - sum(dx) * sum(dy) / len(dx)**2
            assert (int(decimal_oracle) if oracle.denominator == 1 else float(decimal_oracle)) == expected
        result = covariance.population_covariance(left, right)
        assert result == expected and type(result) is type(expected)
        if type(result) is float and result == 0:
            assert math.copysign(1, result) == math.copysign(1, expected)
    refuses(covariance.population_covariance, ([0, 1e308, 1], [0, 1e308, 1]), "invalid_result")
    # Inputs serialize, but the exact integral output exceeds Python's guard.
    refuses(covariance.population_covariance, ([0, 10**3000], [0, 10**3000]), "size_limit")
    shared = [1, 2]
    assert covariance.population_covariance(shared, shared) == 0.25 and shared == [1, 2]


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


def test_complete_arrays_validate_before_selection_without_truncation():
    for left, right in (([], []), ([1], []), ([1, 2], [3]), ([1], [3, 4])):
        refuses(covariance.population_covariance, (left, right), "invalid_selection")
    for invalid in (True, False, None, "private-payload", [1], {"$ref": {"object": "absent"}}):
        refuses(covariance.population_covariance, ([1, invalid], [3, 4]), "invalid_selection")
        refuses(covariance.population_covariance, ([1, 2], [3, invalid]), "invalid_selection")
    for invalid in (None, (1,), "private-payload", ListSubclass([1])):
        refuses(covariance.population_covariance, (invalid, [1]), "invalid_command")
        refuses(covariance.population_covariance, ([1], invalid), "invalid_command")
    cycle = [1]
    cycle.append(cycle)
    for invalid in (IntSubclass(1), FloatSubclass(1), StringSubclass("1"), DictSubclass(a=1),
            Decimal("1"), Fraction(1, 2), object(), cycle, float("nan"), float("inf"),
            float("-inf"), {"later": float("inf")}):
        refuses(covariance.population_covariance, ([1, invalid], [3, 4]), "invalid_command")
        refuses(covariance.population_covariance, ([], [1, invalid]), "invalid_command")
        refuses(covariance.population_covariance, ([1, invalid], []), "invalid_command")
    refuses(covariance.population_covariance, ([], [0, {"later": "\ud800"}]), "invalid_utf8")


def test_combined_tagged_request_count_byte_depth_and_value_bounds():
    assert covariance.population_covariance(list(range(1024)), list(range(1024))) == 87381.25
    for args in (([0] * 1025, [1] * 1025), ([0], [1] * 1025), ([0] * 1025, [1])):
        refuses(covariance.population_covariance, args, "size_limit")
    left, right = [10**29, -(10**29)] * 512, [10**29] * 1024
    request = {"left": tagged(left), "right": tagged(right)}
    padding = 65536 - len(encode_json(request, limits=LIMITS))
    right[-1] *= 10**padding
    assert len(encode_json(request, limits=LIMITS)) == 65536
    # Zero left mean makes this independent literal reduction exact.
    assert covariance.population_covariance(left, right) == -(10**29) * (right[-1] - 10**29) // 1024
    right[-1] *= 10
    refuses(covariance.population_covariance, (left, right), "size_limit")
    # Escapes and both tagged arrays count toward one inclusive byte budget.
    payload = '"\\\n' * 9000
    envelope = {"left": tagged([1, payload]), "right": tagged([3, 4])}
    payload += "x" * (65536 - len(encode_json(envelope, limits=LIMITS)))
    envelope["left"]["value"][1] = payload
    assert len(encode_json(envelope, limits=LIMITS)) == 65536
    refuses(covariance.population_covariance, ([1, payload], [3, 4]), "invalid_selection")
    refuses(covariance.population_covariance, ([1, payload + "x"], [3, 4]), "size_limit")
    # Root, keys, tags, arrays and three numbers account for 17 occurrences.
    left, right = [1, [0] * 16367], [3, 4]
    encode_json({"left": tagged(left), "right": tagged(right)}, limits=LIMITS)
    refuses(covariance.population_covariance, (left, right), "invalid_selection")
    left[1].append(0)
    refuses(covariance.population_covariance, (left, right), "size_limit")
    deep = 1
    for _ in range(13):
        deep = [deep]
    refuses(covariance.population_covariance, ([deep], [1]), "invalid_selection")
    refuses(covariance.population_covariance, ([[deep]], [1]), "size_limit")
    refuses(covariance.population_covariance, ([10**5000], [1]), "size_limit")


def test_complete_observations_provenance_and_detached_results():
    source = {"kind": "state", "ref": {"workspace": "absent", "object": "absent"}, "revision": "r"}
    inputs = observations([1, 2], [3, 5])
    inputs["right"]["sources"] = [source]
    source["revision"] += "x" * (65536 - len(encode_json(inputs, limits=LIMITS)))
    assert len(encode_json(inputs, limits=LIMITS)) == 65536
    original = deepcopy(inputs)
    first = covariance.execute_covariance(None, inputs)
    second = covariance.execute_covariance(None, inputs)
    first["value"]["value"] = 99
    assert second == {"value": tagged(0.5)} and inputs == original
    source["revision"] += "x"
    refuses(covariance.execute_covariance, (None, inputs), "size_limit")
    for later, code in (("\ud800", "invalid_utf8"), (float("nan"), "invalid_command"),
            ([0] * 16384, "size_limit")):
        inputs = observations([], [0])
        inputs["right"]["sources"] = [later]
        refuses(covariance.execute_covariance, (None, inputs), code)
    valid = observations([1], [1])
    for inputs in ({}, {**valid, "later": object()}, {"left": valid["left"]},
            {**valid, "right": {"value": tagged([1])}},
            {**valid, "right": {"value": tagged([1]), "sources": [{}]}},
            {**valid, "right": {"value": {"kind": "text", "value": "private-payload"}, "sources": []}},
            {**valid, "right": {"value": {**tagged([1]), "extra": None}, "sources": []}}):
        refuses(covariance.execute_covariance, (None, inputs), "invalid_command")


def test_definition_matches_existing_schemas_and_detaches_containers():
    code = {"source": {"workspace": "absent", "object": "absent"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = covariance.covariance_definition(code)
    validate_record("Definition", body)
    ports = {port["id"]: port for port in body["ports"]}
    generic = node_library.node_definition(code, "length")["ports"][0]
    assert set(ports) == {"left", "right", "run", "value"}
    for name in ("left", "right"):
        assert ports[name] == {**generic, "id": name}
    assert ports["value"] == math_nodes.math_definition(code, "add")["ports"][-1]
    assert ports["run"] == {"id": "run", "direction": "in", "mode": "action",
                            "cardinality": "one", "type": {"type": "null"}}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_covariance"}
    untouched = deepcopy(body)
    ports["left"]["type"]["properties"]["kind"]["const"] = "changed"
    assert ports["right"]["type"]["properties"]["kind"]["const"] == "json"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert covariance.covariance_definition(code) == untouched and code == original
    refuses(covariance.covariance_definition, (None,), "invalid_command")


def command(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["definition"]
    assert runtime.inspect(ref)["body"] == body
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def publish(runtime, root, module, factory):
    assert isinstance(runtime.sources, FileStore)
    path = Path(module.__file__).resolve()
    assert not path.is_relative_to(ROOT / "src"), "Use an isolated installed candidate wheel"
    data = path.read_bytes()
    assert data == (ROOT / "src/plaina" / path.name).read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["file"]
    capture = command(runtime, "source.capture", {"file": file})["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}
    assert code["artifact_sha256"]
    return put(runtime, factory(code))


def add(key, definition, settings=None, literal=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if literal is not None:
        child["initial_state"] = {"text": literal}
    return {"kind": "add", "child": child}


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})


def graph(runtime, sink_path):
    root = command(runtime, "composition.create", {"name": "Paired measurements"})["composition"]
    definitions = {
        "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
        "decode": publish(runtime, root, node_library, lambda code: node_library.node_definition(code, "decode_json")),
        "covariance": publish(runtime, root, covariance, covariance.covariance_definition),
        "compare": publish(runtime, root, math_nodes, lambda code: math_nodes.math_definition(code, "greater_than")),
    }
    # A real append independently counts connected consumer effects.
    source = '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("a", encoding="utf-8") as stream:
        stream.write(str(inputs["left"]["value"]["value"]) + "\\n")
    return {"value": inputs["left"]["value"]}
'''
    sink_body = covariance.covariance_definition({"source": runtime.sources.retain(source.encode()),
        "sha256": hashlib.sha256(source.encode()).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"})
    sink_body["implementation"]["code"]["entrypoint"] = "execute"
    sink_body["ports"] = [port for port in sink_body["ports"] if port["id"] != "right"]
    sink_body["ports"][0]["type"] = sink_body["ports"][-1]["type"]
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    definitions["sink"] = put(runtime, sink_body)
    nodes = edit(runtime, root, [
        add("left_text", definitions["text"], literal="[1,2]"),
        add("right_text", definitions["text"], literal="[3,5]"),
        add("decode_left", definitions["decode"]), add("decode_right", definitions["decode"]),
        add("covariance", definitions["covariance"]),
        add("compare", definitions["compare"], {"right": tagged(0)}),
        add("sink", definitions["sink"], {"sink": str(sink_path)}),
        wire("left_text", "decode_left"), wire("right_text", "decode_right"),
        wire("decode_left", "covariance", "left"), wire("decode_right", "covariance", "right"),
        wire("covariance", "compare", "left"), wire("covariance", "sink", "left")])
    assert nodes.pop("composition") == root
    return root, nodes, definitions


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "parent": None, "inputs": inputs or {},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def saved(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})


def evidence(runtime, receipt):
    return runtime.inspect(receipt["refs"]["execution"])["body"]


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT body FROM objects WHERE kind='execution' ORDER BY id").fetchall()


def change_text(runtime, node, literal):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": literal}})


@contextmanager
def leaf_calls():
    calls = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and (frame.f_code.co_name in (
                "text", "execute_decode_json", "execute_covariance", "execute_greater_than")
                or (frame.f_code.co_name == "execute" and frame.f_code.co_filename.startswith("capture:"))):
            calls.append((frame.f_code.co_name, frame.f_code.co_filename))

    sys.setprofile(observe)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def consumed(runtime, nodes, definitions):
    return {name: [
        {"kind": "state", "ref": nodes[name + "_text"],
         "revision": runtime.inspect(nodes[name + "_text"])["body"]["state_revision"]},
        {"kind": "definition", **definitions["text"]},
        {"kind": "definition", **definitions["decode"]}]
        for name in ("left", "right")}


def test_retained_paired_graph_edits_failure_correction_replay_and_reopen(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "effects.txt"
    with open_workspace(workspace) as runtime:
        root, nodes, definitions = graph(runtime, sink)
        edit(runtime, root, [{"kind": "settings", "child": "compare", "settings": {"right": tagged(0.0)}}])
        upstream = consumed(runtime, nodes, definitions)
        assert runtime.evaluate({"node": nodes["covariance"], "port": "value"})["value"] == tagged(0.5)
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(True)
        assert rows(runtime) == [] and not sink.exists()
        original_request = request(runtime, nodes["covariance"], "original")
        with leaf_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert [name for name, _ in calls].count("execute_covariance") == 1
        assert all(path.startswith("capture:") for _, path in calls)
        assert "execute_greater_than" not in [name for name, _ in calls]
        original = evidence(runtime, receipt)
        assert original["status"] == "succeeded" and original["dispatch"] == "not_dispatched"
        assert original["definition"] == definitions["covariance"]
        assert original["inputs"] == {"left": {"value": tagged([1, 2]), "sources": upstream["left"]},
                                     "right": {"value": tagged([3, 5]), "sources": upstream["right"]}}
        closure = runtime.inspect(original["closure"])["body"]
        for key, node in nodes.items():
            captured = closure["nodes"][node["object"]]
            definition = runtime.inspect(node)["body"]["definition"]
            assert captured["instance"]["definition"] == definition
            assert captured["definition"] == runtime.inspect(definition["ref"])["body"]
        topology = closure["nodes"][root["object"]]
        assert topology["definition"]["implementation"] == runtime.inspect(root)["body"]["graph"]
        assert topology["instance"]["children"] == nodes
        output = saved(runtime, receipt)
        assert output == {"value": tagged(0.5), "sources": upstream["left"] + upstream["right"][:1]
                          + [{"kind": "definition", **definitions["covariance"]}]}
        assert len(rows(runtime)) == 1 and json.loads(rows(runtime)[0][0]) == original
        assert not sink.exists()
        sink_request = request(runtime, nodes["sink"], "explicit-sink")
        sink_receipt = runtime.invoke(sink_request)
        assert evidence(runtime, sink_receipt)["status"] == "succeeded" and sink.read_text() == "0.5\n"
        change_text(runtime, nodes["right_text"], "[5,3]")
        revised_sources = consumed(runtime, nodes, definitions)
        assert revised_sources["left"] == upstream["left"] and revised_sources["right"] != upstream["right"]
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(False)
        revised_request = request(runtime, nodes["covariance"], "revised")
        revised = runtime.invoke(revised_request)
        assert saved(runtime, revised)["value"] == tagged(-0.5)
        assert evidence(runtime, revised)["inputs"] == {
            "left": {"value": tagged([1, 2]), "sources": revised_sources["left"]},
            "right": {"value": tagged([5, 3]), "sources": revised_sources["right"]}}
        change_text(runtime, nodes["right_text"], "[5,3,1]")
        failed_sources = consumed(runtime, nodes, definitions)
        assert failed_sources["left"] == upstream["left"]
        assert failed_sources["right"] != revised_sources["right"]
        failed_request = request(runtime, nodes["covariance"], "unequal")
        failed_receipt = runtime.invoke(failed_request)
        assert failed_receipt["disposition"] == "accepted" and failed_receipt["error"] is None
        failed = evidence(runtime, failed_receipt)
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["definition"] == definitions["covariance"]
        assert failed["inputs"] == {
            "left": {"value": tagged([1, 2]), "sources": failed_sources["left"]},
            "right": {"value": tagged([5, 3, 1]), "sources": failed_sources["right"]}}
        assert failed["error"]["code"] == "invalid_selection"
        assert saved(runtime, failed_receipt)["error"]["code"] == "execution_unsuccessful"
        baseline = rows(runtime)
        assert len(baseline) == 4
    workspace = workspace.rename(tmp_path / "reopened")
    with open_workspace(workspace) as runtime:
        with leaf_calls() as calls:
            for original_command, expected in ((original_request, receipt), (revised_request, revised),
                    (failed_request, failed_receipt), (sink_request, sink_receipt)):
                assert runtime.invoke(original_command) == expected
            assert saved(runtime, receipt) == output
            assert saved(runtime, revised)["value"] == tagged(-0.5)
            assert saved(runtime, failed_receipt)["error"]["code"] == "execution_unsuccessful"
            conflicting = deepcopy(original_request)
            conflicting["args"]["inputs"] = {"right": tagged([3, 5])}
            assert runtime.invoke(conflicting)["error"]["code"] == "command_conflict"
        assert calls == [] and rows(runtime) == baseline and sink.read_text() == "0.5\n"
        change_text(runtime, nodes["right_text"], "[3,5]")
        change_text(runtime, nodes["left_text"], "[2,4]")
        corrected_request = request(runtime, nodes["covariance"], "corrected")
        corrected = runtime.invoke(corrected_request)
        assert saved(runtime, corrected)["value"] == tagged(1)
        corrected_sources = consumed(runtime, nodes, definitions)
        assert all(corrected_sources[name][0] != upstream[name][0] for name in ("left", "right"))
        assert evidence(runtime, corrected)["inputs"] == {
            "left": {"value": tagged([2, 4]), "sources": corrected_sources["left"]},
            "right": {"value": tagged([3, 5]), "sources": corrected_sources["right"]}}
        assert evidence(runtime, receipt) == original and evidence(runtime, failed_receipt) == failed
        assert runtime.inspect(original["closure"])["body"] == closure
        final_rows = rows(runtime)
        assert len(final_rows) == 5 and sink.read_text() == "0.5\n"
    with open_workspace(workspace) as runtime:
        with leaf_calls() as calls:
            assert runtime.invoke(corrected_request) == corrected
            assert saved(runtime, corrected)["value"] == tagged(1)
            assert saved(runtime, receipt) == output
        assert calls == [] and evidence(runtime, failed_receipt) == failed
        assert rows(runtime) == final_rows and sink.read_text() == "0.5\n"


def test_admission_refusals_and_source_artifact_mismatch(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root, nodes, definitions = graph(runtime, tmp_path / "effects.txt")
        unbound = edit(runtime, root, [add("unbound", definitions["covariance"])])["unbound"]
        baseline = rows(runtime)
        for index, (node, inputs, error) in enumerate((
                (unbound, {}, "missing_port"),
                (nodes["covariance"], {"right": {"kind": "text", "value": "private-payload"}}, "invalid_command"),
                (nodes["covariance"], {"right": tagged(["x" * 1048576])}, "size_limit"))):
            with leaf_calls() as calls:
                refused = runtime.invoke(request(runtime, node, "refused-" + str(index), inputs))
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == error and "private-payload" not in str(refused)
            assert not any(name == "execute_covariance" for name, _ in calls)
            assert rows(runtime) == baseline
        body = runtime.inspect(definitions["covariance"]["ref"])["body"]
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            invalid = deepcopy(body)
            invalid["implementation"]["code"][field] = "0" * 64
            refused = runtime.invoke({"id": field, "op": "definition.put", "args": {"body": invalid}})
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
            assert rows(runtime) == baseline
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
                                               "retained_bytes": 1048576, "deadline_ms": 30000}


@pytest.mark.parametrize("left,right,expected,error", [
    ([10**400, 10**400 + 2], [10**400, 10**400 + 4], 2, None),
    ([1, 2, 3], [6, 4, 2], -1.3333333333333333, None),
    ([0, 1e308, 1], [0, 1e308, 1], None, "invalid_result"),
    ([0, 4 * MAX_FLOAT_INTEGER + 1], [0, 1], None, "invalid_result"),
    ([0, -(4 * MAX_FLOAT_INTEGER + 1)], [0, 1], None, "invalid_result"),
    ([0, 4 * MAX_FLOAT_INTEGER - 1], [0, 1], sys.float_info.max, None),
    ([0, 4 * (MAX_FLOAT_INTEGER + 1)], [0, 1], MAX_FLOAT_INTEGER + 1, None),
    ([1, 2], [3, "private-payload"], None, "invalid_selection"),
])
def test_retained_precision_and_semantic_failures(tmp_path, left, right, expected, error):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        _, nodes, _ = graph(runtime, tmp_path / "effects.txt")
        change_text(runtime, nodes["left_text"], json.dumps(left))
        change_text(runtime, nodes["right_text"], json.dumps(right))
        receipt = runtime.invoke(request(runtime, nodes["covariance"], "numeric"))
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        retained = evidence(runtime, receipt)
        assert retained["inputs"]["left"]["value"] == tagged(left)
        assert retained["inputs"]["right"]["value"] == tagged(right)
        if error:
            assert retained["status"] == "failed" and retained["outputs"] is None
            assert retained["error"] == {"code": error, "message": "Numeric covariance rejected: " + error,
                                         "refs": [], "evidence": []}
        else:
            result = saved(runtime, receipt)["value"]["value"]
            assert result == expected and type(result) is type(expected)
    with open_workspace(workspace) as runtime:
        assert evidence(runtime, receipt) == retained
        if not error:
            result = saved(runtime, receipt)["value"]["value"]
            assert result == expected and type(result) is type(expected)


def _documented_public_graph():
    import hashlib
    import importlib
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from uuid import uuid4

    from plaina.definitions import text_definition
    from plaina import math_nodes, node_library, numeric_covariance
    from plaina.runtime import open_workspace


    def accepted(runtime, operation, args):
        receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
        assert receipt["error"] is None, receipt
        return receipt["refs"]


    def publish(runtime, root, module, factory):
        path = Path(module.__file__).resolve()
        data = path.read_bytes()
        file = accepted(runtime, "file.reference", {"owner": root, "path": str(path)})["file"]
        capture = accepted(runtime, "source.capture", {"file": file})["capture"]
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact, "Use an installed wheel"
        code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}
        ref = accepted(runtime, "definition.put", {"body": factory(code)})["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


    with TemporaryDirectory() as directory:
        with open_workspace(directory) as runtime:
            root = accepted(runtime, "composition.create", {"name": "Paired measurements"})["composition"]
            definitions = {
                "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
                "decode": publish(runtime, root, node_library,
                    lambda code: node_library.node_definition(code, "decode_json")),
                "covariance": publish(runtime, root, numeric_covariance,
                    numeric_covariance.covariance_definition),
                "compare": publish(runtime, root, math_nodes,
                    lambda code: math_nodes.math_definition(code, "greater_than")),
            }
            children = [
                {"key": name + "_text", "definition": definitions["text"], "settings": {},
                 "initial_state": {"text": literal}}
                for name, literal in (("left", "[1,2]"), ("right", "[3,5]"))]
            children += [{"key": name + "_decode", "definition": definitions["decode"], "settings": {}}
                         for name in ("left", "right")]
            children += [{"key": "covariance", "definition": definitions["covariance"], "settings": {}},
                         {"key": "compare", "definition": definitions["compare"],
                          "settings": {"right": {"kind": "json", "value": 0}}}]
            edits = [{"kind": "add", "child": child} for child in children]
            for source, target, port in (("left_text", "left_decode", "input"),
                    ("right_text", "right_decode", "input"), ("left_decode", "covariance", "left"),
                    ("right_decode", "covariance", "right"), ("covariance", "compare", "left")):
                edits.append({"kind": "connect", "binding": {
                    "source": {"child": source, "port": "value"},
                    "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
            nodes = accepted(runtime, "graph.edit", {"composition": root,
                "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})

            def change_right(literal):
                accepted(runtime, "state.compare_set", {"instance": nodes["right_text"],
                    "expected_revision": runtime.inspect(nodes["right_text"])["body"]["state_revision"],
                    "value": {"text": literal}})

            def submit(identity):
                request = {"id": identity, "op": "execution.submit", "args": {
                    "target": {"node": nodes["covariance"], "port": "run"}, "inputs": {}, "parent": None,
                    "expected_definition": definitions["covariance"]["revision"]}}
                receipt = runtime.invoke(request)
                assert receipt["error"] is None, receipt
                return request, receipt

            def output(receipt):
                return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                                     "port": "value"})

            assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"]["value"] is True
            request, receipt = submit("original")
            original = output(receipt)
            assert original["value"] == {"kind": "json", "value": 0.5}
            change_right("[5,3]")
            _, revised = submit("revised")
            assert output(revised)["value"] == {"kind": "json", "value": -0.5}
            assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"]["value"] is False
            change_right("[5,3,1]")
            failed_request, failed_receipt = submit("unequal")
            failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
            assert failed["status"] == "failed" and failed["outputs"] is None
            assert failed["error"]["code"] == "invalid_selection"
        with open_workspace(directory) as runtime:
            assert runtime.invoke(request) == receipt and output(receipt) == original
            assert runtime.invoke(failed_request) == failed_receipt
            change_right("[3,5]")
            _, corrected = submit("corrected")
            assert output(corrected)["value"] == {"kind": "json", "value": 0.5}
            assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed


def test_documented_public_graph():
    guide = ROOT / "docs/numeric-covariance.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    body = inspect.getsource(_documented_public_graph).partition("\n")[2]
    assert example == dedent(body)
    _documented_public_graph()
