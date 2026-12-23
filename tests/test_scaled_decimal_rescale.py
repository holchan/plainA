"""Exact rescaling oracles and installed FileStore/Runtime recovery evidence."""

from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal, Inexact, ROUND_DOWN, ROUND_HALF_EVEN, localcontext
from fractions import Fraction
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit
from urllib.request import url2pathname
from zipfile import ZipFile

import pytest

from plaina.api import validate_record
from plaina.definitions import text_definition
from plaina.math_nodes import math_definition
from plaina.runtime import open_workspace
import plaina.scaled_decimal as decimal
from plaina.serialization import Limits
from test_runtime import add, binding, edit, page, put, saved
from test_scaled_decimal import (
    database_snapshot, occurrences, refused, request, set_text, source_code, tag, wire_bytes,
)


def observations(integer=125, from_scale=2, to_scale=1, rounding="half_even"):
    return {name: {"value": tag(value, "text" if name == "rounding" else "json"), "sources": []}
            for name, value in (("input", integer), ("from_scale", from_scale),
                                ("to_scale", to_scale), ("rounding", rounding))}


@pytest.mark.parametrize("integer,from_scale,to_scale,rounding,expected", [
    (123, 2, 4, "reject", 12300),
    (1200, 3, 2, "reject", 120),
    (-1200, 3, 2, "reject", -120),
    (1250, 3, 2, "half_even", 125),
    (125, 2, 1, "half_even", 12),
    (-125, 2, 1, "half_even", -12),
    (135, 2, 1, "half_even", 14),
    (-135, 2, 1, "half_even", -14),
    (134, 2, 1, "half_even", 13),
    (-134, 2, 1, "half_even", -13),
    (136, 2, 1, "half_even", 14),
    (-136, 2, 1, "half_even", -14),
    (12501, 4, 1, "half_even", 13),
    (-13499, 4, 1, "half_even", -13),
    (139, 2, 1, "toward_zero", 13),
    (-139, 2, 1, "toward_zero", -13),
    (-5, 1, 0, "half_even", 0),
    (-9, 1, 0, "toward_zero", 0),
    (0, 18, 0, "reject", 0),
    (12345678901234567890123456789, 18, 18, "toward_zero", 12345678901234567890123456789),
    (90071992547409935, 1, 0, "half_even", 9007199254740994),
    (-90071992547409935, 1, 0, "half_even", -9007199254740994),
    (1, 0, 18, "half_even", 1000000000000000000),
])
def test_literal_signed_vectors_with_independent_oracles(integer, from_scale, to_scale, rounding, expected):
    rational = Fraction(integer) * Fraction(10)**(to_scale - from_scale)
    if rounding == "reject":
        assert rational == expected
    else:
        assert (round(rational) if rounding == "half_even" else int(rational)) == expected
    with localcontext() as context:
        context.prec = 300
        value = Decimal(integer).scaleb(to_scale - from_scale)
        mode = ROUND_HALF_EVEN if rounding == "half_even" else ROUND_DOWN
        assert int(value.to_integral_value(rounding=mode)) == expected
    supplied = observations(integer, from_scale, to_scale, rounding)
    before = deepcopy(supplied)
    with localcontext() as context:
        context.prec = 2
        context.traps[Inexact] = True
        result = decimal.rescale_integer(integer, from_scale, to_scale, rounding)
        assert type(result) is int and result == expected
        output = decimal.execute_rescale(None, supplied)
    assert output == {"value": tag(expected)}
    assert type(output["value"]["value"]) is int
    assert supplied == before
    if expected == 0:
        assert decimal.format_scaled(result, to_scale) == ("0" if to_scale == 0 else "0." + "0" * to_scale)


def test_inclusive_coefficient_bounds_scale_expansion_and_precision_refusal():
    largest = 10**256 - 1
    for sign in (-1, 1):
        assert decimal.rescale_integer(sign * largest, 18, 18, "reject") == sign * largest
        assert decimal.rescale_integer(sign * 10**237, 0, 18, "reject") == sign * 10**255
        assert decimal.rescale_integer(sign * largest, 1, 0, "half_even") == sign * 10**255
        for value, start, end in ((sign * 10**256, 18, 0),
                                  (sign * 10**238, 0, 18), (sign * largest, 0, 1)):
            refused(lambda: decimal.rescale_integer(value, start, end, "toward_zero"), "size_limit")
            refused(lambda: decimal.execute_rescale(None, observations(value, start, end)), "size_limit")
        refused(lambda: decimal.rescale_integer(sign * 123, 2, 1, "reject"), "invalid_command")
    refused(lambda: decimal.rescale_integer(1 << 100000, 0, 0, "reject"), "size_limit")


class IntegerSubclass(int):
    pass


class TextSubclass(str):
    pass


class DictSubclass(dict):
    pass


class ListSubclass(list):
    pass


def test_strict_types_and_rounding_even_for_equal_scales_zero_and_expansion():
    for value in (True, False, 1.0, None, "1", IntegerSubclass(1), Decimal(1), Fraction(1),
                  float("nan"), float("inf"), b"private"):
        refused(lambda: decimal.rescale_integer(value, 2, 1, "reject"), "invalid_command")
        refused(lambda: decimal.execute_rescale(None, observations(value)), "invalid_command")
    for value in (-1, 19, True, False, 1.0, "1", None, IntegerSubclass(1)):
        for start, end in ((value, 1), (2, value)):
            refused(lambda: decimal.rescale_integer(1, start, end, "reject"), "invalid_command")
            refused(lambda: decimal.execute_rescale(None, observations(1, start, end)), "invalid_command")
    for rounding in ("", "REJECT", "half_up", " reject", "half_even\n", TextSubclass("reject"),
                     None, True, 1, [], {}):
        for coefficient, start, end in ((0, 2, 2), (120, 2, 1), (1, 0, 18)):
            refused(lambda: decimal.rescale_integer(coefficient, start, end, rounding), "invalid_command")
            refused(lambda: decimal.execute_rescale(None, observations(coefficient, start, end, rounding)),
                    "invalid_command")
    for rounding in ("reject", "toward_zero", "half_even"):
        assert decimal.rescale_integer(0, 0, 18, rounding) == 0
        assert decimal.rescale_integer(-123, 2, 2, rounding) == -123


def source():
    return {"kind": "state", "ref": {"workspace": "w", "object": "n"}, "revision": "s0"}


def test_complete_observations_validate_every_source_and_refuse_cycles_without_payloads():
    inputs = observations()
    for name in inputs:
        inputs[name]["sources"] = [source()]
    for name in inputs:
        later = deepcopy(inputs)
        later[name]["sources"].append({**source(), "revision": False})
        refused(lambda: decimal.execute_rescale(None, later), "invalid_command")
        for change in (lambda x: x.pop("sources"), lambda x: x.update(extra="private"),
                       lambda x: x.update(sources=()), lambda x: x.update(sources=[None]),
                       lambda x: x["value"].update(extra="private"),
                       lambda x: x["value"].update(kind="wrong"),
                       lambda x: x["sources"][0].update(revision=""),
                       lambda x: x["sources"][0].update(kind="wrong"),
                       lambda x: x["sources"][0].update(ref={"workspace": "w", "object": True}),
                       lambda x: x["sources"][0].update(sha256="private"),
                       lambda x: x["sources"][0].update(selection={"start": True, "end": 2})):
            bad = deepcopy(inputs)
            change(bad[name])
            error = refused(lambda: decimal.execute_rescale(None, bad), "invalid_command")
            assert "private" not in str(error)
    for bad in ({}, [], DictSubclass(inputs), {**inputs, "extra": {}},
                {**inputs, "input": DictSubclass(inputs["input"])},
                {**inputs, "input": {"value": tag(125), "sources": ListSubclass([source()])}}):
        refused(lambda: decimal.execute_rescale(None, bad), "invalid_command")
    cycle = []
    cycle.append(cycle)
    refused(lambda: decimal.rescale_integer(cycle, 2, 1, "reject"), "invalid_command")
    bad = observations()
    bad["rounding"]["sources"] = cycle
    refused(lambda: decimal.execute_rescale(None, bad), "invalid_command")
    for name in inputs:
        bad = deepcopy(inputs)
        bad[name]["sources"][0]["revision"] = "private\ud800"
        refused(lambda: decimal.execute_rescale(None, bad), "invalid_utf8")
    refused(lambda: decimal.rescale_integer(1, 0, 0, "private\ud800"), "invalid_utf8")


def test_combined_helper_and_full_observation_limits_are_inclusive_and_detached(monkeypatch):
    # Independently measure the complete tagged helper request, not one operand.
    helper = {name: observation["value"] for name, observation in observations().items()}
    helper["rounding"]["value"] = ""
    padding = "x" * (65536 - len(wire_bytes(helper)))
    helper["rounding"]["value"] = padding
    assert len(wire_bytes(helper)) == 65536
    refused(lambda: decimal.rescale_integer(125, 2, 1, padding), "invalid_command")
    refused(lambda: decimal.rescale_integer(125, 2, 1, padding + "x"), "size_limit")
    inputs = observations()
    inputs["rounding"]["sources"] = [source()]
    inputs["rounding"]["sources"][0]["revision"] += "x" * (65536 - len(wire_bytes(inputs)))
    assert len(wire_bytes(inputs)) == 65536
    assert decimal.execute_rescale(None, inputs) == {"value": tag(12)}
    inputs["rounding"]["sources"][0]["revision"] += "x"
    refused(lambda: decimal.execute_rescale(None, inputs), "size_limit")
    nested = 0
    for _ in range(14):
        nested = [nested]
    refused(lambda: decimal.rescale_integer(nested, 2, 1, "reject"), "invalid_command")
    refused(lambda: decimal.rescale_integer([nested], 2, 1, "reject"), "size_limit")
    bad = observations()
    bad["input"]["sources"] = [source()] * 32768
    refused(lambda: decimal.execute_rescale(None, bad), "size_limit")

    # Observe the public serialization boundary and mutate the caller only after
    # decoding: consumption must use the detached complete Observations.
    supplied = observations()
    real_decode, real_encode = decimal.decode_json, decimal.encode_json
    decoded, encoded = [], []

    def decode(data, *, limits):
        assert limits == Limits(max_bytes=65536, max_depth=16, max_values=32768)
        value = real_decode(data, limits=limits)
        decoded.append(value)
        supplied["input"]["value"]["value"] = 999
        return value

    def encode(value, *, limits):
        assert limits == Limits(max_bytes=65536, max_depth=16, max_values=32768)
        encoded.append(deepcopy(value))
        return real_encode(value, limits=limits)

    monkeypatch.setattr(decimal, "decode_json", decode)
    monkeypatch.setattr(decimal, "encode_json", encode)
    result = decimal.execute_rescale(None, supplied)
    assert result == {"value": tag(12)}
    assert decoded[0]["input"]["value"] == tag(125)
    assert encoded[0] == observations()
    assert encoded[-1] == result
    result["value"]["value"] = 0
    assert decoded[0]["input"]["value"] == tag(125)


def test_detached_definition_reuses_numeric_and_text_port_contracts():
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    before = deepcopy(code)
    definition = decimal.rescale_definition(code)
    validate_record("Definition", definition)
    ports = {port["id"]: port for port in definition["ports"]}
    assert set(ports) == {"input", "from_scale", "to_scale", "rounding", "run", "value"}
    assert ports["run"] == {"id": "run", "direction": "in", "mode": "action",
                            "cardinality": "one", "type": {"type": "null"}}
    text = text_definition(code)["ports"][0]["type"]
    numeric = math_definition(code, "add")["ports"][-1]["type"]
    for name in ("input", "from_scale", "to_scale", "rounding", "value"):
        assert ports[name] == {"id": name, "direction": "out" if name == "value" else "in",
                               "mode": "value", "cardinality": "one",
                               "type": text if name == "rounding" else numeric}
    assert definition["defaults"] == {}
    assert definition["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert definition["execution"] == {"behavior": "pure", "effects": []}
    assert definition["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_rescale"}}
    definition["implementation"]["code"]["source"].clear()
    ports["input"]["type"].clear()
    assert ports["value"]["type"] == numeric
    assert code == before and decimal.rescale_definition(code)["ports"][1]["type"] == numeric
    for malformed in ({}, {**code, "extra": "private"}, {**code, "source": []}):
        refused(lambda: decimal.rescale_definition(malformed), "invalid_declaration")


def verify_wheel_modules():
    source_root = Path(__file__).resolve().parents[1] / "src"
    paths = {f"plaina/{name}.py": Path(importlib.import_module(f"plaina.{name}").__file__).resolve()
             for name in ("text", "scaled_decimal")}
    for path in paths.values():
        assert not path.is_relative_to(source_root), f"Set PYTHONPATH to the installed wheel target, got {path}"
    distribution = importlib.metadata.distribution("plaina")
    receipt = json.loads(distribution.read_text("direct_url.json"))
    location = urlsplit(receipt["url"])
    assert location.scheme == "file" and location.netloc in ("", "localhost")
    with ZipFile(url2pathname(location.path)) as wheel:
        for member, path in paths.items():
            assert path == Path(distribution.locate_file(member)).resolve()
            assert wheel.read(member) == path.read_bytes()


@contextmanager
def producer_calls():
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name in ("text", "execute_rescale", "execute_parse", "execute_format"):
            calls.append((frame.f_code.co_name, frame.f_code.co_filename))

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def test_installed_rescale_graph_retains_rounding_failure_correction_and_reopen(tmp_path):
    verify_wheel_modules()
    # Retained modules are cached by source/artifact digest for the host lifetime.
    # Use an independent host so another workspace's capture filename cannot
    # substitute for this scenario's exact published-source provenance.
    if os.environ.get("PLAINA_RESCALE_GRAPH_CHILD") != "1":
        result = subprocess.run([
            sys.executable, "-B", "-m", "pytest", __file__ + "::" +
            "test_installed_rescale_graph_retains_rounding_failure_correction_and_reopen",
            "-q", "-W", "error", "-p", "no:cacheprovider", "--basetemp", str(tmp_path / "child"),
        ], env={**os.environ, "PLAINA_RESCALE_GRAPH_CHILD": "1"},
            capture_output=True, text=True, timeout=90)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "1 passed" in result.stdout
        return
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        codes = {name: source_code(runtime, root, name) for name in ("text", "scaled_decimal")}
        defs = {"text": put(runtime, text_definition(codes["text"])),
                "rescale": put(runtime, decimal.rescale_definition(codes["scaled_decimal"])),
                **{op: put(runtime, decimal.scaled_decimal_definition(codes["scaled_decimal"], op))
                   for op in ("parse", "format")}}
        refs = edit(runtime, root, [
            add("text", defs["text"], initial={"text": "draft"}),
            add("rounding", defs["text"], initial={"text": "half_even"}),
            add("parse", defs["parse"], {"scale": tag(2)}),
            add("rescale", defs["rescale"], {"from_scale": tag(2), "to_scale": tag(1)}),
            add("format", defs["format"], {"scale": tag(1)})])["refs"]
        edit(runtime, root, [
            binding(("text", "value"), ("parse", "input")),
            binding(("parse", "value"), ("rescale", "input")),
            binding(("rounding", "value"), ("rescale", "rounding")),
            binding(("rescale", "value"), ("format", "input"))])
        text_revision = set_text(runtime, refs["text"], "1.25")
        before = database_snapshot(runtime)
        assert occurrences(runtime) == 0
        assert runtime.evaluate({"node": refs["format"], "port": "value"})["value"] == tag("1.2", "text")
        assert occurrences(runtime) == 0 and database_snapshot(runtime) == before
        records = []
        captures = {name: f"capture:{code['source']['object']}:{code['sha256']}"
                    for name, code in codes.items()}

        def run(name, identity):
            command_request = request(runtime, refs[name], identity)
            with producer_calls() as calls:
                receipt = runtime.invoke(command_request)
            assert receipt["error"] is None and receipt["disposition"] == "accepted"
            assert ("text", captures["text"]) in calls
            assert ("execute_parse", captures["scaled_decimal"]) in calls
            assert ("execute_" + name, captures["scaled_decimal"]) in calls
            assert all(path == captures["text" if function == "text" else "scaled_decimal"]
                       for function, path in calls)
            body = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert body["dispatch"] == "not_dispatched"
            records.append((command_request, receipt, body, saved(runtime, receipt)))
            return body, records[-1][3]

        success, output = run("rescale", "initial-rescale")
        assert success["status"] == "succeeded" and output["value"] == tag(12)
        assert {key: obs["value"] for key, obs in success["inputs"].items()} == {
            "input": tag(125), "from_scale": tag(2), "to_scale": tag(1), "rounding": tag("half_even", "text")}
        original_source = {"kind": "state", "ref": refs["text"], "revision": text_revision}
        rounding_source = {"kind": "state", "ref": refs["rounding"], "revision": "s0"}
        assert original_source in success["inputs"]["input"]["sources"]
        assert rounding_source in success["inputs"]["rounding"]["sources"]
        formatted, formatted_output = run("format", "initial-format")
        assert formatted["status"] == "succeeded" and formatted_output["value"] == tag("1.2", "text")
        assert formatted["inputs"]["input"]["value"] == tag(12)
        assert original_source in formatted_output["sources"] and rounding_source in formatted_output["sources"]
        closure = runtime.inspect(formatted["closure"])["body"]
        for name in ("parse", "rescale", "format"):
            assert closure["nodes"][refs[name]["object"]]["definition"]["implementation"]["code"] == {
                **codes["scaled_decimal"], "entrypoint": "execute_" + name}
        for definition in defs.values():
            assert {"kind": "definition", **definition} in formatted_output["sources"]

        reject_revision = set_text(runtime, refs["rounding"], "reject")
        assert occurrences(runtime) == 2
        failure, failed_output = run("rescale", "reject-precision")
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_command"
        assert failed_output["error"]["code"] == "execution_unsuccessful"
        assert failure["inputs"]["input"]["value"] == tag(125)
        assert failure["inputs"]["rounding"]["value"] == tag("reject", "text")
        assert original_source in failure["inputs"]["input"]["sources"]
        assert {"kind": "state", "ref": refs["rounding"], "revision": reject_revision} in failure["inputs"]["rounding"]["sources"]
        corrected_revision = set_text(runtime, refs["rounding"], "half_even")
        assert occurrences(runtime) == 3
        corrected, corrected_output = run("rescale", "corrected-rounding")
        assert corrected["status"] == "succeeded" and corrected_output["value"] == tag(12)
        for key in ("input", "from_scale", "to_scale"):
            assert corrected["inputs"][key] == failure["inputs"][key]
        assert {"kind": "state", "ref": refs["rounding"], "revision": corrected_revision} in corrected_output["sources"]
        assert original_source in corrected_output["sources"]
        assert runtime.inspect(refs["text"])["body"]["state_revision"] == text_revision
        assert occurrences(runtime) == 4
        # A later input edit changes only new evaluation, preserving all evidence.
        set_text(runtime, refs["text"], "1.35")
        before = database_snapshot(runtime)
        assert runtime.evaluate({"node": refs["format"], "port": "value"})["value"] == tag("1.4", "text")
        assert database_snapshot(runtime) == before and occurrences(runtime) == 4
    with open_workspace(workspace) as runtime:
        before = database_snapshot(runtime)
        with producer_calls() as calls:
            for command_request, receipt, body, output in records:
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
                assert saved(runtime, receipt) == output
                assert runtime.invoke(command_request) == receipt
        assert calls == [] and database_snapshot(runtime) == before
        assert occurrences(runtime) == 4
