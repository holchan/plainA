"""Literal Unicode oracles and retained case leaves from an isolated wheel."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
from importlib.metadata import distribution
import json
from pathlib import Path
import sqlite3
import sys

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore
from plaina.text_affixes import affix_definition, starts_with
from plaina.text_case import (
    case_definition, case_text, execute_casefold, execute_lower, execute_upper,
)
from test_runtime import add, binding, command, edit, page, put, saved


EXECUTE = {"lower": execute_lower, "upper": execute_upper, "casefold": execute_casefold}
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def tagged(value):
    return {"kind": "text", "value": value}


def observations(value):
    return {"input": {"value": tagged(value), "sources": []}}


def refused(function, code):
    with pytest.raises(ApiError) as caught:
        function()
    assert caught.value.error["code"] == code
    assert "private-payload" not in json.dumps(caught.value.error)
    assert caught.value.error["refs"] == []


@pytest.fixture(scope="module", autouse=True)
def installed_candidate(tmp_path_factory):
    root = Path(__file__).resolve().parents[1]
    installed = distribution("plaina")
    assert installed.read_text("WHEEL") is not None
    for name in ("text_case", "text", "node_library", "text_affixes"):
        module = importlib.import_module("plaina." + name)
        location = Path(module.__file__).resolve()
        assert not location.is_relative_to(root / "src")
        assert location == Path(installed.locate_file("plaina/" + location.name)).resolve()
        assert location.read_bytes() == (root / "src/plaina" / location.name).read_bytes()
    with open_workspace(tmp_path_factory.mktemp("case-artifact")) as runtime:
        assert runtime.describe()["artifact_sha256"] is not None


@pytest.mark.parametrize("operation,value,expected", [
    ("upper", "Stra\u00dfe", "STRASSE"),
    ("casefold", "Stra\u00dfe", "strasse"),
    ("lower", "\u0130", "i\u0307"),
    ("lower", "I", "i"),
    ("upper", "i", "I"),
    ("lower", "\u039f\u03a3", "\u03bf\u03c2"),
    ("casefold", "\u039f\u03a3", "\u03bf\u03c3"),
    ("upper", "\ufb03", "FFI"),
    ("casefold", "\ufb03", "ffi"),
    ("upper", "\U00010428\U0001f680", "\U00010400\U0001f680"),
    ("lower", "\U00010400\U0001f680", "\U00010428\U0001f680"),
    ("casefold", "\U00010400\U0001f680", "\U00010428\U0001f680"),
    ("upper", " \r\n\x00e\u0301.*$ ", " \r\n\x00E\u0301.*$ "),
    ("lower", " \r\n\x00E\u0301.*$ ", " \r\n\x00e\u0301.*$ "),
    ("casefold", " \r\n\x00E\u0301.*$ ", " \r\n\x00e\u0301.*$ "),
    ("lower", "", ""), ("upper", "", ""), ("casefold", "", ""),
])
def test_literal_unicode_mapping(operation, value, expected):
    supplied = observations(value)
    original = deepcopy(supplied)
    assert case_text(value, operation) == expected
    result = EXECUTE[operation](None, supplied)
    assert result == {"value": tagged(expected)}
    assert supplied == original
    result["value"]["value"] = "changed return"
    assert EXECUTE[operation](None, supplied) == {"value": tagged(expected)}


def test_case_mapping_does_not_normalize():
    assert starts_with(case_text("e\u0301", "upper"), "\u00c9") is False
    assert starts_with(case_text("\u0130", "lower"), "i\u0307") is True


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


@pytest.mark.parametrize("value", [None, False, 1, 1.5, float("inf"), float("nan"),
                                  b"text", [], {}, StringSubclass("private-payload")])
def test_no_implicit_conversion_or_subclasses(value):
    refused(lambda: case_text(value, "upper"), "invalid_command")
    refused(lambda: execute_upper(None, observations(value)), "invalid_command")


@pytest.mark.parametrize("operation", ["title", "capitalize", "swapcase", "UPPER", "", None,
                                      False, [], {}, StringSubclass("upper")])
def test_exact_operation_selection(operation):
    code = "invalid_command" if type(operation) is StringSubclass else "invalid_selection"
    refused(lambda: case_text("private-payload", operation), code)
    refused(lambda: case_definition(code_record(), operation), code)


@pytest.mark.parametrize("value", ["private-payload\ud800", "\udfffprivate-payload"])
def test_strict_unicode(value):
    refused(lambda: case_text(value, "upper"), "invalid_utf8")
    refused(lambda: execute_upper(None, observations(value)), "invalid_utf8")


@pytest.mark.parametrize("operation", ["lower", "upper", "casefold"])
def test_inclusive_complete_request_bytes(operation):
    # Independent compact-JSON byte oracle includes keys, selectors and escaping.
    helper_overhead = len(json.dumps({"value": "", "operation": operation},
        ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    leaf_overhead = len(json.dumps({"inputs": observations(""), "operation": operation},
        ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    # Shrinking mappings let the helper reach its exact request limit while
    # leaving room for the larger tagged result envelope.
    source, mapped = ("\u0131", "I") if operation == "upper" else ("\u212a", "k")
    for overhead, call, unit, result in (
        (helper_overhead, lambda text: case_text(text, operation), source, mapped),
        (leaf_overhead, lambda text: EXECUTE[operation](None, observations(text))["value"]["value"], "0", "0"),
    ):
        count, padding = divmod(65536 - overhead, len(unit.encode("utf-8")))
        text = unit * count + "0" * padding
        assert call(text) == result * count + "0" * padding
        refused(lambda: call(text + "0"), "size_limit")
    refused(lambda: case_text("\x00" * 11000, operation), "size_limit")
    refused(lambda: case_text('"' * 33000, operation), "size_limit")
    refused(lambda: case_text("\U0001f680" * 16384, operation), "size_limit")


@pytest.mark.parametrize("operation,source,expanded", [
    ("lower", "\u0130", "i\u0307"),
    ("upper", "\u0390", "\u0399\u0308\u0301"),
    ("casefold", "\u0390", "\u03b9\u0308\u0301"),
])
def test_inclusive_output_budget_and_expansion_refusal(operation, source, expanded):
    overhead = len(json.dumps({"value": tagged("")}, separators=(",", ":")).encode("utf-8"))
    unit = len(expanded.encode("utf-8"))
    count, padding = divmod(65536 - overhead, unit)
    value = source * count + "0" * padding
    expected = expanded * count + "0" * padding
    assert len(json.dumps({"value": tagged(expected)}, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")) == 65536
    assert case_text(value, operation) == expected
    assert EXECUTE[operation](None, observations(value)) == {"value": tagged(expected)}
    for call in (lambda: case_text(value + "0", operation),
                 lambda: EXECUTE[operation](None, observations(value + "0"))):
        refused(call, "size_limit")


@pytest.mark.parametrize("later,code", [
    (float("nan"), "invalid_command"), (float("inf"), "invalid_command"),
    (b"private-payload", "invalid_command"), (StringSubclass("x"), "invalid_command"),
    (DictSubclass(), "invalid_command"), ("private-payload\ud800", "invalid_utf8"),
    ("private-payload" + "0" * 65536, "size_limit"),
], ids=["nan", "infinity", "bytes", "str-subclass", "dict-subclass", "surrogate", "oversize"])
def test_entire_unused_request_is_validated(later, code):
    supplied = observations("a")
    supplied["input"]["sources"] = [later]
    refused(lambda: execute_upper(None, supplied), code)
    unused_code = code_record()
    unused_code["entrypoint"] = later  # Factory replaces it only after validation.
    refused(lambda: case_definition(unused_code, "upper"), code)


def test_cycles_and_container_subclasses():
    supplied = observations("a")
    supplied["input"]["sources"].append(supplied)
    refused(lambda: execute_upper(None, supplied), "invalid_command")
    refused(lambda: execute_upper(None, DictSubclass(observations("a"))), "invalid_command")


@pytest.mark.parametrize("entrypoint", [None, [], 1, ""])
def test_factory_validates_code_before_replacing_entrypoint(entrypoint):
    code = code_record()
    code["entrypoint"] = entrypoint
    refused(lambda: case_definition(code, "lower"), "invalid_command")


def test_inclusive_depth_and_value_budgets_precede_schema_validation():
    # The leaf request has four containers before a source item and 15 values
    # with an empty sources list (keys count as values in the public codec).
    supplied = observations("a")
    nested = 0
    for _ in range(13):
        nested = [nested]
    supplied["input"]["sources"] = nested
    request = {"inputs": supplied, "operation": "upper"}
    encode_json(request, limits=LIMITS)  # Exactly 16 container levels.
    refused(lambda: execute_upper(None, supplied), "invalid_command")
    supplied["input"]["sources"] = [nested]
    refused(lambda: execute_upper(None, supplied), "size_limit")
    supplied["input"]["sources"] = [0] * (16384 - 15)
    encode_json({"inputs": supplied, "operation": "upper"}, limits=LIMITS)
    refused(lambda: execute_upper(None, supplied), "invalid_command")
    supplied["input"]["sources"].append(0)
    refused(lambda: execute_upper(None, supplied), "size_limit")


@pytest.mark.parametrize("inputs", [None, [], {}, {"extra": observations("a")},
    {"input": {"value": tagged("a"), "sources": ()}},
    {"input": {"value": {"kind": "json", "value": "a"}, "sources": []}},
    {"input": {"value": tagged("a"), "sources": [], "extra": True}},
    {"input": {"value": {**tagged("a"), "extra": True}, "sources": []}},
])
def test_malformed_observations(inputs):
    refused(lambda: execute_lower(None, inputs), "invalid_command")


def code_record():
    return {"source": {"workspace": "example", "object": "source"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}


@pytest.mark.parametrize("operation", ["lower", "upper", "casefold"])
def test_detached_ordinary_definition(operation):
    code = code_record()
    original = deepcopy(code)
    body = case_definition(code, operation)
    assert code == original
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
    library = node_definition(code, "decode_json")
    text_type = library["ports"][0]["type"]
    assert body["ports"] == [
        {"id": "input", "direction": "in", "mode": "value", "cardinality": "one", "type": text_type},
        {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}},
        {"id": "value", "direction": "out", "mode": "value", "cardinality": "one", "type": text_type},
    ]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert body["ports"][-1]["type"] == text_type
    assert case_definition(code, operation)["implementation"]["code"]["source"] == original["source"]


def snapshot(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrence_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def source_code(runtime, root, name):
    assert isinstance(runtime.sources, FileStore)
    source = Path(importlib.import_module("plaina." + name).__file__).resolve()
    data = source.read_bytes()
    assert data == (Path(__file__).resolve().parents[1] / "src/plaina" / source.name).read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def request(runtime, node, identity):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})
    return runtime.inspect(node)["body"]["state_revision"]


@contextmanager
def case_calls():
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name in {"execute_lower", "execute_upper", "execute_casefold"}:
            calls.append(frame.f_code.co_filename)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


@pytest.mark.parametrize("operation,initial,expected,edited,next_value", [
    ("upper", "Stra\u00dfe\r\n\x00\U0001f680", "STRASSE\r\n\x00\U0001f680", "\ufb03", "FFI"),
    ("lower", "\u0130\r\n\x00\U00010400", "i\u0307\r\n\x00\U00010428", "REPORT", "report"),
    ("casefold", "Stra\u00dfe\r\n\x00\U0001f680", "strasse\r\n\x00\U0001f680", "\u039f\u03a3", "\u03bf\u03c3"),
])
def test_installed_composition_retains_revisions_and_replays_without_evaluation(
        tmp_path, operation, initial, expected, edited, next_value):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        text_code = source_code(runtime, root, "text")
        code = source_code(runtime, root, "text_case")
        affix_code = source_code(runtime, root, "text_affixes")
        before = snapshot(runtime)
        body = case_definition(code, operation)
        assert snapshot(runtime) == before
        text_ref = put(runtime, text_definition(text_code))
        leaf_ref = put(runtime, body)
        consumer_ref = put(runtime, affix_definition(affix_code, "starts"))
        refs = edit(runtime, root, [add("text", text_ref, initial={"text": "draft"}),
            add("case", leaf_ref), add("consumer", consumer_ref, {"prefix": tagged(expected)})])["refs"]
        edit(runtime, root, [binding(("text", "value"), ("case", "input")),
                            binding(("case", "value"), ("consumer", "input"))])
        revision = set_text(runtime, refs["text"], initial)
        assert runtime.inspect(root)["body"]["graph"]["actions"] == []
        before = snapshot(runtime)
        assert runtime.evaluate({"node": refs["case"], "port": "value"}) == {
            "value": tagged(expected), "sources": [
                {"kind": "state", "ref": refs["text"], "revision": revision},
                {"kind": "definition", **text_ref}, {"kind": "definition", **leaf_ref}]}
        assert runtime.evaluate({"node": refs["consumer"], "port": "value"})["value"] == {"kind": "json", "value": True}
        assert snapshot(runtime) == before
        assert occurrence_count(runtime) == 0
        original_request = request(runtime, refs["case"], "original")
        with case_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert len(calls) == 1 and calls[0].startswith("capture:")
        assert receipt["error"] is None
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["dispatch"] == "not_dispatched"
        assert evidence["definition"] == leaf_ref
        consumed = evidence["inputs"]["input"]
        capture = consumed["sources"][-1]
        assert consumed == {"value": tagged(initial), "sources": [
            {"kind": "state", "ref": refs["text"], "revision": revision},
            {"kind": "definition", **text_ref}, capture]}
        assert capture["kind"] == "capture"
        assert capture["sha256"] == hashlib.sha256(initial.encode("utf-8")).hexdigest()
        assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == tagged(initial)
        original = saved(runtime, receipt)
        assert original == {"value": tagged(expected), "sources": consumed["sources"] + [
            {"kind": "definition", **leaf_ref}]}
        closure = runtime.inspect(evidence["closure"])["body"]
        assert closure["nodes"][refs["case"]["object"]]["definition"]["implementation"]["code"] == {
            **code, "entrypoint": "execute_" + operation}
        assert occurrence_count(runtime) == 1
        next_revision = set_text(runtime, refs["text"], edited)
        assert runtime.evaluate({"node": refs["case"], "port": "value"})["value"] == tagged(next_value)
        assert occurrence_count(runtime) == 1
        fresh_request = request(runtime, refs["case"], "fresh")
        fresh = runtime.invoke(fresh_request)
        assert saved(runtime, fresh)["value"] == tagged(next_value)
        assert {"kind": "state", "ref": refs["text"], "revision": next_revision} in saved(runtime, fresh)["sources"]
        # Definition edits also govern fresh runs, while the original closure stays pinned.
        replacement_operation = "upper" if operation != "upper" else "lower"
        replacement = put(runtime, case_definition(code, replacement_operation))
        edit(runtime, root, [{"kind": "adopt", "child": "case", "definition": replacement}])
        adopted_request = request(runtime, refs["case"], "adopted")
        adopted = runtime.invoke(adopted_request)
        adopted_value = {"upper": "\ufb03", "lower": "REPORT", "casefold": "\u039f\u03a3"}[operation]
        assert saved(runtime, adopted)["value"] == tagged(adopted_value)
        assert saved(runtime, receipt) == original
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with case_calls() as calls:
            assert saved(runtime, receipt) == original
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
            for req, result in ((original_request, receipt), (fresh_request, fresh), (adopted_request, adopted)):
                assert runtime.invoke(req) == result
            conflict = deepcopy(original_request)
            conflict["args"]["inputs"] = {"input": tagged("changed")}
            assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert calls == []
        assert snapshot(runtime) == before
        assert occurrence_count(runtime) == 3


def test_expansion_failure_correction_and_reopen_preserve_original_evidence(tmp_path):
    workspace = tmp_path / "workspace"
    oversized = "\u0130" * 22000
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        text_ref = put(runtime, text_definition(source_code(runtime, root, "text")))
        leaf_ref = put(runtime, case_definition(source_code(runtime, root, "text_case"), "lower"))
        refs = edit(runtime, root, [add("text", text_ref, initial={"text": oversized}), add("case", leaf_ref)])["refs"]
        edit(runtime, root, [binding(("text", "value"), ("case", "input"))])
        failed_request = request(runtime, refs["case"], "overflow")
        failure = runtime.invoke(failed_request)
        assert failure["error"] is None and failure["disposition"] == "accepted"
        evidence = runtime.inspect(failure["refs"]["execution"])["body"]
        assert evidence["status"] == "failed"
        assert evidence["error"]["code"] == "size_limit"
        assert evidence["outputs"] is None
        assert evidence["inputs"]["input"]["value"] == tagged(oversized)
        assert saved(runtime, failure)["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs["text"], "\u0130")
        # Accepted identity remains bound even after the current source is corrected.
        assert runtime.invoke(failed_request) == failure
        corrected_request = request(runtime, refs["case"], "corrected")
        corrected = runtime.invoke(corrected_request)
        assert saved(runtime, corrected)["value"] == tagged("i\u0307")
        assert occurrence_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with case_calls() as calls:
            assert runtime.invoke(failed_request) == failure
            assert runtime.invoke(corrected_request) == corrected
            assert runtime.inspect(failure["refs"]["execution"])["body"] == evidence
            assert saved(runtime, failure)["error"]["code"] == "execution_unsuccessful"
            assert saved(runtime, corrected)["value"] == tagged("i\u0307")
        assert calls == []
        assert snapshot(runtime) == before


def test_documented_composition_and_correction_example():
    document = (Path(__file__).resolve().parents[1] / "docs/text-case.md").read_text(encoding="utf-8")
    example = document.split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, "docs/text-case.md", "exec"), {"__name__": "__example__"})
