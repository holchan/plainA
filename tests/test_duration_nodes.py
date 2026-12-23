"""Literal duration oracles and installed-source FileStore/Runtime evidence."""

from contextlib import closing
from copy import deepcopy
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
from textwrap import dedent
import time

ROOT = Path(__file__).resolve().parents[1]


def install_candidate(scratch):
    scratch = Path(scratch).resolve()
    scratch.mkdir(parents=True, exist_ok=False)
    project = scratch / "candidate"
    project.mkdir()
    for name in ("pyproject.toml", "README.md"):
        shutil.copy2(ROOT / name, project / name)
    shutil.copytree(ROOT / "src", project / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info"))
    temporary = scratch / "temporary"
    temporary.mkdir()
    environment = dict(os.environ, TMP=str(temporary), TEMP=str(temporary),
                       PIP_CACHE_DIR=str(scratch / "pip-cache"))
    subprocess.run([sys.executable, "-B", "-m", "pip", "wheel", "--no-index", "--no-deps",
                    "--no-build-isolation", "--wheel-dir", str(scratch / "wheels"), str(project)],
                   cwd=scratch, env=environment, check=True)
    wheel, = (scratch / "wheels").glob("*.whl")
    target = scratch / "target"
    subprocess.run([sys.executable, "-B", "-m", "pip", "install", "--no-index", "--no-deps",
                    "--target", str(target), str(wheel)], cwd=scratch, env=environment, check=True)
    installed = target / "plaina/duration_nodes.py"
    assert installed.read_bytes() == (ROOT / "src/plaina/duration_nodes.py").read_bytes()
    evidence = {"wheel": str(wheel), "target": str(target),
                "artifact_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "module_sha256": hashlib.sha256(installed.read_bytes()).hexdigest()}
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    install_candidate(sys.argv[1])
    raise SystemExit


import pytest

from plaina.api import ApiError, encode
from plaina.definitions import LIMITS, text_definition
import plaina.duration_nodes as durations
import plaina.math_nodes as math_nodes
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.sources import FileStore
import plaina.timestamp_nodes as stamps
from test_runtime import add, binding, command, edit, page, put, saved


def tagged(kind, value):
    return {"kind": kind, "value": value}


def leaf_input(kind, value, sources=None):
    return {"input": {"value": tagged(kind, value), "sources": sources or []}}


def rejects(function, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        function(value)
    assert caught.value.error == {"code": code, "message": "Duration conversion rejected",
                                  "refs": [], "evidence": []}


def test_literal_vectors_and_signed_endpoints():
    for number, text in [(0, "0:00:00.000"), (90061002, "25:01:01.002"),
                         (-1, "-0:00:00.001"), (360000000, "100:00:00.000"),
                         (9223372036854775807, "2562047788015:12:55.807"),
                         (-9223372036854775807, "-2562047788015:12:55.807"),
                         (-3600001, "-1:00:00.001"), (59999, "0:00:59.999")]:
        parsed, formatted = durations.parse_duration(text), durations.format_duration(number)
        assert parsed == number and type(parsed) is int
        assert formatted == text and type(formatted) is str
    for number in [-9223372036854775808, 9223372036854775808, 10**10000]:
        rejects(durations.format_duration, number, "size_limit")
    for text in ["2562047788015:12:55.808", "-2562047788015:12:55.808",
                 "2562047788016:00:00.000", "9" * 5000 + ":00:00.000"]:
        rejects(durations.parse_duration, text, "size_limit")


def test_canonical_grammar_preserves_whole_fraction_and_refuses_implicit_units():
    for text in ["", "0", "1.0", "1ms", "1 day", "00:00:00.000", "01:00:00.000",
                 "+1:00:00.000", "-0:00:00.000", "0:60:00.000", "0:00:60.000",
                 "0:0:00.000", "0:00:0.000", "0:00:00", "0:00:00.1", "0:00:00.0010",
                 "0:00:00.9999", "0:00:00.000Z", "1970-01-01T00:00:00Z",
                 "１:00:00.000", "0:00:00.٠٠١", " 0:00:00.000", "0:00:00.000\n"]:
        rejects(durations.parse_duration, text)
    assert durations.parse_duration("25:01:01.002") == 90061002
    rejects(durations.parse_duration, "private-payload\ud800", "invalid_utf8")


def test_builtin_types_only_and_no_clock_or_queue(monkeypatch):
    class Integer(int):
        pass

    class Number(float):
        pass

    class Text(str):
        pass

    for value in [None, True, False, 1, 1.5, b"0:00:00.000", [], {}, Text("0:00:00.000")]:
        rejects(durations.parse_duration, value)
    for value in [None, True, False, 1.0, 1.5, float("nan"), float("inf"),
                  Integer(0), Number(0), "0", [], {}]:
        rejects(durations.format_duration, value)
        rejects(lambda v: durations.execute_format(None, leaf_input("json", v)), value)

    def forbidden(*args, **kwargs):
        pytest.fail("Duration conversion cannot read clocks or admit queue work")

    from plaina.durable_queue import DurableQueue
    # Queue calls and wall-clock reads are separate from Runtime's admission clock.
    monkeypatch.setattr(DurableQueue, "enqueue", forbidden)
    for name in ("time", "localtime", "gmtime", "mktime"):
        monkeypatch.setattr(time, name, forbidden)
    assert durations.parse_duration("25:01:01.002") == 90061002
    assert durations.format_duration(-1) == "-0:00:00.001"


def test_complete_observations_sources_and_unused_data_are_validated_and_detached():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    inputs = leaf_input("text", "25:01:01.002", [source])
    before = deepcopy(inputs)
    output = durations.execute_parse(None, inputs)
    assert output == {"value": tagged("json", 90061002)} and inputs == before
    output["value"]["value"] = -1
    assert durations.execute_parse(None, inputs) == {"value": tagged("json", 90061002)}
    assert durations.execute_format(None, leaf_input("json", -1)) == {
        "value": tagged("text", "-0:00:00.001")}
    for request in [None, {}, {"input": {}}, {"input": {"value": tagged("text", "0:00:00.000")}},
                    leaf_input("text", "0:00:00.000", [source, {}]), leaf_input("json", 0),
                    {**inputs, "unused": 0}, leaf_input("text", "0:00:00.000", [{**source, "extra": 1}]),
                    leaf_input("text", "0:00:00.000", [{**source, "selection": {"start": True, "end": 2}}])]:
        rejects(lambda v: durations.execute_parse(None, v), request)
    cycle = []
    cycle.append(cycle)
    for unused, code in [(cycle, "invalid_command"), (object(), "invalid_command"),
                         (float("nan"), "invalid_command"), ("private-payload\udfff", "invalid_utf8")]:
        rejects(lambda v: durations.execute_parse(None, v), {**inputs, "unused": unused}, code)
    rejects(lambda v: durations.execute_parse(None, v),
            leaf_input("text", "0:00:00.000", [source, {**source, "revision": "private\udfff"}]),
            "invalid_utf8")


def test_inclusive_combined_serialization_budgets():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    inputs = leaf_input("text", "0:00:00.000", [source])
    compact = lambda v: json.dumps(v, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    source["revision"] += "r" * (65536 - len(compact(inputs)))
    assert len(compact(inputs)) == 65536
    assert durations.execute_parse(None, inputs) == {"value": tagged("json", 0)}
    source["revision"] += "r"
    rejects(lambda v: durations.execute_parse(None, v), inputs, "size_limit")
    rejects(durations.parse_duration, "x" * 65536, "size_limit")
    # Isolate the value and depth budgets from the byte budget and shape checks.
    rejects(lambda v: durations.execute_parse(None, v), [0] * 32767)
    rejects(lambda v: durations.execute_parse(None, v), [0] * 32768, "size_limit")
    deep = 0
    for _ in range(16):
        deep = [deep]
    rejects(lambda v: durations.execute_parse(None, v), deep)
    rejects(lambda v: durations.execute_parse(None, v), [deep], "size_limit")


def test_detached_declarations_use_exact_text_math_schemas_and_do_no_io(monkeypatch):
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}

    def forbidden(*args, **kwargs):
        pytest.fail("Declaration cannot read or transform source")

    with monkeypatch.context() as guard:
        guard.setattr(Path, "read_bytes", forbidden)
        guard.setattr(durations, "parse_duration", forbidden)
        guard.setattr(durations, "format_duration", forbidden)
        parse = durations.duration_definition(code, "parse")
        report = durations.duration_definition(code, "format")
    text = text_definition(code)["ports"][0]["type"]
    number = math_nodes.math_definition(code, "subtract")["ports"][-1]["type"]
    for body, operation, incoming, outgoing in [(parse, "parse", text, number),
                                               (report, "format", number, text)]:
        assert body["ports"] == [
            {"id": "input", "direction": "in", "mode": "value", "cardinality": "one", "type": incoming},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one", "type": outgoing}]
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
    parse["implementation"]["code"]["source"]["object"] = "changed"
    parse["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert code["source"]["object"] == "c"
    assert durations.duration_definition(code, "parse")["ports"][0]["type"] == text
    for bad_code, operation in [(code, "PARSE"), (code, []), ({}, "parse"),
                                ({**code, "extra": "private\udfff"}, "parse")]:
        with pytest.raises(ApiError) as caught:
            durations.duration_definition(bad_code, operation)
        assert caught.value.error["code"] == "invalid_declaration"
        assert "private" not in str(caught.value)


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        tables = database.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: database.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall()
                for name, in tables}


def captured_code(runtime, root, module):
    path = Path(module.__file__).resolve()
    assert not path.is_relative_to(ROOT / "src")
    assert path.read_bytes() == (ROOT / "src/plaina" / path.name).read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact, "Use the isolated installed candidate"
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"]["value"].encode() == path.read_bytes()
    return {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = page(runtime)
        codes = {key: captured_code(runtime, root, module) for key, module in [
            ("duration", durations), ("stamps", stamps), ("math", math_nodes),
            ("library", library), ("text", importlib.import_module("plaina.text"))]}
        yield runtime, root, codes


def submission(runtime, node):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": {}, "parent": None}


def change_text(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})


def test_timestamp_subtract_duration_template_and_retained_parse_survive_edits_replay_reopen(host, monkeypatch):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    template = text_definition(codes["text"], "template")
    # The generic Object implementation accepts JSON strings. Narrow its editable
    # declaration to Text input and Template's string-map output for exact wires.
    object_body = library.node_definition(codes["library"], "object")
    object_body["ports"][1]["type"] = template["ports"][0]["type"]
    object_body["ports"][-1]["type"] = template["ports"][1]["type"]
    definitions = {"text": put(runtime, text_definition(codes["text"])),
        "timestamp": put(runtime, stamps.timestamp_definition(codes["stamps"], "parse")),
        "parse": put(runtime, durations.duration_definition(codes["duration"], "parse")),
        "format": put(runtime, durations.duration_definition(codes["duration"], "format")),
        "subtract": put(runtime, math_nodes.math_definition(codes["math"], "subtract")),
        "object": put(runtime, object_body), "template": put(runtime, template)}
    refs = edit(runtime, root, [
        add("later", definitions["text"], initial={"text": "1970-01-02T01:01:01.002Z"}),
        add("earlier", definitions["text"], initial={"text": "1970-01-01T00:00:00Z"}),
        add("literal", definitions["text"], initial={"text": "25:01:01.002"}),
        add("a", definitions["timestamp"]), add("b", definitions["timestamp"]),
        add("difference", definitions["subtract"]), add("format", definitions["format"]),
        add("parse", definitions["parse"]),
        add("object", definitions["object"], {"key": tagged("text", "duration")}),
        add("report", definitions["template"], {"pattern": tagged("text", "report duration $duration")}),
        binding(("later", "value"), ("a", "input")), binding(("earlier", "value"), ("b", "input")),
        binding(("a", "value"), ("difference", "left")), binding(("b", "value"), ("difference", "right")),
        binding(("difference", "value"), ("format", "input")),
        binding(("format", "value"), ("object", "input")), binding(("object", "value"), ("report", "values")),
        binding(("literal", "value"), ("parse", "input"))])["refs"]
    assert rows(runtime)["executions"] == []
    before = rows(runtime)
    assert runtime.evaluate({"node": refs["report"], "port": "value"})["value"] == tagged(
        "text", "report duration 25:01:01.002")
    assert rows(runtime) == before
    args = submission(runtime, refs["parse"])
    original = command(runtime, "execution.submit", args, "retain-duration")
    evidence = runtime.inspect(original["refs"]["execution"])
    result = saved(runtime, original)
    assert len(rows(runtime)["executions"]) == 1
    assert evidence["body"]["status"] == "succeeded" and evidence["body"]["dispatch"] == "not_dispatched"
    assert evidence["body"]["definition"] == definitions["parse"]
    consumed = evidence["body"]["inputs"]["input"]
    assert consumed["value"] == tagged("text", "25:01:01.002")
    assert {"kind": "state", "ref": refs["literal"],
            "revision": runtime.inspect(refs["literal"])["body"]["state_revision"]} in consumed["sources"]
    assert {"kind": "definition", **definitions["text"]} in consumed["sources"]
    assert any(s["kind"] == "capture" and s["sha256"] == hashlib.sha256(b"25:01:01.002").hexdigest()
               for s in consumed["sources"])
    assert result["value"] == tagged("json", 90061002)
    assert {"kind": "definition", **definitions["parse"]} in result["sources"]
    closure = runtime.inspect(evidence["body"]["closure"])["body"]["nodes"]
    assert closure[refs["parse"]["object"]]["definition"]["implementation"]["code"] == {
        **codes["duration"], "entrypoint": "execute_parse"}
    report_args = submission(runtime, refs["report"])
    report_receipt = command(runtime, "execution.submit", report_args, "retain-report")
    report = saved(runtime, report_receipt)
    assert report["value"] == tagged("text", "report duration 25:01:01.002")
    report_evidence = runtime.inspect(report_receipt["refs"]["execution"])["body"]
    assert report_evidence["inputs"]["values"]["value"] == tagged("json", {"duration": "25:01:01.002"})
    report_nodes = runtime.inspect(report_evidence["closure"])["body"]["nodes"]
    assert report_nodes[refs["format"]["object"]]["definition"]["implementation"]["code"] == {
        **codes["duration"], "entrypoint": "execute_format"}
    for key in ("text", "timestamp", "subtract", "format", "object", "template"):
        assert {"kind": "definition", **definitions[key]} in report["sources"]
    for key in ("later", "earlier"):
        assert {"kind": "state", "ref": refs[key],
                "revision": runtime.inspect(refs[key])["body"]["state_revision"]} in report["sources"]
    # Runtime's unchanged cumulative budget includes both consumed and produced evidence.
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        size, limits = db.execute("SELECT retained_bytes,limits FROM executions WHERE id=?",
                                 (original["refs"]["execution"]["object"],)).fetchone()
    assert json.loads(limits) == LIMITS
    assert size == len(encode(evidence["body"]["inputs"])) + len(encode(evidence["body"]["outputs"]))
    change_text(runtime, refs["literal"], "-0:00:00.001")
    change_text(runtime, refs["later"], "1970-01-01T00:00:00.001Z")
    assert len(rows(runtime)["executions"]) == 2
    before = rows(runtime)
    assert saved(runtime, original) == result and saved(runtime, report_receipt) == report
    assert rows(runtime) == before
    fresh = command(runtime, "execution.submit", args, "revised-duration")
    fresh_report = command(runtime, "execution.submit", report_args, "revised-report")
    assert saved(runtime, fresh)["value"] == tagged("json", -1)
    assert saved(runtime, fresh_report)["value"] == tagged("text", "report duration 0:00:00.001")
    runtime.close()
    with open_workspace(workspace) as reopened:
        def forbidden(*args, **kwargs):
            pytest.fail("Saved reads and replay cannot reevaluate or read sources")

        monkeypatch.setattr(reopened, "_leaf", forbidden)
        monkeypatch.setattr(reopened.sources, "read", forbidden)
        before = rows(reopened)
        snapshot = reopened.inspect(original["refs"]["execution"])
        assert snapshot["body"] == evidence["body"] and snapshot["revision"] == evidence["revision"]
        assert reopened.inspect(report_receipt["refs"]["execution"])["body"] == report_evidence
        assert reopened.inspect(report_evidence["closure"])["body"]["nodes"] == report_nodes
        assert saved(reopened, original) == result and saved(reopened, report_receipt) == report
        assert command(reopened, "execution.submit", args, "retain-duration") == original
        assert command(reopened, "execution.submit", report_args, "retain-report") == report_receipt
        assert rows(reopened) == before and len(before["executions"]) == 4


def test_admitted_failure_null_outputs_correction_and_reopen(host):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    text = put(runtime, text_definition(codes["text"]))
    parse = put(runtime, durations.duration_definition(codes["duration"], "parse"))
    refs = edit(runtime, root, [add("text", text, initial={"text": "0:00:00.0019"}),
        add("parse", parse), binding(("text", "value"), ("parse", "input"))])["refs"]
    before = rows(runtime)
    assert runtime.evaluate({"node": refs["parse"], "port": "value"})["error"]["code"] == "invalid_command"
    assert rows(runtime) == before
    args = submission(runtime, refs["parse"])
    failed = command(runtime, "execution.submit", args, "invalid-duration")
    failure = runtime.inspect(failed["refs"]["execution"])["body"]
    assert failed["disposition"] == "accepted"
    assert failure["status"] == "failed" and failure["outputs"] is None
    assert failure["error"]["code"] == "invalid_command"
    assert failure["inputs"]["input"]["value"] == tagged("text", "0:00:00.0019")
    assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
    change_text(runtime, refs["text"], "0:00:00.001")
    assert command(runtime, "execution.submit", args, "invalid-duration") == failed
    corrected = command(runtime, "execution.submit", args, "corrected-duration")
    assert saved(runtime, corrected)["value"] == tagged("json", 1)
    runtime.close()
    with open_workspace(workspace) as reopened:
        before = rows(reopened)
        assert reopened.inspect(failed["refs"]["execution"])["body"] == failure
        assert saved(reopened, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(reopened, corrected)["value"] == tagged("json", 1)
        assert command(reopened, "execution.submit", args, "invalid-duration") == failed
        assert rows(reopened) == before and len(before["executions"]) == 2


def test_pre_admission_refusals_and_source_artifact_mismatch(host):
    runtime, root, codes = host
    body = durations.duration_definition(codes["duration"], "parse")
    definition = put(runtime, body)
    node = edit(runtime, root, [add("parse", definition)])["refs"]["parse"]
    for override, expected in [({}, "missing_port"), ({"input": tagged("json", 1)}, "invalid_command")]:
        receipt = runtime.invoke({"id": "refuse-" + expected, "op": "execution.submit",
                                  "args": {**submission(runtime, node), "inputs": override}})
        assert receipt["error"]["code"] == expected and "execution" not in receipt["refs"]
        assert rows(runtime)["executions"] == []
    for field, expected in [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")]:
        bad = deepcopy(body)
        bad["implementation"]["code"][field] = "0" * 64
        receipt = runtime.invoke({"id": "bad-" + field, "op": "definition.put", "args": {"body": bad}})
        assert receipt["error"]["code"] == expected and "definition" not in receipt["refs"]
        assert rows(runtime)["executions"] == []


def test_number_schema_admits_float_but_format_refuses_without_truncation(host):
    runtime, root, codes = host
    definition = put(runtime, durations.duration_definition(codes["duration"], "format"))
    node = edit(runtime, root, [add("format", definition, {"input": tagged("json", 1.9)})])["refs"]["format"]
    receipt = command(runtime, "execution.submit", submission(runtime, node), "fraction-refused")
    evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert evidence["status"] == "failed" and evidence["outputs"] is None
    assert evidence["inputs"]["input"]["value"] == tagged("json", 1.9)
    assert evidence["error"]["code"] == "invalid_command"


def _duration_example():
    from plaina.duration_nodes import parse_duration, format_duration
    from plaina.timestamp_nodes import parse_timestamp
    from plaina.math_nodes import calculate
    from plaina.text import template

    assert parse_duration("25:01:01.002") == 90061002
    assert format_duration(0) == "0:00:00.000"
    assert format_duration(-1) == "-0:00:00.001"
    assert format_duration(360000000) == "100:00:00.000"
    difference = calculate("subtract", parse_timestamp("1970-01-02T01:01:01.002Z"),
                           parse_timestamp("1970-01-01T00:00:00Z"))
    assert template("report duration $duration", {"duration": format_duration(difference)}) == (
        "report duration 25:01:01.002")


def test_documented_helper_example():
    guide = ROOT / "docs/duration-nodes.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    assert example == dedent(inspect.getsource(_duration_example).split("\n", 1)[1])
    _duration_example()
