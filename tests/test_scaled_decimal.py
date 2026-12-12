"""Exact decimal oracles and installed, retained Runtime interchange."""

from contextlib import closing, contextmanager
from copy import deepcopy
from decimal import Decimal, Inexact, localcontext
from fractions import Fraction
import hashlib
import importlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import urlparse
from urllib.request import url2pathname

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.math_nodes import math_definition
from plaina.runtime import open_workspace
from plaina.scaled_decimal import (
    execute_format, execute_parse, format_scaled, parse_scaled, scaled_decimal_definition,
)
from plaina.sources import FileStore
from test_runtime import add, binding, command, edit, page, put, saved


def tag(value, kind="json"):
    return {"kind": kind, "value": value}


def observations(value, scale, kind="text"):
    return {"input": {"value": tag(value, kind), "sources": []},
            "scale": {"value": tag(scale), "sources": []}}


def refused(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.error["code"] == code
    assert caught.value.error["refs"] == [] and caught.value.error["evidence"] == []
    return caught.value.error


@pytest.mark.parametrize("text,scale,integer,canonical", [
    ("12.30", 2, 1230, "12.30"),
    ("-0.05", 2, -5, "-0.05"),
    ("0.1", 2, 10, "0.10"),
    ("-0.00", 2, 0, "0.00"),
    ("12", 0, 12, "12"),
    ("-12", 0, -12, "-12"),
    ("0.000000000000000001", 18, 1, "0.000000000000000001"),
    ("-1.25", 18, -1250000000000000000, "-1.250000000000000000"),
    ("9007199254740993.01", 2, 900719925474099301, "9007199254740993.01"),
])
def test_literal_round_trips_and_independent_rational_oracle(text, scale, integer, canonical):
    assert Fraction(text) * 10**scale == integer
    inputs = observations(text, scale)
    before = deepcopy(inputs)
    assert parse_scaled(text, scale) == integer
    assert type(parse_scaled(text, scale)) is int
    assert execute_parse(None, inputs) == {"value": tag(integer)}
    assert inputs == before
    assert format_scaled(integer, scale) == canonical
    assert Fraction(canonical) == Fraction(integer, 10**scale)
    assert execute_format(None, observations(integer, scale, "json")) == {"value": tag(canonical, "text")}
    assert parse_scaled(canonical, scale) == integer


def test_decimal_context_cannot_round_or_change_conversion():
    with localcontext() as context:
        context.prec = 2
        context.traps[Inexact] = True
        assert parse_scaled("12345678901234567890.12", 2) == 1234567890123456789012
        assert format_scaled(1234567890123456789012, 2) == "12345678901234567890.12"


def test_coefficient_limits_include_padding_and_ignore_the_sign():
    largest = 10**256 - 1
    for sign in (1, -1):
        literal = ("-" if sign < 0 else "") + "9" * 256
        assert parse_scaled(literal, 0) == sign * largest
        assert format_scaled(sign * largest, 0) == literal
        fixed = ("-" if sign < 0 else "") + "9" * 238 + "." + "9" * 18
        assert format_scaled(sign * largest, 18) == fixed
        assert parse_scaled(fixed, 18) == sign * largest
        refused(lambda: parse_scaled(literal + "0", 0), "size_limit")
        refused(lambda: parse_scaled(literal, 1), "size_limit")
        refused(lambda: format_scaled(sign * 10**256, 18), "size_limit")
    assert parse_scaled("1" + "0" * 237, 18) == 10**255
    refused(lambda: format_scaled(1 << 100000, 2), "size_limit")


class TextSubclass(str):
    pass


class IntegerSubclass(int):
    pass


def test_strict_builtin_types_and_scales():
    for scale in (-1, 19, True, False, 2.0, "2", None, IntegerSubclass(2), 1 << 100000):
        for call in (lambda: parse_scaled("1", scale), lambda: format_scaled(1, scale),
                     lambda: execute_parse(None, observations("1", scale)),
                     lambda: execute_format(None, observations(1, scale, "json"))):
            refused(call, "invalid_command")
    for value in (None, b"1", True, 1, 1.0, Decimal("1"), Fraction(1), TextSubclass("1")):
        refused(lambda: parse_scaled(value, 2), "invalid_command")
        refused(lambda: execute_parse(None, observations(value, 2)), "invalid_command")
    for value in (None, "1", True, False, 1.0, float("nan"), float("inf"),
                  Decimal("1"), Fraction(1), IntegerSubclass(1)):
        refused(lambda: format_scaled(value, 2), "invalid_command")
        refused(lambda: execute_format(None, observations(value, 2, "json")), "invalid_command")


def test_refuse_grammar_precision_and_invalid_unicode_without_payloads():
    for text in ("", " 1", "1 ", "1\n", "+1", "01", "-01", ".1", "1.", "--1",
                 "1e2", "1E2", "1_000", "1,000", "1/2", "NaN", "Infinity",
                 "\u0661.2", "1.\uff12", "\u22121", "1\x00", "0.001"):
        for call in (lambda: parse_scaled(text, 2), lambda: execute_parse(None, observations(text, 2))):
            error = refused(call, "invalid_command")
            assert error["message"] in ("Decimal Text has invalid grammar",
                                        "Decimal Text exceeds the selected fractional precision")
    refused(lambda: parse_scaled("1.0", 0), "invalid_command")
    refused(lambda: parse_scaled("0." + "0" * 19, 18), "invalid_command")
    for text in ("private\ud800", "\udfff", "\ud800\udc00"):
        for call in (lambda: parse_scaled(text, 2), lambda: execute_parse(None, observations(text, 2))):
            assert refused(call, "invalid_utf8")["message"] == "Scaled decimal requires strict Unicode"


def wire_bytes(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def test_complete_request_and_observation_budgets_before_publication():
    # Both tagged operands fit individually; their combined request does not.
    overhead = len(wire_bytes({"input": tag("", "text"), "scale": tag(2)}))
    text = "1" * (65536 - overhead + 1)
    assert len(wire_bytes(tag(text, "text"))) < 65536
    assert len(wire_bytes({"input": tag(text, "text"), "scale": tag(2)})) == 65537
    assert refused(lambda: parse_scaled(text, 2), "size_limit")["message"] == "Scaled decimal exceeds resource limits"
    # The ABI also bounds the complete request including supplied sources.
    for execute, value, kind in ((execute_parse, "0.10", "text"), (execute_format, 10, "json")):
        inputs = observations(value, 2, kind)
        inputs["input"]["sources"] = [""]
        padding = 65536 - len(wire_bytes(inputs))
        inputs["input"]["sources"][0] = "x" * padding
        assert len(wire_bytes(inputs)) == 65536
        expected = tag(10) if execute is execute_parse else tag("0.10", "text")
        assert execute(None, inputs)["value"] == expected
        inputs["input"]["sources"][0] += "x"
        refused(lambda: execute(None, inputs), "size_limit")
    nested = []
    for _ in range(16):
        nested = [nested]
    for sources in ([None] * 16384, nested, ["\ud800"]):
        inputs = observations("1", 2)
        inputs["input"]["sources"] = sources
        refused(lambda: execute_parse(None, inputs), "invalid_utf8" if sources == ["\ud800"] else "size_limit")


def test_entrypoints_refuse_malformed_observations():
    for execute, value, kind in ((execute_parse, "1", "text"), (execute_format, 1, "json")):
        for change in (lambda x: x.pop("scale"), lambda x: x.update(extra={}),
                       lambda x: x.update(input=tag(value, kind)),
                       lambda x: x["input"].update(sources=()),
                       lambda x: x["input"]["value"].update(extra="private"),
                       lambda x: x["input"]["value"].update(kind="wrong"),
                       lambda x: x["scale"]["value"].update(kind="text")):
            inputs = observations(value, 2, kind)
            change(inputs)
            refused(lambda: execute(None, inputs), "invalid_command")


def test_detached_definitions_match_existing_text_and_number_schemas():
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    before = deepcopy(code)
    text = text_definition(code)["ports"][0]["type"]
    number = math_definition(code, "add")["ports"][-1]["type"]
    for operation in ("parse", "format"):
        body = scaled_decimal_definition(code, operation)
        ports = {p["id"]: p for p in body["ports"]}
        assert set(ports) == {"run", "input", "scale", "value"}
        assert ports["run"] == {"id": "run", "direction": "in", "mode": "action",
                                "cardinality": "one", "type": {"type": "null"}}
        for name in ("input", "scale", "value"):
            assert ports[name]["mode"] == "value" and ports[name]["cardinality"] == "one"
            assert ports[name]["direction"] == ("out" if name == "value" else "in")
            expected = text if (name == "input" and operation == "parse"
                                or name == "value" and operation == "format") else number
            assert ports[name]["type"] == expected
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
        body["implementation"]["code"]["source"].clear()
        ports["input"]["type"].clear()
        assert ports["value"]["type"] != {}
        assert code == before
    for operation in ("add", "Parse", "execute_parse", "", None, [], True):
        refused(lambda: scaled_decimal_definition(code, operation), "invalid_declaration")


def database_snapshot(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def source_code(runtime, root, module_name):
    assert isinstance(runtime.sources, FileStore)
    receipt = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    wheel = Path(url2pathname(urlparse(receipt["url"]).path))
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert runtime.describe()["artifact_sha256"] == artifact
    source = Path(importlib.import_module("plaina." + module_name).__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src" / "plaina" / (module_name + ".py")
    assert source != candidate.resolve(), "Use an isolated installed candidate"
    data = source.read_bytes()
    assert data == candidate.read_bytes(), "Installed module must match candidate source"
    file = command(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tag(data.decode("utf-8"), "text")
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


@contextmanager
def codec_calls():
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name in ("execute_parse", "execute_format"):
            calls.append((frame.f_code.co_name, frame.f_code.co_filename))

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})
    return runtime.inspect(node)["body"]["state_revision"]


def test_installed_decimal_graph_retains_exact_inputs_revisions_failures_and_replay(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        codes = {name: source_code(runtime, root, name) for name in ("text", "scaled_decimal", "math_nodes")}
        defs = {"text": put(runtime, text_definition(codes["text"])),
                "add": put(runtime, math_definition(codes["math_nodes"], "add")),
                **{op: put(runtime, scaled_decimal_definition(codes["scaled_decimal"], op))
                   for op in ("parse", "format")}}
        assert occurrences(runtime) == 0
        refs = edit(runtime, root, [
            add("first", defs["text"], initial={"text": "draft"}),
            add("second", defs["text"], initial={"text": "0.20"}),
            add("parse_first", defs["parse"], {"scale": tag(2)}),
            add("parse_second", defs["parse"], {"scale": tag(2)}),
            add("add", defs["add"]), add("format", defs["format"], {"scale": tag(2)})])["refs"]
        assert occurrences(runtime) == 0
        edit(runtime, root, [
            binding(("first", "value"), ("parse_first", "input")),
            binding(("second", "value"), ("parse_second", "input")),
            binding(("parse_first", "value"), ("add", "left")),
            binding(("parse_second", "value"), ("add", "right")),
            binding(("add", "value"), ("format", "input"))])
        first_revision = set_text(runtime, refs["first"], "0.10")
        before = database_snapshot(runtime)
        for name, expected in (("parse_first", tag(10)), ("parse_second", tag(20)),
                               ("add", tag(30)), ("format", tag("0.30", "text"))):
            assert runtime.evaluate({"node": refs[name], "port": "value"})["value"] == expected
        assert occurrences(runtime) == 0 and database_snapshot(runtime) == before
        accepted = []
        evidence = []
        outputs = []
        for name, expected in (("parse_first", 10), ("parse_second", 20), ("add", 30), ("format", "0.30")):
            command_request = request(runtime, refs[name], "original-" + name)
            with codec_calls() as calls:
                receipt = runtime.invoke(command_request)
            assert receipt["error"] is None and receipt["disposition"] == "accepted"
            expected_filename = ("capture:" + codes["scaled_decimal"]["source"]["object"]
                                 + ":" + codes["scaled_decimal"]["sha256"])
            assert all(filename == expected_filename for _, filename in calls)
            assert calls, "The real retained codec must execute"
            body = runtime.inspect(receipt["refs"]["execution"])["body"]
            output = saved(runtime, receipt)
            assert body["status"] == "succeeded"
            assert output["value"] == tag(expected, "text" if name == "format" else "json")
            if name in ("add", "format"):
                consumed = body["inputs"]
                literal_inputs = {"left": 10, "right": 20} if name == "add" else {"input": 30, "scale": 2}
                for key, literal in literal_inputs.items():
                    assert consumed[key]["value"] == tag(literal)
                    assert type(consumed[key]["value"]["value"]) is int
            else:
                assert body["inputs"]["input"]["value"] == tag("0.10" if name == "parse_first" else "0.20", "text")
                assert body["inputs"]["scale"]["value"] == tag(2)
            accepted.append((command_request, receipt))
            evidence.append(body)
            outputs.append(output)
        final_sources = outputs[-1]["sources"]
        for name, revision in (("first", first_revision), ("second", "s0")):
            assert {"kind": "state", "ref": refs[name], "revision": revision} in final_sources
        for declaration in defs.values():
            assert {"kind": "definition", **declaration} in final_sources
        for output, text in zip(outputs[:2], ("0.10", "0.20"), strict=True):
            # Text inputs are captured at each explicit Parse acceptance. The
            # later Format consumes a number, so its sources carry revisions.
            capture, = [s for s in output["sources"]
                        if s["kind"] == "capture" and s["sha256"] == hashlib.sha256(text.encode()).hexdigest()]
            assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == tag(text, "text")
        closure = runtime.inspect(evidence[-1]["closure"])["body"]
        for name, operation in (("parse_first", "parse"), ("parse_second", "parse"), ("format", "format")):
            assert closure["nodes"][refs[name]["object"]]["definition"]["implementation"]["code"] == {
                **codes["scaled_decimal"], "entrypoint": "execute_" + operation}
        bad_revision = set_text(runtime, refs["first"], "0.001")
        failed_request = request(runtime, refs["parse_first"], "excess-precision")
        failure = runtime.invoke(failed_request)
        assert failure["disposition"] == "accepted" and failure["error"] is None
        failed = runtime.inspect(failure["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_command"
        assert failed["inputs"]["input"]["value"] == tag("0.001", "text")
        assert {"kind": "state", "ref": refs["first"], "revision": bad_revision} in failed["inputs"]["input"]["sources"]
        assert saved(runtime, failure)["error"]["code"] == "execution_unsuccessful"
        corrected_revision = set_text(runtime, refs["first"], "0.15")
        corrected_request = request(runtime, refs["parse_first"], "corrected-parse")
        corrected = runtime.invoke(corrected_request)
        assert saved(runtime, corrected)["value"] == tag(15)
        fresh = runtime.invoke(request(runtime, refs["format"], "corrected-report"))
        fresh_output = saved(runtime, fresh)
        assert fresh_output["value"] == tag("0.35", "text")
        assert {"kind": "state", "ref": refs["first"], "revision": corrected_revision} in fresh_output["sources"]
        assert occurrences(runtime) == 7
    with open_workspace(workspace) as runtime:
        before = database_snapshot(runtime)
        with codec_calls() as calls:
            for (command_request, receipt), body, output in zip(accepted, evidence, outputs, strict=True):
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
                assert saved(runtime, receipt) == output
                assert runtime.invoke(command_request) == receipt
            assert runtime.inspect(failure["refs"]["execution"])["body"] == failed
            assert runtime.invoke(failed_request) == failure
            assert runtime.invoke(corrected_request) == corrected
            assert saved(runtime, fresh) == fresh_output
        assert calls == [] and occurrences(runtime) == 7
        assert database_snapshot(runtime) == before
