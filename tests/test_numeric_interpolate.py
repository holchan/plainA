"""Literal range-mapping oracles and an isolated installed-wheel workspace journey."""

from contextlib import closing, contextmanager
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
import hashlib
import importlib
import inspect
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from textwrap import dedent
from types import SimpleNamespace
from uuid import uuid4

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def installed():
    """Build only in task-owned scratch; never install into dependency Python."""
    scratch_root = Path("C:/tmp") if os.name == "nt" else ROOT
    with tempfile.TemporaryDirectory(prefix="interpolation-", dir=scratch_root) as temporary:
        scratch = Path(temporary)
        source, target = scratch / "source", scratch / "target"
        shutil.copytree(ROOT / "src", source / "src",
                        ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
        for name in ("pyproject.toml", "README.md"):
            shutil.copyfile(ROOT / name, source / name)
        result = subprocess.run([sys.executable, "-B", "-c",
            "from setuptools.build_meta import build_wheel; build_wheel('../wheels')"],
            cwd=source, capture_output=True, text=True, encoding="utf-8", timeout=180,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        assert result.returncode == 0, result.stdout + result.stderr
        wheel, = (scratch / "wheels").glob("*.whl")
        result = subprocess.run([sys.executable, "-B", "-m", "pip", "install", "--no-index",
            "--no-deps", "--no-compile", "--target", str(target), str(wheel)],
            cwd=scratch, capture_output=True, text=True, encoding="utf-8", timeout=180,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        assert result.returncode == 0, result.stdout + result.stderr
        # All behavioral tests run in a fresh interpreter against this exact wheel.
        # A separate process also prevents interference from neighboring suites'
        # imports or the installed Runtime's retained-source module cache.
        yield SimpleNamespace(target=target, scratch=scratch, wheel=wheel)


def test_isolated_installed_candidate(installed):
    environment = dict(os.environ, PYTHONPATH=str(installed.target),
        PYTHONDONTWRITEBYTECODE="1", PLAINA_INTERPOLATE_TEST_TARGET=str(installed.target),
        TEMP=str(installed.scratch), TMP=str(installed.scratch))
    result = subprocess.run([sys.executable, "-B", "-m", "pytest",
        str(Path(__file__)), "-q", "-p", "no:cacheprovider", "-k", "not isolated_installed_candidate"],
        cwd=installed.scratch, env=environment, capture_output=True, text=True,
        encoding="utf-8", timeout=300,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    print("Candidate wheel SHA256:", hashlib.sha256(installed.wheel.read_bytes()).hexdigest())
    print(result.stdout)
    assert result.returncode == 0, result.stdout + result.stderr


# The parent collects only the packaging boundary test. Its child collects the
# complete behavioral suite and uses no checkout imports or shared installation.
INSTALLED_CHILD = "PLAINA_INTERPOLATE_TEST_TARGET" in os.environ


if INSTALLED_CHILD:
    from plaina.api import ApiError, validate_record
    from plaina.definitions import text_definition
    from plaina import math_nodes, node_library, numeric_interpolate as interpolation, value_adapters
    from plaina.runtime import open_workspace
    from plaina.serialization import Limits, encode_json
    from plaina.sources import FileStore
    LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)


def tagged(value):
    return {"kind": "json", "value": value}


NAMES = ("input", "input_start", "input_end", "output_start", "output_end", "clamp")
VALID = (25, 0, 100, 0, 1, True)


def observations(operands=VALID):
    return {name: {"value": tagged(value), "sources": []}
            for name, value in zip(NAMES, operands)}


def refuses(function, args, code):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code, "message": "Interpolation rejected: " + code,
                                 "refs": [], "evidence": []}


@pytest.mark.parametrize("operands,expected", [
    (VALID, 0.25),
    ((120, 0, 100, 0, 1, True), 1),
    ((120, 0, 100, 0, 1, False), 1.2),
    ((75, 100, 0, 0, 10, False), 2.5),
    ((25, 0, 100, 10, 0, False), 7.5),
    ((120, 100, 0, 10, 0, True), 10),
    ((-1, 100, 0, 10, 0, True), 0),
    ((0, -1e308, 1e308, -1e308, 1e308, False), 0),
    ((0.0, 0, 100, 3.0, 9, False), 3),
    ((100, 0, 100, 3, 9.0, False), 9),
    ((10**400 + 1, 10**400, 10**400 + 4, 0, 1, False), 0.25),
    ((1, 0, 2, 10**400, 10**400 + 2, False), 10**400 + 1),
    ((0.3, 0, 1, 0, 0.1, False), 0.03),
])
def test_literal_direct_and_abi_results_round_once(operands, expected):
    result = interpolation.interpolate_value(*operands)
    assert result == expected and type(result) is type(expected)
    inputs = observations(operands)
    original = deepcopy(inputs)
    first = interpolation.execute_interpolate(None, inputs)
    second = interpolation.execute_interpolate(None, inputs)
    assert first == second == {"value": tagged(expected)}
    assert type(first["value"]["value"]) is type(expected)
    first["value"]["value"] = -999
    assert second == {"value": tagged(expected)} and inputs == original


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


def test_all_operands_validate_before_clamping_or_equal_range_selection():
    cycle = []
    cycle.append(cycle)
    for index in range(5):
        for invalid, code in ((True, "invalid_command"), ("private-payload", "invalid_command"),
                (None, "invalid_command"), (IntSubclass(1), "invalid_command"),
                (FloatSubclass(1), "invalid_command"), (Decimal("1"), "invalid_command"),
                (Fraction(1, 2), "invalid_command"), (float("inf"), "invalid_command"),
                (float("nan"), "invalid_command"), (cycle, "invalid_command"),
                ({"unused": "\ud800"}, "invalid_utf8")):
            operands = [120, 0, 100, 0, 1, True]
            operands[index] = invalid
            refuses(interpolation.interpolate_value, operands, code)
            refuses(interpolation.execute_interpolate, (None, observations(operands)), code)
    for clamp in (0, 1, None, "true", [], IntSubclass(1)):
        refuses(interpolation.interpolate_value, (*VALID[:5], clamp), "invalid_command")
    for clamp in (False, True):
        refuses(interpolation.interpolate_value, (120, 1, 1.0, 0, 1, clamp), "invalid_selection")
    # A finite nonintegral rational too large for float; integral results never
    # pass through float, but still encounter the codec's unchanged int guard.
    refuses(interpolation.interpolate_value, (1, 0, 2, 10**400, 10**400 + 1, False), "invalid_result")
    refuses(interpolation.interpolate_value, (10**3000, 0, 1, 0, 10**2000, False), "size_limit")
    refuses(interpolation.interpolate_value, (10**5000, *VALID[1:]), "size_limit")


def test_complete_combined_request_inclusive_budgets():
    # Malformed endpoint data still consumes the combined tagged request budget.
    operands = list(VALID)
    operands[4] = '"' * 10000 + "\\" * 10000 + "\n" * 10000
    envelope = {name: tagged(value) for name, value in zip(NAMES, operands)}
    operands[4] += "x" * (65536 - len(encode_json(envelope, limits=LIMITS)))
    envelope["output_end"] = tagged(operands[4])
    assert len(encode_json(envelope, limits=LIMITS)) == 65536
    refuses(interpolation.interpolate_value, operands, "invalid_command")
    operands[4] += "x"
    refuses(interpolation.interpolate_value, operands, "size_limit")
    # Full unused containers are rejected rather than truncated, including the
    # public value-occurrence guard (the byte guard can also apply here).
    operands[4] = [0] * 32768
    refuses(interpolation.interpolate_value, operands, "size_limit")
    deep = 0
    for _ in range(14):
        deep = [deep]
    operands[4] = deep
    refuses(interpolation.interpolate_value, operands, "invalid_command")
    operands[4] = [deep]
    refuses(interpolation.interpolate_value, operands, "size_limit")


def test_complete_observations_validate_every_source_and_detach():
    source = {"kind": "state", "ref": {"workspace": "absent", "object": "absent"}, "revision": "r"}
    inputs = observations()
    inputs["clamp"]["sources"] = [source]
    source["revision"] += '"\\\n' * 9000
    source["revision"] += "x" * (65536 - len(encode_json(inputs, limits=LIMITS)))
    assert len(encode_json(inputs, limits=LIMITS)) == 65536
    original = deepcopy(inputs)
    assert interpolation.execute_interpolate(None, inputs) == {"value": tagged(0.25)}
    assert inputs == original
    source["revision"] += "x"
    refuses(interpolation.execute_interpolate, (None, inputs), "size_limit")
    for later, code in (("\ud800", "invalid_utf8"), (float("nan"), "invalid_command"),
                        ([0] * 32768, "size_limit"), ({}, "invalid_command")):
        inputs = observations((120, 1, 1, 0, 1, True))
        inputs["clamp"]["sources"] = [source, later]
        # Keep the first source valid and small to expose later malformed data.
        source["revision"] = "r"
        refuses(interpolation.execute_interpolate, (None, inputs), code)
    valid = observations()
    for inputs in ({}, {**valid, "later": object()}, {"input": valid["input"]},
            {**valid, "clamp": {"value": tagged(True)}},
            {**valid, "clamp": {"value": {"kind": "text", "value": "true"}, "sources": []}},
            {**valid, "clamp": {"value": {**tagged(True), "extra": 1}, "sources": []}}):
        refuses(interpolation.execute_interpolate, (None, inputs), "invalid_command")


def test_detached_definition_reuses_exact_schemas_without_defaults():
    code = {"source": {"workspace": "absent", "object": "absent"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = interpolation.interpolation_definition(code)
    validate_record("Definition", body)
    ports = {port["id"]: port for port in body["ports"]}
    assert len(ports) == len(body["ports"]) == 8
    assert set(ports) == {*NAMES, "run", "value"}
    math = math_nodes.math_definition(code, "add")
    for name in NAMES:
        expected = deepcopy(math["ports"][1])
        expected["id"] = name
        if name == "clamp":
            expected["type"] = math_nodes.math_definition(code, "greater_than")["ports"][-1]["type"]
            assert expected["type"] == value_adapters.adapter_definition(code, "json_to_boolean")["ports"][-1]["type"]
        assert ports[name] == expected
    assert ports["value"] == math["ports"][-1] and ports["run"] == math["ports"][0]
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_interpolate"}
    untouched = deepcopy(body)
    ports["input"]["type"]["properties"]["kind"]["const"] = "changed"
    assert ports["input_end"]["type"]["properties"]["kind"]["const"] == "json"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert interpolation.interpolation_definition(code) == untouched and code == original
    for invalid in (None, {}, {**code, "sha256": "bad"}):
        refuses(interpolation.interpolation_definition, (invalid,), "invalid_command")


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
    assert path.is_relative_to(Path(os.environ["PLAINA_INTERPOLATE_TEST_TARGET"]))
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
def producer_calls():
    calls = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name in ("execute_text", "execute_decode_json", "execute_select", "execute_json_to_number", "execute_interpolate"):
            calls.append((frame.f_code.co_name, frame.f_code.co_filename))

    sys.setprofile(observe)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def graph(runtime, sink_path):
    root = command(runtime, "composition.create", {"name": "Normalize measurements"})["composition"]
    definitions = {
        "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
        "decode": publish(runtime, root, node_library, lambda code: node_library.node_definition(code, "decode_json")),
        "select": publish(runtime, root, node_library, lambda code: node_library.node_definition(code, "select")),
        "number": publish(runtime, root, value_adapters, lambda code: value_adapters.adapter_definition(code, "json_to_number")),
        "interpolate": publish(runtime, root, interpolation, interpolation.interpolation_definition),
        "compare": publish(runtime, root, math_nodes, lambda code: math_nodes.math_definition(code, "greater_than")),
    }
    source = '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("a", encoding="utf-8") as stream:
        stream.write(str(inputs["left"]["value"]["value"]) + "\\n")
    return {"value": inputs["left"]["value"]}
'''
    sink_body = math_nodes.math_definition({"source": runtime.sources.retain(source.encode()),
        "sha256": hashlib.sha256(source.encode()).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}, "greater_than")
    sink_body["implementation"]["code"]["entrypoint"] = "execute"
    sink_body["ports"] = [port for port in sink_body["ports"] if port["id"] != "right"]
    sink_body["ports"][1]["type"] = deepcopy(sink_body["ports"][-1]["type"])
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    definitions["sink"] = put(runtime, sink_body)
    settings = {name: tagged(value) for name, value in zip(NAMES[1:], VALID[1:])}
    nodes = edit(runtime, root, [
        add("text", definitions["text"], literal='{"measurement":25,"unused":"original"}'),
        add("decode", definitions["decode"]),
        add("select", definitions["select"], {"path": tagged(["measurement"])}),
        add("number", definitions["number"]), add("interpolate", definitions["interpolate"], settings),
        add("compare", definitions["compare"], {"right": tagged(0.2)}),
        add("sink", definitions["sink"], {"sink": str(sink_path)}),
        wire("text", "decode"), wire("decode", "select"), wire("select", "number"),
        wire("number", "interpolate"), wire("interpolate", "compare", "left"), wire("compare", "sink", "left")])
    return root, nodes, definitions


def test_installed_composition_retains_decision_revisions_and_replay_across_reopen(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "effects.txt"
    with open_workspace(workspace) as runtime:
        root, nodes, definitions = graph(runtime, sink)
        change_text(runtime, nodes["text"], '{"measurement":25,"unused":"original"}')
        edit(runtime, root, [{"kind": "settings", "child": "compare", "settings": {"right": tagged(0.2)}}])
        upstream = [{"kind": "state", "ref": nodes["text"],
                     "revision": runtime.inspect(nodes["text"])["body"]["state_revision"]},
                    *[{"kind": "definition", **definitions[name]} for name in ("text", "decode", "select", "number")]]
        for _ in range(2):
            assert runtime.evaluate({"node": nodes["interpolate"], "port": "value"}) == {
                "value": tagged(0.25), "sources": upstream + [{"kind": "definition", **definitions["interpolate"]}]}
            assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(True)
        assert rows(runtime) == [] and not sink.exists()
        original_request = request(runtime, nodes["interpolate"], "original")
        with producer_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert [name for name, _ in calls].count("execute_interpolate") == 1
        assert all(path.startswith("capture:") for _, path in calls)
        original = evidence(runtime, receipt)
        assert original["status"] == "succeeded" and original["dispatch"] == "not_dispatched"
        assert original["definition"] == definitions["interpolate"]
        expected_inputs = observations()
        expected_inputs["input"]["sources"] = upstream
        assert original["inputs"] == expected_inputs
        retained = saved(runtime, receipt)
        assert retained == {"value": tagged(0.25), "sources": upstream + [
            {"kind": "definition", **definitions["interpolate"]}]}
        closure = runtime.inspect(original["closure"])["body"]
        captured = closure["nodes"][nodes["interpolate"]["object"]]
        assert captured["instance"]["definition"] == definitions["interpolate"]
        code = captured["definition"]["implementation"]["code"]
        assert code["sha256"] == hashlib.sha256(Path(interpolation.__file__).read_bytes()).hexdigest()
        assert code["artifact_sha256"] == runtime.describe()["artifact_sha256"]
        assert code["entrypoint"] == "execute_interpolate"
        assert runtime.read({"kind": "capture", "capture": code["source"]})["value"] == {
            "kind": "text", "value": Path(interpolation.__file__).read_bytes().decode("utf-8")}
        assert len(rows(runtime)) == 1 and json.loads(rows(runtime)[0][0]) == original
        assert not sink.exists()
        # Retain the actual threshold decision with a separate explicit action.
        decision = runtime.invoke(request(runtime, nodes["compare"], "decision"))
        assert saved(runtime, decision)["value"] == tagged(True)
        assert evidence(runtime, decision)["inputs"]["left"] == retained
        assert not sink.exists() and len(rows(runtime)) == 2
        sink_receipt = runtime.invoke(request(runtime, nodes["sink"], "explicit-effect"))
        assert evidence(runtime, sink_receipt)["status"] == "succeeded"
        assert sink.read_text() == "True\n"
        change_text(runtime, nodes["text"], '{"measurement":10,"unused":"corrected"}')
        baseline = rows(runtime)
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(False)
        with producer_calls() as calls:
            assert runtime.invoke(original_request) == receipt
            assert saved(runtime, receipt) == retained
            assert saved(runtime, decision)["value"] == tagged(True)
        assert calls == [] and rows(runtime) == baseline
        fresh_request = request(runtime, nodes["interpolate"], "fresh")
        fresh = runtime.invoke(fresh_request)
        assert saved(runtime, fresh)["value"] == tagged(0.1)
        fresh_input = evidence(runtime, fresh)["inputs"]["input"]
        assert fresh_input["value"] == tagged(10)
        assert fresh_input["sources"][0]["revision"] != upstream[0]["revision"]
        assert fresh_input["sources"][1:] == upstream[1:]
        assert evidence(runtime, receipt) == original
        assert runtime.inspect(original["closure"])["body"] == closure
        assert sink.read_text() == "True\n" and len(rows(runtime)) == 4
        baseline = rows(runtime)
    with open_workspace(workspace) as runtime:
        with producer_calls() as calls:
            assert runtime.invoke(original_request) == receipt
            assert runtime.invoke(fresh_request) == fresh
            assert saved(runtime, receipt) == retained
            assert saved(runtime, decision)["value"] == tagged(True)
            assert saved(runtime, fresh)["value"] == tagged(0.1)
        assert calls == [] and rows(runtime) == baseline
        assert evidence(runtime, receipt) == original
        assert runtime.inspect(original["closure"])["body"] == closure
        retained["sources"].clear()
        assert saved(runtime, receipt) == original["outputs"]["value"]
        assert sink.read_text() == "True\n"


def test_admitted_equal_range_failure_correction_and_pre_admission_refusals(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, nodes, definitions = graph(runtime, tmp_path / "effects.txt")
        failed_request = request(runtime, nodes["interpolate"], "equal-range", {"input_end": tagged(0)})
        receipt = runtime.invoke(failed_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = evidence(runtime, receipt)
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": "invalid_selection", "message": "Interpolation rejected: invalid_selection",
                                   "refs": [], "evidence": []}
        assert failed["inputs"]["input_start"]["value"] == failed["inputs"]["input_end"]["value"] == tagged(0)
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change_text(runtime, nodes["text"], '{"measurement":75}')
        corrected = runtime.invoke(request(runtime, nodes["interpolate"], "corrected"))
        assert saved(runtime, corrected)["value"] == tagged(0.75)
        assert evidence(runtime, receipt) == failed
        unbound = edit(runtime, root, [add("unbound", definitions["interpolate"])])["unbound"]
        baseline = rows(runtime)
        for index, (node, inputs, error) in enumerate((
                (unbound, {}, "missing_port"),
                (nodes["interpolate"], {"input": {"kind": "text", "value": "private-payload"}}, "invalid_command"),
                (nodes["interpolate"], {"input": tagged("x" * 1048576)}, "size_limit"))):
            with producer_calls() as calls:
                refused = runtime.invoke(request(runtime, node, "refused-" + str(index), inputs))
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == error and "private-payload" not in str(refused)
            assert not any(name == "execute_interpolate" for name, _ in calls)
            assert rows(runtime) == baseline
        body = runtime.inspect(definitions["interpolate"]["ref"])["body"]
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            invalid = deepcopy(body)
            invalid["implementation"]["code"][field] = "0" * 64
            refused = runtime.invoke({"id": field, "op": "definition.put", "args": {"body": invalid}})
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
            assert rows(runtime) == baseline
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
                                               "retained_bytes": 1048576, "deadline_ms": 30000}
    with open_workspace(workspace) as runtime:
        with producer_calls() as calls:
            assert runtime.invoke(failed_request) == receipt
            assert evidence(runtime, receipt) == failed
            assert saved(runtime, corrected)["value"] == tagged(0.75)
        assert calls == [] and rows(runtime) == baseline


def test_retained_descending_extreme_and_huge_integer_ranges(tmp_path):
    workspace = tmp_path / "workspace"
    cases = [((75, 100, 0, 0, 10, False), 2.5),
             ((0, -1e308, 1e308, -1e308, 1e308, False), 0),
             ((1, 0, 2, 10**400, 10**400 + 2, False), 10**400 + 1)]
    retained = []
    with open_workspace(workspace) as runtime:
        _, nodes, _ = graph(runtime, tmp_path / "effects.txt")
        for index, (operands, expected) in enumerate(cases):
            receipt = runtime.invoke(request(runtime, nodes["interpolate"], "numeric-" + str(index),
                {name: tagged(value) for name, value in zip(NAMES, operands)}))
            assert receipt["error"] is None
            record = evidence(runtime, receipt)
            assert record["inputs"] == observations(operands)
            result = saved(runtime, receipt)["value"]["value"]
            assert result == expected and type(result) is type(expected)
            retained.append((receipt, record))
    with open_workspace(workspace) as runtime:
        for (receipt, record), (_, expected) in zip(retained, cases):
            assert evidence(runtime, receipt) == record
            result = saved(runtime, receipt)["value"]["value"]
            assert result == expected and type(result) is type(expected)


def _documented_composition():
    import hashlib
    import importlib
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from uuid import uuid4

    from plaina.definitions import text_definition
    from plaina import math_nodes, node_library, numeric_interpolate, value_adapters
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


    def tagged(value):
        return {"kind": "json", "value": value}


    with TemporaryDirectory() as directory:
        with open_workspace(directory) as runtime:
            root = accepted(runtime, "composition.create", {"name": "Normalize"})["composition"]
            definitions = {
                "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
                "decode": publish(runtime, root, node_library,
                    lambda code: node_library.node_definition(code, "decode_json")),
                "select": publish(runtime, root, node_library,
                    lambda code: node_library.node_definition(code, "select")),
                "number": publish(runtime, root, value_adapters,
                    lambda code: value_adapters.adapter_definition(code, "json_to_number")),
                "map": publish(runtime, root, numeric_interpolate,
                    numeric_interpolate.interpolation_definition),
                "compare": publish(runtime, root, math_nodes,
                    lambda code: math_nodes.math_definition(code, "greater_than")),
            }
            children = [{"key": key, "definition": definition, "settings": {}}
                        for key, definition in definitions.items()]
            children[0]["initial_state"] = {"text": '{"measurement":25}'}
            children[2]["settings"] = {"path": tagged(["measurement"])}
            children[4]["settings"] = {"input_start": tagged(0), "input_end": tagged(100),
                "output_start": tagged(0), "output_end": tagged(1), "clamp": tagged(True)}
            children[5]["settings"] = {"right": tagged(0.2)}
            edits = [{"kind": "add", "child": child} for child in children]
            for source, target, port in (("text", "decode", "input"),
                    ("decode", "select", "input"), ("select", "number", "input"),
                    ("number", "map", "input"), ("map", "compare", "left")):
                edits.append({"kind": "connect", "binding": {
                    "source": {"child": source, "port": "value"},
                    "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
            nodes = accepted(runtime, "graph.edit", {"composition": root,
                "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
            assert runtime.evaluate({"node": nodes["map"], "port": "value"})["value"] == tagged(0.25)
            request = {"id": "retain-decision", "op": "execution.submit", "args": {
                "target": {"node": nodes["compare"], "port": "run"}, "inputs": {}, "parent": None,
                "expected_definition": definitions["compare"]["revision"]}}
            receipt = runtime.invoke(request)
            assert receipt["error"] is None
            output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                              "port": "value"}
            original = runtime.read(output_request)
            assert original["value"] == tagged(True)

            # Equal input endpoints fail even when clamped. Run the mapping leaf
            # directly to retain this semantic failure with null outputs.
            failed_request = {"id": "equal-endpoints", "op": "execution.submit", "args": {
                "target": {"node": nodes["map"], "port": "run"},
                "inputs": {"input_end": tagged(0)}, "parent": None,
                "expected_definition": definitions["map"]["revision"]}}
            failed_receipt = runtime.invoke(failed_request)
            assert failed_receipt["disposition"] == "accepted"
            failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
            assert failed["status"] == "failed" and failed["outputs"] is None
            assert failed["error"]["code"] == "invalid_selection"

            accepted(runtime, "state.compare_set", {"instance": nodes["text"],
                "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
                "value": {"text": '{"measurement":10}'}})
            corrected = runtime.invoke({**request, "id": "corrected-decision"})
            assert runtime.read({**output_request, "execution": corrected["refs"]["execution"]})["value"] == tagged(False)
        with open_workspace(directory) as runtime:
            assert runtime.invoke(request) == receipt
            assert runtime.invoke(failed_request) == failed_receipt
            assert runtime.read(output_request) == original
            assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed


def test_documented_public_composition():
    guide = ROOT / "docs/numeric-interpolate.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    source = inspect.getsource(_documented_composition)
    assert example == dedent(source.split("\n", 1)[1])
    _documented_composition()


if INSTALLED_CHILD:
    del test_isolated_installed_candidate
else:
    for _name in list(globals()):
        if _name.startswith("test_") and _name != "test_isolated_installed_candidate":
            del globals()[_name]
