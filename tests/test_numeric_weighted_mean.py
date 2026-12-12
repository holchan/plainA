"""Literal arithmetic oracles and an isolated installed-wheel workspace journey."""

from contextlib import closing, contextmanager
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from uuid import uuid4

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def installed():
    """Build only in task-owned scratch; never install into dependency Python."""
    scratch_root = Path("C:/tmp") if os.name == "nt" else ROOT
    with tempfile.TemporaryDirectory(prefix="weighted-mean-", dir=scratch_root) as temporary:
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
        PYTHONDONTWRITEBYTECODE="1", PLAINA_WEIGHTED_TEST_TARGET=str(installed.target),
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
INSTALLED_CHILD = "PLAINA_WEIGHTED_TEST_TARGET" in os.environ


if INSTALLED_CHILD:
    from plaina.api import ApiError, validate_record
    from plaina.definitions import text_definition
    from plaina import math_nodes, node_library, numeric_weighted_mean as weighted
    from plaina.runtime import open_workspace
    from plaina.serialization import Limits, encode_json
    from plaina.sources import FileStore
    LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def tagged(value):
    return {"kind": "json", "value": value}


def observations(values, weights):
    return {name: {"value": tagged(value), "sources": []}
            for name, value in (("values", values), ("weights", weights))}


def refuses(function, args, code):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code, "message": "Weighted mean rejected: " + code,
                                 "refs": [], "evidence": []}


@pytest.mark.parametrize("values,weights,expected", [
    ([10, 20, 40], [1, 2, 1], 22.5),
    ([1e308, 1e308], [1e308, 1e308], 1e308),
    ([10, 99], [1, 0], 10.0),
    ([1e16, 1, -1e16], [1, 1, 1], 0.3333333333333333),
    ([10**400, -(10**400), 3], [10**400, 10**400, 10**400], 1.0),
    ([1, 2], [5e-324, 5e-324], 1.5),
    ([5e-324, 1e-323], [1, 1], 1e-323),
    ([0.1, 0.2], [0.1, 0.2], 0.16666666666666669),
    ([9007199254740993, 9007199254740995], [1, 1], 9007199254740994.0),
])
def test_literal_exact_totals_round_once(values, weights, expected):
    original = deepcopy((values, weights))
    result = weighted.weighted_mean(values, weights)
    assert type(result) is float and result == expected and math.isfinite(result)
    assert weighted.execute_weighted_mean(None, observations(values, weights)) == {"value": tagged(expected)}
    assert (values, weights) == original


def test_zero_sign_and_unrepresentable_result():
    for values, weights in (([-0.0], [1]), ([-1e308, 1e308], [1e308, 1e308])):
        result = weighted.weighted_mean(values, weights)
        assert result == 0.0 and math.copysign(1, result) == 1
    # Underflow is rounded normally; only exact zero is forced positive.
    result = weighted.weighted_mean([-5e-324, 0], [1, 10])
    assert result == 0.0 and math.copysign(1, result) == -1
    refuses(weighted.weighted_mean, ([10**400], [1]), "invalid_result")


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


def test_selection_and_every_later_zero_weight_operand_are_validated():
    for values, weights in (([], []), ([1], []), ([1, 2], [1]),
            ([1, 2], [0, -1]), ([1, 2], [0, -0.0])):
        refuses(weighted.weighted_mean, (values, weights), "invalid_selection")
    for invalid in (True, None, "private-payload", [1], {"$ref": {"object": "absent"}}):
        refuses(weighted.weighted_mean, ([10, invalid], [1, 0]), "invalid_selection")
        refuses(weighted.weighted_mean, ([10, 20], [1, invalid]), "invalid_selection")
    for invalid in (None, (1,), "private-payload", ListSubclass([1])):
        refuses(weighted.weighted_mean, (invalid, [1]), "invalid_command")
        refuses(weighted.weighted_mean, ([1], invalid), "invalid_command")
    cycle = [1]
    cycle.append(cycle)
    for invalid in (IntSubclass(1), FloatSubclass(1), StringSubclass("private-payload"),
            DictSubclass(a=1), Decimal("1"), Fraction(1, 2), object(), cycle,
            float("nan"), float("inf"), float("-inf"), {"later": float("inf")}):
        refuses(weighted.weighted_mean, ([10, invalid], [1, 0]), "invalid_command")
        # A length/selection failure must not hide malformed later data.
        refuses(weighted.weighted_mean, ([], [1, invalid]), "invalid_command")
    refuses(weighted.weighted_mean, ([1, {"later": "\ud800"}], [1, 0]), "invalid_utf8")
    refuses(weighted.weighted_mean, ([], [1, {"later": "\ud800"}]), "invalid_utf8")


def test_inclusive_count_and_complete_tagged_escaped_byte_limits():
    assert weighted.weighted_mean(list(range(1024)), [1] * 1024) == 511.5
    for values, weights in (([0] * 1025, [1] * 1025), ([1], [1] * 1025)):
        refuses(weighted.weighted_mean, (values, weights), "size_limit")
    # 1024 alternating +/- 30-digit ints with 1024 30-digit weights: 64072
    # bytes including the tagged envelope. Widen 732 weights by two digits
    # to hit 65536 exactly; widen one more digit for the one-over case.
    values = [10**29, -(10**29)] * 512
    weights = [10**29] * 1024
    weights[:732] = [10**31] * 732
    envelope = {"values": tagged(values), "weights": tagged(weights)}
    assert len(encode_json(envelope, limits=LIMITS)) == 65536
    assert math.isfinite(weighted.weighted_mean(values, weights))
    weights[-1] = 10**30
    refuses(weighted.weighted_mean, (values, weights), "size_limit")
    # Escaping counts the serialized bytes, not the unescaped source text.
    payload = "\"" * 10000 + "\\" * 10000 + "\n" * 10000
    envelope = {"values": tagged([1, payload]), "weights": tagged([1, 0])}
    overhead = len(encode_json(envelope, limits=LIMITS))
    padding = 65536 - overhead
    payload += "x" * padding
    envelope["values"]["value"][1] = payload
    assert len(encode_json(envelope, limits=LIMITS)) == 65536
    refuses(weighted.weighted_mean, ([1, payload], [1, 0]), "invalid_selection")
    refuses(weighted.weighted_mean, ([1, payload + "x"], [1, 0]), "size_limit")


def test_complete_request_depth_value_and_integer_guards():
    # Tagged combined request: root + two keys + two tagged objects + four
    # inner keys + two kind strings + two arrays + three numbers + a nested
    # array = 17 occurrences. Its 16367 children hit 16384 exactly.
    values, weights = [1, [0] * 16367], [1, 0]
    envelope = {"values": tagged(values), "weights": tagged(weights)}
    encode_json(envelope, limits=LIMITS)
    refuses(weighted.weighted_mean, (values, weights), "invalid_selection")
    values[1].append(0)
    refuses(weighted.weighted_mean, (values, weights), "size_limit")
    deep = 1
    for _ in range(13):
        deep = [deep]
    refuses(weighted.weighted_mean, ([deep], [1]), "invalid_selection")
    refuses(weighted.weighted_mean, ([[deep]], [1]), "size_limit")
    refuses(weighted.weighted_mean, ([10**5000], [1]), "size_limit")


def test_complete_observations_escape_boundaries_and_detached_outputs():
    source = {"kind": "state", "ref": {"workspace": "absent", "object": "absent"}, "revision": "r"}
    inputs = observations([10, 20, 40], [1, 2, 1])
    inputs["weights"]["sources"] = [source]
    source["revision"] += "\"\\\n" * 9000
    source["revision"] += "x" * (65536 - len(encode_json(inputs, limits=LIMITS)))
    assert len(encode_json(inputs, limits=LIMITS)) == 65536
    original = deepcopy(inputs)
    first = weighted.execute_weighted_mean(None, inputs)
    second = weighted.execute_weighted_mean(None, inputs)
    assert first == second == {"value": tagged(22.5)}
    first["value"]["value"] = 999
    assert second == {"value": tagged(22.5)} and inputs == original
    source["revision"] += "x"
    refuses(weighted.execute_weighted_mean, (None, inputs), "size_limit")
    shared = [10, 20]
    assert weighted.weighted_mean(shared, shared) == 16.666666666666668
    assert shared == [10, 20]
    for later, code in (("\ud800", "invalid_utf8"), (float("nan"), "invalid_command"),
            ([0] * 16384, "size_limit")):
        inputs = observations([], [0])
        inputs["weights"]["sources"] = [later]
        refuses(weighted.execute_weighted_mean, (None, inputs), code)


def test_malformed_observation_tags_and_unused_data():
    valid = observations([1], [1])
    invalid = [{}, {**valid, "later": object()},
        {"values": valid["values"]},
        {**valid, "weights": {"value": tagged([1])}},
        {**valid, "weights": {"value": tagged([1]), "sources": [{}]}},
        {**valid, "weights": {"value": {"kind": "text", "value": "private-payload"}, "sources": []}},
        {**valid, "weights": {"value": {**tagged([1]), "extra": None}, "sources": []}}]
    for inputs in invalid:
        refuses(weighted.execute_weighted_mean, (None, inputs), "invalid_command")


def test_definition_matches_public_schemas_and_detaches_all_containers():
    code = {"source": {"workspace": "absent", "object": "absent"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = weighted.weighted_mean_definition(code)
    validate_record("Definition", body)
    ports = {port["id"]: port for port in body["ports"]}
    generic = node_library.node_definition(code, "length")["ports"][0]
    assert set(ports) == {"values", "weights", "run", "value"}
    for name in ("values", "weights"):
        assert ports[name] == {**generic, "id": name}
    assert ports["value"] == math_nodes.math_definition(code, "add")["ports"][-1]
    assert ports["run"] == {"id": "run", "direction": "in", "mode": "action",
                            "cardinality": "one", "type": {"type": "null"}}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_weighted_mean"}
    untouched = deepcopy(body)
    ports["values"]["type"]["properties"]["kind"]["const"] = "changed"
    assert ports["weights"]["type"]["properties"]["kind"]["const"] == "json"
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["state"]["initial"]["changed"] = True
    assert weighted.weighted_mean_definition(code) == untouched and code == original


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
    assert path.is_relative_to(Path(os.environ["PLAINA_WEIGHTED_TEST_TARGET"]))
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
    root = command(runtime, "composition.create", {"name": "Weighted measurements"})["composition"]
    definitions = {
        "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
        "decode": publish(runtime, root, node_library, lambda code: node_library.node_definition(code, "decode_json")),
        "mean": publish(runtime, root, weighted, weighted.weighted_mean_definition),
        "compare": publish(runtime, root, math_nodes, lambda code: math_nodes.math_definition(code, "greater_than")),
    }
    # A real file append, owned by an explicit ordinary leaf, observes effects
    # independently of the execution database and establishes a live sentinel.
    source = '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("a", encoding="utf-8") as stream:
        stream.write(str(inputs["values"]["value"]["value"]) + "\\n")
    return {"value": inputs["values"]["value"]}
'''
    sink_body = weighted.weighted_mean_definition({"source": runtime.sources.retain(source.encode()),
        "sha256": hashlib.sha256(source.encode()).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"})
    sink_body["implementation"]["code"]["entrypoint"] = "execute"
    sink_body["ports"] = [port for port in sink_body["ports"] if port["id"] != "weights"]
    numeric = math_nodes.math_definition(sink_body["implementation"]["code"], "add")["ports"][-1]["type"]
    sink_body["ports"][0]["type"] = numeric
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    definitions["sink"] = put(runtime, sink_body)
    nodes = edit(runtime, root, [
        add("measurements", definitions["text"], literal="[10,20,40]"),
        add("weights", definitions["text"], literal="[1,2,1]"),
        add("decode_values", definitions["decode"]), add("decode_weights", definitions["decode"]),
        add("mean", definitions["mean"]), add("compare", definitions["compare"], {"right": tagged(20)}),
        add("sink", definitions["sink"], {"sink": str(sink_path)}),
        wire("measurements", "decode_values"), wire("weights", "decode_weights"),
        wire("decode_values", "mean", "values"), wire("decode_weights", "mean", "weights"),
        wire("mean", "compare", "left"), wire("mean", "sink", "values")])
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
def producer_calls():
    calls = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name in ("execute_text", "execute_decode_json", "execute_weighted_mean"):
            calls.append((frame.f_code.co_name, frame.f_code.co_filename))

    sys.setprofile(observe)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def test_real_graph_retains_ordered_revisions_failures_and_effects_across_reopen(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "effects.txt"
    with open_workspace(workspace) as runtime:
        root, nodes, definitions = graph(runtime, sink)
        assert rows(runtime) == [] and not sink.exists()
        # Even editing either original producer and repeated complete preview
        # must leave occurrence and effect counts at zero.
        change_text(runtime, nodes["measurements"], "[10,20,40]")
        change_text(runtime, nodes["weights"], "[1,2,1]")
        upstream = {}
        for port, text in (("values", "measurements"), ("weights", "weights")):
            upstream[port] = [
                {"kind": "state", "ref": nodes[text], "revision": runtime.inspect(nodes[text])["body"]["state_revision"]},
                {"kind": "definition", **definitions["text"]},
                {"kind": "definition", **definitions["decode"]}]
        for _ in range(2):
            assert runtime.evaluate({"node": nodes["mean"], "port": "value"})["value"] == tagged(22.5)
            assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == tagged(True)
        assert rows(runtime) == [] and not sink.exists()
        original_request = request(runtime, nodes["mean"], "original")
        with producer_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert len([name for name, _ in calls if name == "execute_weighted_mean"]) == 1
        assert all(path.startswith("capture:") for _, path in calls)
        original = evidence(runtime, receipt)
        assert original["status"] == "succeeded" and original["dispatch"] == "not_dispatched"
        assert original["definition"] == definitions["mean"]
        closure = runtime.inspect(original["closure"])["body"]
        captured_node = closure["nodes"][nodes["mean"]["object"]]
        assert captured_node["instance"]["definition"] == definitions["mean"]
        assert captured_node["definition"] == runtime.inspect(definitions["mean"]["ref"])["body"]
        assert original["inputs"] == {
            "values": {"value": tagged([10, 20, 40]), "sources": upstream["values"]},
            "weights": {"value": tagged([1, 2, 1]), "sources": upstream["weights"]}}
        output = saved(runtime, receipt)
        # Shared definition revisions appear once, in first consumption order.
        assert output == {"value": tagged(22.5), "sources": upstream["values"] +
            upstream["weights"][:1] + [{"kind": "definition", **definitions["mean"]}]}
        assert len(rows(runtime)) == 1 and json.loads(rows(runtime)[0][0]) == original
        assert not sink.exists()
        # Prove the connected sentinel is executable and produces one actual
        # effect only when explicitly submitted, independent of mean Run.
        sink_request = request(runtime, nodes["sink"], "explicit-sink")
        sink_receipt = runtime.invoke(sink_request)
        assert evidence(runtime, sink_receipt)["status"] == "succeeded"
        assert sink.read_text() == "22.5\n"
        change_text(runtime, nodes["weights"], "[0,0,0]")
        assert runtime.evaluate({"node": nodes["mean"], "port": "value"})["error"]["code"] == "invalid_selection"
        failed_request = request(runtime, nodes["mean"], "all-zero")
        failed_receipt = runtime.invoke(failed_request)
        assert failed_receipt["disposition"] == "accepted" and failed_receipt["error"] is None
        failed = evidence(runtime, failed_receipt)
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["inputs"]["weights"]["value"] == tagged([0, 0, 0])
        assert failed["error"]["code"] == "invalid_selection"
        assert saved(runtime, failed_receipt)["error"]["code"] == "execution_unsuccessful"
        change_text(runtime, nodes["weights"], "[1,2,1]")
        change_text(runtime, nodes["measurements"], "[10,20,50]")
        corrected_request = request(runtime, nodes["mean"], "corrected")
        corrected = runtime.invoke(corrected_request)
        assert saved(runtime, corrected)["value"] == tagged(25.0)
        assert upstream["values"][0] not in saved(runtime, corrected)["sources"]
        assert evidence(runtime, receipt) == original and evidence(runtime, failed_receipt) == failed
        assert runtime.inspect(original["closure"])["body"] == closure
        assert sink.read_text() == "22.5\n" and len(rows(runtime)) == 4
        baseline = rows(runtime)
        retained_code = runtime.inspect(definitions["mean"]["ref"])["body"]["implementation"]["code"]
        assert retained_code["sha256"] == hashlib.sha256(Path(weighted.__file__).read_bytes()).hexdigest()
        assert retained_code["artifact_sha256"] == runtime.describe()["artifact_sha256"]
    with open_workspace(workspace) as runtime:
        with producer_calls() as calls:
            for command_request, expected in ((original_request, receipt), (failed_request, failed_receipt),
                    (corrected_request, corrected), (sink_request, sink_receipt)):
                assert runtime.invoke(command_request) == expected
            assert saved(runtime, receipt) == output
            assert saved(runtime, corrected)["value"] == tagged(25.0)
            assert saved(runtime, failed_receipt)["error"]["code"] == "execution_unsuccessful"
        assert calls == [] and rows(runtime) == baseline and sink.read_text() == "22.5\n"
        assert evidence(runtime, receipt) == original and evidence(runtime, failed_receipt) == failed
        assert runtime.inspect(original["closure"])["body"] == closure
        output["value"]["value"] = -999
        output["sources"].clear()
        assert saved(runtime, receipt) == original["outputs"]["value"]


def test_admission_refusals_and_source_artifact_pins(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root, nodes, definitions = graph(runtime, tmp_path / "effects.txt")
        unbound = edit(runtime, root, [add("unbound", definitions["mean"])])["unbound"]
        baseline = rows(runtime)
        for index, (node, inputs, error) in enumerate((
                (unbound, {}, "missing_port"),
                (nodes["mean"], {"weights": {"kind": "text", "value": "private-payload"}}, "invalid_command"),
                (nodes["mean"], {"weights": tagged(["x" * 1048576])}, "size_limit"))):
            with producer_calls() as calls:
                refused = runtime.invoke(request(runtime, node, "refused-" + str(index), inputs))
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == error and "private-payload" not in str(refused)
            assert not any(name == "execute_weighted_mean" for name, _ in calls)
            assert rows(runtime) == baseline
        body = runtime.inspect(definitions["mean"]["ref"])["body"]
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            invalid = deepcopy(body)
            invalid["implementation"]["code"][field] = "0" * 64
            refused = runtime.invoke({"id": field, "op": "definition.put", "args": {"body": invalid}})
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
            assert rows(runtime) == baseline
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
                                               "retained_bytes": 1048576, "deadline_ms": 30000}


@pytest.mark.parametrize("values,weights,expected,error", [
    ([1e308, 1e308], [1e308, 1e308], 1e308, None),
    ([10**400], [1], None, "invalid_result"),
    ([10, "private-payload"], [1, 0], None, "invalid_selection"),
])
def test_installed_retained_extreme_and_zero_weight_validation(tmp_path, values, weights, expected, error):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        _, nodes, _ = graph(runtime, tmp_path / "effects.txt")
        change_text(runtime, nodes["measurements"], json.dumps(values))
        change_text(runtime, nodes["weights"], json.dumps(weights))
        receipt = runtime.invoke(request(runtime, nodes["mean"], "numeric"))
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        retained = evidence(runtime, receipt)
        assert retained["inputs"]["values"]["value"] == tagged(values)
        assert retained["inputs"]["weights"]["value"] == tagged(weights)
        if error:
            assert retained["status"] == "failed" and retained["outputs"] is None
            assert retained["error"] == {"code": error, "message": "Weighted mean rejected: " + error,
                                         "refs": [], "evidence": []}
        else:
            result = saved(runtime, receipt)["value"]["value"]
            assert type(result) is float and result == expected
    with open_workspace(workspace) as runtime:
        assert evidence(runtime, receipt) == retained
        if not error:
            result = saved(runtime, receipt)["value"]["value"]
            assert type(result) is float and result == expected


def test_documented_public_composition():
    guide = ROOT / "docs/numeric-weighted-mean.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})


# Do not skip required checks: the installed subprocess executes these same
# collected tests. Remove the wrapper there to avoid recursive builds.
if INSTALLED_CHILD:
    del test_isolated_installed_candidate
else:
    for _name in list(globals()):
        if _name.startswith("test_") and _name != "test_isolated_installed_candidate":
            del globals()[_name]
