"""Independent magnitude oracles and installed Runtime capture/recovery scenarios."""

from contextlib import closing, contextmanager
from copy import deepcopy
from decimal import Decimal, localcontext
import hashlib
import importlib
from inspect import getsource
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
from plaina import math_nodes, node_library
import plaina.numeric_norm as norm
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
        "message": "Numeric norm rejected: " + code, "refs": [], "evidence": []}


@pytest.mark.parametrize("values,expected", [
    ([3, 4], 5.0), ([-3, 4, 12], 13.0), ([], 0.0),
    ([-0.0, 0], 0.0), ([5e-324, 0], 5e-324),
])
def test_literal_magnitudes_are_floats_and_preserve_inputs(values, expected):
    original = deepcopy(values)
    result = norm.norm_value(values)
    assert type(result) is float and result == expected
    if result == 0:
        assert math.copysign(1, result) == 1
    inputs = observation(values)
    untouched = deepcopy(inputs)
    output = norm.execute_norm(None, inputs)
    assert output == {"value": tagged(expected)}
    assert type(output["value"]["value"]) is float
    output["value"]["value"] = -100
    assert inputs == untouched and values == original


def test_extremes_match_independent_high_precision_decimal_oracle():
    fixtures = [[1e308, 1e308], [1e-300, 1e-300],
                [1e308, 1e-300, -2e307], [1e-300, 3e-301, -2e-302],
                [1] * 1024, [10**308, 10**308], [5e-324, 0]]
    with localcontext() as context:
        context.prec = 2000
        for values in fixtures:
            components = [Decimal(value) for value in values]
            expected = sum((value * value for value in components), Decimal(0)).sqrt()
            result = norm.norm_value(values)
            assert type(result) is float and math.isfinite(result) and result > 0
            assert abs(Decimal.from_float(result) - expected) / expected <= Decimal("2e-15")
    for values in ([1e308] * 4, [10**400], [0, -10**400]):
        refuses(norm.norm_value, values, "invalid_result")
        refuses(execute, observation(values), "invalid_result")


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


def test_validate_all_later_members_before_arithmetic_or_selection():
    for values in (None, (3, 4), "private-payload", ListSubclass([3, 4])):
        refuses(norm.norm_value, values, "invalid_command")
    for invalid in (True, False, None, "private-payload", {}, [1]):
        refuses(norm.norm_value, [10**400, invalid], "invalid_selection")
        refuses(execute, observation([1e308, 1e308, 1e308, 1e308, invalid]), "invalid_selection")
    for invalid in (IntSubclass(1), FloatSubclass(1.0), StringSubclass("1"),
                    DictSubclass(a=1), ListSubclass([1]), Decimal("1.5"),
                    float("nan"), float("inf"), float("-inf")):
        refuses(norm.norm_value, [10**400, invalid], "invalid_command")
        refuses(execute, observation([10**400, invalid]), "invalid_command")
    cycle = [0, 1]
    cycle.append(cycle)
    refuses(norm.norm_value, cycle, "invalid_command")
    refuses(norm.norm_value, [10**400, {"later": "\ud800"}], "invalid_utf8")
    refuses(norm.norm_value, ["private-payload", {"later": float("inf")}], "invalid_command")


def test_complete_tagged_request_and_collection_budgets():
    assert norm.norm_value([1] * 1024) == 32.0
    refuses(norm.norm_value, [1] * 1025, "size_limit")
    values = [""]
    request = {"input": tagged(values)}
    values[0] = "x" * (65536 - len(encode_json(request, limits=LIMITS)))
    assert len(encode_json(request, limits=LIMITS)) == 65536
    refuses(norm.norm_value, values, "invalid_selection")
    refuses(norm.norm_value, [values[0] + "x"], "size_limit")
    nested = 0
    for _ in range(13):
        nested = [nested]
    refuses(norm.norm_value, [nested], "invalid_selection")
    refuses(norm.norm_value, [[nested]], "size_limit")
    refuses(norm.norm_value, [[0] * 16376], "invalid_selection")
    refuses(norm.norm_value, [[0] * 16377], "size_limit")
    refuses(norm.norm_value, [10**5000], "size_limit")


def test_complete_output_map_is_budgeted_before_return(monkeypatch):
    expected = {"value": tagged(0.0)}
    budget = len(encode_json(expected)) - 1
    assert len(encode_json({"input": tagged([])})) <= budget
    assert len(encode_json(tagged(0.0))) <= budget
    monkeypatch.setattr(norm, "_LIMITS", Limits(max_bytes=budget, max_depth=16, max_values=16384))
    refuses(norm.norm_value, [], "size_limit")


def execute(inputs):
    return norm.execute_norm(None, inputs)


def test_complete_observations_and_provenance_are_strict_and_bounded():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    inputs = observation([3, 4])
    inputs["input"]["sources"] = [source]
    source["revision"] += "x" * (65536 - len(encode_json(inputs, limits=LIMITS)))
    assert len(encode_json(inputs, limits=LIMITS)) == 65536
    original = deepcopy(inputs)
    assert execute(inputs) == {"value": tagged(5.0)}
    assert inputs == original
    source["revision"] += "x"
    refuses(execute, inputs, "size_limit")
    valid_source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    for later, code in (("\ud800", "invalid_utf8"), (float("nan"), "invalid_command"),
                        ([0] * 16384, "size_limit"), ({}, "invalid_command"),
                        ({**valid_source, "revision": 1}, "invalid_command")):
        inputs = observation(["private-payload"])
        inputs["input"]["sources"] = [valid_source, later]
        refuses(execute, inputs, code)
    malformed = [
        {}, {"unexpected": observation([1])["input"]},
        {**observation([1]), "extra": None},
        {"input": {"value": tagged([1])}},
        {"input": {"value": tagged([1]), "sources": [{}]}},
        {"input": {"value": {"kind": "text", "value": "private-payload"}, "sources": []}},
        {"input": {"value": {**tagged([1]), "extra": None}, "sources": []}},
        DictSubclass(observation([1])),
    ]
    for inputs in malformed:
        refuses(execute, inputs, "invalid_command")
    inputs = observation([1])
    inputs["extra"] = "\ud800"
    refuses(execute, inputs, "invalid_utf8")
    inputs = observation([1])
    inputs["input"]["sources"].append(inputs)
    refuses(execute, inputs, "invalid_command")


def test_declaration_validates_and_detaches_existing_schemas_without_source_access():
    code = {"source": {"workspace": "absent", "object": "absent"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = norm.norm_definition(code)
    validate_record("Definition", body)
    ports = {port["id"]: port for port in body["ports"]}
    assert set(ports) == {"input", "run", "value"}
    assert ports["input"] == node_library.node_definition(code, "length")["ports"][0]
    assert ports["value"] == math_nodes.math_definition(code, "add")["ports"][-1]
    assert ports["run"] == {"id": "run", "direction": "in", "type": {"type": "null"},
                            "cardinality": "one", "mode": "action"}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_norm"}
    untouched = deepcopy(body)
    ports["input"]["type"]["properties"]["kind"]["const"] = "changed"
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["state"]["initial"]["changed"] = True
    assert norm.norm_definition(code) == untouched and code == original
    for invalid in (None, {}, {**code, "sha256": "bad"}, {**code, "extra": True}, {**code, "entrypoint": 1},
                    {**code, "entrypoint": ""}, DictSubclass(code)):
        refuses(norm.norm_definition, invalid, "invalid_command")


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


def graph(runtime, literal="[3,4]"):
    root = command(runtime, "composition.create", {"name": "Measurement summary"})["composition"]
    definitions = {
        "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
        "decode": publish(runtime, root, node_library, lambda code: node_library.node_definition(code, "decode_json")),
        "norm": publish(runtime, root, norm, norm.norm_definition),
        "compare": publish(runtime, root, math_nodes, lambda code: math_nodes.math_definition(code, "greater_than")),
    }
    nodes = edit(runtime, root, [add("text", definitions["text"], state={"text": literal}),
        add("decode", definitions["decode"]), add("norm", definitions["norm"]),
        add("compare", definitions["compare"], {"right": tagged(4)}),
        connect("text", "decode"), connect("decode", "norm"), connect("norm", "compare", "left")])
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


def persisted_body(runtime, ref):
    """Read original SQLite JSON bytes independently of Runtime inspection."""
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT body FROM objects WHERE id=?", (ref["object"],)).fetchone()[0]


@contextmanager
def norm_calls(*, all_leaves=False):
    calls = []
    previous = sys.getprofile()
    names = {"execute_norm"}
    if all_leaves:
        names.update({"text", "execute_decode_json", "execute_greater_than"})

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name in names:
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
        assert runtime.evaluate({"node": nodes["norm"], "port": "value"}) == {
            "value": tagged(5.0), "sources": upstream + [{"kind": "definition", **definitions["norm"]}]}
        with norm_calls(all_leaves=True) as preview_calls:
            decision = runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"]
        assert decision == tagged(True) and decision["value"] is True
        assert len(preview_calls) == 4 and all(path.startswith("capture:") for path in preview_calls)
        edit(runtime, root, [{"kind": "settings", "child": "compare", "settings": {"right": tagged(4)}}])
        assert rows(runtime) == {"objects": [], "executions": [], "revisions": []}
        original_request = request(runtime, nodes["norm"], "original")
        with norm_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert receipt["error"] is None and len(calls) == 1 and calls[0].startswith("capture:")
        original = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert original["status"] == "succeeded" and original["dispatch"] == "not_dispatched"
        assert original["definition"] == definitions["norm"]
        assert original["inputs"] == {"input": {"value": tagged([3, 4]), "sources": upstream}}
        closure = json.loads(persisted_body(runtime, original["closure"]))
        captured = closure["nodes"]
        assert captured[nodes["norm"]["object"]]["instance"]["definition"] == definitions["norm"]
        norm_code = captured[nodes["norm"]["object"]]["definition"]["implementation"]["code"]
        assert norm_code["sha256"] == hashlib.sha256(Path(norm.__file__).read_bytes()).hexdigest()
        assert norm_code["artifact_sha256"] == runtime.describe()["artifact_sha256"]
        assert norm_code["entrypoint"] == "execute_norm"
        assert runtime.read({"kind": "capture", "capture": norm_code["source"]})["value"] == {
            "kind": "text", "value": Path(norm.__file__).read_bytes().decode("utf-8")}
        bindings = captured[root["object"]]["definition"]["implementation"]["bindings"]
        assert bindings == [connect("text", "decode")["binding"],
                            connect("decode", "norm")["binding"],
                            connect("norm", "compare", "left")["binding"]]
        retained = saved(runtime, receipt)
        assert retained == original["outputs"]["value"] and retained["value"] == tagged(5.0)
        assert type(retained["value"]["value"]) is float
        assert len(rows(runtime)["executions"]) == 1
        body = persisted_body(runtime, receipt["refs"]["execution"])
        closure_body = persisted_body(runtime, original["closure"])
        assert json.loads(body) == original
        change_text(runtime, nodes["text"], "[0,0]")
        baseline = rows(runtime)
        preview = runtime.evaluate({"node": nodes["norm"], "port": "value"})
        assert preview["value"] == tagged(0.0) and type(preview["value"]["value"]) is float
        decision = runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"]
        assert decision == tagged(False) and decision["value"] is False
        assert rows(runtime) == baseline
        fresh_request = request(runtime, nodes["norm"], "fresh")
        with norm_calls() as calls:
            fresh = runtime.invoke(fresh_request)
        assert fresh["error"] is None and len(calls) == 1
        new_saved = saved(runtime, fresh)
        assert new_saved["value"] == tagged(0.0) and type(new_saved["value"]["value"]) is float
        fresh_body = runtime.inspect(fresh["refs"]["execution"])["body"]
        assert fresh_body["inputs"] == {"input": {
            "value": tagged([0, 0]), "sources": preview["sources"][:-1]}}
        assert fresh_body["definition"] == definitions["norm"]
        assert fresh_body["inputs"]["input"]["sources"][0]["revision"] != revision
        assert fresh_body["inputs"]["input"]["sources"][1:] == upstream[1:]
        assert upstream[0] not in new_saved["sources"]
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        assert persisted_body(runtime, receipt["refs"]["execution"]) == body
        assert persisted_body(runtime, original["closure"]) == closure_body
        assert len(rows(runtime)["executions"]) == 2
        fresh_bytes = persisted_body(runtime, fresh["refs"]["execution"])
        baseline = rows(runtime)
    with open_workspace(workspace) as runtime:
        with norm_calls(all_leaves=True) as calls:
            assert runtime.invoke(original_request) == receipt
            assert runtime.invoke(fresh_request) == fresh
        assert calls == [] and rows(runtime) == baseline
        with norm_calls(all_leaves=True) as reads:
            assert saved(runtime, receipt) == retained and saved(runtime, fresh) == new_saved
        assert reads == []
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        assert persisted_body(runtime, receipt["refs"]["execution"]) == body
        assert persisted_body(runtime, original["closure"]) == closure_body
        assert runtime.inspect(fresh["refs"]["execution"])["body"] == fresh_body
        assert persisted_body(runtime, fresh["refs"]["execution"]) == fresh_bytes
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(False)
        retained["value"]["value"] = -100
        retained["sources"].clear()
        assert saved(runtime, receipt) == original["outputs"]["value"]


@pytest.mark.parametrize("literal,error", [
    ('[1,2,"private-payload"]', "invalid_selection"),
    ("[" + ",".join(["0"] * 1025) + "]", "size_limit"),
    ("[1e308,1e308,1e308,1e308]", "invalid_result"),
])
def test_semantic_failure_retains_no_output_and_correction_keeps_failed_evidence(tmp_path, literal, error):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        _, nodes, definitions = graph(runtime, literal)
        assert runtime.evaluate({"node": nodes["norm"], "port": "value"})["error"]["code"] == error
        assert rows(runtime)["executions"] == []
        failed_request = request(runtime, nodes["norm"], "failed")
        with norm_calls() as calls:
            receipt = runtime.invoke(failed_request)
        assert len(calls) == 1
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["dispatch"] == "not_dispatched"
        assert failed["error"] == {"code": error, "message": "Numeric norm rejected: " + error,
                                   "refs": [], "evidence": []}
        assert failed["inputs"]["input"]["value"] == tagged(json.loads(literal))
        assert failed["definition"] == definitions["norm"]
        failed_bytes = persisted_body(runtime, receipt["refs"]["execution"])
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change_text(runtime, nodes["text"], "[3,4]")
        with norm_calls(all_leaves=True) as calls:
            assert runtime.invoke(failed_request) == receipt
        assert calls == []
        corrected_request = request(runtime, nodes["norm"], "corrected")
        with norm_calls() as calls:
            corrected = runtime.invoke(corrected_request)
        assert len(calls) == 1
        assert corrected["error"] is None and saved(runtime, corrected)["value"] == tagged(5.0)
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(True)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert len(rows(runtime)["executions"]) == 2
        baseline = rows(runtime)
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert persisted_body(runtime, receipt["refs"]["execution"]) == failed_bytes
        with norm_calls(all_leaves=True) as calls:
            assert saved(runtime, corrected)["value"] == tagged(5.0)
            assert runtime.invoke(failed_request) == receipt
            assert runtime.invoke(corrected_request) == corrected
        assert calls == [] and rows(runtime) == baseline


def test_pre_admission_wrong_tag_missing_input_and_runtime_budget_create_no_occurrence(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root, nodes, definitions = graph(runtime)
        unbound = edit(runtime, root, [add("unbound", definitions["norm"])])["unbound"]
        cases = [(unbound, {}, "missing_port"),
                 (nodes["norm"], {"input": {"kind": "text", "value": "private-payload"}}, "invalid_command"),
                 (nodes["norm"], {"input": tagged(["x" * 1048576])}, "size_limit")]
        baseline = rows(runtime)
        for index, (node, inputs, error) in enumerate(cases):
            with norm_calls() as calls:
                refused = runtime.invoke(request(runtime, node, "refused-" + str(index), inputs))
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == error and "private-payload" not in str(refused)
            assert calls == [] and rows(runtime) == baseline
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
                                               "retained_bytes": 1048576, "deadline_ms": 30000}


def test_publication_refuses_source_digest_and_artifact_mismatch(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        _, _, definitions = graph(runtime)
        body = runtime.inspect(definitions["norm"]["ref"])["body"]
        baseline = rows(runtime)
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            invalid = deepcopy(body)
            invalid["implementation"]["code"][field] = "0" * 64
            refused = runtime.invoke({"id": field, "op": "definition.put", "args": {"body": invalid}})
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
            assert rows(runtime) == baseline


def _installed_graph_example():
    import hashlib
    import importlib
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from uuid import uuid4

    from plaina.definitions import text_definition
    from plaina import math_nodes, node_library, numeric_norm
    from plaina.runtime import open_workspace


    def accepted(runtime, operation, args):
        receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
        assert receipt["error"] is None, receipt
        return receipt["refs"]


    def publish(runtime, module, factory):
        data = Path(module.__file__).read_bytes()
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact, "Use an installed wheel"
        code = {"source": runtime.sources.retain(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}
        ref = accepted(runtime, "definition.put", {"body": factory(code)})["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


    with TemporaryDirectory() as directory:
        with open_workspace(directory) as runtime:
            definitions = {
                "text": publish(runtime, importlib.import_module("plaina.text"), text_definition),
                "decode": publish(runtime, node_library,
                    lambda code: node_library.node_definition(code, "decode_json")),
                "norm": publish(runtime, numeric_norm, numeric_norm.norm_definition),
                "compare": publish(runtime, math_nodes,
                    lambda code: math_nodes.math_definition(code, "greater_than")),
            }
            root = accepted(runtime, "composition.create", {"name": "Measurements"})["composition"]
            children = [{"key": key, "definition": definition, "settings": {}}
                        for key, definition in definitions.items()]
            children[0]["initial_state"] = {"text": "[3,4]"}
            children[-1]["settings"] = {"right": {"kind": "json", "value": 4}}
            edits = [{"kind": "add", "child": child} for child in children]
            for source, target, port in (("text", "decode", "input"),
                    ("decode", "norm", "input"), ("norm", "compare", "left")):
                edits.append({"kind": "connect", "binding": {
                    "source": {"child": source, "port": "value"},
                    "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
            nodes = accepted(runtime, "graph.edit", {"composition": root,
                "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
            assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == {
                "kind": "json", "value": True}
            request = {"id": "retain-norm", "op": "execution.submit", "args": {
                "target": {"node": nodes["norm"], "port": "run"}, "inputs": {}, "parent": None,
                "expected_definition": definitions["norm"]["revision"]}}
            receipt = runtime.invoke(request)
            assert receipt["error"] is None
            output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                              "port": "value"}
            original = runtime.read(output_request)
            assert original["value"] == {"kind": "json", "value": 5.0}
            accepted(runtime, "state.compare_set", {"instance": nodes["text"],
                "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
                "value": {"text": "[0,0]"}})
            assert runtime.evaluate({"node": nodes["norm"], "port": "value"})["value"] == {
                "kind": "json", "value": 0.0}
            fresh = runtime.invoke({**request, "id": "retain-fresh-norm"})
            assert fresh["error"] is None
        with open_workspace(directory) as runtime:
            assert runtime.invoke(request) == receipt
            assert runtime.read(output_request) == original
            assert runtime.read({**output_request, "execution": fresh["refs"]["execution"]})["value"] == {
                "kind": "json", "value": 0.0}


def test_documented_installed_graph():
    guide = ROOT / "docs/numeric-norm.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    assert example == dedent(getsource(_installed_graph_example).split("\n", 1)[1])
    _installed_graph_example()
