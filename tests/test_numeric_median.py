"""Numeric oracles and retained median behavior through the installed Runtime."""

from contextlib import closing, contextmanager
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
import hashlib
import importlib
import json
import math
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

import pytest

from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
from plaina import math_nodes, node_library
import plaina.numeric_median as median
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
ROOT = Path(__file__).resolve().parents[1]


def tagged(value):
    return {"kind": "json", "value": value}


def observation(values):
    return {"input": {"value": tagged(values), "sources": []}}


def refuses(function, value, code):
    with pytest.raises(ApiError) as caught:
        function(value)
    assert caught.value.error == {"code": code,
        "message": "Numeric median rejected: " + code, "refs": [], "evidence": []}


@pytest.mark.parametrize("values,expected", [
    ([9, 1, 5], 5), ([1, 4, 2, 3], 2.5),
    ([1, 2, 3, 4, 5], 3), ([5, 4, 3, 2, 1], 3),
    ([7, 7, 7, 7], 7), ([8.0], 8.0),
])
def test_literal_medians_sort_without_mutating(values, expected):
    original = values.copy()
    result = median.median_value(values)
    assert result == expected and type(result) is type(expected)
    assert values == original
    assert median.execute_median(None, observation(values)) == {"value": tagged(expected)}


def test_stable_odd_selection_preserves_equal_operand_types_and_zero_signs():
    fixtures = [
        ([0.0, -0.0, 0], float, -1),
        ([-0.0, 0.0, 0], float, 1),
        ([0.0, 0, -0.0], int, None),
        ([1.0, 1, 1.0], int, None),
        ([1, 1.0, 1], float, None),
        ([2, -0.0, 0.0, 0, -2], float, 1),
    ]
    for values, expected_type, sign in fixtures:
        result = median.median_value(values)
        expected = 1 if values[0] == 1 else 0
        assert result == expected
        assert type(result) is expected_type
        retained = median.execute_median(None, observation(values))["value"]["value"]
        assert type(retained) is expected_type and retained == result
        if sign is not None:
            assert math.copysign(1, result) == sign
            assert math.copysign(1, retained) == sign


def test_exact_numeric_order_and_integer_midpoints_beyond_floating_range():
    huge = 10**400
    fixtures = [
        ([9007199254740993, 9007199254740992.0, 9007199254740994], 9007199254740993),
        ([huge, 1e308, huge + 1], huge),
        ([huge, huge + 2], huge + 1),
        ([-huge, huge], 0),
        ([-huge, huge + 1], 0.5),
    ]
    for values, expected in fixtures:
        result = median.median_value(values)
        assert result == expected and type(result) is type(expected)


def test_float_midpoints_avoid_overflow_cancellation_and_subnormal_loss():
    fixtures = [
        ([1e308, 1e308], 1e308),
        ([-1e308, 1e308], 0.0),
        ([10**308, 1e308], 1e308),
        ([5e-324, 5e-324], 5e-324),
        ([5e-324, 1e-323], 1e-323),
        ([1.0, 2], 1.5),
    ]
    for values, expected in fixtures:
        result = median.median_value(values)
        assert type(result) is float and result == expected and math.isfinite(result)
    for values in ([10**400, 10**400 + 1], [1e308, 10**400]):
        refuses(median.median_value, values, "invalid_result")


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


class StringSubclass(str):
    pass


def test_empty_nonarrays_and_invalid_later_members_refuse_atomically():
    refuses(median.median_value, [], "invalid_selection")
    for values in (None, (1, 2), "private-payload", ListSubclass([1])):
        refuses(median.median_value, values, "invalid_command")
    # Valid JSON with unsuitable numeric members is a semantic failure.
    for invalid in (True, False, None, "private-payload", {}, [1]):
        refuses(median.median_value, [0, 1, invalid], "invalid_selection")
    for invalid in (IntSubclass(1), FloatSubclass(1.0), StringSubclass("1"),
                    Decimal("1.5"), Fraction(3, 2), float("nan"),
                    float("inf"), float("-inf")):
        refuses(median.median_value, [0, 1, invalid], "invalid_command")
    cycle = [0, 1]
    cycle.append(cycle)
    refuses(median.median_value, cycle, "invalid_command")
    refuses(median.median_value, [0, 1, {"later": "\ud800"}], "invalid_utf8")
    refuses(median.median_value, [0, 1, {"later": float("inf")}], "invalid_command")


def test_collection_count_and_complete_serialization_budgets():
    assert median.median_value(list(range(1024))) == 511.5
    refuses(median.median_value, [0] * 1025, "size_limit")
    # These JSON values would fail numeric selection, but the whole request
    # must first reject byte, depth, value and integer conversion excesses.
    deep = 0
    for _ in range(16):
        deep = [deep]
    for values in ([0, "x" * 65536], [0, deep], [0, [0] * 16384], [10**5000]):
        refuses(median.median_value, values, "size_limit")


def execute(inputs):
    return median.execute_median(None, inputs)


def test_complete_observations_and_provenance_are_strict_and_bounded():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    inputs = observation([9, 1, 5])
    inputs["input"]["sources"] = [source]
    # Account for the entire Observation, not just the selected array or value.
    source["revision"] += "x" * (65536 - len(encode_json(inputs, limits=LIMITS)))
    assert len(encode_json(inputs, limits=LIMITS)) == 65536
    assert execute(inputs) == {"value": tagged(5)}
    source["revision"] += "x"
    refuses(execute, inputs, "size_limit")
    for later, code in (("\ud800", "invalid_utf8"), (float("nan"), "invalid_command"),
                        ([0] * 16384, "size_limit")):
        inputs = observation([1])
        inputs["input"]["sources"] = [later]
        refuses(execute, inputs, code)
    malformed = [
        {}, {"unexpected": observation([1])["input"]},
        {**observation([1]), "extra": None},
        {"input": {"value": tagged([1])}},
        {"input": {"value": tagged([1]), "sources": [{}]}},
        {"input": {"value": {"kind": "text", "value": "private-payload"}, "sources": []}},
        {"input": {"value": {**tagged([1]), "extra": None}, "sources": []}},
    ]
    for inputs in malformed:
        refuses(execute, inputs, "invalid_command")


def test_declaration_uses_existing_schemas_and_detaches_code_and_ports():
    code = {"source": {"workspace": "absent", "object": "absent"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = median.median_definition(code)
    validate_record("Definition", body)
    ports = {port["id"]: port for port in body["ports"]}
    assert set(ports) == {"input", "run", "value"}
    assert ports["input"] == node_library.node_definition(code, "length")["ports"][0]
    assert ports["value"] == math_nodes.math_definition(code, "add")["ports"][-1]
    assert ports["run"] == {"id": "run", "direction": "in", "type": {"type": "null"},
                            "cardinality": "one", "mode": "action"}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_median"}
    untouched = deepcopy(body)
    ports["input"]["type"]["properties"]["kind"]["const"] = "changed"
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["state"]["initial"]["changed"] = True
    assert median.median_definition(code) == untouched and code == original


def command(runtime, operation, args, identity=None):
    result = runtime.invoke({"id": identity or uuid4().hex, "op": operation, "args": args})
    assert result["error"] is None, result
    return result["refs"]


def publish(runtime, root, module, factory):
    assert isinstance(runtime.sources, FileStore)
    data = Path(module.__file__).read_bytes()
    assert data == (ROOT / "src/plaina" / Path(module.__file__).name).read_bytes()
    assert not Path(module.__file__).resolve().is_relative_to(ROOT / "src")
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact, "Use the isolated installed candidate wheel"
    file = command(runtime, "file.create", {"owner": root, "relative_path": Path(module.__file__).name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["file"]
    capture = command(runtime, "source.capture", {"file": file})["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    body = factory(code)
    ref = command(runtime, "definition.put", {"body": body})["definition"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def connect(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})


def graph(runtime, literal="[9,1,5]"):
    root = command(runtime, "composition.create", {"name": "Measurement summary"})["composition"]
    definitions = {
        "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
        "decode": publish(runtime, root, node_library, lambda code: node_library.node_definition(code, "decode_json")),
        "median": publish(runtime, root, median, median.median_definition),
        "compare": publish(runtime, root, math_nodes, lambda code: math_nodes.math_definition(code, "greater_than")),
    }
    nodes = edit(runtime, root, [add("text", definitions["text"], state={"text": literal}),
        add("decode", definitions["decode"]), add("median", definitions["median"]),
        add("compare", definitions["compare"], {"right": tagged(4)}),
        connect("text", "decode"), connect("decode", "median"), connect("median", "compare", "left")])
    return root, nodes, definitions


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "parent": None, "inputs": inputs or {},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def saved(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return {table: database.execute(query).fetchall() for table, query in {
            "objects": "SELECT * FROM objects WHERE kind='execution' ORDER BY id",
            "executions": "SELECT * FROM executions ORDER BY id",
            "revisions": "SELECT * FROM revisions WHERE object_id IN (SELECT id FROM executions) ORDER BY object_id,kind,revision",
        }.items()}


@contextmanager
def median_calls():
    calls = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "median_value":
            calls.append(frame.f_code.co_filename)

    sys.setprofile(observe)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def change_text(runtime, node, literal):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": literal}})


def test_retained_decoded_measurements_compare_edit_replay_and_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, nodes, definitions = graph(runtime)
        assert rows(runtime) == {"objects": [], "executions": [], "revisions": []}
        revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        upstream = [{"kind": "state", "ref": nodes["text"], "revision": revision},
                    {"kind": "definition", **definitions["text"]},
                    {"kind": "definition", **definitions["decode"]}]
        assert runtime.evaluate({"node": nodes["median"], "port": "value"}) == {
            "value": tagged(5), "sources": upstream + [{"kind": "definition", **definitions["median"]}]}
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(True)
        edit(runtime, root, [{"kind": "settings", "child": "compare", "settings": {"right": tagged(4)}}])
        assert rows(runtime) == {"objects": [], "executions": [], "revisions": []}
        original_request = request(runtime, nodes["median"], "original")
        with median_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert receipt["error"] is None and len(calls) == 1 and calls[0].startswith("capture:")
        original = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert original["status"] == "succeeded" and original["dispatch"] == "not_dispatched"
        assert original["definition"] == definitions["median"]
        assert original["inputs"] == {"input": {"value": tagged([9, 1, 5]), "sources": upstream}}
        retained = saved(runtime, receipt)
        assert retained == original["outputs"]["value"] and retained["value"] == tagged(5)
        assert len(rows(runtime)["executions"]) == 1
        # Independent persisted JSON readback establishes the evidence boundary.
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            body = database.execute("SELECT body FROM objects WHERE id=?", (receipt["refs"]["execution"]["object"],)).fetchone()[0]
            assert json.loads(body) == original
        change_text(runtime, nodes["text"], "[1,4,2,3]")
        baseline = rows(runtime)
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(False)
        assert rows(runtime) == baseline
        fresh_request = request(runtime, nodes["median"], "fresh")
        fresh = runtime.invoke(fresh_request)
        assert fresh["error"] is None and saved(runtime, fresh)["value"] == tagged(2.5)
        new_saved = saved(runtime, fresh)
        assert upstream[0] not in new_saved["sources"]
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        baseline = rows(runtime)
    with open_workspace(workspace) as runtime:
        with median_calls() as calls:
            assert runtime.invoke(original_request) == receipt
            assert runtime.invoke(fresh_request) == fresh
        assert calls == [] and rows(runtime) == baseline
        assert saved(runtime, receipt) == retained and saved(runtime, fresh) == new_saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(False)
        retained["value"]["value"] = -100
        retained["sources"].clear()
        assert saved(runtime, receipt) == original["outputs"]["value"]


@pytest.mark.parametrize("literal,error", [
    ('[1,2,"private-payload"]', "invalid_selection"),
    ("[" + ",".join(["0"] * 1025) + "]", "size_limit"),
    ("[" + str(10**400) + "," + str(10**400 + 1) + "]", "invalid_result"),
])
def test_semantic_failure_retains_no_output_and_correction_keeps_failed_evidence(tmp_path, literal, error):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        _, nodes, definitions = graph(runtime, literal)
        assert runtime.evaluate({"node": nodes["median"], "port": "value"})["error"]["code"] == error
        assert rows(runtime)["executions"] == []
        failed_request = request(runtime, nodes["median"], "failed")
        receipt = runtime.invoke(failed_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": error, "message": "Numeric median rejected: " + error,
                                   "refs": [], "evidence": []}
        assert failed["inputs"]["input"]["value"] == tagged(json.loads(literal))
        assert failed["definition"] == definitions["median"]
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change_text(runtime, nodes["text"], "[2,6,10]")
        with median_calls() as calls:
            assert runtime.invoke(failed_request) == receipt
        assert calls == []
        corrected = runtime.invoke(request(runtime, nodes["median"], "corrected"))
        assert corrected["error"] is None and saved(runtime, corrected)["value"] == tagged(6)
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(True)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert len(rows(runtime)["executions"]) == 2
        baseline = rows(runtime)
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert saved(runtime, corrected)["value"] == tagged(6)
        with median_calls() as calls:
            assert runtime.invoke(failed_request) == receipt
        assert calls == [] and rows(runtime) == baseline


def test_pre_admission_wrong_tag_missing_input_and_runtime_budget_create_no_occurrence(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root, nodes, definitions = graph(runtime)
        unbound = edit(runtime, root, [add("unbound", definitions["median"])])["unbound"]
        cases = [(unbound, {}, "missing_port"),
                 (nodes["median"], {"input": {"kind": "text", "value": "private-payload"}}, "invalid_command"),
                 (nodes["median"], {"input": tagged(["x" * 1048576])}, "size_limit")]
        baseline = rows(runtime)
        for index, (node, inputs, error) in enumerate(cases):
            with median_calls() as calls:
                refused = runtime.invoke(request(runtime, node, "refused-" + str(index), inputs))
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == error and "private-payload" not in str(refused)
            assert calls == [] and rows(runtime) == baseline
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
                                               "retained_bytes": 1048576, "deadline_ms": 30000}


def test_publication_refuses_source_digest_and_artifact_mismatch(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        _, _, definitions = graph(runtime)
        body = runtime.inspect(definitions["median"]["ref"])["body"]
        baseline = rows(runtime)
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            invalid = deepcopy(body)
            invalid["implementation"]["code"][field] = "0" * 64
            refused = runtime.invoke({"id": field, "op": "definition.put", "args": {"body": invalid}})
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
            assert rows(runtime) == baseline


@pytest.mark.parametrize("literal,expected,sign", [
    ("[0.0,-0.0,0]", -0.0, -1),
    ("[0.0,0,-0.0]", 0, None),
    ("[" + str(10**400) + "," + str(10**400 + 2) + "]", 10**400 + 1, None),
    ("[1e308,1e308]", 1e308, None),
])
def test_runtime_retains_numeric_type_precision_and_odd_zero_sign(tmp_path, literal, expected, sign):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        _, nodes, _ = graph(runtime, literal)
        receipt = runtime.invoke(request(runtime, nodes["median"], "numeric"))
        assert receipt["error"] is None
        result = saved(runtime, receipt)["value"]["value"]
        assert result == expected and type(result) is type(expected)
        if sign is not None:
            assert math.copysign(1, result) == sign
    with open_workspace(workspace) as runtime:
        result = saved(runtime, receipt)["value"]["value"]
        assert result == expected and type(result) is type(expected)
        if sign is not None:
            assert math.copysign(1, result) == sign


def test_documented_installed_graph():
    guide = ROOT / "docs/numeric-median.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})
