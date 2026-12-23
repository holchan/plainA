"""Independent numeric oracles and real installed-workspace retention checks."""

from contextlib import closing, contextmanager
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
import hashlib
import importlib
import importlib.metadata
from inspect import getsource
import json
import math
from pathlib import Path
import sqlite3
import sys
from textwrap import dedent
from uuid import uuid4

import pytest

from plaina.api import ApiError, validate_record, validate_schema
from plaina.definitions import text_definition
from plaina import math_nodes, node_library
from plaina.numeric_median import median_value
import plaina.numeric_percentile as percentile
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
ROOT = Path(__file__).resolve().parents[1]


def tagged(value):
    return {"kind": "json", "value": value}


def observations(values, selector=95):
    return {name: {"value": tagged(value), "sources": []}
            for name, value in (("input", values), ("percentile", selector))}


def execute(inputs):
    return percentile.execute_percentile(None, inputs)


def refuses(function, argument, code):
    with pytest.raises(ApiError) as caught:
        function(argument)
    assert caught.value.error == {"code": code,
        "message": "Numeric percentile rejected: " + code, "refs": [], "evidence": []}


def select(request):
    return percentile.percentile_value(*request)


def test_literal_nearest_ranks_singletons_and_unchanged_even_median():
    values = [40, 10, 30, 20]
    for selector, expected in ((0, 10), (25, 10), (50, 20), (75, 30), (95, 40), (100, 40)):
        result = percentile.percentile_value(values, selector)
        assert result == expected and type(result) is int
        assert execute(observations(values, selector)) == {"value": tagged(expected)}
    assert values == [40, 10, 30, 20]
    assert median_value(values) == 25
    for selector in range(101):
        result = percentile.percentile_value([8.0], selector)
        assert result == 8.0 and type(result) is float
    # Non-quartile ranks discriminate ceiling from floor or interpolation.
    for selector, expected in ((1, 1), (33, 1), (34, 2), (66, 2), (67, 3), (99, 3)):
        assert percentile.percentile_value([3, 1, 2], selector) == expected


def test_stable_ties_exact_mixed_comparisons_and_huge_integer_selection():
    huge = 10**400
    cases = [([0.0, -0.0, 0], 50, -0.0), ([0.0, 0, -0.0], 50, 0),
             ([1, 1.0, 1], 50, 1.0),
             ([9007199254740993, 9007199254740992.0, 9007199254740994], 50, 9007199254740993),
             ([huge + 1, 1e308, huge], 100, huge + 1), ([-huge, -1e308, 0], 0, -huge)]
    for values, selector, expected in cases:
        original = values.copy()
        result = percentile.percentile_value(values, selector)
        retained = execute(observations(values, selector))["value"]["value"]
        for actual in (result, retained):
            assert actual == expected and type(actual) is type(expected)
            if type(expected) is float:
                assert math.copysign(1, actual) == math.copysign(1, expected)
        assert values == original


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


def test_invalid_selectors_and_all_later_members_fail_at_both_extreme_ranks():
    for selector in (True, False, 50.0, -1, 101, "95", None, IntSubclass(95)):
        refuses(select, ([1, 2], selector), "invalid_command")
    for selector in (0, 100):
        refuses(select, ([], selector), "invalid_selection")
        for values in (None, (1, 2), "private-payload", ListSubclass([1])):
            refuses(select, (values, selector), "invalid_command")
        for bad in (True, False, None, "private-payload", {}, [1], IntSubclass(1),
                    FloatSubclass(1), Decimal("1.5"), Fraction(3, 2), float("nan"),
                    float("inf"), float("-inf")):
            refuses(select, ([0, 1, bad], selector), "invalid_command")
        cycle = [0, 1]
        cycle.append(cycle)
        refuses(select, (cycle, selector), "invalid_command")
        refuses(select, ([0, {"later": "\ud800"}], selector), "invalid_utf8")
        refuses(select, ([0, {"later": float("inf")}], selector), "invalid_command")
        refuses(select, ([0, "x" * 65536], selector), "size_limit")


def test_combined_request_inclusive_count_byte_depth_and_value_limits():
    assert percentile.percentile_value(list(range(1024)), 100) == 1023
    refuses(select, ([0] * 1025, 0), "size_limit")
    # Both keys and the selector count toward the complete request's byte budget.
    payload = "é"
    request = {"values": [1, payload], "percentile": 100}
    padding = 65536 - len(encode_json(request, limits=LIMITS))
    payload += "x" * padding
    request["values"][1] = payload
    assert len(encode_json(request, limits=LIMITS)) == 65536
    refuses(select, ([1, payload], 100), "invalid_command")
    refuses(select, ([1, payload + "x"], 100), "size_limit")
    # Root, two keys, values list, 1, nested list, selector = seven values.
    values = [1, [0] * 16377]
    encode_json({"values": values, "percentile": 0}, limits=LIMITS)
    refuses(select, (values, 0), "invalid_command")
    values[1].append(0)
    refuses(select, (values, 0), "size_limit")
    deep = 1
    for _ in range(14):
        deep = [deep]
    encode_json({"values": [deep], "percentile": 100}, limits=LIMITS)
    refuses(select, ([deep], 100), "invalid_command")
    refuses(select, ([[deep]], 100), "size_limit")
    refuses(select, ([10**5000], 100), "size_limit")


def test_complete_abi_observations_validate_both_sources_and_remain_detached():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    inputs = observations([40, 10, 30, 20])
    inputs["percentile"]["sources"] = [source]
    source["revision"] += "x" * (65536 - len(encode_json(inputs, limits=LIMITS)))
    assert len(encode_json(inputs, limits=LIMITS)) == 65536
    original = deepcopy(inputs)
    result = execute(inputs)
    assert result == {"value": tagged(40)} and inputs == original
    source["revision"] += "x"
    refuses(execute, inputs, "size_limit")
    assert result == {"value": tagged(40)}
    for name in ("input", "percentile"):
        for later, error in (({}, "invalid_command"), ("\ud800", "invalid_utf8"),
                             (float("nan"), "invalid_command"), ([0] * 16384, "size_limit")):
            inputs = observations([1], 0)
            inputs[name]["sources"] = [later]
            refuses(execute, inputs, error)
        inputs = observations([1], 100)
        inputs[name]["sources"] = [{**source, "revision": "r", "encoding": "latin-1"}]
        refuses(execute, inputs, "invalid_command")
    malformed = [{}, {"input": observations([1])["input"]},
                 {**observations([1]), "extra": None}]
    for name in ("input", "percentile"):
        for bad in ({"value": tagged(1)}, {"value": {"kind": "text", "value": "private-payload"}, "sources": []},
                    {"value": {**tagged(1), "extra": None}, "sources": []}):
            malformed.append({**observations([1]), name: bad})
    for inputs in malformed:
        refuses(execute, inputs, "invalid_command")


def test_definition_detaches_code_and_matches_existing_public_port_contracts():
    code = {"source": {"workspace": "absent", "object": "absent"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = percentile.percentile_definition(code)
    validate_record("Definition", body)
    ports = {port["id"]: port for port in body["ports"]}
    assert set(ports) == {"input", "percentile", "run", "value"}
    assert ports["input"] == node_library.node_definition(code, "length")["ports"][0]
    assert ports["value"] == math_nodes.math_definition(code, "add")["ports"][-1]
    assert ports["run"] == {"id": "run", "direction": "in", "type": {"type": "null"},
                            "cardinality": "one", "mode": "action"}
    selector = ports["percentile"]
    assert {key: value for key, value in selector.items() if key != "type"} == {
        "id": "percentile", "direction": "in", "cardinality": "one", "mode": "value"}
    for value in (0, 95, 100):
        validate_schema(selector["type"], tagged(value))
    for value in (-1, 101, True, "95", 50.5):
        with pytest.raises(ApiError):
            validate_schema(selector["type"], tagged(value))
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_percentile"}
    untouched = deepcopy(body)
    ports["input"]["type"]["properties"]["kind"]["const"] = "changed"
    selector["type"]["properties"]["value"]["minimum"] = 99
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["state"]["initial"]["changed"] = True
    assert percentile.percentile_definition(code) == untouched and code == original


def command(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


def publish(runtime, root, module, factory):
    assert isinstance(runtime.sources, FileStore)
    data = Path(module.__file__).read_bytes()
    assert data == (ROOT / "src/plaina" / Path(module.__file__).name).read_bytes()
    assert not Path(module.__file__).resolve().is_relative_to(ROOT / "src")
    artifact = runtime.describe()["artifact_sha256"]
    distribution = importlib.metadata.distribution("plaina")
    direct = json.loads(distribution.read_text("direct_url.json"))
    assert artifact == direct["archive_info"]["hashes"]["sha256"]
    assert artifact, "Use the isolated installed candidate wheel"
    file = command(runtime, "file.create", {"owner": root, "relative_path": Path(module.__file__).name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["file"]
    capture = command(runtime, "source.capture", {"file": file})["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = command(runtime, "definition.put", {"body": factory(code)})["definition"]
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


def graph(runtime, literal="[40,10,30,20]", selector=95):
    root = command(runtime, "composition.create", {"name": "Tail measurements"})["composition"]
    definitions = {
        "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
        "decode": publish(runtime, root, node_library, lambda code: node_library.node_definition(code, "decode_json")),
        "percentile": publish(runtime, root, percentile, percentile.percentile_definition),
        "compare": publish(runtime, root, math_nodes, lambda code: math_nodes.math_definition(code, "greater_than")),
    }
    nodes = edit(runtime, root, [add("text", definitions["text"], state={"text": literal}),
        add("decode", definitions["decode"]), add("percentile", definitions["percentile"], {"percentile": tagged(selector)}),
        add("compare", definitions["compare"], {"right": tagged(35)}),
        connect("text", "decode"), connect("decode", "percentile"), connect("percentile", "compare", "left")])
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


@contextmanager
def percentile_calls():
    calls = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "percentile_value":
            calls.append(frame.f_code.co_filename)

    sys.setprofile(observe)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def change_text(runtime, node, literal):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": literal}})


def test_installed_graph_retains_exact_inputs_closure_revisions_and_replays_after_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, nodes, definitions = graph(runtime)
        assert rows(runtime) == []
        revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        upstream = [{"kind": "state", "ref": nodes["text"], "revision": revision},
                    {"kind": "definition", **definitions["text"]},
                    {"kind": "definition", **definitions["decode"]}]
        for _ in range(2):
            preview = runtime.evaluate({"node": nodes["percentile"], "port": "value"})
            assert preview == {"value": tagged(40), "sources": upstream + [{"kind": "definition", **definitions["percentile"]}]}
            assert type(preview["value"]["value"]) is int
            assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(True)
        change_text(runtime, nodes["text"], "[40,10,30,20]")
        # Setting the same state may advance its revision; capture the consumed one.
        upstream[0]["revision"] = runtime.inspect(nodes["text"])["body"]["state_revision"]
        edit(runtime, root, [{"kind": "settings", "child": "percentile", "settings": {"percentile": tagged(95)}}])
        assert rows(runtime) == []
        original_request = request(runtime, nodes["percentile"], "original")
        with percentile_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert receipt["error"] is None and len(calls) == 1 and calls[0].startswith("capture:")
        original = evidence(runtime, receipt)
        assert original["status"] == "succeeded" and original["dispatch"] == "not_dispatched"
        assert original["definition"] == definitions["percentile"]
        assert original["inputs"] == {"input": {"value": tagged([40, 10, 30, 20]), "sources": upstream},
                                      "percentile": {"value": tagged(95), "sources": []}}
        retained = saved(runtime, receipt)
        assert retained == original["outputs"]["value"] and retained["value"] == tagged(40)
        assert type(retained["value"]["value"]) is int
        assert len(rows(runtime)) == 1
        closure = runtime.inspect(original["closure"])["body"]
        captured = closure["nodes"][nodes["percentile"]["object"]]
        assert captured["definition"] == runtime.inspect(definitions["percentile"]["ref"])["body"]
        assert captured["instance"]["settings"] == {"percentile": tagged(95)}
        assert closure["nodes"][root["object"]]["definition"]["implementation"]["bindings"] == [
            connect("text", "decode")["binding"], connect("decode", "percentile")["binding"],
            connect("percentile", "compare", "left")["binding"]]
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            body = database.execute("SELECT body FROM objects WHERE id=?", (receipt["refs"]["execution"]["object"],)).fetchone()[0]
            assert json.loads(body) == original
        change_text(runtime, nodes["text"], "[4,1,3,2]")
        revised = runtime.inspect(nodes["text"])["body"]["state_revision"]
        edit(runtime, root, [{"kind": "settings", "child": "percentile", "settings": {"percentile": tagged(50)}}])
        baseline = rows(runtime)
        assert len(baseline) == 1
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(False)
        assert rows(runtime) == baseline
        fresh_request = request(runtime, nodes["percentile"], "fresh")
        fresh = runtime.invoke(fresh_request)
        assert fresh["error"] is None and saved(runtime, fresh)["value"] == tagged(2)
        new_saved = saved(runtime, fresh)
        assert type(new_saved["value"]["value"]) is int
        new_inputs = evidence(runtime, fresh)["inputs"]
        assert new_inputs["input"]["value"] == tagged([4, 1, 3, 2])
        assert new_inputs["input"]["sources"] == [{**upstream[0], "revision": revised}, *upstream[1:]]
        assert new_inputs["percentile"]["value"] == tagged(50)
        assert upstream[0] not in new_saved["sources"]
        assert evidence(runtime, receipt) == original and len(rows(runtime)) == 2
        baseline = rows(runtime)
    with open_workspace(workspace) as runtime:
        with percentile_calls() as calls:
            assert saved(runtime, receipt) == retained and saved(runtime, fresh) == new_saved
            assert runtime.invoke(original_request) == receipt
            assert runtime.invoke(fresh_request) == fresh
            assert evidence(runtime, receipt) == original
        assert calls == [] and rows(runtime) == baseline
        retained["value"]["value"] = -100
        retained["sources"].clear()
        assert saved(runtime, receipt) == original["outputs"]["value"]


def test_admitted_failure_is_retained_and_requires_fresh_command_after_correction(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        _, nodes, definitions = graph(runtime, "[1,true,3]")
        assert runtime.evaluate({"node": nodes["percentile"], "port": "value"})["error"]["code"] == "invalid_command"
        assert rows(runtime) == []
        failed_request = request(runtime, nodes["percentile"], "failed")
        receipt = runtime.invoke(failed_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = evidence(runtime, receipt)
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": "invalid_command", "message": "Numeric percentile rejected: invalid_command",
                                   "refs": [], "evidence": []}
        assert failed["inputs"]["input"]["value"] == tagged([1, True, 3])
        assert failed["definition"] == definitions["percentile"]
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change_text(runtime, nodes["text"], "[40,10,30,20]")
        with percentile_calls() as calls:
            assert runtime.invoke(failed_request) == receipt
        assert calls == [] and len(rows(runtime)) == 1
        corrected = runtime.invoke(request(runtime, nodes["percentile"], "corrected"))
        assert corrected["error"] is None and saved(runtime, corrected)["value"] == tagged(40)
        assert evidence(runtime, receipt) == failed and len(rows(runtime)) == 2
        baseline = rows(runtime)
    with open_workspace(workspace) as runtime:
        with percentile_calls() as calls:
            assert evidence(runtime, receipt) == failed
            assert saved(runtime, corrected)["value"] == tagged(40)
            assert runtime.invoke(failed_request) == receipt
        assert calls == [] and rows(runtime) == baseline


def test_missing_wrong_tag_and_runtime_budget_refuse_before_admission(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root, nodes, definitions = graph(runtime)
        unbound = edit(runtime, root, [add("unbound", definitions["percentile"])])["unbound"]
        cases = [(unbound, {"input": tagged([1])}, "missing_port"),
                 (unbound, {"percentile": tagged(95)}, "missing_port"),
                 (nodes["percentile"], {"input": {"kind": "text", "value": "private-payload"}}, "invalid_command"),
                 (nodes["percentile"], {"percentile": {"kind": "text", "value": "95"}}, "invalid_command"),
                 (nodes["percentile"], {"percentile": tagged(101)}, "invalid_command"),
                 (nodes["percentile"], {"input": tagged(["x" * 1048576])}, "size_limit")]
        baseline = rows(runtime)
        for index, (node, inputs, error) in enumerate(cases):
            with percentile_calls() as calls:
                refused = runtime.invoke(request(runtime, node, "refused-" + str(index), inputs))
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == error and "private-payload" not in str(refused)
            assert calls == [] and rows(runtime) == baseline
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
                                               "retained_bytes": 1048576, "deadline_ms": 30000}


def test_publication_refuses_digest_and_installed_artifact_mismatch(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        _, _, definitions = graph(runtime)
        body = runtime.inspect(definitions["percentile"]["ref"])["body"]
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            invalid = deepcopy(body)
            invalid["implementation"]["code"][field] = "0" * 64
            refused = runtime.invoke({"id": field, "op": "definition.put", "args": {"body": invalid}})
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
            assert rows(runtime) == []


def test_effectful_upstream_requires_activation_and_override_does_not_send_it(tmp_path):
    marker = tmp_path / "producer-effects.txt"
    marker.write_bytes(b"")
    source = b'''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["marker"]
    with Path(path).open("ab") as stream:
        stream.write(b"effect\\n")
    return {"value": {"kind": "text", "value": "[40,10,30,20]"}}
'''
    with open_workspace(tmp_path / "workspace") as runtime:
        root, nodes, _ = graph(runtime)
        code = {"source": runtime.sources.retain(source), "sha256": hashlib.sha256(source).hexdigest(),
                "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"}
        body = text_definition(code)
        body["implementation"]["code"]["entrypoint"] = "execute"
        body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
        ref = command(runtime, "definition.put", {"body": body})["definition"]
        definition = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
        edit(runtime, root, [{"kind": "adopt", "child": "text", "definition": definition},
                             {"kind": "settings", "child": "text", "settings": {"marker": str(marker)}}])
        assert runtime.evaluate({"node": nodes["percentile"], "port": "value"})["error"]["code"] == "activation_required"
        refused = runtime.invoke(request(runtime, nodes["percentile"], "implicit"))
        assert refused["disposition"] == "rejected" and refused["error"]["code"] == "activation_required"
        assert rows(runtime) == [] and marker.read_bytes() == b""
        receipt = runtime.invoke(request(runtime, nodes["percentile"], "supplied", {"input": tagged([40, 10, 30, 20])}))
        assert receipt["error"] is None and saved(runtime, receipt)["value"] == tagged(40)
        assert len(rows(runtime)) == 1 and marker.read_bytes() == b""
        produced = runtime.invoke(request(runtime, nodes["text"], "explicit-producer"))
        assert produced["error"] is None and evidence(runtime, produced)["status"] == "succeeded"
        assert marker.read_bytes() == b"effect\n" and len(rows(runtime)) == 2


@pytest.mark.parametrize("values,expected", [([0.0, -0.0, 0], -0.0), ([10**400 + 2, 10**400], 10**400)])
def test_saved_operand_type_precision_and_zero_sign_survive_reopen(tmp_path, values, expected):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        _, nodes, _ = graph(runtime, json.dumps(values), 50)
        receipt = runtime.invoke(request(runtime, nodes["percentile"], "numeric"))
        assert receipt["error"] is None
    with open_workspace(workspace) as runtime:
        result = saved(runtime, receipt)["value"]["value"]
        assert result == expected and type(result) is type(expected)
        if type(result) is float:
            assert math.copysign(1, result) == -1


def documented_abi_example():
    from plaina.numeric_percentile import execute_percentile

    assert execute_percentile(None, {
        "input": {"value": {"kind": "json", "value": [40,10,30,20]}, "sources": []},
        "percentile": {"value": {"kind": "json", "value": 95}, "sources": []},
    }) == {"value": {"kind": "json", "value": 40}}


def test_documented_abi_example():
    guide = ROOT / "docs/numeric-percentile.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    assert example == dedent(getsource(documented_abi_example).partition("\n")[2])
    documented_abi_example()
