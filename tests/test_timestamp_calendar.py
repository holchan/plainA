"""Calendar oracles and installed-source composition across real SQLite reopen."""

import builtins
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import importlib
import inspect
import json
import locale
from pathlib import Path
import subprocess
import sys
from textwrap import dedent
import time


ROOT = Path(__file__).resolve().parents[1]


if __name__ == "__main__":
    # Reuse the timestamp suite's wheel builder, which owns its scratch target
    # and never installs project bytes into the shared dependency environment.
    subprocess.run([sys.executable, "-B", str(ROOT / "tests/test_timestamp_nodes.py"),
                    sys.argv[1]], check=True)
    scratch = Path(sys.argv[1]).resolve()
    installed = scratch / "target/plaina/timestamp_calendar.py"
    assert installed.read_bytes() == (ROOT / "src/plaina/timestamp_calendar.py").read_bytes()
    provenance = scratch / "provenance.json"
    evidence = json.loads(provenance.read_text(encoding="utf-8"))
    evidence["calendar_sha256"] = hashlib.sha256(installed.read_bytes()).hexdigest()
    provenance.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps(evidence, indent=2))
    raise SystemExit


import pytest

import plaina
from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.math_nodes as math_nodes
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.sources import FileStore
import plaina.timestamp_calendar as calendar
import plaina.timestamp_nodes as stamps
from test_runtime import add, binding, command, edit, page, put, saved
from test_timestamp_nodes import captured_code, change_text, leaf_input, rows, submission, tagged


EPOCH = {"year": 1970, "month": 1, "day": 1, "hour": 0, "minute": 0, "second": 0,
         "millisecond": 0, "weekday": 3, "day_of_year": 1,
         "iso_year": 1970, "iso_week": 1, "iso_weekday": 4}


def reject(function, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        function(value)
    assert caught.value.error == {"code": code, "message": "UTC calendar conversion rejected",
                                  "refs": [], "evidence": []}


def execute(inputs):
    return calendar.execute_calendar(None, inputs)


def test_literal_epoch_negative_fraction_leap_iso_transition_and_endpoints():
    cases = [
        (0, EPOCH),
        (-1, {"year": 1969, "month": 12, "day": 31, "hour": 23, "minute": 59, "second": 59,
              "millisecond": 999, "weekday": 2, "day_of_year": 365,
              "iso_year": 1970, "iso_week": 1, "iso_weekday": 3}),
        (951782400000, {"year": 2000, "month": 2, "day": 29, "hour": 0, "minute": 0, "second": 0,
                       "millisecond": 0, "weekday": 1, "day_of_year": 60,
                       "iso_year": 2000, "iso_week": 9, "iso_weekday": 2}),
        (1609459200000, {"year": 2021, "month": 1, "day": 1, "hour": 0, "minute": 0, "second": 0,
                        "millisecond": 0, "weekday": 4, "day_of_year": 1,
                        "iso_year": 2020, "iso_week": 53, "iso_weekday": 5}),
        (-62135596800000, {"year": 1, "month": 1, "day": 1, "hour": 0, "minute": 0, "second": 0,
                          "millisecond": 0, "weekday": 0, "day_of_year": 1,
                          "iso_year": 1, "iso_week": 1, "iso_weekday": 1}),
        (253402300799999, {"year": 9999, "month": 12, "day": 31, "hour": 23, "minute": 59,
                          "second": 59, "millisecond": 999, "weekday": 4, "day_of_year": 365,
                          "iso_year": 9999, "iso_week": 52, "iso_weekday": 5}),
    ]
    for milliseconds, expected in cases:
        assert calendar.calendar_fields(milliseconds) == expected
        assert execute(leaf_input("json", milliseconds)) == {"value": tagged("json", expected)}
        assert all(type(value) is int for value in calendar.calendar_fields(milliseconds).values())


def test_independent_datetime_calendar_oracles():
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    for milliseconds in [-62135596800000, -11670912000001, -2203891200000, -86400001,
                         -1, 0, 1, 951782400000, 1609459200000, 1709210096789, 253402300799999]:
        observed = epoch + timedelta(milliseconds=milliseconds)
        iso = observed.isocalendar()
        expected = dict(zip(("year", "month", "day", "hour", "minute", "second"),
                            observed.timetuple()[:6]))
        expected.update(millisecond=observed.microsecond // 1000,
                        weekday=observed.timetuple().tm_wday,
                        day_of_year=observed.timetuple().tm_yday,
                        iso_year=iso.year, iso_week=iso.week, iso_weekday=iso.weekday)
        assert calendar.calendar_fields(milliseconds) == expected


def test_strict_builtin_integers_and_detached_results():
    class Integer(int):
        pass

    for value in [True, False, 0.0, -1.0, float("nan"), float("inf"), None, "0", [], {},
                  b"0", Integer(0), -62135596800001, 253402300800000]:
        reject(calendar.calendar_fields, value)
        reject(execute, leaf_input("json", value))
    first = calendar.calendar_fields(0)
    first["year"] = 3
    assert calendar.calendar_fields(0) == EPOCH


def test_complete_observations_sources_subclasses_and_no_partial_results():
    source = {"kind": "capture", "ref": {"workspace": "w", "object": "o"}, "revision": "r",
              "sha256": "a" * 64, "encoding": "utf-8", "selection": {"start": 0, "end": 1}}
    request = leaf_input("json", 0, [source])
    before = deepcopy(request)
    assert execute(request) == {"value": tagged("json", EPOCH)}
    assert request == before
    for bad_source in [{}, {**source, "sha256": "private-payload"},
                       {**source, "selection": {"start": True, "end": 1}},
                       {**source, "extra": 0}, {**source, "ref": {"object": "o"}}]:
        reject(execute, leaf_input("json", 0, [source, bad_source]))
    for bad in [None, {}, {"input": {}}, {"input": {"value": tagged("json", 0)}},
                {**request, "extra": 1}, leaf_input("text", "0"),
                {"input": {**request["input"], "extra": 1}},
                {"input": {"value": {**tagged("json", 0), "extra": 1}, "sources": []}}]:
        reject(execute, bad)
    class Object(dict):
        pass

    class Array(list):
        pass

    class Text(str):
        pass

    for bad in [Object(request), {"input": Object(request["input"])},
                leaf_input("json", 0, Array([source])),
                leaf_input("json", 0, [{**source, "revision": Text("r")}])]:
        reject(execute, bad)
    reject(execute, leaf_input("json", 0, [{**source, "revision": "private-payload\ud800"}]),
           "invalid_utf8")
    cycle = []
    cycle.append(cycle)
    reject(execute, {"input": {"value": tagged("json", 0), "sources": cycle}})


def test_complete_request_inclusive_byte_depth_and_count_budgets():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    request = leaf_input("json", 0, [source])
    compact = lambda value: json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    source["revision"] += "r" * (65536 - len(compact(request)))
    assert len(compact(request)) == 65536
    assert execute(request) == {"value": tagged("json", EPOCH)}
    source["revision"] += "r"
    reject(execute, request, "size_limit")
    reject(execute, [0] * 16383)
    reject(execute, [0] * 16384, "size_limit")
    deep = 0
    for _ in range(16):
        deep = [deep]
    reject(execute, deep)
    reject(execute, [deep], "size_limit")
    reject(calendar.calendar_fields, 10**5000, "size_limit")


def test_no_clock_locale_timezone_or_import_and_construction_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Calendar interpretation must not read clocks, locale or files")

    for name in ("time", "time_ns", "localtime", "gmtime", "mktime", "strftime"):
        monkeypatch.setattr(time, name, forbidden)
    monkeypatch.setattr(locale, "localeconv", forbidden)
    with monkeypatch.context() as guard:
        guard.delitem(sys.modules, "plaina.timestamp_calendar")
        guard.delattr(plaina, "timestamp_calendar")
        guard.setattr(builtins, "open", forbidden)
        guard.setattr(Path, "open", forbidden)
        guard.setattr(Path, "read_bytes", forbidden)
        import plaina.timestamp_calendar as fresh

        assert fresh is not calendar and fresh.__file__ == calendar.__file__
        fresh.calendar_definition(code_record())
        calendar.calendar_definition(code_record())
        for zone in ("UTC", "Pacific/Honolulu", "Asia/Kathmandu"):
            guard.setenv("TZ", zone)
            assert calendar.calendar_fields(0) == EPOCH
            assert fresh.calendar_fields(0) == EPOCH


def code_record():
    return {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}


def test_declaration_exact_schemas_code_validation_and_detachment():
    code = code_record()
    body = calendar.calendar_definition(code)
    number = math_nodes.math_definition(code, "subtract")["ports"][-1]["type"]
    generic = library.node_definition(code, "select")["ports"][0]["type"]
    assert body["ports"] == [
        {"id": "input", "direction": "in", "mode": "value", "cardinality": "one", "type": number},
        {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}},
        {"id": "value", "direction": "out", "mode": "value", "cardinality": "one", "type": generic}]
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_calendar"}}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert code == code_record()
    assert calendar.calendar_definition(code)["ports"][0]["type"] == number
    for bad in [None, [], {}, {**code, "sha256": "private-payload"}, {**code, "artifact_sha256": None}]:
        with pytest.raises(ApiError) as caught:
            calendar.calendar_definition(bad)
        assert caught.value.error == {"code": "invalid_declaration", "message": "Invalid UTC calendar Code record",
                                      "refs": [], "evidence": []}


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = page(runtime)
        codes = {key: captured_code(runtime, root, module) for key, module in [
            ("calendar", calendar), ("stamps", stamps), ("library", library),
            ("text", importlib.import_module("plaina.text"))]}
        yield runtime, root, codes


def test_editable_report_preview_execution_and_retained_reopen(host, tmp_path, monkeypatch):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    effect_path = tmp_path / "downstream.txt"
    # A real explicit downstream leaf would write a file if accidentally run.
    effect_source = ('from pathlib import Path\n'
        'def execute(context, inputs):\n'
        f'    Path({str(effect_path)!r}).write_text("activated", encoding="utf-8")\n'
        '    return {"value": inputs["input"]["value"]}\n')
    file = command(runtime, "file.create", {"owner": root, "relative_path": "sink.py",
        "content": effect_source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    sink_body = library.node_definition({"source": capture,
        "sha256": hashlib.sha256(effect_source.encode()).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"}, "encode_json")
    sink_body["implementation"]["code"]["entrypoint"] = "execute"
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink_body["ports"][-1]["type"] = deepcopy(sink_body["ports"][0]["type"])
    text = put(runtime, text_definition(codes["text"]))
    parse = put(runtime, stamps.timestamp_definition(codes["stamps"], "parse"))
    fields = put(runtime, calendar.calendar_definition(codes["calendar"]))
    select = put(runtime, library.node_definition(codes["library"], "select"))
    encode = put(runtime, library.node_definition(codes["library"], "encode_json"))
    sink = put(runtime, sink_body)
    refs = edit(runtime, root, [add("text", text, initial={"text": "2000-02-29T00:00:00Z"}),
        add("parse", parse), add("calendar", fields),
        add("select", select, {"path": tagged("json", ["day_of_year"])}),
        add("encode", encode), add("sink", sink),
        binding(("text", "value"), ("parse", "input")),
        binding(("parse", "value"), ("calendar", "input")),
        binding(("calendar", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
        binding(("select", "value"), ("sink", "input"))])["refs"]
    assert rows(runtime)["executions"] == []
    before = rows(runtime)
    assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == tagged("text", "60")
    preview = runtime.evaluate({"node": refs["calendar"], "port": "value"})
    assert preview["value"]["value"]["day_of_year"] == 60
    assert rows(runtime) == before and not effect_path.exists()
    args = submission(runtime, refs["calendar"])
    receipt = command(runtime, "execution.submit", args, "original-calendar")
    snapshot = runtime.inspect(receipt["refs"]["execution"])
    evidence = snapshot["body"]
    result = saved(runtime, receipt)
    assert evidence["status"] == "succeeded" and evidence["definition"] == fields
    assert evidence["inputs"]["input"]["value"] == tagged("json", 951782400000)
    consumed_sources = evidence["inputs"]["input"]["sources"]
    original_state = runtime.inspect(refs["text"])["body"]["state_revision"]
    assert {"kind": "state", "ref": refs["text"], "revision": original_state} in consumed_sources
    for definition in (text, parse):
        assert {"kind": "definition", **definition} in consumed_sources
    assert result["value"] == preview["value"]
    assert {"kind": "definition", **fields} in result["sources"]
    closure = runtime.inspect(evidence["closure"])["body"]
    assert closure["nodes"][refs["calendar"]["object"]]["definition"] == runtime.inspect(fields["ref"])["body"]
    assert len(rows(runtime)["executions"]) == 1 and not effect_path.exists()
    report_args = submission(runtime, refs["encode"])
    report_receipt = command(runtime, "execution.submit", report_args, "original-report")
    assert saved(runtime, report_receipt)["value"] == tagged("text", "60")
    change_text(runtime, refs["text"], "2021-01-01T00:00:00Z")
    before = rows(runtime)
    assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == tagged("text", "1")
    assert rows(runtime) == before and not effect_path.exists()
    revised = command(runtime, "execution.submit", args, "revised-calendar")
    revised_result = saved(runtime, revised)
    assert revised_result["value"]["value"]["iso_year"] == 2020
    assert revised_result["value"]["value"]["iso_week"] == 53
    assert revised_result["value"]["value"]["day_of_year"] == 1
    current = runtime.inspect(receipt["refs"]["execution"])
    assert (current["ref"], current["revision"], current["body"]) == (
        snapshot["ref"], snapshot["revision"], snapshot["body"])
    runtime.close()
    with open_workspace(workspace) as reopened:
        def forbidden(*args, **kwargs):
            pytest.fail("Retained read and exact replay must not reevaluate leaves or sources")

        monkeypatch.setattr(reopened, "_leaf", forbidden)
        monkeypatch.setattr(reopened.sources, "read", forbidden)
        before = rows(reopened)
        assert saved(reopened, receipt) == result
        assert saved(reopened, revised) == revised_result
        assert saved(reopened, report_receipt)["value"] == tagged("text", "60")
        current = reopened.inspect(receipt["refs"]["execution"])
        assert (current["ref"], current["revision"], current["body"]) == (
            snapshot["ref"], snapshot["revision"], snapshot["body"])
        assert reopened.inspect(evidence["closure"])["body"] == closure
        assert command(reopened, "execution.submit", args, "original-calendar") == receipt
        assert command(reopened, "execution.submit", report_args, "original-report") == report_receipt
        conflict = reopened.invoke({"id": "original-calendar", "op": "execution.submit",
            "args": {**args, "inputs": {"input": tagged("json", 0)}}})
        assert conflict["error"]["code"] == "command_conflict"
        assert rows(reopened) == before and len(before["executions"]) == 3
        assert not effect_path.exists()
        # Positive control: the same sink really writes when deliberately run.
        monkeypatch.undo()
        sink_receipt = command(reopened, "execution.submit", submission(reopened, refs["sink"]), "explicit-sink")
        assert saved(reopened, sink_receipt)["value"] == tagged("json", 1)
        assert effect_path.read_text(encoding="utf-8") == "activated"


def test_admitted_float_failure_fresh_correction_and_reopened_original_evidence(host, monkeypatch):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    definition = put(runtime, calendar.calendar_definition(codes["calendar"]))
    node = edit(runtime, root, [add("calendar", definition, {"input": tagged("json", 0.0)})])["refs"]["calendar"]
    before = rows(runtime)
    assert runtime.evaluate({"node": node, "port": "value"})["error"]["code"] == "invalid_command"
    assert rows(runtime) == before
    args = submission(runtime, node)
    receipt = command(runtime, "execution.submit", args, "invalid-integer")
    failure = runtime.inspect(receipt["refs"]["execution"])
    assert failure["body"]["status"] == "failed" and failure["body"]["outputs"] is None
    assert failure["body"]["inputs"]["input"]["value"] == tagged("json", 0.0)
    assert failure["body"]["error"] == {"code": "invalid_command", "message": "UTC calendar conversion rejected",
                                        "refs": [], "evidence": []}
    assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
    edit(runtime, root, [{"kind": "settings", "child": "calendar", "settings": {"input": tagged("json", 0)}}])
    assert command(runtime, "execution.submit", args, "invalid-integer") == receipt
    corrected = command(runtime, "execution.submit", args, "corrected-integer")
    result = saved(runtime, corrected)
    assert result["value"] == tagged("json", EPOCH)
    runtime.close()
    with open_workspace(workspace) as reopened:
        def forbidden(*args, **kwargs):
            pytest.fail("Recovery must not evaluate leaves")

        monkeypatch.setattr(reopened, "_leaf", forbidden)
        before = rows(reopened)
        current = reopened.inspect(receipt["refs"]["execution"])
        assert (current["ref"], current["revision"], current["body"]) == (
            failure["ref"], failure["revision"], failure["body"])
        assert saved(reopened, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(reopened, corrected) == result
        assert command(reopened, "execution.submit", args, "invalid-integer") == receipt
        assert rows(reopened) == before and len(before["executions"]) == 2


def test_definition_put_refuses_wrong_source_and_artifact_pins(host):
    runtime, root, codes = host
    for field, error in [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")]:
        code = {**codes["calendar"], field: "f" * 64}
        receipt = runtime.invoke({"id": "wrong-" + field, "op": "definition.put",
                                  "args": {"body": calendar.calendar_definition(code)}})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert receipt["refs"] == {}


def documented_helper_example():
    from plaina.timestamp_calendar import calendar_fields
    from plaina.timestamp_nodes import parse_timestamp

    assert calendar_fields(0) == {
        "year": 1970, "month": 1, "day": 1, "hour": 0, "minute": 0, "second": 0,
        "millisecond": 0, "weekday": 3, "day_of_year": 1,
        "iso_year": 1970, "iso_week": 1, "iso_weekday": 4,
    }
    assert calendar_fields(-1)["millisecond"] == 999
    assert calendar_fields(parse_timestamp("2000-02-29T00:00:00Z"))["day_of_year"] == 60
    assert calendar_fields(parse_timestamp("2021-01-01T00:00:00Z"))["iso_year"] == 2020


def test_documented_helper_example():
    guide = ROOT / "docs/timestamp-calendar.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    assert example == dedent(inspect.getsource(documented_helper_example).split("\n", 1)[1])
    documented_helper_example()
