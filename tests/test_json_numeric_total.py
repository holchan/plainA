"""Independent total oracles and real installed-source workspace workflows.

Run this file as a script to build and test an isolated wheel target.
"""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import uuid

import pytest

from plaina import json_numeric_total as total, json_projection, math_nodes, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore

ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
SCRATCH = Path("C:/tmp/plaina-numeric-total-e4443fde") if os.name == "nt" else ROOT / ".total-scratch"


def j(value):
    return {"kind": "json", "value": value}


def command(runtime, op, args):
    receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM executions").fetchone()[0]


def publish(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    path = Path(module.__file__).resolve()
    # Runtime evidence must use installed candidate bytes, never the source tree.
    assert ROOT / "src" not in path.parents
    data = path.read_bytes()
    assert data == (ROOT / "src/plaina" / path.name).read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run the isolated wheel runner in this file"
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    assert runtime.inspect(ref)["body"] == body
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def add(key, definition, settings=None, text=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if text is not None:
        child["initial_state"] = {"text": text}
    return {"kind": "add", "child": child}


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def saved(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})


def evidence(runtime, receipt):
    return runtime.inspect(receipt["refs"]["execution"])["body"]


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def change_text(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})


def setup(runtime, document="[2,3,-1]", project=False):
    root = command(runtime, "composition.create", {"name": "Ordered total"})["refs"]["composition"]
    code = {name: publish(runtime, root, module) for name, module in {
        "total": total, "decode": node_library, "text": importlib.import_module("plaina.text"),
        "multiply": math_nodes}.items()}
    definitions = {"total": put(runtime, total.total_definition(code["total"])),
        "text": put(runtime, text_definition(code["text"])),
        "decode": put(runtime, node_library.node_definition(code["decode"], "decode_json")),
        "multiply": put(runtime, math_nodes.math_definition(code["multiply"], "multiply"))}
    edits = [add("text", definitions["text"], text=document), add("decode", definitions["decode"]),
        add("total", definitions["total"]), add("multiply", definitions["multiply"], {"right": j(10)}),
        wire("text", "decode"), wire("total", "multiply", "left")]
    if project:
        definitions["project"] = put(runtime, json_projection.projection_definition(
            publish(runtime, root, json_projection)))
        edits += [add("project", definitions["project"], {"path": j(["amount"])}),
                  wire("decode", "project"), wire("project", "total")]
    else:
        edits += [wire("decode", "total")]
    return edit(runtime, root, edits), definitions, code


@pytest.mark.parametrize("values,expected", [
    ([], 0), ([2, 3, -1], 4), ([2**200, 3, -(2**200)], 3),
    ([1e16, 1, -1e16], 0.0), ([1, 2.5, -1], 2.5),
    ([3, 3, -2, 3], 7), ([1.0, -1.0], 0.0), ([0] * 1024, 0),
])
def test_literal_ordered_totals(values, expected):
    original = deepcopy(values)
    actual = total.total_values(values)
    assert actual == expected and type(actual) is type(expected)
    assert values == original
    assert total.execute_total(None, {"input": {"value": j(values), "sources": []}}) == {"value": j(expected)}


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


class StringSubclass(str):
    pass


@pytest.mark.parametrize("values,code", [
    (None, "invalid_command"), ((1, 2), "invalid_command"), (j([1]), "invalid_command"),
    (ListSubclass([1]), "invalid_command"), ([1, IntSubclass(2)], "invalid_command"),
    ([1, FloatSubclass(2)], "invalid_command"), ([StringSubclass("private")], "invalid_command"),
    ([1, True], "invalid_command"), ([1, False], "invalid_command"), ([1, None], "invalid_command"),
    ([1, "private"], "invalid_command"), ([1, {}], "invalid_command"), ([1, []], "invalid_command"),
    ([1, float("inf")], "invalid_command"), ([float("nan")], "invalid_command"),
    ([float("-inf")], "invalid_command"), ([1, "private\ud800"], "invalid_utf8"),
    ([1e308, 1e308, -1e308], "invalid_command"), ([10**400, 1.0], "invalid_command"),
    ([0] * 1025, "size_limit"), ([10**20000], "size_limit"),
])
def test_complete_refusals_are_sanitized(values, code):
    with pytest.raises(ApiError) as failure:
        total.total_values(values)
    assert failure.value.error == {"code": code, "message": {
        "invalid_command": "Total requires an array of finite built-in numbers",
        "invalid_utf8": "Total requires strict Unicode",
        "size_limit": "Total exceeds a resource limit"}[code], "refs": [], "evidence": []}


def test_validate_every_later_value_before_arithmetic_and_detach(monkeypatch):
    operands = [1, 2.0]
    called = []
    original = total.sum_values
    def observe(values):
        assert values is not operands
        called.append(values)
        return original(values)
    monkeypatch.setattr(total, "sum_values", observe)
    assert total.total_values(operands) == 3.0
    assert called == [[1, 2.0]]
    called.clear()
    for values in ([1e308, 1e308, True], [1, {"unused": float("nan")}], [1, "\ud800"]):
        with pytest.raises(ApiError):
            total.total_values(values)
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ApiError) as failure:
        total.total_values([1, cycle])
    assert failure.value.error["code"] == "invalid_command"
    assert called == []


def test_inclusive_combined_byte_budget_and_one_over():
    values = [10**62] * 1023 + [10**50]
    assert len(encode_json({"values": values}, limits=LIMITS)) == 65536
    assert total.total_values(values) == 1023 * 10**62 + 10**50
    values[-1] = 10**51
    with pytest.raises(ApiError) as failure:
        total.total_values(values)
    assert failure.value.error["code"] == "size_limit"


@pytest.mark.parametrize("dimension", ["depth", "values"])
def test_inclusive_serialization_limits_validate_unused_data_before_numeric_shape(dimension):
    if dimension == "values":
        # Root, key, outer list and nested list contribute four occurrences.
        at_limit, over = [[0] * 16380], [[0] * 16381]
    else:
        nested = 0
        for _ in range(14):
            nested = [nested]
        at_limit, over = [nested], [[nested]]  # Request root adds one level.
    encode_json({"values": at_limit}, limits=LIMITS)
    with pytest.raises(ApiError) as failure:
        total.total_values(at_limit)
    assert failure.value.error["code"] == "invalid_command"  # Valid JSON, nonnumeric member.
    with pytest.raises(ApiError) as failure:
        total.total_values(over)
    assert failure.value.error["code"] == "size_limit"


def test_complete_result_is_also_bounded_by_decimal_conversion_limit():
    # Two individually serializable integers produce a sum one decimal digit too long.
    digits = sys.get_int_max_str_digits()
    assert digits > 0
    value = 8 * 10**(digits - 1)
    encode_json({"values": [value, value]}, limits=LIMITS)
    with pytest.raises(ApiError) as failure:
        total.total_values([value, value])
    assert failure.value.error["code"] == "size_limit"


def test_detached_definition_matches_existing_schemas():
    code = {"source": {"workspace": "sample", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unchanged"}
    original = deepcopy(code)
    definition = total.total_definition(code)
    assert [p["id"] for p in definition["ports"]] == ["input", "run", "value"]
    assert definition["ports"][0]["type"] == node_library.node_definition(code, "decode_json")["ports"][-1]["type"]
    assert definition["ports"][-1]["type"] == math_nodes.math_definition(code, "add")["ports"][1]["type"]
    assert definition["ports"][1] == {"id": "run", "direction": "in", "mode": "action",
                                       "cardinality": "one", "type": {"type": "null"}}
    assert all(p["cardinality"] == "one" for p in definition["ports"])
    assert definition["defaults"] == {}
    assert definition["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert definition["execution"] == {"behavior": "pure", "effects": []}
    assert definition["implementation"]["code"] == {**original, "entrypoint": "execute_total"}
    definition["implementation"]["code"]["source"]["object"] = "changed"
    assert code == original
    assert math_nodes.math_definition(code, "sum")["ports"][1]["cardinality"] == "many"


def test_editable_composition_retains_exact_observations_and_revisions(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sentinel = tmp_path / "external.txt"
    sentinel.write_bytes(b"unchanged")
    with open_workspace(workspace) as runtime:
        nodes, definitions, codes = setup(runtime)
        snapshot = rows(runtime)
        assert preview(runtime, nodes["total"])["value"] == j(4)
        assert preview(runtime, nodes["multiply"])["value"] == j(40)
        assert rows(runtime) == snapshot and occurrences(runtime) == 0
        original_request = request(runtime, nodes["total"], "original")
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        result, execution = saved(runtime, receipt), evidence(runtime, receipt)
        assert result["value"] == j(4)
        assert execution["status"] == "succeeded" and execution["definition"] == definitions["total"]
        input_observation = execution["inputs"]["input"]
        assert input_observation["value"] == j([2, 3, -1])
        assert execution["outputs"] == {"value": result}
        state_revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        expected_sources = [{"kind": "state", "ref": nodes["text"], "revision": state_revision},
                            *[{"kind": "definition", **definitions[key]} for key in ("text", "decode")]]
        assert input_observation["sources"] == expected_sources
        assert result["sources"] == expected_sources + [{"kind": "definition", **definitions["total"]}]
        for key in ("text", "decode", "total"):
            record = runtime.inspect(definitions[key]["ref"])
            assert record["revision"] == definitions[key]["revision"]
            consumed_code = record["body"]["implementation"]["code"]
            assert consumed_code["source"] == codes[key]["source"]
            captured = runtime.read({"kind": "capture", "capture": consumed_code["source"]})
            assert hashlib.sha256(captured["value"]["value"].encode()).hexdigest() == codes[key]["sha256"]
            assert captured["sources"][0]["revision"] == codes[key]["sha256"]
        assert occurrences(runtime) == 1
        change_text(runtime, nodes["text"], "[8,0.5]")
        assert preview(runtime, nodes["multiply"])["value"] == j(85.0)
        assert occurrences(runtime) == 1
        later = runtime.invoke(request(runtime, nodes["total"], "later"))
        assert saved(runtime, later)["value"] == j(8.5)
        assert evidence(runtime, receipt) == execution and saved(runtime, receipt) == result
        def forbidden(*args):
            pytest.fail("Saved output or accepted replay reevaluated a leaf")
        monkeypatch.setattr(runtime, "_leaf", forbidden)
        snapshot = rows(runtime)
        assert runtime.invoke(original_request) == receipt and saved(runtime, receipt) == result
        assert rows(runtime) == snapshot
    with open_workspace(workspace) as runtime:
        monkeypatch.setattr(runtime, "_leaf", forbidden)
        snapshot = rows(runtime)
        assert evidence(runtime, receipt) == execution and saved(runtime, receipt) == result
        assert saved(runtime, later)["value"] == j(8.5)
        assert runtime.invoke(original_request) == receipt
        assert occurrences(runtime) == 2 and rows(runtime) == snapshot
    assert sentinel.read_bytes() == b"unchanged"


def test_projection_output_binds_directly_to_total(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        nodes, definitions, _ = setup(runtime, '[{"amount":2},{"amount":3},{"amount":-1}]', project=True)
        snapshot = rows(runtime)
        assert preview(runtime, nodes["total"])["value"] == j(4)
        assert preview(runtime, nodes["multiply"])["value"] == j(40)
        assert rows(runtime) == snapshot
        receipt = runtime.invoke(request(runtime, nodes["total"], "projected"))
        assert saved(runtime, receipt)["value"] == j(4)
        observed = evidence(runtime, receipt)["inputs"]["input"]
        assert observed["value"] == j([2, 3, -1])
        assert {"kind": "definition", **definitions["project"]} in observed["sources"]
        assert occurrences(runtime) == 1


@pytest.mark.parametrize("document,error", [
    ("[1,true]", "invalid_command"), ("[1e308,1e308,-1e308]", "invalid_command"),
    ('[1,"private"]', "invalid_command"),
    ("[" + ",".join(["0"] * 1025) + "]", "size_limit"),
])
def test_failure_correction_and_original_evidence_survive_reopen(tmp_path, document, error):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        nodes, _, _ = setup(runtime, document)
        original = request(runtime, nodes["total"], "failed")
        receipt = runtime.invoke(original)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = evidence(runtime, receipt)
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["inputs"]["input"]["value"] == j(json.loads(document))
        assert failed["error"] == {"code": error, "message": {
            "invalid_command": "Total requires an array of finite built-in numbers",
            "size_limit": "Total exceeds a resource limit"}[error], "refs": [], "evidence": []}
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change_text(runtime, nodes["text"], "[2,3,-1]")
        corrected = runtime.invoke(request(runtime, nodes["total"], "corrected"))
        assert saved(runtime, corrected)["value"] == j(4)
        assert evidence(runtime, receipt) == failed
        assert occurrences(runtime) == 2
    with open_workspace(workspace) as runtime:
        snapshot = rows(runtime)
        assert evidence(runtime, receipt) == failed
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, corrected)["value"] == j(4)
        assert runtime.invoke(original) == receipt and rows(runtime) == snapshot


def test_existing_decoder_rejects_malformed_unicode_before_total_admission(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        nodes, _, _ = setup(runtime, '[1,"\\ud800"]')
        receipt = runtime.invoke(request(runtime, nodes["total"], "bad-unicode"))
        assert receipt["disposition"] == "rejected"
        assert receipt["error"]["code"] == "invalid_unicode"  # Existing decoder vocabulary.
        assert occurrences(runtime) == 0


@pytest.mark.parametrize("inputs,error", [({}, "missing_port"),
    ({"input": {"kind": "text", "value": "[1]"}}, "invalid_command")])
def test_required_input_admission(tmp_path, inputs, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Admission"})["refs"]["composition"]
        definition = put(runtime, total.total_definition(publish(runtime, root, total)))
        node = edit(runtime, root, [add("total", definition)])["total"]
        receipt = runtime.invoke(request(runtime, node, "invalid", inputs))
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert receipt["refs"] == {} and occurrences(runtime) == 0


def test_executable_documented_composition():
    document = ROOT / "docs/json-numeric-total.md"
    example = document.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(document), "exec"), {})


def run_process(args, cwd, environment=None):
    result = subprocess.run(args, cwd=cwd, env=environment, capture_output=True, text=True,
        encoding="utf-8", timeout=600,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    print(result.stdout, end="")
    print(result.stderr, end="", file=sys.stderr)
    assert result.returncode == 0, f"Command failed with exit {result.returncode}: {args}"


if __name__ == "__main__":
    SCRATCH.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="candidate-", dir=SCRATCH) as temporary:
        scratch = Path(temporary)
        source, target = scratch / "source", scratch / "target"
        shutil.copytree(ROOT / "src", source / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
        for name in ("pyproject.toml", "README.md"):
            shutil.copyfile(ROOT / name, source / name)
        run_process([sys.executable, "-B", "-c",
            "from setuptools.build_meta import build_wheel; build_wheel('../wheels')"], source)
        wheel, = (scratch / "wheels").glob("*.whl")
        run_process([sys.executable, "-B", "-m", "pip", "install", "--no-deps", "--no-compile",
                     "--target", str(target), str(wheel)], scratch)
        assert (target / "plaina/json_numeric_total.py").read_bytes() == (ROOT / "src/plaina/json_numeric_total.py").read_bytes()
        print("Wheel SHA256:", hashlib.sha256(wheel.read_bytes()).hexdigest(), flush=True)
        environment = dict(os.environ, PYTHONPATH=str(target), PYTHONDONTWRITEBYTECODE="1",
                           TEMP=str(scratch), TMP=str(scratch))
        suites = sys.argv[1:] or ["tests/test_json_numeric_total.py"]
        run_process([sys.executable, "-m", "pytest", *suites, "-q", "-p", "no:cacheprovider"], ROOT, environment)
