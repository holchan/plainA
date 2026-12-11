"""Directional rounding through installed retained code and durable boundaries."""

from contextlib import closing, contextmanager
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
import hashlib
import importlib
import json
from pathlib import Path
import sqlite3
import sys

import pytest

from plaina import math_nodes, math_unary
from plaina.api import ApiError
from plaina.math_unary import ceil_number, floor_number, unary_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore
from test_runtime import add, binding, command, edit, page, port, put, saved


ROOT = Path(__file__).resolve().parents[1]
OPERATIONS = [("floor", floor_number, math_unary.execute_floor),
              ("ceil", ceil_number, math_unary.execute_ceil)]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def tagged(value):
    return {"kind": "json", "value": value}


def observations(value, sources=None):
    return {"input": {"value": tagged(value), "sources": sources or []}}


@pytest.fixture(autouse=True)
def installed_candidate():
    for name in ("math_unary", "math_nodes", "runtime", "definitions", "serialization", "sources"):
        installed = Path(importlib.import_module("plaina." + name).__file__).resolve()
        candidate = ROOT / "src/plaina" / (name + ".py")
        assert not installed.is_relative_to(ROOT / "src"), "Use an isolated installed wheel"
        assert installed.read_bytes() == candidate.read_bytes()


@pytest.mark.parametrize("operation,function,execute", OPERATIONS)
@pytest.mark.parametrize("value,lower,upper", [
    (3.5, 3, 4), (-3.5, -4, -3), (2.0, 2, 2), (-2.0, -2, -2),
    (0.0, 0, 0), (-0.0, 0, 0), (9007199254740993, 9007199254740993, 9007199254740993),
    (10**400 + 1, 10**400 + 1, 10**400 + 1),
    (-(10**400 + 1), -(10**400 + 1), -(10**400 + 1)),
    (sys.float_info.max, (2**53 - 1) * 2**971, (2**53 - 1) * 2**971),
    (-sys.float_info.max, -(2**53 - 1) * 2**971, -(2**53 - 1) * 2**971),
    (5e-324, 0, 1), (-5e-324, -1, 0),
])
def test_literal_direction_precision_and_builtin_integer(operation, function, execute, value, lower, upper):
    expected = lower if operation == "floor" else upper
    supplied = observations(value)
    before = deepcopy(supplied)
    direct = function(value)
    retained = execute(None, supplied)
    assert direct == expected and type(direct) is int
    assert retained == {"value": tagged(expected)}
    assert type(retained["value"]["value"]) is int
    assert supplied == before


class IntegerSubclass(int):
    pass


class FloatSubclass(float):
    pass


@pytest.mark.parametrize("operation,function,execute", OPERATIONS)
@pytest.mark.parametrize("invalid", [True, False, None, "private-number", [], {},
    Decimal("3.5"), Fraction(7, 2), IntegerSubclass(3), FloatSubclass(3.5),
    float("nan"), float("inf"), float("-inf")])
def test_no_coercion_subclasses_or_nonfinite_fallback(operation, function, execute, invalid):
    for invoke in (lambda: function(invalid), lambda: execute(None, observations(invalid))):
        with pytest.raises(ApiError) as caught:
            invoke()
        assert caught.value.error == {"code": "invalid_command",
            "message": "Unary numeric input is not bounded JSON" if type(invalid) not in
                (bool, type(None), str, list, dict) else "value must be a built-in integer or float",
            "refs": [], "evidence": []}


@pytest.mark.parametrize("operation,function,execute", OPERATIONS)
def test_inclusive_complete_request_bytes_depth_values_and_number_conversion(operation, function, execute):
    # Independently measure compact UTF-8, including the complete Observation envelope.
    request = observations(3.5, [""])
    overhead = len(json.dumps(request, separators=(",", ":")).encode())
    request["input"]["sources"] = ["x" * (65536 - overhead)]
    assert len(encode_json(request, limits=LIMITS)) == 65536
    assert execute(None, request)["value"] == tagged(3 if operation == "floor" else 4)
    request["input"]["sources"][0] += "x"
    with pytest.raises(ApiError) as caught:
        execute(None, request)
    assert caught.value.error["code"] == "size_limit"
    # The envelope has 11 value occurrences; each source adds one.
    for count, succeeds in ((16373, True), (16374, False)):
        request = observations(2, [0] * count)
        if succeeds:
            assert execute(None, request) == {"value": tagged(2)}
        else:
            with pytest.raises(ApiError) as caught:
                execute(None, request)
            assert caught.value.error["code"] == "size_limit"
    for levels, succeeds in ((14, True), (15, False)):
        nested = None
        for _ in range(levels):
            nested = [nested]
        request = observations(2, nested)
        if succeeds:
            assert execute(None, request) == {"value": tagged(2)}
        else:
            with pytest.raises(ApiError) as caught:
                execute(None, request)
            assert caught.value.error["code"] == "size_limit"
    digits = sys.get_int_max_str_digits()
    assert digits > 0, "Keep the configured Python number-conversion guard"
    largest = 10**digits - 1
    for value in (largest, -largest):
        assert function(value) == value and type(function(value)) is int
        assert execute(None, observations(value)) == {"value": tagged(value)}
    for value in (10**digits, -(10**digits), 1 << 262145):
        for invoke in (lambda: function(value), lambda: execute(None, observations(value))):
            with pytest.raises(ApiError) as caught:
                invoke()
            assert caught.value.error["code"] == "size_limit"
    # Existing direct helpers keep their unbounded integer contract.
    assert math_unary.absolute(-(10**digits)) == 10**digits
    assert math_unary.negate(-(10**digits)) == 10**digits


@pytest.mark.parametrize("operation,function,execute", OPERATIONS)
@pytest.mark.parametrize("change", [
    lambda x: x.pop("input"), lambda x: x.update(extra=None),
    lambda x: x.update(input=tagged(3)), lambda x: x["input"].update(sources=()),
    lambda x: x["input"]["value"].update(kind="text"),
    lambda x: x["input"]["value"].update(extra=True),
])
def test_malformed_complete_requests(operation, function, execute, change):
    supplied = observations(3.5)
    change(supplied)
    with pytest.raises(ApiError) as caught:
        execute(None, supplied)
    assert caught.value.error["code"] == "invalid_command"


def test_detached_declarations_preserve_numeric_contract_and_order():
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    before = deepcopy(code)
    legacy = unary_definition(code, "absolute")
    for operation in ("floor", "ceil"):
        first = unary_definition(code, operation)
        second = unary_definition(code, operation)
        assert code == before
        assert first["ports"] == legacy["ports"]
        assert first["defaults"] == {}
        assert first["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert first["execution"] == {"behavior": "pure", "effects": []}
        assert first["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
        first["ports"][1]["type"]["properties"]["value"] = {}
        first["implementation"]["code"]["source"]["object"] = "changed"
        assert second["ports"] == legacy["ports"] and second["implementation"]["code"]["source"] == code["source"]
    for unsupported in ("round", "ceiling", None, [], True):
        with pytest.raises(ApiError) as caught:
            unary_definition(code, unsupported)
        assert caught.value.error["code"] == "invalid_declaration"


def snapshot(runtime):
    """Read every table independently, without Runtime's derived views."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return [json.loads(row[0]) for row in db.execute("SELECT body FROM objects WHERE kind='execution' ORDER BY id")]


def assert_refusal_records(runtime, before, supplied, receipt, registered=True):
    """Only an admitted command's fingerprint and refusal receipt may be added."""
    expected = deepcopy(before)
    if registered:
        wire = json.dumps(supplied, ensure_ascii=False, allow_nan=False,
                          sort_keys=True, separators=(",", ":")).encode("utf-8")
        fingerprint = hashlib.sha256(wire).hexdigest()
        expected["commands"].append((supplied["id"], fingerprint))
        body = json.dumps(receipt, ensure_ascii=False, allow_nan=False,
                          sort_keys=True, separators=(",", ":")).encode("utf-8")
        expected["receipts"].append((supplied["id"], fingerprint, body))
        for name in ("commands", "receipts"):
            expected[name].sort(key=repr)
    assert snapshot(runtime) == expected
    after = snapshot(runtime)
    with leaf_calls() as calls:
        assert runtime.invoke(supplied) == receipt
    assert calls == [] and snapshot(runtime) == after


@contextmanager
def leaf_calls():
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name in {
                "execute", "execute_floor", "execute_ceil", "execute_divide",
                "execute_multiply", "execute_greater_equal"}:
            calls.append(frame.f_code.co_name)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def capture_code(runtime, root, path):
    data = path.read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"}


PRODUCER = '''def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    value = state["value"]["value"]
    sources = list(state["sources"])
    for capture in value["captures"]:
        sources.extend(context.runtime.read({"kind": "capture", "capture": capture})["sources"])
    return {"value": {"value": {"kind": "json", "value": value["number"]}, "sources": sources}}
'''

SINK = '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    Path(path).write_text(str(inputs["input"]["value"]) + inputs["source"]["value"]["value"], encoding="utf-8")
    return {"value": inputs["input"]}
'''


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        assert runtime.describe()["artifact_sha256"] is not None
        root = page(runtime)
        paths = {"unary": Path(math_unary.__file__).resolve(), "math": Path(math_nodes.__file__).resolve()}
        for name, text in (("producer", PRODUCER), ("sink", SINK)):
            paths[name] = tmp_path / (name + ".py")
            paths[name].write_text(text, encoding="utf-8")
        code = {name: capture_code(runtime, root, path) for name, path in paths.items()}
        schema = unary_definition(code["unary"], "floor")["ports"][1]["type"]
        producer = put(runtime, {"ports": [port("value", schema=schema)], "defaults": {},
            "state": {"schema": {"type": "object", "required": ["number", "captures"],
                "additionalProperties": False, "properties": {"number": {},
                    "captures": {"type": "array", "items": {"type": "object"}}}},
                "initial": {"number": 7, "captures": []}},
            "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "python", "code": code["producer"]}})
        definitions = {"producer": producer}
        for operation in ("floor", "ceil"):
            definitions[operation] = put(runtime, unary_definition(code["unary"], operation))
        for operation in ("divide", "multiply", "greater_equal"):
            definitions[operation] = put(runtime, math_nodes.math_definition(code["math"], operation))
        sink_definition = {"ports": [port("run", "in", action=True), port("input", "in", schema=schema),
            port("source", "in", schema={"type": "object", "required": ["kind", "value"],
                "additionalProperties": False, "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}),
            port("value", schema=schema)], "defaults": {},
            "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
            "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "implementation": {"kind": "python", "code": code["sink"]}}
        definitions["sink"] = put(runtime, sink_definition)
        # A retained ordinary source producer connects the actual candidate source to the sink.
        source_path = tmp_path / "source_value.py"
        source_path.write_text('def source_value(context, inputs):\n    return {"value": context.runtime.read({"kind": "capture", "capture": context.runtime.inspect(context.instance)["body"]["settings"]["capture"]})}\n', encoding="utf-8")
        paths["source"] = source_path
        source_code = capture_code(runtime, root, source_path)
        source_code["entrypoint"] = "source_value"
        source_definition = deepcopy(sink_definition)
        source_definition["ports"] = [port("value", schema=sink_definition["ports"][2]["type"])]
        source_definition["execution"] = {"behavior": "pure", "effects": []}
        source_definition["implementation"]["code"] = source_code
        definitions["source"] = put(runtime, source_definition)
        sink = tmp_path / "sink.txt"
        sink.write_bytes(b"scratch preimage\r\n")
        refs = edit(runtime, root, [add("producer", producer), add("divide", definitions["divide"], {"right": tagged(2)}),
            add("source", definitions["source"], {"capture": code["unary"]["source"]}),
            binding(("producer", "value"), ("divide", "left"))])["refs"]
        for operation in ("floor", "ceil"):
            refs.update(edit(runtime, root, [add(operation, definitions[operation]),
                add(operation + "_multiply", definitions["multiply"], {"right": tagged(10)}),
                add(operation + "_compare", definitions["greater_equal"], {"right": tagged(35)}),
                add(operation + "_sink", definitions["sink"], {"path": str(sink)}),
                binding(("divide", "value"), (operation, "input")),
                binding((operation, "value"), (operation + "_multiply", "left")),
                binding((operation + "_multiply", "value"), (operation + "_compare", "left")),
                binding((operation + "_multiply", "value"), (operation + "_sink", "input")),
                binding(("source", "value"), (operation + "_sink", "source"))])["refs"])
        assert occurrences(runtime) == []
        yield runtime, root, refs, definitions, code, paths, sink


def request(runtime, node, identity, supplied=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": supplied or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def revise(runtime, producer, number, captures=None):
    command(runtime, "state.compare_set", {"instance": producer,
        "expected_revision": runtime.inspect(producer)["body"]["state_revision"],
        "value": {"number": number, "captures": captures or []}})
    return runtime.inspect(producer)["body"]["state_revision"]


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def preview_without_writes(runtime, refs, expected):
    before = snapshot(runtime)
    for _ in range(2):
        for name, value in expected.items():
            observed = evaluate(runtime, refs[name])
            assert observed["value"] == tagged(value)
            assert type(observed["value"]["value"]) is type(value)
    assert snapshot(runtime) == before


def assert_original_code(runtime, receipt, declaration, code):
    body = runtime.inspect(receipt["refs"]["execution"])["body"]
    closure = runtime.inspect(body["closure"])["body"]
    node = closure["nodes"][body["target"]["node"]["object"]]
    assert body["definition"] == declaration
    assert node["definition"]["implementation"]["code"] == code
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        assert json.loads(db.execute("SELECT body FROM objects WHERE id=?", (receipt["refs"]["execution"]["object"],)).fetchone()[0]) == body
        retained, = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?", (code["sha256"], code["artifact_sha256"])).fetchone()
    assert hashlib.sha256(retained).hexdigest() == code["sha256"]
    return body


def test_typed_divide_rounding_consumers_revisions_and_reopen(host):
    runtime, root, refs, definitions, code, paths, sink = host
    preimages = {path: path.read_bytes() for path in [*paths.values(), sink]}
    preview_without_writes(runtime, refs, {"divide": 3.5, "floor": 3, "ceil": 4,
        "floor_multiply": 30, "ceil_multiply": 40, "floor_compare": False, "ceil_compare": True})
    originals = []
    for operation, expected in (("floor", 3), ("ceil", 4)):
        consumed = evaluate(runtime, refs["divide"])
        assert consumed == {"value": tagged(3.5), "sources": [
            {"kind": "state", "ref": refs["producer"], "revision": "s0"},
            {"kind": "definition", **definitions["producer"]},
            {"kind": "definition", **definitions["divide"]}]}
        original_request = request(runtime, refs[operation], operation + "-original")
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        body = assert_original_code(runtime, receipt, definitions[operation],
            {**code["unary"], "entrypoint": "execute_" + operation})
        assert body["status"] == "succeeded" and body["dispatch"] == "not_dispatched"
        assert body["inputs"] == {"input": consumed}
        output = saved(runtime, receipt)
        assert output == {"value": tagged(expected), "sources": [*consumed["sources"], {"kind": "definition", **definitions[operation]}]}
        assert type(output["value"]["value"]) is int
        originals.append((original_request, receipt, body, output))
        assert len(occurrences(runtime)) == len(originals)
    revision = revise(runtime, refs["producer"], -7)
    assert revision != "s0"
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        stored_revision, = db.execute("SELECT revision FROM cells WHERE object_id=? AND kind='state'",
                                     (refs["producer"]["object"],)).fetchone()
    assert revision == stored_revision
    preview_without_writes(runtime, refs, {"divide": -3.5, "floor": -4, "ceil": -3,
        "floor_multiply": -40, "ceil_multiply": -30, "floor_compare": False, "ceil_compare": False})
    for operation, expected in (("floor", -4), ("ceil", -3)):
        receipt = runtime.invoke(request(runtime, refs[operation], operation + "-negative"))
        body = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert body["status"] == "succeeded" and body["inputs"]["input"]["value"] == tagged(-3.5)
        assert body["inputs"]["input"]["sources"][0] == {"kind": "state", "ref": refs["producer"], "revision": revision}
        assert saved(runtime, receipt)["value"] == tagged(expected)
        assert type(saved(runtime, receipt)["value"]["value"]) is int
    assert len(occurrences(runtime)) == 4
    assert all(body["target"]["node"] in (refs["floor"], refs["ceil"]) for body in occurrences(runtime))
    assert all(path.read_bytes() == data for path, data in preimages.items())
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        before = snapshot(reopened)
        with leaf_calls() as calls:
            for original_request, receipt, body, output in originals:
                assert saved(reopened, receipt) == output
                assert reopened.inspect(receipt["refs"]["execution"])["body"] == body
                assert reopened.invoke(original_request) == receipt
                conflicting = deepcopy(original_request)
                conflicting["args"]["inputs"] = {"input": tagged(99)}
                assert reopened.invoke(conflicting)["error"]["code"] == "command_conflict"
        assert calls == [] and snapshot(reopened) == before
        assert all(path.read_bytes() == data for path, data in preimages.items())


@pytest.mark.parametrize("operation", ["floor", "ceil"])
def test_real_bad_producer_and_pre_admission_inputs_recover(host, operation):
    runtime, root, refs, definitions, code, paths, sink = host
    node = edit(runtime, root, [add("unbound", definitions[operation])])["refs"]["unbound"]
    for index, (supplied, error) in enumerate((({}, "missing_port"), ({"input": tagged(True)}, "invalid_command"),
            ({"input": {"kind": "text", "value": "private-number"}}, "invalid_command"),
            ({"input": tagged(None)}, "invalid_command"), ({"input": tagged(float("inf"))}, "invalid_command"))):
        before = snapshot(runtime)
        supplied_request = request(runtime, node, "bad-" + str(index), supplied)
        with leaf_calls() as calls:
            receipt = runtime.invoke(supplied_request)
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == error and calls == []
        assert_refusal_records(runtime, before, supplied_request, receipt, registered=index != 4)
    # A real typed producer violates its numeric output; output validation refuses it.
    for invalid in (True, None, "private-number"):
        revise(runtime, refs["producer"], invalid)
        before = snapshot(runtime)
        for _ in range(2):
            assert evaluate(runtime, refs[operation])["error"]["code"] == "invalid_result"
        assert snapshot(runtime) == before
        supplied_request = request(runtime, refs[operation], "bad-producer-" + str(invalid))
        receipt = runtime.invoke(supplied_request)
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == "invalid_result"
        assert receipt["refs"] == {}
        assert_refusal_records(runtime, before, supplied_request, receipt)
        assert "private-number" not in str(receipt["error"])
    revise(runtime, refs["producer"], 7)
    corrected = runtime.invoke(request(runtime, refs[operation], "corrected-producer"))
    assert saved(runtime, corrected)["value"] == tagged(3 if operation == "floor" else 4)
    assert len(occurrences(runtime)) == 1 and sink.read_bytes() == b"scratch preimage\r\n"


@pytest.mark.parametrize("operation", ["floor", "ceil"])
def test_actual_capture_evidence_budget_failure_and_fresh_correction(host, operation):
    runtime, root, refs, definitions, code, paths, sink = host
    # Real captures, not invented Sources or a weakened numeric schema. Each
    # selection retains distinct evidence from the same actual file.
    file = command(runtime, "file.create", {"owner": root, "relative_path": "evidence.txt",
        "content": "x" * 320, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    captures = [command(runtime, "source.capture", {"file": file,
        "selection": {"start": i, "end": i + 1}})["refs"]["capture"] for i in range(320)]
    evidence = [runtime.read({"kind": "capture", "capture": capture})["sources"][0] for capture in captures]
    revision = revise(runtime, refs["producer"], 7, captures)
    # Feed the ordinary typed numeric producer directly to isolate this leaf's
    # complete-Observation limit from Divide's behavior.
    node = edit(runtime, root, [add("bounded", definitions[operation]),
        binding(("producer", "value"), ("bounded", "input"))])["refs"]["bounded"]
    expected_input = {"value": tagged(7), "sources": [
        {"kind": "state", "ref": refs["producer"], "revision": revision},
        *evidence, {"kind": "definition", **definitions["producer"]}]}
    assert len(json.dumps({"input": expected_input}, separators=(",", ":")).encode()) > 65536
    before = snapshot(runtime)
    for _ in range(2):
        assert evaluate(runtime, node)["error"]["code"] == "size_limit"
    assert snapshot(runtime) == before and occurrences(runtime) == []
    accepted_request = request(runtime, node, "accepted-budget-failure")
    failed = runtime.invoke(accepted_request)
    assert failed["disposition"] == "accepted" and failed["error"] is None
    body = assert_original_code(runtime, failed, definitions[operation],
        {**code["unary"], "entrypoint": "execute_" + operation})
    assert body["status"] == "failed" and body["outputs"] is None
    assert body["dispatch"] == "not_dispatched"
    assert body["inputs"] == {"input": expected_input}
    assert body["error"] == {"code": "size_limit", "message": "Unary numeric input is not bounded JSON", "refs": [], "evidence": []}
    assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
    revise(runtime, refs["producer"], -3.5)
    corrected_request = request(runtime, node, "corrected-budget")
    corrected = runtime.invoke(corrected_request)
    expected = -4 if operation == "floor" else -3
    assert saved(runtime, corrected)["value"] == tagged(expected)
    assert runtime.inspect(corrected["refs"]["execution"])["body"]["status"] == "succeeded"
    assert len(occurrences(runtime)) == 2
    assert runtime.inspect(failed["refs"]["execution"])["body"] == body
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        before = snapshot(reopened)
        with leaf_calls() as calls:
            assert reopened.invoke(accepted_request) == failed
            assert reopened.invoke(corrected_request) == corrected
            assert reopened.inspect(failed["refs"]["execution"])["body"] == body
            assert saved(reopened, failed)["error"]["code"] == "execution_unsuccessful"
            assert saved(reopened, corrected)["value"] == tagged(expected)
        assert calls == [] and snapshot(reopened) == before
        assert sink.read_bytes() == b"scratch preimage\r\n"


@pytest.mark.parametrize("operation", ["floor", "ceil"])
@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_publication_refuses_wrong_digest_or_artifact(host, operation, field, error):
    runtime, root, refs, definitions, code, paths, sink = host
    declaration = unary_definition(code["unary"], operation)
    declaration["implementation"]["code"][field] = "0" * 64
    before = snapshot(runtime)
    supplied_request = {"id": "bad-code", "op": "definition.put", "args": {"body": declaration}}
    receipt = runtime.invoke(supplied_request)
    assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
    assert_refusal_records(runtime, before, supplied_request, receipt)
    assert occurrences(runtime) == []
