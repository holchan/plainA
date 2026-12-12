"""Exact histogram oracles and retained execution through an installed wheel."""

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
import plaina.numeric_histogram as histogram
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore


LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
ROOT = Path(__file__).resolve().parents[1]


def tagged(value):
    return {"kind": "json", "value": value}


def observations(values, boundaries):
    return {name: {"value": tagged(value), "sources": []}
            for name, value in (("values", values), ("boundaries", boundaries))}


def execute(inputs):
    return histogram.execute_histogram(None, inputs)


def refuses(function, code, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code,
        "message": "Numeric histogram rejected: " + code, "refs": [], "evidence": []}


def test_literal_bins_equality_empty_inputs_and_detached_results():
    cases = [
        ([-1, 0, 1, 2, 2, 9], [0, 2], [1, 2, 3]),
        ([2, -1, 9, 2, 1, 0], [0, 2], [1, 2, 3]),
        ([], [0, 2], [0, 0, 0]),
        ([9, -1, 9], [], [3]),
        ([], [], [0]),
        ([-0.0, 0, 0.0, -1], [-0.0], [1, 3]),
    ]
    for values, cuts, counts in cases:
        original = deepcopy((values, cuts))
        expected = {"boundaries": cuts.copy(), "counts": counts}
        result = histogram.histogram_values(values, cuts)
        assert result == expected and sum(result["counts"]) == len(values)
        assert all(type(count) is int for count in result["counts"])
        inputs = observations(values, cuts)
        assert execute(inputs) == {"value": tagged(expected)}
        result["boundaries"].append(100)
        result["counts"].clear()
        assert (values, cuts) == original and inputs == observations(*original)


def test_huge_integer_cuts_mixed_floats_and_signed_boundary_types():
    huge = 10**400
    cuts = [-huge, -0.0, 9007199254740992.0, 9007199254740993, huge, huge + 1]
    values = [huge + 1, 9007199254740993, -huge - 1, -0.0, huge, 1e308,
              9007199254740992, 0, huge + 2, -huge, -1e308]
    result = histogram.histogram_values(values, cuts)
    assert result == {"boundaries": cuts, "counts": [1, 2, 2, 1, 2, 1, 2]}
    assert [type(cut) for cut in result["boundaries"]] == [int, float, float, int, int, int]
    assert math.copysign(1, result["boundaries"][1]) == -1
    assert values[0] == huge + 1 and result["boundaries"] is not cuts


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


def test_full_late_member_validation_and_bad_cut_order():
    for invalid in (True, False, None, "private-payload", {}, [1]):
        refuses(histogram.histogram_values, "invalid_selection", [0, 1, invalid], [0])
        refuses(histogram.histogram_values, "invalid_selection", [], [0, 1, invalid])
    for invalid in (IntSubclass(2), FloatSubclass(2.0), Decimal("2"), Fraction(2),
                    float("nan"), float("inf"), float("-inf")):
        refuses(histogram.histogram_values, "invalid_command", [0, invalid], [])
        refuses(histogram.histogram_values, "invalid_command", [], [0, invalid])
    for cuts in ([0, 1, 1], [0, 1, 1.0], [-0.0, 0], [0, -0.0], [0, 2, 1]):
        refuses(histogram.histogram_values, "invalid_selection", [], cuts)
    for invalid in (None, (1, 2), "private-payload", ListSubclass([1])):
        refuses(histogram.histogram_values, "invalid_command", invalid, [])
        refuses(histogram.histogram_values, "invalid_command", [], invalid)
    cycle = [1]
    cycle.append(cycle)
    refuses(histogram.histogram_values, "invalid_command", [0, cycle], [])
    refuses(histogram.histogram_values, "invalid_utf8", [], [0, {"late": "\ud800"}])
    refuses(histogram.histogram_values, "invalid_command", [0, {"late": float("inf")}], [])


def test_count_limits_and_combined_request_byte_boundary():
    result = histogram.histogram_values(list(range(1024)), list(range(1023)))
    assert result == {"boundaries": list(range(1023)), "counts": [0] + [1] * 1022 + [2]}
    refuses(histogram.histogram_values, "size_limit", [0] * 1025, [])
    refuses(histogram.histogram_values, "size_limit", [], list(range(1024)))
    # Each operand fits alone, but the complete two-operand request must fit.
    cuts = [10**4090 + index for index in range(8)]
    values = [10**4090] * 7 + [0]
    request = {"values": values, "boundaries": cuts}
    remaining = 65536 - len(encode_json(request, limits=LIMITS))
    values[-1] = 10**remaining  # replaces one digit with remaining+1 digits
    assert len(encode_json(request, limits=LIMITS)) == 65536
    assert histogram.histogram_values(values, cuts)["counts"] == [0, 7] + [0] * 6 + [1]
    values[-1] *= 10
    for value in (values, cuts):
        assert len(encode_json(value, limits=LIMITS)) < 65536
    refuses(histogram.histogram_values, "size_limit", values, cuts)
    refuses(histogram.histogram_values, "size_limit", [10**5000], [])


def test_complete_tagged_output_byte_boundary():
    cuts = [1] + [10**4090 + index for index in range(15)]
    output = {"value": tagged({"boundaries": cuts, "counts": [0] * 17})}
    remaining = 65536 - len(encode_json(output, limits=LIMITS))
    cuts[0] = 10**remaining
    assert len(encode_json(output, limits=LIMITS)) == 65536
    assert histogram.histogram_values([], cuts) == output["value"]["value"]
    cuts[0] *= 10
    assert len(encode_json({"values": [], "boundaries": cuts}, limits=LIMITS)) < 65536
    with pytest.raises(SerializationError, match="byte_limit"):
        encode_json(output, limits=LIMITS)
    refuses(histogram.histogram_values, "size_limit", [], cuts)


def test_complete_request_depth_and_value_boundaries():
    # Root object + values list + 14 nested containers is the inclusive depth.
    nested = 0
    for _ in range(14):
        nested = [nested]
    request = {"values": [1, nested], "boundaries": []}
    encode_json(request, limits=LIMITS)
    refuses(histogram.histogram_values, "invalid_selection", request["values"], [])
    refuses(histogram.histogram_values, "size_limit", [1, [nested]], [])
    # Root, two keys, two operand lists and the invalid nested list use 6 values.
    values = [[0] * (16384 - 6)]
    encode_json({"values": values, "boundaries": []}, limits=LIMITS)
    refuses(histogram.histogram_values, "invalid_selection", values, [])
    values[0].append(0)
    refuses(histogram.histogram_values, "size_limit", values, [])


def test_complete_observation_budgets_and_malformed_later_sources():
    inputs = observations([1], [0])
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    inputs["boundaries"]["sources"] = [source]
    source["revision"] += "x" * (65536 - len(encode_json(inputs, limits=LIMITS)))
    assert len(encode_json(inputs, limits=LIMITS)) == 65536
    assert execute(inputs) == {"value": tagged({"boundaries": [0], "counts": [0, 1]})}
    source["revision"] += "x"
    refuses(execute, "size_limit", inputs)
    for later, code in (("\ud800", "invalid_utf8"), (float("nan"), "invalid_command"),
                        ([0] * 16384, "size_limit"), ({}, "invalid_command")):
        inputs = observations([1], [0])
        inputs["boundaries"]["sources"] = [later]
        refuses(execute, code, inputs)
    for name in ("values", "boundaries"):
        inputs = observations([1], [0])
        for invalid in ({"value": tagged([])}, {"value": tagged([]), "sources": [{}]},
                        {"value": {**tagged([]), "extra": None}, "sources": []},
                        {"value": {"kind": "text", "value": "private-payload"}, "sources": []}):
            inputs[name] = invalid
            refuses(execute, "invalid_command", inputs)
        inputs = observations([1], [0])
        del inputs[name]
        refuses(execute, "invalid_command", inputs)
    refuses(execute, "invalid_command", {**observations([], []), "extra": None})
    refuses(execute, "invalid_command", [])


def test_declaration_uses_generic_ports_and_detaches_every_caller_value():
    code = {"source": {"workspace": "absent", "object": "absent"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = histogram.histogram_definition(code)
    validate_record("Definition", body)
    ports = {port["id"]: port for port in body["ports"]}
    assert set(ports) == {"values", "boundaries", "run", "value"}
    schema = node_library.node_definition(code, "decode_json")["ports"][-1]["type"]
    for name in ("values", "boundaries", "value"):
        assert ports[name] == {"id": name, "direction": "out" if name == "value" else "in",
                              "type": schema, "cardinality": "one", "mode": "value"}
    assert ports["run"] == {"id": "run", "direction": "in", "type": {"type": "null"},
                            "cardinality": "one", "mode": "action"}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_histogram"}
    untouched = deepcopy(body)
    ports["values"]["type"]["properties"]["kind"]["const"] = "changed"
    assert ports["boundaries"]["type"] == schema and ports["value"]["type"] == schema
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["state"]["initial"]["changed"] = True
    assert histogram.histogram_definition(code) == untouched and code == original


def command(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


def publish(runtime, root, module, factory, filename=None):
    assert isinstance(runtime.sources, FileStore)
    data = Path(module.__file__).read_bytes()
    assert data == (ROOT / "src/plaina" / Path(module.__file__).name).read_bytes()
    assert not Path(module.__file__).resolve().is_relative_to(ROOT / "src")
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact, "Use an isolated installed candidate wheel"
    file = command(runtime, "file.create", {"owner": root, "relative_path": filename or Path(module.__file__).name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["file"]
    capture = command(runtime, "source.capture", {"file": file})["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = command(runtime, "definition.put", {"body": factory(code)})["definition"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    assert runtime.inspect(ref)["body"]["implementation"]["code"]["sha256"] == code["sha256"]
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


def graph(runtime, values="[-1,0,1,2,2,9]", cuts="[0,2]"):
    root = command(runtime, "composition.create", {"name": "Measurement distribution"})["composition"]

    def select_counts(code):
        body = node_library.node_definition(code, "select")
        # This path selects a count. Runtime checks the numeric declaration at
        # the output boundary; the retained Select implementation is unchanged.
        body["ports"][-1]["type"] = next(
            port["type"] for port in math_nodes.math_definition(code, "equal")["ports"]
            if port["id"] == "left")
        return body

    definitions = {
        "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
        "decode": publish(runtime, root, node_library, lambda code: node_library.node_definition(code, "decode_json")),
        "histogram": publish(runtime, root, histogram, histogram.histogram_definition),
        "select": publish(runtime, root, node_library, select_counts, "select.py"),
        "compare": publish(runtime, root, math_nodes, lambda code: math_nodes.math_definition(code, "equal")),
    }
    nodes = edit(runtime, root, [
        add("measurements", definitions["text"], state={"text": values}),
        add("cuts", definitions["text"], state={"text": cuts}),
        add("decode_values", definitions["decode"]), add("decode_cuts", definitions["decode"]),
        add("histogram", definitions["histogram"]),
        add("select", definitions["select"], {"path": tagged(["counts", 2])}),
        add("compare", definitions["compare"], {"right": tagged(3)}),
        connect("measurements", "decode_values"), connect("cuts", "decode_cuts"),
        connect("decode_values", "histogram", "values"), connect("decode_cuts", "histogram", "boundaries"),
        connect("histogram", "select"), connect("select", "compare", "left")])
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
def leaf_calls():
    calls = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and (frame.f_code.co_name.startswith("execute_")
                                or frame.f_code.co_name == "histogram_values"):
            calls.append((frame.f_code.co_name, frame.f_code.co_filename))

    sys.setprofile(observe)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def change_text(runtime, node, literal):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": literal}})


def test_editable_graph_retains_full_observations_and_reopens_without_evaluation(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        with leaf_calls() as calls:
            root, nodes, definitions = graph(runtime)
        assert calls == [] and rows(runtime) == {"objects": [], "executions": [], "revisions": []}
        upstream = {}
        for port, text in (("values", "measurements"), ("boundaries", "cuts")):
            upstream[port] = [{"kind": "state", "ref": nodes[text],
                               "revision": runtime.inspect(nodes[text])["body"]["state_revision"]},
                              {"kind": "definition", **definitions["text"]},
                              {"kind": "definition", **definitions["decode"]}]
        expected = tagged({"boundaries": [0, 2], "counts": [1, 2, 3]})
        for _ in range(2):
            assert runtime.evaluate({"node": nodes["histogram"], "port": "value"})["value"] == expected
            assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(True)
        with leaf_calls() as calls:
            change_text(runtime, nodes["measurements"], "[-1,0,1,2,2,9]")
            edit(runtime, root, [{"kind": "settings", "child": "compare", "settings": {"right": tagged(3)}}])
        assert calls == [] and rows(runtime)["executions"] == []
        # A same-value edit has its own producer state revision.
        upstream["values"][0]["revision"] = runtime.inspect(nodes["measurements"])["body"]["state_revision"]
        original_request = request(runtime, nodes["histogram"], "original")
        with leaf_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert receipt["error"] is None
        histogram_calls = [file for name, file in calls if name == "histogram_values"]
        assert len(histogram_calls) == 1 and histogram_calls[0].startswith("capture:")
        original = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert original["status"] == "succeeded" and original["dispatch"] == "not_dispatched"
        assert original["definition"] == definitions["histogram"]
        assert original["inputs"] == {
            "values": {"value": tagged([-1, 0, 1, 2, 2, 9]), "sources": upstream["values"]},
            "boundaries": {"value": tagged([0, 2]), "sources": upstream["boundaries"]}}
        retained = saved(runtime, receipt)
        assert retained == original["outputs"]["value"] and retained["value"] == expected
        assert retained["sources"] == upstream["boundaries"] + [upstream["values"][0],
            {"kind": "definition", **definitions["histogram"]}]
        assert len(rows(runtime)["executions"]) == 1  # no downstream submissions
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            body = database.execute("SELECT body FROM objects WHERE id=?",
                (receipt["refs"]["execution"]["object"],)).fetchone()[0]
            assert json.loads(body) == original
        change_text(runtime, nodes["measurements"], "[0,2,2,9]")
        change_text(runtime, nodes["cuts"], "[0,3]")
        baseline = rows(runtime)
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(False)
        assert rows(runtime) == baseline
        fresh_request = request(runtime, nodes["histogram"], "fresh")
        fresh = runtime.invoke(fresh_request)
        assert fresh["error"] is None
        new_saved = saved(runtime, fresh)
        assert new_saved["value"] == tagged({"boundaries": [0, 3], "counts": [0, 3, 1]})
        for port in ("values", "boundaries"):
            assert upstream[port][0] not in new_saved["sources"]
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        baseline = rows(runtime)
    with open_workspace(workspace) as runtime:
        with leaf_calls() as calls:
            assert runtime.invoke(original_request) == receipt
            assert runtime.invoke(fresh_request) == fresh
            assert saved(runtime, receipt) == retained and saved(runtime, fresh) == new_saved
        assert calls == [] and rows(runtime) == baseline
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        retained["value"]["value"]["counts"].clear()
        retained["sources"].clear()
        assert saved(runtime, receipt) == original["outputs"]["value"]


@pytest.mark.parametrize("values,cuts,error", [
    ('[1,2,"private-payload"]', "[0,2]", "invalid_selection"),
    ("[]", '[0,2,"private-payload"]', "invalid_selection"),
    ("[1]", "[0,2,2.0]", "invalid_selection"),
    ("[" + ",".join(["0"] * 1025) + "]", "[0,2]", "size_limit"),
], ids=["late-measurement", "late-cut", "equal-cuts", "measurement-count"])
def test_admitted_failure_and_fresh_correction_preserve_old_observations(tmp_path, values, cuts, error):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        _, nodes, definitions = graph(runtime, values, cuts)
        assert runtime.evaluate({"node": nodes["histogram"], "port": "value"})["error"]["code"] == error
        assert rows(runtime)["executions"] == []
        failed_request = request(runtime, nodes["histogram"], "failed")
        receipt = runtime.invoke(failed_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": error, "message": "Numeric histogram rejected: " + error,
                                   "refs": [], "evidence": []}
        assert failed["inputs"]["values"]["value"] == tagged(json.loads(values))
        assert failed["inputs"]["boundaries"]["value"] == tagged(json.loads(cuts))
        assert failed["definition"] == definitions["histogram"]
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change_text(runtime, nodes["measurements"], "[-1,0,1,2,2,9]")
        change_text(runtime, nodes["cuts"], "[0,2]")
        with leaf_calls() as calls:
            assert runtime.invoke(failed_request) == receipt
        assert calls == []
        corrected = runtime.invoke(request(runtime, nodes["histogram"], "corrected"))
        assert corrected["error"] is None
        expected = tagged({"boundaries": [0, 2], "counts": [1, 2, 3]})
        assert saved(runtime, corrected)["value"] == expected
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(True)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert len(rows(runtime)["executions"]) == 2
        baseline = rows(runtime)
    with open_workspace(workspace) as runtime:
        with leaf_calls() as calls:
            assert runtime.invoke(failed_request) == receipt
            assert saved(runtime, corrected)["value"] == expected
        assert calls == [] and rows(runtime) == baseline
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed


def test_pre_admission_refusals_integrity_and_unchanged_runtime_limits(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root, nodes, definitions = graph(runtime)
        unbound = edit(runtime, root, [add("unbound", definitions["histogram"])])["unbound"]
        baseline = rows(runtime)
        for index, (node, inputs, error) in enumerate([
            (unbound, {}, "missing_port"),
            (unbound, {"values": tagged([])}, "missing_port"),
            (unbound, {"boundaries": tagged([])}, "missing_port"),
            (nodes["histogram"], {"values": {"kind": "text", "value": "private-payload"}}, "invalid_command"),
            (nodes["histogram"], {"boundaries": tagged(["x" * 1048576])}, "size_limit"),
        ]):
            with leaf_calls() as calls:
                refused = runtime.invoke(request(runtime, node, "refused-" + str(index), inputs))
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == error and "private-payload" not in str(refused)
            assert calls == [] and rows(runtime) == baseline
        body = runtime.inspect(definitions["histogram"]["ref"])["body"]
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            invalid = deepcopy(body)
            invalid["implementation"]["code"][field] = "0" * 64
            refused = runtime.invoke({"id": field, "op": "definition.put", "args": {"body": invalid}})
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
            assert rows(runtime) == baseline
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
                                               "retained_bytes": 1048576, "deadline_ms": 30000}


def test_runtime_retains_empty_bins_huge_cuts_and_boundary_zero_sign(tmp_path):
    huge = 10**400
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        _, nodes, _ = graph(runtime, json.dumps([huge, 1e308, huge + 1, -0.0]),
                            json.dumps([-0.0, huge, huge + 1]))
        first = runtime.invoke(request(runtime, nodes["histogram"], "huge"))
        assert first["error"] is None
        result = saved(runtime, first)["value"]["value"]
        assert result == {"boundaries": [-0.0, huge, huge + 1], "counts": [0, 2, 1, 1]}
        change_text(runtime, nodes["measurements"], "[]")
        empty = runtime.invoke(request(runtime, nodes["histogram"], "empty"))
        assert saved(runtime, empty)["value"]["value"]["counts"] == [0, 0, 0, 0]
        change_text(runtime, nodes["cuts"], "[]")
        no_cuts = runtime.invoke(request(runtime, nodes["histogram"], "no-cuts"))
        assert saved(runtime, no_cuts)["value"] == tagged({"boundaries": [], "counts": [0]})
    with open_workspace(workspace) as runtime:
        assert saved(runtime, first)["value"]["value"] == result
        cuts = saved(runtime, first)["value"]["value"]["boundaries"]
        assert [type(cut) for cut in cuts] == [float, int, int]
        assert math.copysign(1, cuts[0]) == -1
        assert saved(runtime, empty)["value"]["value"]["counts"] == [0, 0, 0, 0]
        assert saved(runtime, no_cuts)["value"] == tagged({"boundaries": [], "counts": [0]})


def test_documented_installed_example():
    guide = ROOT / "docs/numeric-histogram.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})
