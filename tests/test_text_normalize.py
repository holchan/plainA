"""Literal normalization oracles and installed, retained workspace workflows."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import sqlite3
import sys

import pytest

from plaina import text_normalize
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.text_affixes import affix_definition, starts_with
from plaina.text_normalize import execute_normalize, normalization_definition, normalize_text
from test_runtime import EMPTY_STATE, add, binding, command, edit, page, port, put


def tagged(value):
    return {"kind": "text", "value": value}


def supplied(value="e\u0301", form="NFC"):
    return {"input": tagged(value), "form": tagged(form)}


def observations(value="e\u0301", form="NFC"):
    return {key: {"value": value, "sources": []}
            for key, value in supplied(value, form).items()}


def wire_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


@pytest.mark.parametrize("value,form,expected", [
    ("e\u0301", "NFC", "\u00e9"),
    ("\u00e9", "NFD", "e\u0301"),
    ("\ufb03", "NFKC", "ffi"),
    ("\ufb03", "NFC", "\ufb03"),
    ("\ufb03\u00e9", "NFKD", "ffie\u0301"),
    ("\uff21\u00a0", "NFKC", "A "),
    ("\u1100\u1161", "NFC", "\uac00"),
    ("\uac00", "NFD", "\u1100\u1161"),
    ("a\u0315\u0300", "NFD", "a\u0300\u0315"),
    ("\r\n\x00\U0001f9ede\u0301", "NFC", "\r\n\x00\U0001f9ed\u00e9"),
    ("\r\n\x00\U0001f600\U0010ffff", "NFKD", "\r\n\x00\U0001f600\U0010ffff"),
    ("", "NFC", ""), ("", "NFD", ""), ("", "NFKC", ""), ("", "NFKD", ""),
])
def test_literal_normalization(value, form, expected):
    assert normalize_text(value, form) == expected
    inputs = observations(value, form)
    original = deepcopy(inputs)
    assert execute_normalize(None, inputs) == {"value": tagged(expected)}
    assert inputs == original


class StringSubclass(str):
    pass


class Coercible:
    def __str__(self):
        raise AssertionError("normalization must not coerce operands")


ERRORS = {
    "invalid_command": "Text normalization requires built-in strings and an explicit Unicode form",
    "invalid_utf8": "Text normalization requires strict Unicode",
    "size_limit": "Text normalization exceeds resource limits",
}


def assert_error(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.error == {
        "code": code, "message": ERRORS[code], "refs": [], "evidence": []}


@pytest.mark.parametrize("invalid", [None, True, 4, 1.5, float("nan"), float("inf"),
    b"private-payload", [], {}, StringSubclass("NFC"), Coercible()])
def test_exact_builtin_string_operands(invalid):
    for value, form in ((invalid, "NFC"), ("private-payload", invalid)):
        assert_error(lambda: normalize_text(value, form), "invalid_command")
        assert_error(lambda: execute_normalize(None, observations(value, form)), "invalid_command")


@pytest.mark.parametrize("form", ["", "nfc", " NFD", "NFKC ", "NfKd", "NFC\n",
                                   "NFC\x00", "NFKCC", "private-payload"])
def test_form_is_explicit_and_exact(form):
    assert_error(lambda: normalize_text("", form), "invalid_command")


@pytest.mark.parametrize("invalid", ["private-payload\ud800", "\udfffprivate-payload",
                                     "\ud83d\ude00"])
def test_surrogates_in_either_operand_are_payload_free(invalid):
    assert_error(lambda: normalize_text(invalid, "NFC"), "invalid_utf8")
    assert_error(lambda: normalize_text("", invalid), "invalid_utf8")


def test_inclusive_combined_request_budget_and_one_over():
    overhead = wire_size(supplied("", "NFC"))
    exact = "a" * (65536 - overhead)
    assert wire_size(supplied(exact, "NFC")) == 65536
    assert normalize_text(exact, "NFC") == exact
    assert wire_size(supplied(exact + "a", "NFC")) == 65537
    assert_error(lambda: normalize_text(exact + "a", "NFC"), "size_limit")
    # Escaping and multibyte text count as actual serialized UTF-8 bytes.
    for value in ("\x00" * 11000, '"' * 33000, "\U0001f9ed" * 16384,
                  "a" * 65536, "a" * 65537):
        assert_error(lambda: normalize_text(value, "NFC"), "size_limit")


def test_inclusive_tagged_output_budget_and_normalization_expansion():
    overhead = wire_size({"value": tagged("")})
    count, padding = divmod(65536 - overhead, 4)
    value = "\u0344" * count + "x" * padding
    expected = "\u0308\u0301" * count + "x" * padding
    assert wire_size(supplied(value, "NFD")) < 65536
    assert wire_size({"value": tagged(expected)}) == 65536
    assert normalize_text(value, "NFD") == expected
    assert wire_size({"value": tagged(expected + "x")}) == 65537
    assert_error(lambda: normalize_text(value + "x", "NFD"), "size_limit")
    # This valid request expands beyond even the separate raw UTF-8 bound.
    assert wire_size(supplied("\ufdfa" * 2500, "NFKD")) < 65536
    assert_error(lambda: normalize_text("\ufdfa" * 2500, "NFKD"), "size_limit")


def test_input_validation_precedes_normalization_allocation(monkeypatch):
    def unexpected_normalization(*args):
        raise AssertionError("Invalid or oversized requests must not be normalized")

    # Restore before pytest's own Unicode-aware terminal rendering runs.
    with monkeypatch.context() as patch:
        patch.setattr(text_normalize.unicodedata, "normalize", unexpected_normalization)
        for value, form, code in (
            ("a" * 65537, "NFC", "size_limit"),
            ("\U0001f9ed" * 16385, "NFC", "size_limit"),
            ("a" * 65536, "NFC", "size_limit"),
            ("", "NFC" * 30000, "size_limit"),
            ("private-payload\ud800", "NFC", "invalid_utf8"),
            ("private-payload", "nfc", "invalid_command"),
        ):
            assert_error(lambda: normalize_text(value, form), code)


@pytest.mark.parametrize("change", [
    lambda x: x.pop("form"), lambda x: x.update(extra={}),
    lambda x: x.update(input=tagged("x")),
    lambda x: x["input"].update(sources={}),
    lambda x: x["form"].update(extra=True),
    lambda x: x["input"]["value"].update(kind="json"),
    lambda x: x["input"]["value"].update(kind=StringSubclass("text")),
    lambda x: x["form"]["value"].update(extra=True),
])
def test_entrypoint_rejects_malformed_observations(change):
    inputs = observations()
    change(inputs)
    assert_error(lambda: execute_normalize(None, inputs), "invalid_command")


def test_definition_is_detached_and_requires_both_text_ports():
    code = {"source": {"workspace": "unit", "object": "capture"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = normalization_definition(code)
    assert body == {
        "ports": [port("run", "in", action=True), port("input", "in"),
                  port("form", "in"), port("value")],
        "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_normalize"}}}
    other = normalization_definition(code)
    body["implementation"]["code"]["source"].clear()
    body["ports"][1]["type"].clear()
    assert body["ports"][2] == port("form", "in")
    assert code == original
    assert normalization_definition(code) == other


def source_code(runtime, owner, name):
    assert isinstance(runtime.sources, FileStore)
    module = importlib.import_module("plaina." + name)
    source = Path(module.__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src/plaina" / source.name
    assert not source.is_relative_to(candidate.parent)
    data = source.read_bytes()
    assert data == candidate.read_bytes(), "Installed wheel bytes must match this candidate"
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "An installed candidate wheel is required"
    file = command(runtime, "file.create", {"owner": owner, "relative_path": source.name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def occurrence_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM executions").fetchone()[0]


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def saved(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})


def evidence(runtime, receipt):
    return runtime.inspect(receipt["refs"]["execution"])["body"]


@contextmanager
def normalization_calls():
    """Count actual retained evaluations without replacing runtime behavior."""
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "execute_normalize":
            calls.append(frame.f_code.co_filename)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def assert_capture(runtime, observation, value):
    capture = observation["sources"][-1]
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    assert capture == {"kind": "capture", "ref": capture["ref"], "revision": digest,
                       "sha256": digest, "encoding": "utf-8"}
    assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
        "value": tagged(value), "sources": [capture]}


def test_installed_editable_text_normalize_starts_with_retention_and_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    original = "e\u0301\r\n\x00\U0001f9ed"
    later = "\ufb03\r\n\x00\U0001f600"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        codes = {name: source_code(runtime, owner, name)
                 for name in ("text", "text_normalize", "text_affixes")}
        definitions = {
            "text": put(runtime, text_definition(codes["text"])),
            "normalize": put(runtime, normalization_definition(codes["text_normalize"])),
            "starts": put(runtime, affix_definition(codes["text_affixes"], "starts"))}
        assert occurrence_count(runtime) == 0
        refs = edit(runtime, owner, [add("text", definitions["text"], initial={"text": "draft"}),
            add("normalize", definitions["normalize"], {"form": tagged("NFC")}),
            add("starts", definitions["starts"], {"prefix": tagged("\u00e9")}),
            add("literal", definitions["starts"], {"prefix": tagged("\u00e9")})])["refs"]
        edit(runtime, owner, [binding(("text", "value"), ("normalize", "input")),
            binding(("normalize", "value"), ("starts", "input")),
            binding(("text", "value"), ("literal", "input"))])
        command(runtime, "state.compare_set", {"instance": refs["text"],
            "expected_revision": runtime.inspect(refs["text"])["body"]["state_revision"],
            "value": {"text": original}})
        revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        assert runtime.evaluate({"node": refs["normalize"], "port": "value"})["value"] == tagged("\u00e9\r\n\x00\U0001f9ed")
        assert runtime.evaluate({"node": refs["starts"], "port": "value"})["value"] == {"kind": "json", "value": True}
        assert runtime.evaluate({"node": refs["literal"], "port": "value"})["value"] == {"kind": "json", "value": False}
        assert starts_with(original, "\u00e9") is False
        assert occurrence_count(runtime) == 0
        first_request = request(runtime, refs["normalize"], "normalize-first")
        with normalization_calls() as calls:
            first = runtime.invoke(first_request)
        assert len(calls) == 1 and calls[0].startswith("capture:")
        assert first["error"] is None
        first_body = evidence(runtime, first)
        assert first_body["status"] == "succeeded"
        assert first_body["definition"] == definitions["normalize"]
        assert first_body["inputs"]["input"]["value"] == tagged(original)
        assert first_body["inputs"]["form"]["value"] == tagged("NFC")
        assert_capture(runtime, first_body["inputs"]["input"], original)
        assert_capture(runtime, first_body["inputs"]["form"], "NFC")
        state_source = {"kind": "state", "ref": refs["text"], "revision": revision}
        assert state_source in first_body["inputs"]["input"]["sources"]
        closure = runtime.inspect(first_body["closure"])["body"]
        captured = closure["nodes"][refs["normalize"]["object"]]
        assert captured["definition"]["implementation"]["code"] == {
            **codes["text_normalize"], "entrypoint": "execute_normalize"}
        captured_owner = closure["nodes"][owner["object"]]
        assert captured_owner["definition"]["implementation"]["bindings"] == [
            binding(("text", "value"), ("normalize", "input"))["binding"],
            binding(("normalize", "value"), ("starts", "input"))["binding"],
            binding(("text", "value"), ("literal", "input"))["binding"]]
        assert captured["instance"]["settings"] == {"form": tagged("NFC")}
        first_saved = saved(runtime, first)
        assert first_saved["value"] == tagged("\u00e9\r\n\x00\U0001f9ed")
        assert state_source in first_saved["sources"]
        assert {"kind": "definition", **definitions["normalize"]} in first_saved["sources"]
        assert occurrence_count(runtime) == 1
        decision_request = request(runtime, refs["starts"], "retain-true")
        decision = runtime.invoke(decision_request)
        assert decision["error"] is None
        decision_saved = saved(runtime, decision)
        assert decision_saved["value"] == {"kind": "json", "value": True}
        assert state_source in decision_saved["sources"]
        command(runtime, "state.compare_set", {"instance": refs["text"],
            "expected_revision": revision, "value": {"text": later}})
        later_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        edit(runtime, owner, [{"kind": "settings", "child": "normalize", "settings": {"form": tagged("NFKC")}}])
        assert occurrence_count(runtime) == 2
        later_request = request(runtime, refs["normalize"], "normalize-later")
        second = runtime.invoke(later_request)
        assert second["error"] is None
        second_body = evidence(runtime, second)
        assert second_body["status"] == "succeeded"
        assert second_body["inputs"]["input"]["value"] == tagged(later)
        assert_capture(runtime, second_body["inputs"]["input"], later)
        second_saved = saved(runtime, second)
        assert second_saved["value"] == tagged("ffi\r\n\x00\U0001f600")
        assert state_source not in second_saved["sources"]
        assert {"kind": "state", "ref": refs["text"], "revision": later_revision} in second_saved["sources"]
        with normalization_calls() as calls:
            assert runtime.invoke(first_request) == first
        assert calls == []
        assert occurrence_count(runtime) == 3
    with open_workspace(workspace) as runtime:
        with normalization_calls() as calls:
            for receipt, body, observation in ((first, first_body, first_saved), (second, second_body, second_saved)):
                assert evidence(runtime, receipt) == body
                assert saved(runtime, receipt) == observation
            assert saved(runtime, decision) == decision_saved
            assert runtime.inspect(first_body["closure"])["body"] == closure
            for original_request, receipt in ((first_request, first), (later_request, second), (decision_request, decision)):
                assert runtime.invoke(original_request) == receipt
        assert calls == []
        assert occurrence_count(runtime) == 3


@pytest.mark.parametrize("inputs,code", [
    (supplied("private-payload", "nfc"), "invalid_command"),
    (supplied("\u0344" * 16384, "NFD"), "size_limit"),
    (supplied("a" * 65536, "NFC"), "size_limit"),
])
def test_failed_direct_occurrence_requires_fresh_corrected_command(tmp_path, inputs, code):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        declaration = put(runtime, normalization_definition(source_code(runtime, owner, "text_normalize")))
        node = edit(runtime, owner, [add("normalize", declaration)])["refs"]["normalize"]
        failed_request = request(runtime, node, "failed", inputs)
        failure = runtime.invoke(failed_request)
        assert failure["error"] is None and failure["disposition"] == "accepted"
        failed_body = evidence(runtime, failure)
        assert failed_body["status"] == "failed" and failed_body["outputs"] is None
        assert failed_body["error"] == {"code": code, "message": ERRORS[code], "refs": [], "evidence": []}
        for key, value in inputs.items():
            assert failed_body["inputs"][key]["value"] == value
        assert occurrence_count(runtime) == 1
        corrected = supplied("e\u0301", "NFC")
        conflict = runtime.invoke(request(runtime, node, "failed", corrected))
        assert conflict["error"]["code"] == "command_conflict"
        corrected_request = request(runtime, node, "corrected", corrected)
        success = runtime.invoke(corrected_request)
        assert success["error"] is None
        assert evidence(runtime, success)["status"] == "succeeded"
        retained = saved(runtime, success)
        assert retained["value"] == tagged("\u00e9")
        assert evidence(runtime, failure) == failed_body
    with open_workspace(workspace) as runtime:
        with normalization_calls() as calls:
            assert runtime.invoke(failed_request) == failure
            assert runtime.invoke(corrected_request) == success
            assert evidence(runtime, failure) == failed_body
            assert saved(runtime, success) == retained
        assert calls == []
        assert occurrence_count(runtime) == 2


@pytest.mark.parametrize("field,value,code", [
    ("sha256", "f" * 64, "integrity_error"),
    ("artifact_sha256", "f" * 64, "invalid_version"),
])
def test_definition_publication_enforces_source_and_artifact_pins(tmp_path, field, value, code):
    with open_workspace(tmp_path / "workspace") as runtime:
        owner = page(runtime)
        record = source_code(runtime, owner, "text_normalize")
        record[field] = value
        receipt = runtime.invoke({"id": "forged", "op": "definition.put", "args": {
            "body": normalization_definition(record)}})
        assert receipt["disposition"] == "rejected"
        assert receipt["error"]["code"] == code
        assert occurrence_count(runtime) == 0


@pytest.mark.parametrize("inputs,code", [
    ({"input": {"kind": "json", "value": "private-payload"}, "form": tagged("NFC")}, "invalid_command"),
    (supplied("private-payload\ud800", "NFC"), "invalid_utf8"),
    (supplied("e\u0301", "private-payload\udfff"), "invalid_utf8"),
])
def test_runtime_admission_refuses_malformed_values_without_occurrences(tmp_path, inputs, code):
    with open_workspace(tmp_path / "workspace") as runtime:
        owner = page(runtime)
        declaration = put(runtime, normalization_definition(source_code(runtime, owner, "text_normalize")))
        node = edit(runtime, owner, [add("normalize", declaration)])["refs"]["normalize"]
        receipt = runtime.invoke(request(runtime, node, "invalid", inputs))
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == code
        assert "private-payload" not in json.dumps(receipt["error"])
        assert occurrence_count(runtime) == 0
