"""Numerical oracles, real FileStore/Runtime activation and executable guide."""

from copy import deepcopy
from contextlib import closing
from decimal import Decimal
from fractions import Fraction
import hashlib
import os
from pathlib import Path
import subprocess
import sqlite3
import struct
import sys

import pytest

from plaina import math_nodes
from plaina.api import ApiError
from plaina.math_nodes import (calculate, math_definition, maximum_values, minimum_values,
                               product_values, sum_values)
from plaina.runtime import open_workspace
from plaina.sources import FileStore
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


def numeric_producers(host, values, targets=("sum",)):
    runtime, root, code = host
    assert isinstance(runtime.sources, FileStore)
    schema = math_definition(code, "add")["ports"][1]["type"]
    source = '''
def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": state["value"]["value"]["number"]},
                      "sources": state["sources"]}}
'''
    file = command(runtime, "file.create", {"owner": root, "relative_path": "numbers.py",
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    producer = put(runtime, {"ports": [port("value", schema=schema)], "defaults": {},
        "state": {"schema": {"type": "object", "required": ["number"],
            "additionalProperties": False, "properties": {"number": {"type": "number"}}},
            "initial": {"number": 0}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {
            **code, "source": capture, "sha256": hashlib.sha256(source.encode()).hexdigest(),
            "entrypoint": "execute"}}})
    # Both placement and connection storage order differ from binding order a,c,b.
    refs = edit(runtime, root, [add(key, producer, initial={"number": value})
        for key, value in zip(("a", "b", "c"), (values[0], values[2], values[1]))])["refs"]
    edit(runtime, root, [link for target in targets for link in (
        binding(("b", "value"), (target, "values"), 30),
        binding(("a", "value"), (target, "values"), 10),
        binding(("c", "value"), (target, "values"), 20))])
    return refs


def place(host, operation):
    runtime, root, code = host
    definition = put(runtime, math_definition(code, operation))
    node = edit(runtime, root, [add(operation, definition)])["refs"][operation]
    return node, definition


@pytest.mark.parametrize("values,expected", [
    ([], 0), ([7], 7), ([-2.5], -2.5), ([4, 4, -3], 5),
    ([-7, -12, 5], -14), ([2**200 + 1, 3, -(2**200)], 4),
    ([2**200 + 1, 3], 2**200 + 4), ([3] * 1024, 3072),
    ([1e16, -1e16, 1], 1.0), ([1e16, 1, -1e16], 0.0),
])
def test_sum_values_exact_answers_order_types_and_unchanged_inputs(values, expected):
    original = values.copy()
    result = sum_values(values)
    assert result == expected
    assert type(result) is type(expected)
    assert values == original


def test_sum_values_exact_rational_oracle_for_mixed_binary_floats():
    # These representable fractions have no rounding at intermediate boundaries.
    result = sum_values([-3.625, 2, 1.75, -0.125])
    assert Fraction(result) == Fraction(-29, 8) + 2 + Fraction(7, 4) - Fraction(1, 8)
    assert type(result) is float


class IntegerSubclass(int):
    pass


class FloatSubclass(float):
    pass


class ListSubclass(list):
    pass


@pytest.mark.parametrize("values,expected", [
    ([], 1), ([7], 7), ([2, -3, 4], -24), ([2**60 + 1, 3], 3458764513820540931),
    ([-3.625, 2, 1.75, -0.125], 1.5859375), ([1] * 1024, 1),
    ([0, 2.5], 0.0), ([0.0, -2], -0.0), ([-0.0, 2], -0.0),
])
def test_product_exact_answers_types_signed_zero_and_unchanged_inputs(values, expected):
    original = values.copy()
    result = product_values(values)
    assert result == expected
    assert type(result) is type(expected)
    if type(result) is float:
        assert struct.pack(">d", result) == struct.pack(">d", expected)
    assert len(values) == len(original)
    assert all(value is before for value, before in zip(values, original))


def test_product_fraction_oracle_and_order_sensitive_overflow():
    # Exact binary fractions have no rounding at any intermediate step.
    assert Fraction(product_values([-3.625, 2, 1.75, -0.125])) == (
        Fraction(-29, 8) * 2 * Fraction(7, 4) * Fraction(-1, 8))
    assert product_values([1e308, 1e-308, 2.0]) == 1.9999999999999998
    with pytest.raises(ApiError) as failure:
        product_values([1e308, 2.0, 1e-308])
    assert failure.value.error["code"] == "invalid_result"


@pytest.mark.parametrize("invalid", [True, False, None, "private-factor-7351", [], {},
    (), complex(7351, 1), Decimal("7351.25"), Fraction(7351, 4),
    IntegerSubclass(7351), FloatSubclass(7351.25), ListSubclass([1]),
    float("nan"), float("inf"), float("-inf")])
def test_product_validates_all_factors_before_arithmetic_without_payloads(invalid):
    # A single-pass fold would return invalid_result before finding the bad member.
    for values in ([0, invalid], [1e308, 2.0, invalid]):
        original = values.copy()
        with pytest.raises(ApiError) as failure:
            product_values(values)
        assert failure.value.error == {"code": "invalid_command", "message": (
            "values must contain only finite numbers" if type(invalid) is float else
            "values must contain only integers or floats, excluding booleans"),
            "refs": [], "evidence": []}
        assert len(values) == len(original)
        assert all(value is before for value, before in zip(values, original))


def test_product_requires_bounded_builtin_list_without_consuming_iterators():
    iterator = iter([2, 3])
    generator = (value for value in [2, 3])
    for invalid in (None, True, 2, 2.5, "private-factor-7351", (2, 3), {2, 3}, {},
                    ListSubclass([2, 3]), iterator, generator, [1] * 1025):
        with pytest.raises(ApiError) as failure:
            product_values(invalid)
        assert failure.value.error == {"code": "invalid_command",
            "message": "values must be a list of at most 1024 numbers",
            "refs": [], "evidence": []}
    assert list(iterator) == [2, 3]
    assert list(generator) == [2, 3]


@pytest.mark.parametrize("values,message", [
    ([1e308, 2.0, 0], "Arithmetic result is nonfinite; use smaller operands"),
    ([10**400, 0.5, 0], "Arithmetic overflow; use smaller operands"),
    ([0.0, 10**400], "Arithmetic overflow; use smaller operands"),
])
def test_product_evaluates_every_intermediate_even_with_zero(values, message):
    original = values.copy()
    with pytest.raises(ApiError) as failure:
        product_values(values)
    assert failure.value.error == {
        "code": "invalid_result", "message": message, "refs": [], "evidence": []}
    assert values == original


EXTREMA = (minimum_values, maximum_values)


@pytest.mark.parametrize("values,smallest,largest", [
    ([7], 7, 7), ([-2.5], -2.5, -2.5), ([-7, -12, -3], -12, -3),
    ([4, 4, -3], -3, 4), ([2, -3.5, 1.25], -3.5, 2),
    ([1, 1.0], 1, 1), ([1.0, 1], 1.0, 1.0),
    ([2**53 + 1, float(2**53)], 9007199254740992.0, 9007199254740993),
    ([float(2**53), 2**53 + 1], 9007199254740992.0, 9007199254740993),
    ([10**400, 1e308, -(10**400)], -(10**400), 10**400),
    (list(range(-512, 512)), -512, 511), ([3] * 1024, 3, 3),
])
def test_extrema_exact_answers_types_and_unchanged_inputs(values, smallest, largest):
    original = values.copy()
    for reduce, expected in zip(EXTREMA, (smallest, largest)):
        result = reduce(values)
        assert result == expected
        assert type(result) is type(expected)
        assert len(values) == len(original)
        assert all(value is before for value, before in zip(values, original))


@pytest.mark.parametrize("reduce", EXTREMA)
@pytest.mark.parametrize("values,zero_bytes", [
    ([-0.0, 0.0], "8000000000000000"),
    ([0.0, -0.0], "0000000000000000"),
    ([-0.0, 0], "8000000000000000"),
])
def test_extrema_keep_first_equal_signed_zero(reduce, values, zero_bytes):
    # IEEE-754 bytes independently distinguish zero signs; numeric equality cannot.
    original = [struct.pack(">d", value) for value in values]
    result = reduce(values)
    assert type(result) is float
    assert struct.pack(">d", result) == bytes.fromhex(zero_bytes)
    assert [struct.pack(">d", value) for value in values] == original
    assert type(reduce([0, -0.0])) is int


@pytest.mark.parametrize("reduce", EXTREMA)
@pytest.mark.parametrize("invalid", [True, False, None, "private-operand-7351", [], {},
    (), {1}, b"7351", complex(7351, 1), Decimal("7351.25"), Fraction(7351, 4),
    IntegerSubclass(7351), FloatSubclass(7351.25), ListSubclass([1]),
    float("nan"), float("inf"), float("-inf")])
def test_extrema_validate_trailing_members_without_payload_or_mutation(reduce, invalid):
    values = [-(10**400), 10**400, invalid]
    original = values.copy()
    with pytest.raises(ApiError) as failure:
        reduce(values)
    assert failure.value.error == {"code": "invalid_command", "message": (
        "values must contain only finite numbers" if type(invalid) is float else
        "values must contain only integers or floats, excluding booleans"),
        "refs": [], "evidence": []}
    assert len(values) == len(original)
    assert all(value is before for value, before in zip(values, original))


@pytest.mark.parametrize("reduce", EXTREMA)
@pytest.mark.parametrize("invalid", [[], [1] * 1025, None, True, 1, 1.0, "private-operand-7351",
    b"123", (1, 2), {1, 2}, {"number": 1}, ListSubclass([1, 2])])
def test_extrema_require_a_nonempty_bounded_builtin_list(reduce, invalid):
    original = invalid.copy() if isinstance(invalid, list) else None
    with pytest.raises(ApiError) as failure:
        reduce(invalid)
    assert failure.value.error == {"code": "invalid_command",
        "message": "values must be a nonempty list of at most 1024 numbers",
        "refs": [], "evidence": []}
    if original is not None:
        assert invalid == original


@pytest.mark.parametrize("reduce", EXTREMA)
@pytest.mark.parametrize("factory", [iter, lambda values: (value for value in values)])
def test_extrema_refuse_iterators_without_consuming_them(reduce, factory):
    values = factory([2, 1])
    with pytest.raises(ApiError) as failure:
        reduce(values)
    assert failure.value.error["code"] == "invalid_command"
    assert list(values) == [2, 1]


@pytest.mark.parametrize("operation", ["minimum", "maximum"])
def test_extrema_declarations_empty_failure_and_new_command_recovery(host, operation):
    runtime, _, code = host
    original_code = deepcopy(code)
    node, ref = place(host, operation)
    body = runtime.inspect(ref["ref"])["body"]
    schema = math_definition(code, "add")["ports"][1]["type"]
    assert code == original_code
    assert body["ports"] == [port("run", "in", action=True),
        port("values", "in", schema=schema, many=True), port("value", schema=schema)]
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["state"] == {
        "schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {}
    cursor = runtime.inspect(node)["cursor"]
    current = runtime.evaluate({"node": node, "port": "value"})
    assert current["error"]["code"] == "invalid_command"
    assert runtime.changes(cursor)["changes"] == []
    failed = submit(runtime, node, "empty-extremum")
    execution = runtime.inspect(failed["refs"]["execution"])["body"]
    assert execution["status"] == "failed"
    assert execution["dispatch"] == "not_dispatched"
    assert execution["inputs"] == {"values": {"value": tagged([]), "sources": []}}
    assert execution["outputs"] is None
    assert execution["error"]["code"] == "invalid_command"
    assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
    numeric_producers(host, [17, 17, 17], targets=(operation,))
    valid = submit(runtime, node, "connected-extremum")
    assert saved(runtime, valid)["value"] == tagged(17)
    assert submit(runtime, node, "empty-extremum") == failed
    assert runtime.inspect(failed["refs"]["execution"])["body"] == execution
    with pytest.raises(ApiError) as failure:
        calculate(operation, 1, 2)
    assert failure.value.error["code"] == "invalid_declaration"


@pytest.mark.parametrize("values,smallest,largest,expected_range,zero_bytes", [
    ([2**60 + 1, -7, 3], -7, 1152921504606846977, 1152921504606846984, None),
    ([1, 1.0, 1], 1, 1, 0, None),
    ([1.0, 1, 1.0], 1.0, 1.0, 0.0, None),
    ([-0.0, 0.0, 0], -0.0, -0.0, 0.0, "8000000000000000"),
    ([0.0, -0.0, 0], 0.0, 0.0, 0.0, "0000000000000000"),
])
def test_extrema_order_range_provenance_and_durable_occurrences(host, tmp_path,
        values, smallest, largest, expected_range, zero_bytes):
    runtime, root, code = host
    # Place the fixed graph in one public edit, without repeated intermediate graphs.
    operations = ("minimum", "maximum", "subtract", "equal")
    definitions = {operation: put(runtime, math_definition(code, operation))
                   for operation in operations}
    placed = edit(runtime, root, [add(operation, definitions[operation])
                                  for operation in operations])["refs"]
    nodes = {operation: placed[operation] for operation in ("minimum", "maximum")}
    producers = numeric_producers(host, values, targets=tuple(nodes))
    range_node, comparison = placed["subtract"], placed["equal"]
    edit(runtime, root, [binding(("maximum", "value"), ("subtract", "left")),
        binding(("minimum", "value"), ("subtract", "right")),
        binding(("subtract", "value"), ("equal", "left"))])
    sink_path = tmp_path / "sink.txt"
    schema = math_definition(code, "add")["ports"][1]["type"]
    sink = definition(runtime, runtime.sources, '''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("a", encoding="utf-8") as stream:
        stream.write(str(inputs["input"]["value"]["value"]) + "\\n")
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in", schema=schema),
        port("value", schema=schema)], "explicit", ["local_commit"])
    sink_node = edit(runtime, root, [add("sink", sink, {"sink": str(sink_path)}),
        binding(("subtract", "value"), ("sink", "input"))])["refs"]["sink"]
    observations = [runtime.evaluate({"node": producers[key], "port": "value"})
                    for key in ("a", "c", "b")]
    sources = [source for observation in observations for source in observation["sources"]]
    cursor = runtime.inspect(root)["cursor"]
    currents = {}
    for operation, expected in (("minimum", smallest), ("maximum", largest)):
        current = runtime.evaluate({"node": nodes[operation], "port": "value"})
        assert current["value"] == tagged(expected)
        assert type(current["value"]["value"]) is type(expected)
        if zero_bytes is not None:
            assert struct.pack(">d", current["value"]["value"]) == bytes.fromhex(zero_bytes)
        assert all(source in current["sources"] for source in sources)
        currents[operation] = current
    assert runtime.evaluate({"node": range_node, "port": "value"})["value"] == tagged(expected_range)
    assert runtime.changes(cursor)["changes"] == []
    assert not sink_path.exists()
    originals = {}
    for operation, node in nodes.items():
        receipt = submit(runtime, node, "original-" + operation)
        body = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert body["status"] == "succeeded"
        assert body["dispatch"] == "not_dispatched"
        consumed = body["inputs"]["values"]
        assert consumed["value"] == tagged([tagged(value) for value in values])
        assert [type(item["value"]) for item in consumed["value"]["value"]] == [
            type(value) for value in values]
        if zero_bytes is not None:
            assert [struct.pack(">d", item["value"]) for item in consumed["value"]["value"]] == [
                struct.pack(">d", value) for value in values]
        assert all(source in consumed["sources"] for source in sources)
        output = saved(runtime, receipt)
        assert output == currents[operation]
        assert type(output["value"]["value"]) is type(currents[operation]["value"]["value"])
        originals[operation] = (receipt, body, output)
    compared = submit(runtime, comparison, "compare-range", {"right": tagged(expected_range)})
    compared_output = saved(runtime, compared)
    assert compared_output["value"] == tagged(True)
    for _, _, output in originals.values():
        assert all(source in compared_output["sources"] for source in output["sources"])
    for key, number in (("a", 8), ("c", 9), ("b", 10)):
        command(runtime, "state.compare_set", {"instance": producers[key],
            "expected_revision": "s0", "value": {"number": number}})
    fresh = {}
    for operation, expected in (("minimum", 8), ("maximum", 10)):
        current = runtime.evaluate({"node": nodes[operation], "port": "value"})
        assert current["value"] == tagged(expected)
        fresh[operation] = submit(runtime, nodes[operation], "updated-" + operation)
        assert saved(runtime, fresh[operation]) == current
        assert saved(runtime, originals[operation][0]) == originals[operation][2]
        assert current["sources"] != originals[operation][2]["sources"]
    assert not sink_path.exists()
    submit(runtime, sink_node, "explicit-sink")
    assert sink_path.read_text() == "2\n"
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        cursor = reopened.inspect(root)["cursor"]
        for operation, (receipt, body, output) in originals.items():
            assert submit(reopened, nodes[operation], "original-" + operation) == receipt
            retained_output = saved(reopened, receipt)
            assert retained_output == output
            assert type(retained_output["value"]["value"]) is type(output["value"]["value"])
            retained_body = reopened.inspect(receipt["refs"]["execution"])["body"]
            assert retained_body == body
            retained_values = retained_body["inputs"]["values"]["value"]["value"]
            assert [type(item["value"]) for item in retained_values] == [type(value) for value in values]
            if zero_bytes is not None:
                assert struct.pack(">d", retained_output["value"]["value"]) == bytes.fromhex(zero_bytes)
                assert [struct.pack(">d", item["value"]) for item in retained_values] == [
                    struct.pack(">d", value) for value in values]
            assert submit(reopened, nodes[operation], "updated-" + operation) == fresh[operation]
        assert reopened.changes(cursor)["changes"] == []
        assert sink_path.read_text() == "2\n"


@pytest.mark.parametrize("invalid", [True, False, None, "private-operand-7351", [], {},
    Decimal("7351.25"), Fraction(7351, 4), IntegerSubclass(7351), FloatSubclass(7351.25),
    float("nan"), float("inf"), float("-inf")])
def test_sum_values_refuses_invalid_members_without_payload_or_mutation(invalid):
    values = [11, invalid, 13]
    original = values.copy()
    with pytest.raises(ApiError) as failure:
        sum_values(values)
    assert failure.value.error == {
        "code": "invalid_command", "message": (
            "right must be finite" if type(invalid) is float else
            "right must be an integer or float, excluding booleans"),
        "refs": [], "evidence": [],
    }
    assert all(value is before for value, before in zip(values, original))


@pytest.mark.parametrize("invalid", [None, True, "123", (1, 2), {1, 2}, {},
    ListSubclass([1, 2]), iter([1, 2]), [1] * 1025])
def test_sum_values_requires_a_bounded_builtin_list(invalid):
    with pytest.raises(ApiError) as failure:
        sum_values(invalid)
    assert failure.value.error == {"code": "invalid_command",
        "message": "values must be a list of at most 1024 numbers", "refs": [], "evidence": []}
    if type(invalid) is list:
        assert invalid == [1] * 1025


@pytest.mark.parametrize("values,message", [
    ([1e308, 1e308, -1e308], "Arithmetic result is nonfinite; use smaller operands"),
    ([10**400, 0.5, -(10**400)], "Arithmetic overflow; use smaller operands"),
    ([0.5, 10**400], "Arithmetic overflow; use smaller operands"),
])
def test_sum_values_refuses_intermediate_overflow_without_partial_total(values, message):
    original = values.copy()
    with pytest.raises(ApiError) as failure:
        sum_values(values)
    assert failure.value.error == {
        "code": "invalid_result", "message": message, "refs": [], "evidence": []}
    assert values == original


@pytest.mark.parametrize("operation,identity", [("sum", 0), ("product", 1)])
def test_list_arithmetic_definition_and_empty_runtime_fold(host, operation, identity):
    runtime, _, code = host
    original = deepcopy(code)
    node, ref = place(host, operation)
    body = runtime.inspect(ref["ref"])["body"]
    assert code == original
    assert body["ports"] == [port("run", "in", action=True),
        port("values", "in", schema=math_definition(code, "add")["ports"][1]["type"], many=True),
        port("value", schema=math_definition(code, "add")["ports"][1]["type"])]
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
    assert body["ports"] == math_definition(code, "sum")["ports"]
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["state"] == {
        "schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {}
    cursor = runtime.inspect(node)["cursor"]
    assert runtime.evaluate({"node": node, "port": "value"})["value"] == tagged(identity)
    assert runtime.changes(cursor)["changes"] == []
    receipt = submit(runtime, node, "empty-" + operation)
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["inputs"] == {"values": {"value": tagged([]), "sources": []}}
    assert saved(runtime, receipt)["value"] == tagged(identity)
    assert type(saved(runtime, receipt)["value"]["value"]) is int
    with pytest.raises(ApiError) as failure:
        calculate(operation, 1, 2)
    assert failure.value.error["code"] == "invalid_declaration"


@pytest.mark.parametrize("operation,values,expected,changed,updated", [
    ("sum", [2**60 + 1, -7, 3], 1152921504606846973, 8, 1152921504606846978),
    ("sum", [1e16, -1e16, 1], 1.0, 2, 2.0),
    ("sum", [1e16, 1, -1e16], 0.0, 0, 1e16),
    ("product", [2**60 + 1, 3, 1], 3458764513820540931, 2, 6917529027641081862),
    ("product", [1e308, 1e-308, 2.0], 1.9999999999999998, 1.0, 0.9999999999999999),
])
def test_list_arithmetic_order_provenance_consumers_and_durable_occurrences(host, tmp_path,
        operation, values, expected, changed, updated):
    runtime, root, code = host
    node, reduction = place(host, operation)
    refs = numeric_producers(host, values, targets=(operation,))
    consumer, _ = place(host, "greater_than")
    edit(runtime, root, [binding((operation, "value"), ("greater_than", "left"))])
    # An effectful downstream consumer provides a real sink boundary.
    sink_path = tmp_path / "sink.txt"
    schema = math_definition(code, "add")["ports"][1]["type"]
    sink = definition(runtime, runtime.sources, '''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("a", encoding="utf-8") as stream:
        stream.write(str(inputs["input"]["value"]["value"]) + "\\n")
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in", schema=schema),
        port("value", schema=schema)], "explicit", ["local_commit"])
    sink_node = edit(runtime, root, [add("sink", sink, {"sink": str(sink_path)}),
        binding((operation, "value"), ("sink", "input"))])["refs"]["sink"]

    def occurrence_count():
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]

    assert occurrence_count() == 0
    source_observations = [runtime.evaluate({"node": refs[key], "port": "value"})
                           for key in ("a", "c", "b")]
    cursor = runtime.inspect(root)["cursor"]
    current = runtime.evaluate({"node": node, "port": "value"})
    assert current["value"] == tagged(expected)
    assert type(current["value"]["value"]) is type(expected)
    for observation in source_observations:
        for source in observation["sources"]:
            assert source in current["sources"]
    assert runtime.changes(cursor)["changes"] == []
    assert not sink_path.exists()
    receipt = submit(runtime, node, "original-" + operation)
    original_body = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert original_body["status"] == "succeeded"
    assert original_body["dispatch"] == "not_dispatched"
    assert occurrence_count() == 1
    producer = runtime.inspect(refs["a"])["body"]["definition"]
    sources = [{"kind": "state", "ref": refs["a"], "revision": "s0"},
               {"kind": "definition", **producer},
               {"kind": "state", "ref": refs["c"], "revision": "s0"},
               {"kind": "state", "ref": refs["b"], "revision": "s0"}]
    assert original_body["inputs"] == {
        "values": {"value": tagged([tagged(v) for v in values]), "sources": sources}}
    assert original_body["definition"] == reduction
    closure = runtime.inspect(original_body["closure"])["body"]["nodes"]
    assert closure[node["object"]]["definition"] == math_definition(code, operation)
    assert closure[node["object"]]["instance"]["definition"] == reduction
    for key in ("a", "c", "b"):
        captured = closure[refs[key]["object"]]
        assert captured["instance"]["definition"] == producer
        assert captured["definition"] == runtime.inspect(producer["ref"])["body"]
    assert original_body["inputs"]["values"]["value"] == tagged([tagged(v) for v in values])
    for observation in source_observations:
        for source in observation["sources"]:
            assert source in original_body["inputs"]["values"]["sources"]
    original = saved(runtime, receipt)
    assert original == current
    assert original["sources"] == sources + [{"kind": "definition", **reduction}]
    over = submit(runtime, consumer, "compare-total", {"right": tagged(expected - 1)})
    assert saved(runtime, over)["value"] == tagged(True)
    for source in original["sources"]:
        assert source in saved(runtime, over)["sources"]
    command(runtime, "state.compare_set", {"instance": refs["b"], "expected_revision": "s0",
        "value": {"number": changed}})
    updated_revision = runtime.inspect(refs["b"])["body"]["state_revision"]
    assert updated_revision != "s0"
    assert occurrence_count() == 2
    assert saved(runtime, receipt) == original
    fresh = submit(runtime, node, "updated-" + operation)
    assert saved(runtime, fresh)["value"] == tagged(updated)
    assert saved(runtime, fresh)["sources"] != original["sources"]
    fresh_body = runtime.inspect(fresh["refs"]["execution"])["body"]
    assert fresh_body["inputs"] == {"values": {
        "value": tagged([tagged(v) for v in [*values[:2], changed]]),
        "sources": [*sources[:3], {"kind": "state", "ref": refs["b"],
                                  "revision": updated_revision}]}}
    assert not sink_path.exists()
    sink_receipt = submit(runtime, sink_node, "explicit-sink")
    assert occurrence_count() == 4
    assert sink_path.read_text() == str(updated) + "\n"
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        cursor = reopened.inspect(root)["cursor"]
        assert submit(reopened, node, "original-" + operation) == receipt
        assert submit(reopened, node, "updated-" + operation) == fresh
        assert submit(reopened, consumer, "compare-total", {"right": tagged(expected - 1)}) == over
        assert submit(reopened, sink_node, "explicit-sink") == sink_receipt
        assert saved(reopened, receipt) == original
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == original_body
        assert saved(reopened, fresh)["value"] == tagged(updated)
        assert reopened.inspect(fresh["refs"]["execution"])["body"] == fresh_body
        assert occurrence_count() == 4
        assert reopened.changes(cursor)["changes"] == []
        assert sink_path.read_text() == str(updated) + "\n"


@pytest.mark.parametrize("operation,values,corrected,expected", [
    ("sum", [1e308, 1e308, -1e308], -1e308, -1e308),
    ("product", [1e308, 2.0, 0], 0.5, 0.0),
])
def test_list_arithmetic_retains_overflow_and_corrected_explicit_work_after_reopen(
        host, operation, values, corrected, expected):
    runtime, _, _ = host
    node, _ = place(host, operation)
    refs = numeric_producers(host, values, targets=(operation,))
    failed = submit(runtime, node, "overflow-" + operation)
    body = runtime.inspect(failed["refs"]["execution"])["body"]
    assert body["status"] == "failed"
    assert body["dispatch"] == "not_dispatched"
    assert body["outputs"] is None
    assert body["inputs"]["values"]["value"] == tagged([tagged(v) for v in values])
    assert body["error"] == {"code": "invalid_result",
        "message": "Arithmetic result is nonfinite; use smaller operands", "refs": [], "evidence": []}
    assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
    command(runtime, "state.compare_set", {"instance": refs["c"], "expected_revision": "s0",
        "value": {"number": corrected}})
    assert submit(runtime, node, "overflow-" + operation) == failed
    valid = submit(runtime, node, "corrected-" + operation)
    output = saved(runtime, valid)
    assert output["value"] == tagged(expected)
    assert runtime.inspect(failed["refs"]["execution"])["body"] == body
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        cursor = reopened.inspect(node)["cursor"]
        assert submit(reopened, node, "overflow-" + operation) == failed
        assert submit(reopened, node, "corrected-" + operation) == valid
        assert reopened.inspect(failed["refs"]["execution"])["body"] == body
        assert saved(reopened, valid) == output
        assert saved(reopened, failed)["error"]["code"] == "execution_unsuccessful"
        assert reopened.changes(cursor)["changes"] == []


@pytest.mark.parametrize("operation", ["sum", "product", "minimum", "maximum"])
@pytest.mark.parametrize("invalid", [True, None, "private-operand-7351", [], {}])
def test_reduction_bad_producer_publishes_no_result_and_corrected_state_can_run(host, invalid, operation):
    runtime, root, code = host
    node, _ = place(host, operation)
    schema = math_definition(code, operation)["ports"][1]["type"]
    # Trusted source can violate its declaration; use real output validation.
    producer = definition(runtime, runtime.sources, '''
def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": state["value"]["value"]["number"]},
                      "sources": state["sources"]}}
''', [port("value", schema=schema)], state={
        "schema": {"type": "object", "required": ["number"],
                   "additionalProperties": False, "properties": {"number": {}}},
        "initial": {"number": invalid}})
    upstream = edit(runtime, root, [add("bad", producer),
        binding(("bad", "value"), (operation, "values"))])["refs"]["bad"]
    cursor = runtime.inspect(root)["cursor"]
    assert runtime.evaluate({"node": node, "port": "value"})["error"]["code"] == "invalid_result"
    rejected = runtime.invoke({"id": "bad-producer-sum", "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": {}, "parent": None}})
    assert rejected["disposition"] == "rejected"
    assert rejected["error"]["code"] == "invalid_result"
    assert rejected["refs"] == {}
    assert "private-operand-7351" not in str(rejected)
    assert runtime.changes(cursor)["changes"] == []
    command(runtime, "state.compare_set", {"instance": upstream,
        "expected_revision": "s0", "value": {"number": 17}})
    corrected = submit(runtime, node, "corrected-producer-sum")
    assert saved(runtime, corrected)["value"] == tagged(17)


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
