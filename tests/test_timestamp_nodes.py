"""Exact calendar oracles and real installed-source retained conversions.

Run this file as a script with a new scratch path to build an isolated candidate.
"""

from contextlib import closing
from copy import deepcopy
import calendar
from datetime import datetime, timedelta, timezone
import hashlib
import importlib
import json
import locale
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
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
    installed = target / "plaina/timestamp_nodes.py"
    assert installed.read_bytes() == (ROOT / "src/plaina/timestamp_nodes.py").read_bytes()
    evidence = {"wheel": str(wheel), "target": str(target),
                "artifact_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "module_sha256": hashlib.sha256(installed.read_bytes()).hexdigest()}
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    install_candidate(sys.argv[1])
    raise SystemExit


import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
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
    assert caught.value.error == {"code": code, "message": "Timestamp conversion rejected",
                                  "refs": [], "evidence": []}


def test_literal_epoch_leap_offset_precision_and_endpoints():
    for text, expected in [
        ("1970-01-01T00:00:00Z", 0), ("1970-01-01T01:00:00+01:00", 0),
        ("1969-12-31T23:59:59.999Z", -1), ("1970-01-01T00:00:00.1Z", 100),
        ("1970-01-01T00:00:00.01+00:00", 10), ("1970-01-01T00:00:00.001Z", 1),
        ("1969-12-31T00:01:00-23:59", 0), ("1970-01-01T23:59:00+23:59", 0),
        ("2000-02-29T00:00:00Z", 951782400000),
        ("2024-02-29T12:34:56.789Z", 1709210096789),
        ("2024-02-29T18:04:56.789+05:30", 1709210096789),
        ("2024-02-29T09:04:56.789-03:30", 1709210096789),
        ("0001-01-01T00:00:00Z", -62135596800000),
        ("0001-01-01T23:59:00+23:59", -62135596800000),
        ("9999-12-31T23:59:59.999Z", 253402300799999),
        ("9999-12-31T00:00:59.999-23:59", 253402300799999),
    ]:
        result = stamps.parse_timestamp(text)
        assert result == expected and type(result) is int
    for number, expected in [
        (0, "1970-01-01T00:00:00.000Z"), (-1, "1969-12-31T23:59:59.999Z"),
        (1, "1970-01-01T00:00:00.001Z"), (100, "1970-01-01T00:00:00.100Z"),
        (-86400001, "1969-12-30T23:59:59.999Z"),
        (951782400000, "2000-02-29T00:00:00.000Z"),
        (1709210096789, "2024-02-29T12:34:56.789Z"),
        (-62135596800000, "0001-01-01T00:00:00.000Z"),
        (253402300799999, "9999-12-31T23:59:59.999Z"),
    ]:
        result = stamps.format_timestamp(number)
        assert result == expected and type(result) is str


def test_independent_calendar_and_timedelta_oracles():
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    # Cross centuries, leap rules, negative division and non-hour offset transitions.
    for fields, minutes in [((1, 1, 2, 1, 2, 3, 4000), 1439),
                           ((1600, 2, 29, 23, 59, 59, 999000), -47),
                           ((1900, 3, 1, 0, 0, 0, 0), 330),
                           ((1969, 12, 31, 23, 59, 59, 1000), 0),
                           ((2000, 2, 29, 12, 0, 0, 12000), -210),
                           ((9999, 12, 30, 23, 59, 59, 999000), -1439)]:
        local = datetime(*fields, tzinfo=timezone(timedelta(minutes=minutes)))
        utc = local.astimezone(timezone.utc)
        expected = calendar.timegm(utc.utctimetuple()) * 1000 + utc.microsecond // 1000
        delta = utc - epoch
        assert expected == delta.days * 86400000 + delta.seconds * 1000 + delta.microseconds // 1000
        assert stamps.parse_timestamp(local.isoformat(timespec="milliseconds")) == expected
        report = (f"{utc.year:04d}-{utc.month:02d}-{utc.day:02d}T"
                  f"{utc.hour:02d}:{utc.minute:02d}:{utc.second:02d}.{utc.microsecond // 1000:03d}Z")
        assert stamps.format_timestamp(expected) == report


def test_complete_ascii_grammar_and_calendar_refusals():
    invalid = ["", "private-payload", "1970-01-01", "1970-01-01T00:00:00",
        "1970-01-01t00:00:00Z", "1970-01-01T00:00:00z", "1970-1-01T00:00:00Z",
        "1970-01-01 00:00:00Z", "1970-01-01T00:00:00.Z", "1970-01-01T00:00:00.0000Z",
        "1970-01-01T00:00:60Z", "1970-01-01T24:00:00Z", "1970-01-01T00:60:00Z",
        "1970-01-01T00:00:00-00:00", "1970-01-01T00:00:00+24:00",
        "1970-01-01T00:00:00+00:60", "1970-01-01T00:00:00+0000",
        "1970-01-01T00:00:00+1:00", "0000-01-01T00:00:00Z", "10000-01-01T00:00:00Z",
        "1900-02-29T00:00:00Z", "2023-02-29T00:00:00Z", "2024-04-31T00:00:00Z",
        "2024-00-01T00:00:00Z", "2024-13-01T00:00:00Z", "2024-01-00T00:00:00Z",
        "１９７０-01-01T00:00:00Z", "1970-01-01T00:00:00.١Z"]
    valid = "1970-01-01T00:00:00Z"
    invalid += [" " + valid, valid + " ", valid + "\n", valid + "\0", valid + "private-payload"]
    for text in invalid:
        rejects(stamps.parse_timestamp, text)
    for text in ["private-payload\ud800", "1970-01-01T00:00:00Z\udfff"]:
        rejects(stamps.parse_timestamp, text, "invalid_utf8")


def test_strict_builtin_types_and_utc_overflow_from_offsets():
    class Integer(int):
        pass

    class Text(str):
        pass

    for value in [None, True, False, 0, 1.0, b"1970-01-01T00:00:00Z", [], {},
                  Text("1970-01-01T00:00:00Z")]:
        rejects(stamps.parse_timestamp, value)
    for value in [None, True, False, 0.0, -1.0, float("nan"), float("inf"), "0", [], {},
                  Integer(0), -62135596800001, 253402300800000, 10**100]:
        rejects(stamps.format_timestamp, value)
    for text in ["0001-01-01T00:00:00+00:01", "9999-12-31T23:59:59.999-00:01",
                 "0001-01-01T23:58:59.999+23:59", "9999-12-31T00:01:00-23:59"]:
        with pytest.raises(OverflowError):
            datetime.fromisoformat(text).astimezone(timezone.utc)
        rejects(stamps.parse_timestamp, text)


def test_conversion_ignores_clocks_local_timezone_and_locale(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Timestamp interchange must not read a clock or local conversion")

    for name in ("time", "localtime", "gmtime", "mktime", "strftime"):
        monkeypatch.setattr(time, name, forbidden)
    monkeypatch.setattr(locale, "localeconv", forbidden)
    for zone in ("UTC", "Pacific/Honolulu", "Asia/Kathmandu"):
        monkeypatch.setenv("TZ", zone)
        assert stamps.parse_timestamp("1970-01-01T01:00:00.001+01:00") == 1
        assert stamps.format_timestamp(-1) == "1969-12-31T23:59:59.999Z"


def test_complete_observations_detachment_and_serialized_budgets():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    inputs = leaf_input("text", "1970-01-01T00:00:00Z", [source])
    before = deepcopy(inputs)
    assert stamps.execute_parse(None, inputs) == {"value": tagged("json", 0)}
    assert inputs == before
    assert stamps.execute_format(None, leaf_input("json", -1)) == {
        "value": tagged("text", "1969-12-31T23:59:59.999Z")}
    for request in [None, {}, {"input": {}}, {"input": {"value": tagged("text", "x")}},
                    leaf_input("text", "1970-01-01T00:00:00Z", [{}]),
                    {"input": {"value": {"kind": "text", "value": "x", "extra": 1}, "sources": []}},
                    {**inputs, "extra": 1}, leaf_input("json", 0)]:
        rejects(lambda value: stamps.execute_parse(None, value), request)
    for value in [True, 0.0, 1.25, "0"]:
        rejects(lambda value: stamps.execute_format(None, leaf_input("json", value)), value)
    rejects(lambda value: stamps.execute_parse(None, value),
            leaf_input("text", "1970-01-01T00:00:00Z", [{**source, "revision": "private-payload\udfff"}]),
            "invalid_utf8")
    compact = lambda value: json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    source["revision"] += "r" * (65536 - len(compact(inputs)))
    assert len(compact(inputs)) == 65536
    assert stamps.execute_parse(None, inputs) == {"value": tagged("json", 0)}
    source["revision"] += "r"
    rejects(lambda value: stamps.execute_parse(None, value), inputs, "size_limit")
    rejects(stamps.parse_timestamp, "x" * 65535, "size_limit")  # JSON quotes count.
    many = leaf_input("text", "1970-01-01T00:00:00Z", [before["input"]["sources"][0]] * 1000)
    rejects(lambda value: stamps.execute_parse(None, value), many, "size_limit")
    # Isolate the value budget below the byte budget. Structural rejection is
    # reached at the inclusive limit; one further value exceeds serialization.
    rejects(lambda value: stamps.execute_parse(None, value), [0] * 16383)
    rejects(lambda value: stamps.execute_parse(None, value), [0] * 16384, "size_limit")
    deep = 0
    for _ in range(16):
        deep = [deep]
    rejects(lambda value: stamps.execute_parse(None, value), deep)
    rejects(lambda value: stamps.execute_parse(None, value),
            [deep], "size_limit")


def test_declarations_preserve_exact_existing_schemas_and_detach(monkeypatch):
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}

    def forbidden(*args, **kwargs):
        pytest.fail("Declaration must not read source")

    with monkeypatch.context() as guard:
        guard.setattr(Path, "read_bytes", forbidden)
        parse = stamps.timestamp_definition(code, "parse")
        report = stamps.timestamp_definition(code, "format")
    text_schema = text_definition(code)["ports"][0]["type"]
    number_schema = math_nodes.math_definition(code, "subtract")["ports"][-1]["type"]
    for body, operation, incoming, outgoing in [(parse, "parse", text_schema, number_schema),
                                               (report, "format", number_schema, text_schema)]:
        assert body["ports"] == [
            {"id": "input", "direction": "in", "mode": "value", "cardinality": "one", "type": incoming},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one", "type": outgoing}]
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
    parse["implementation"]["code"]["source"]["object"] = "mutated"
    parse["ports"][0]["type"]["properties"]["kind"]["const"] = "mutated"
    assert code["source"]["object"] == "c"
    assert stamps.timestamp_definition(code, "parse")["ports"][0]["type"] == text_schema
    for operation in [None, [], True, "PARSE", "execute_parse", "parse_timestamp"]:
        with pytest.raises(ApiError) as caught:
            stamps.timestamp_definition(code, operation)
        assert caught.value.error["code"] == "invalid_declaration"
    for bad in [None, [], {}, {"source": "private-payload"}]:
        with pytest.raises(ApiError) as caught:
            stamps.timestamp_definition(bad, "parse")
        assert caught.value.error["code"] == "invalid_declaration"
        assert "private-payload" not in str(caught.value.error)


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
    observation = runtime.read({"kind": "capture", "capture": capture})
    assert observation["value"]["value"].encode("utf-8") == path.read_bytes()
    return {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = page(runtime)
        codes = {key: captured_code(runtime, root, module) for key, module in [
            ("stamps", stamps), ("math", math_nodes), ("library", library),
            ("text", importlib.import_module("plaina.text"))]}
        yield runtime, root, codes


def submission(runtime, node):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": {}, "parent": None}


def change_text(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})


def test_editable_comparison_retains_original_inputs_sources_and_receipts_after_reopen(host, monkeypatch):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    # The graph requires schema equality. Narrow the editable existing encoder
    # declaration to numbers; keep its actual retained implementation unchanged.
    encoder = library.node_definition(codes["library"], "encode_json")
    encoder["ports"][0]["type"] = math_nodes.math_definition(codes["math"], "subtract")["ports"][-1]["type"]
    definitions = {"text": put(runtime, text_definition(codes["text"])),
        "parse": put(runtime, stamps.timestamp_definition(codes["stamps"], "parse")),
        "format": put(runtime, stamps.timestamp_definition(codes["stamps"], "format")),
        "subtract": put(runtime, math_nodes.math_definition(codes["math"], "subtract")),
        "json": put(runtime, encoder)}
    refs = edit(runtime, root, [
        add("later", definitions["text"], initial={"text": "1970-01-01T01:00:01+01:00"}),
        add("earlier", definitions["text"], initial={"text": "1970-01-01T00:00:00Z"}),
        add("a", definitions["parse"]), add("b", definitions["parse"]),
        add("difference", definitions["subtract"]), add("json", definitions["json"]),
        add("report", definitions["format"]),
        binding(("later", "value"), ("a", "input")), binding(("earlier", "value"), ("b", "input")),
        binding(("a", "value"), ("difference", "left")), binding(("b", "value"), ("difference", "right")),
        binding(("difference", "value"), ("json", "input")), binding(("a", "value"), ("report", "input"))])["refs"]
    assert rows(runtime)["executions"] == []
    before = rows(runtime)
    assert runtime.evaluate({"node": refs["json"], "port": "value"})["value"] == tagged("text", "1000")
    assert runtime.evaluate({"node": refs["report"], "port": "value"})["value"] == tagged(
        "text", "1970-01-01T00:00:01.000Z")
    assert rows(runtime) == before
    args = submission(runtime, refs["a"])
    receipt = command(runtime, "execution.submit", args, "retain-original")
    evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
    original_revision = runtime.inspect(receipt["refs"]["execution"])["revision"]
    result = saved(runtime, receipt)
    assert evidence["status"] == "succeeded"
    assert evidence["definition"] == definitions["parse"]
    consumed = evidence["inputs"]["input"]
    assert consumed["value"] == tagged("text", "1970-01-01T01:00:01+01:00")
    state_source = {"kind": "state", "ref": refs["later"],
                    "revision": runtime.inspect(refs["later"])["body"]["state_revision"]}
    assert state_source in consumed["sources"]
    assert {"kind": "definition", **definitions["text"]} in consumed["sources"]
    assert any(s["kind"] == "capture" and s["sha256"] == hashlib.sha256(
        b"1970-01-01T01:00:01+01:00").hexdigest() for s in consumed["sources"])
    assert result["value"] == tagged("json", 1000)
    assert {"kind": "definition", **definitions["parse"]} in result["sources"]
    report_args = submission(runtime, refs["report"])
    report_receipt = command(runtime, "execution.submit", report_args, "retain-report")
    report = saved(runtime, report_receipt)
    assert report["value"] == tagged("text", "1970-01-01T00:00:01.000Z")
    json_receipt = command(runtime, "execution.submit", submission(runtime, refs["json"]), "retain-comparison")
    assert saved(runtime, json_receipt)["value"] == tagged("text", "1000")
    change_text(runtime, refs["later"], "1970-01-01T00:00:02Z")
    assert len(rows(runtime)["executions"]) == 3
    before = rows(runtime)
    assert runtime.evaluate({"node": refs["json"], "port": "value"})["value"] == tagged("text", "2000")
    assert rows(runtime) == before
    fresh = command(runtime, "execution.submit", args, "retain-revised")
    assert saved(runtime, fresh)["value"] == tagged("json", 2000)
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
    assert saved(runtime, receipt) == result
    runtime.close()
    with open_workspace(workspace) as reopened:
        def forbidden(*args, **kwargs):
            pytest.fail("Saved reads and replay must not evaluate leaves or reread sources")

        monkeypatch.setattr(reopened, "_leaf", forbidden)
        monkeypatch.setattr(reopened.sources, "read", forbidden)
        before = rows(reopened)
        assert saved(reopened, receipt) == result
        assert saved(reopened, report_receipt) == report
        snapshot = reopened.inspect(receipt["refs"]["execution"])
        assert snapshot["body"] == evidence and snapshot["revision"] == original_revision
        assert command(reopened, "execution.submit", args, "retain-original") == receipt
        assert command(reopened, "execution.submit", report_args, "retain-report") == report_receipt
        assert rows(reopened) == before and len(before["executions"]) == 4


def test_invalid_calendar_retains_failed_occurrence_and_recovers_with_fresh_id(host):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    text = put(runtime, text_definition(codes["text"]))
    parse = put(runtime, stamps.timestamp_definition(codes["stamps"], "parse"))
    refs = edit(runtime, root, [add("text", text, initial={"text": "2023-02-29T00:00:00Z"}),
        add("parse", parse), binding(("text", "value"), ("parse", "input"))])["refs"]
    before = rows(runtime)
    assert runtime.evaluate({"node": refs["parse"], "port": "value"})["error"]["code"] == "invalid_command"
    assert rows(runtime) == before
    args = submission(runtime, refs["parse"])
    receipt = command(runtime, "execution.submit", args, "invalid-calendar")
    assert receipt["disposition"] == "accepted"
    failure = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failure["status"] == "failed" and failure["outputs"] is None
    assert failure["error"] == {"code": "invalid_command", "message": "Timestamp conversion rejected",
                                        "refs": [], "evidence": []}
    assert failure["inputs"]["input"]["value"] == tagged("text", "2023-02-29T00:00:00Z")
    assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
    change_text(runtime, refs["text"], "2000-02-29T00:00:00Z")
    assert command(runtime, "execution.submit", args, "invalid-calendar") == receipt
    corrected = command(runtime, "execution.submit", args, "corrected-calendar")
    result = saved(runtime, corrected)
    assert result["value"] == tagged("json", 951782400000)
    assert runtime.inspect(corrected["refs"]["execution"])["body"]["status"] == "succeeded"
    runtime.close()
    with open_workspace(workspace) as reopened:
        before = rows(reopened)
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failure
        assert saved(reopened, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(reopened, corrected) == result
        assert command(reopened, "execution.submit", args, "invalid-calendar") == receipt
        assert rows(reopened) == before and len(before["executions"]) == 2


def test_format_accepts_existing_number_schema_but_refuses_float_at_consumption(host):
    runtime, root, codes = host
    definition = put(runtime, stamps.timestamp_definition(codes["stamps"], "format"))
    node = edit(runtime, root, [add("format", definition, {"input": tagged("json", 0.0)})])["refs"]["format"]
    receipt = command(runtime, "execution.submit", submission(runtime, node), "float-refused")
    evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert evidence["status"] == "failed" and evidence["outputs"] is None
    assert evidence["inputs"]["input"]["value"] == tagged("json", 0.0)
    assert evidence["error"]["code"] == "invalid_command"


def test_documented_helper_example():
    guide = ROOT / "docs/timestamp-nodes.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})
