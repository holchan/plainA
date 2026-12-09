"""Numerical oracles, real FileStore/Runtime activation and executable guide."""

from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
import hashlib
import os
from pathlib import Path
import subprocess
import sys

import pytest

from plaina import math_nodes
from plaina.api import ApiError
from plaina.math_nodes import calculate, math_definition
from plaina.runtime import open_workspace
from test_runtime import add, binding, command, definition, edit, page, port, put, saved, submit


# Literal answers distinguish operand ordering, equality, and strict inequalities.
CASES = [
    ("add", -7, 12, 5),
    ("subtract", -7, 12, -19),
    ("multiply", -7, 12, -84),
    ("divide", -7, 2, -3.5),
    ("equal", 3, 3.0, True),
    ("equal", 3, 4, False),
    ("not_equal", 3, 3.0, False),
    ("not_equal", 3, 4, True),
    ("less_than", -2, 3, True),
    ("less_than", 3, 3, False),
    ("less_equal", 3, 3, True),
    ("less_equal", 4, 3, False),
    ("greater_than", 4, 3, True),
    ("greater_than", 3, 3, False),
    ("greater_equal", 3, 3, True),
    ("greater_equal", -2, 3, False),
]
OPERATIONS = tuple(dict.fromkeys(case[0] for case in CASES))


def tagged(value):
    return {"kind": "json", "value": value}


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        # This is installed provenance, not a synthetic artifact or injected store.
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact, "Run against a wheel installed into an isolated target"
        source = Path(math_nodes.__file__).read_bytes()
        file = command(runtime, "file.create", {
            "owner": root, "relative_path": "math_nodes.py",
            "content": source.decode("utf-8"), "encoding": "utf-8", "immutable": True,
        })["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        code = {"source": capture, "sha256": hashlib.sha256(source).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}
        yield runtime, root, code


def place(host, operation):
    runtime, root, code = host
    definition = put(runtime, math_definition(code, operation))
    node = edit(runtime, root, [add(operation, definition)])["refs"][operation]
    return node, definition


@pytest.mark.parametrize("operation,left,right,expected", CASES)
def test_direct_calculation(operation, left, right, expected):
    result = calculate(operation, left, right)
    assert result == expected
    assert type(result) is type(expected)


@pytest.mark.parametrize("operation", ["add", "subtract", "multiply", "divide"])
def test_fraction_oracle_for_binary_exact_floats_and_large_integers(operation):
    # Fractions supply an independent exact rational oracle, including mixed signs.
    left, right = Fraction(-29, 8), Fraction(7, 4)
    exact = {"add": left + right, "subtract": left - right,
             "multiply": left * right, "divide": left / right}[operation]
    assert calculate(operation, float(left), float(right)) == float(exact)
    integer = 2**200 + 1
    if operation != "divide":
        exact_integer = {"add": Fraction(integer) + 3,
                         "subtract": Fraction(integer) - 3,
                         "multiply": Fraction(integer) * 3}[operation]
        result = calculate(operation, integer, 3)
        assert result == exact_integer
        assert type(result) is int


def test_comparisons_preserve_large_integer_precision_and_native_float_equality():
    assert calculate("equal", 2**53 + 1, float(2**53)) is False
    assert calculate("greater_than", 2**53 + 1, float(2**53)) is True
    assert calculate("equal", 0.1 + 0.2, 0.3) is False
    assert calculate("equal", -0.0, 0) is True
    assert calculate("divide", 0, -2) == 0


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("invalid", [True, "12", None, Decimal("1.5"), float("nan"),
                                   float("inf"), float("-inf")])
def test_all_operations_reject_coercion_and_nonfinite_operands(operation, side, invalid):
    operands = {"left": 1, "right": 2, side: invalid}
    with pytest.raises(ApiError) as failure:
        calculate(operation, **operands)
    assert failure.value.error["code"] == "invalid_command"
    assert side in failure.value.error["message"]


@pytest.mark.parametrize("zero", [0, 0.0, -0.0])
def test_division_by_zero_is_an_explicit_error(zero):
    with pytest.raises(ApiError, match="Division by zero") as failure:
        calculate("divide", 1, zero)
    assert failure.value.error["code"] == "invalid_result"


@pytest.mark.parametrize("operation,left,right", [
    ("add", 1e308, 1e308), ("subtract", -1e308, 1e308),
    ("multiply", 1e308, 2), ("divide", 1e308, 1e-308),
    ("divide", 10**400, 1), ("add", 10**400, 0.5),
])
def test_nonfinite_and_float_conversion_overflow_never_return_a_value(operation, left, right):
    with pytest.raises(ApiError) as failure:
        calculate(operation, left, right)
    assert failure.value.error["code"] == "invalid_result"


@pytest.mark.parametrize("operation", ["power", "", None, [], True])
def test_unknown_operations_are_refused_without_fallback(operation):
    with pytest.raises(ApiError) as failure:
        calculate(operation, 1, 2)
    assert failure.value.error["code"] == "invalid_declaration"
    with pytest.raises(ApiError) as failure:
        math_definition({}, operation)
    assert failure.value.error["code"] == "invalid_declaration"


@pytest.mark.parametrize("operation,left,right,expected", CASES)
def test_real_runtime_activation_and_declarations(host, operation, left, right, expected):
    runtime, _, code = host
    original_code = deepcopy(code)
    node, definition = place(host, operation)
    assert code == original_code
    declaration = runtime.inspect(definition["ref"])["body"]
    assert declaration["execution"] == {"behavior": "pure", "effects": []}
    assert declaration["state"] == {
        "schema": {"type": "object", "additionalProperties": False}, "initial": {},
    }
    ports = {port["id"]: port for port in declaration["ports"]}
    for name in ("left", "right"):
        assert ports[name]["direction"] == "in"
        assert ports[name]["cardinality"] == "one"
        assert ports[name]["type"]["properties"]["value"] == {"type": "number"}
    kind = "boolean" if type(expected) is bool else "number"
    assert ports["value"]["type"]["properties"]["value"] == {"type": kind}

    receipt = submit(runtime, node, "calculate", {"left": tagged(left), "right": tagged(right)})
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded"
    assert execution["dispatch"] == "not_dispatched"
    assert execution["inputs"]["left"]["value"] == tagged(left)
    result = saved(runtime, receipt)
    assert result["value"] == tagged(expected)
    assert type(result["value"]["value"]) is type(expected)
    assert {"kind": "definition", **definition} in result["sources"]
    assert submit(runtime, node, "calculate", {"left": tagged(left), "right": tagged(right)}) == receipt


@pytest.mark.parametrize("operation,left,right,message", [
    ("divide", 1, 0, "Division by zero"),
    ("add", 1e308, 1e308, "nonfinite"),
    ("multiply", 1e308, 2, "nonfinite"),
    ("divide", 10**400, 1, "overflow"),
])
def test_runtime_failure_publishes_no_output_and_later_valid_inputs_work(host, operation, left, right, message):
    runtime, _, _ = host
    node, _ = place(host, operation)
    receipt = submit(runtime, node, "bad", {"left": tagged(left), "right": tagged(right)})
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "failed"
    assert execution["outputs"] is None
    assert execution["dispatch"] == "not_dispatched"
    assert execution["error"]["code"] == "invalid_result"
    assert message in execution["error"]["message"]
    assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
    valid = submit(runtime, node, "valid", {"left": tagged(6), "right": tagged(2)})
    assert runtime.inspect(valid["refs"]["execution"])["body"]["status"] == "succeeded"


@pytest.mark.parametrize("invalid", [True, None, "3", [3], float("nan"), float("inf")])
@pytest.mark.parametrize("operation", ["add", "equal"])
def test_runtime_rejects_invalid_numeric_inputs_before_acceptance(host, invalid, operation):
    runtime, _, _ = host
    node, _ = place(host, operation)
    receipt = runtime.invoke({"id": "invalid", "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": {"left": tagged(invalid), "right": tagged(2)}, "parent": None,
    }})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == "invalid_command"
    assert "execution" not in receipt["refs"]


def test_missing_input_is_not_zero_and_boolean_output_cannot_feed_numeric_input(host):
    runtime, root, _ = host
    node, numeric = place(host, "add")
    comparison, boolean = place(host, "equal")
    receipt = runtime.invoke({"id": "missing", "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "expected_definition": numeric["revision"],
        "inputs": {"left": tagged(1)}, "parent": None,
    }})
    assert receipt["error"]["code"] == "missing_port"
    receipt = runtime.invoke({"id": "invalid-binding", "op": "graph.edit", "args": {
        "composition": root, "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": [binding(("equal", "value"), ("add", "left"))],
    }})
    assert receipt["error"]["code"] == "invalid_declaration"
    assert runtime.inspect(comparison)["body"]["definition"] == boolean


def test_definition_records_do_not_share_mutable_configuration(host):
    _, _, code = host
    first = math_definition(code, "add")
    second = math_definition(code, "add")
    first["ports"][1]["type"]["properties"]["value"]["type"] = "string"
    first["implementation"]["code"]["source"]["object"] = "changed"
    assert second["ports"][1]["type"]["properties"]["value"]["type"] == "number"
    assert second["implementation"]["code"]["source"] == code["source"]


def test_current_evaluation_composes_pure_bindings_without_creating_an_occurrence(host):
    runtime, root, code = host
    schema = math_definition(code, "multiply")["ports"][1]["type"]
    constant = definition(runtime, runtime.sources,
        'def execute(context, inputs): return {"value": {"kind": "json", "value": 2.5}}',
        [port("value", schema=schema)])
    node, _ = place(host, "multiply")
    edit(runtime, root, [add("constant", constant),
        binding(("constant", "value"), ("multiply", "left")),
        binding(("constant", "value"), ("multiply", "right"))])
    cursor = runtime.inspect(node)["cursor"]
    result = runtime.evaluate({"node": node, "port": "value"})
    assert result["value"] == tagged(6.25)
    assert runtime.changes(cursor)["changes"] == []
    assert runtime.inspect(node)["body"]["state"] == {}


def test_composed_guide_calculation_reopens_and_preserves_original_outputs(tmp_path):
    guide = (Path(__file__).resolve().parents[1] / "docs" / "math-nodes.md").read_text(encoding="utf-8")
    example = guide.split("```python\n", 1)[1].split("```", 1)[0]
    # Execute the actual user example in a fresh process outside the source tree.
    checks = '''
with open_workspace(sys.argv[1]) as runtime:
    assert runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": "total"})["value"] == {"kind": "json", "value": 8.0}
    assert runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": "over_limit"})["value"] == {"kind": "json", "value": True}
    # A second occurrence uses fresh inputs; the old occurrence remains evidence.
    inputs["people"] = {"kind": "json", "value": 0}
    failed = invoke("execution.submit", target={"node": node, "port": "run"},
                    expected_definition=calculation["revision"], inputs=inputs, parent=None)
    failed_body = runtime.inspect(failed["refs"]["execution"])["body"]
    assert failed_body["status"] == "failed"
    assert failed_body["error"]["code"] == "invalid_result"
    assert failed_body["outputs"] is None
    assert runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": "total"})["value"]["value"] == 8.0
    sources = runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                            "port": "over_limit"})["sources"]
    assert len([source for source in sources if source["kind"] == "definition"]) == 5
'''
    process = subprocess.run(
        [sys.executable, "-B", "-c", example + checks, str(tmp_path / "calculation")],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert process.stdout.strip() == "8.0 True"
