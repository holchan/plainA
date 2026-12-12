"""Literal component oracles and installed, retained workspace workflows."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import sqlite3
import sys

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.url_component import (
    component_definition, decode_component, encode_component, execute_decode, execute_encode,
)
from test_runtime import add, binding, command, edit, page, put, saved


def text(value):
    return {"kind": "text", "value": value}


def observations(value):
    return {"input": {"value": text(value), "sources": []}}


def wire_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


@pytest.mark.parametrize("plain,encoded", [
    ("", ""),
    ("AZaz09-._~", "AZaz09-._~"),
    ("a/b +?", "a%2Fb%20%2B%3F"),
    ("a/b +\u00e9", "a%2Fb%20%2B%C3%A9"),
    ("%2F", "%252F"),
    ("\r\n\x00", "%0D%0A%00"),
    ("\U0001f680e\u0301", "%F0%9F%9A%80e%CC%81"),
    (":/?#[]@!$&'()*+,;=", "%3A%2F%3F%23%5B%5D%40%21%24%26%27%28%29%2A%2B%2C%3B%3D"),
])
def test_independent_literal_values(plain, encoded):
    assert encode_component(plain) == encoded
    assert decode_component(encoded) == plain
    assert execute_encode(None, observations(plain)) == {"value": text(encoded)}
    assert execute_decode(None, observations(encoded)) == {"value": text(plain)}


@pytest.mark.parametrize("encoded,expected", [
    ("a%2fb%20%2B%C3%A9", "a/b +\u00e9"),
    ("%252F", "%2F"), ("%2b", "+"), ("%7e%41%61%30", "~Aa0"),
    ("%ef%bb%bf", "\ufeff"), ("%F4%8F%BF%BF", "\U0010ffff"),
])
def test_decode_once_and_accept_either_hex_case(encoded, expected):
    assert decode_component(encoded) == expected
    assert execute_decode(None, observations(encoded)) == {"value": text(expected)}


@pytest.mark.parametrize("value,code", [
    ("+", "invalid_selection"), ("/", "invalid_selection"),
    ("?", "invalid_selection"), ("a=b&c=d", "invalid_selection"),
    (" ", "invalid_selection"), ("\u00e9", "invalid_selection"),
    ("\x00", "invalid_selection"), ("%", "invalid_selection"),
    ("%2", "invalid_selection"), ("%2G", "invalid_selection"),
    ("%+1", "invalid_selection"), ("%FF", "invalid_utf8"),
    ("%C0%AF", "invalid_utf8"), ("%ED%A0%80", "invalid_utf8"),
    ("%F4%90%80%80", "invalid_utf8"), ("%E2%82", "invalid_utf8"),
    ("%80", "invalid_utf8"), ("%C3a", "invalid_utf8"),
])
def test_decode_refuses_without_partial_success(value, code):
    for invoke in (lambda: decode_component(value),
                   lambda: execute_decode(None, observations(value))):
        with pytest.raises(ApiError) as caught:
            invoke()
        assert caught.value.error["code"] == code
        assert caught.value.error["refs"] == [] and caught.value.error["evidence"] == []


class StringSubclass(str):
    pass


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


@pytest.mark.parametrize("bad,code", [
    (None, "invalid_command"), (False, "invalid_command"),
    (1, "invalid_command"), (b"secret", "invalid_command"),
    ([], "invalid_command"), ({}, "invalid_command"),
    (StringSubclass("secret"), "invalid_command"),
    ("secret\ud800", "invalid_utf8"), ("\udfffsecret", "invalid_utf8"),
    ("secret" + "a" * 65536, "size_limit"),
], ids=["none", "boolean", "integer", "bytes", "list", "dict", "subclass",
        "high-surrogate", "low-surrogate", "oversized"])
@pytest.mark.parametrize("helper,execute", [(encode_component, execute_encode),
                                           (decode_component, execute_decode)])
def test_strict_types_unicode_and_sanitized_errors(bad, code, helper, execute):
    for invoke in (lambda: helper(bad), lambda: execute(None, observations(bad))):
        with pytest.raises(ApiError) as caught:
            invoke()
        assert caught.value.error["code"] == code
        assert "secret" not in json.dumps(caught.value.error)


@pytest.mark.parametrize("execute", [execute_encode, execute_decode])
def test_entire_observation_is_validated_before_transform(execute):
    cycle = []
    cycle.append(cycle)
    # These later/unused values must not be discarded while extracting Text.
    for later, code in [
        (cycle, "invalid_command"), ([float("nan")], "invalid_command"),
        ([float("inf")], "invalid_command"), ([object()], "invalid_command"),
        ([StringSubclass("secret")], "invalid_command"),
        (ListSubclass(), "invalid_command"), ([DictSubclass()], "invalid_command"),
        (["secret\ud800"], "invalid_utf8"), (["a" * 65536], "size_limit"),
    ]:
        supplied = observations("%")
        supplied["input"]["sources"] = later
        with pytest.raises(ApiError) as caught:
            execute(None, supplied)
        assert caught.value.error["code"] == code
        assert "secret" not in json.dumps(caught.value.error)


@pytest.mark.parametrize("execute", [execute_encode, execute_decode])
def test_complete_request_inclusive_byte_depth_and_value_limits(execute):
    supplied = observations("")
    overhead = wire_size(supplied)
    supplied["input"]["value"]["value"] = "a" * (65536 - overhead)
    assert wire_size(supplied) == 65536
    original = deepcopy(supplied)
    assert execute(None, supplied) == {"value": text("a" * (65536 - overhead))}
    assert supplied == original
    supplied["input"]["value"]["value"] += "a"
    with pytest.raises(ApiError) as caught:
        execute(None, supplied)
    assert caught.value.error["code"] == "size_limit"

    # Root and observation occupy two containers; sources reaches depth three.
    nested = None
    for _ in range(14):
        nested = [nested]
    supplied = observations("")
    supplied["input"]["sources"] = nested
    assert execute(None, supplied) == {"value": text("")}
    supplied["input"]["sources"] = [nested]
    with pytest.raises(ApiError) as caught:
        execute(None, supplied)
    assert caught.value.error["code"] == "size_limit"

    # Eleven value/key occurrences precede the contents of the sources array.
    supplied = observations("")
    supplied["input"]["sources"] = [0] * (16384 - 11)
    assert execute(None, supplied) == {"value": text("")}
    supplied["input"]["sources"].append(0)
    with pytest.raises(ApiError) as caught:
        execute(None, supplied)
    assert caught.value.error["code"] == "size_limit"


def test_helpers_and_complete_results_have_inclusive_budgets():
    # Input and result maps have equally sized keys, so this hits both envelopes.
    overhead = wire_size({"input": text("")})
    value = "a" * (65536 - overhead)
    for helper in (encode_component, decode_component):
        assert helper(value) == value
        with pytest.raises(ApiError) as caught:
            helper(value + "a")
        assert caught.value.error["code"] == "size_limit"

    # Encoding expansion hits the result bound while its request remains small.
    output_overhead = wire_size({"value": text("")})
    percent_count, remaining = divmod(65536 - output_overhead, 3)
    plain = "/" * percent_count + "a" * remaining
    expected = "%2F" * percent_count + "a" * remaining
    assert wire_size({"value": text(expected)}) == 65536
    assert encode_component(plain) == expected
    assert execute_encode(None, observations(plain)) == {"value": text(expected)}
    for invoke in (lambda: encode_component(plain + "a"),
                   lambda: execute_encode(None, observations(plain + "a"))):
        with pytest.raises(ApiError) as caught:
            invoke()
        assert caught.value.error["code"] == "size_limit"

    # Decoded NULs need six JSON bytes each, despite three input bytes each.
    nul_count, remaining = divmod(65536 - output_overhead, 6)
    encoded = "%00" * nul_count + "a" * remaining
    expected = "\x00" * nul_count + "a" * remaining
    assert wire_size({"value": text(expected)}) == 65536
    assert decode_component(encoded) == expected
    assert execute_decode(None, observations(encoded)) == {"value": text(expected)}
    for invoke in (lambda: decode_component(encoded + "a"),
                   lambda: execute_decode(None, observations(encoded + "a"))):
        with pytest.raises(ApiError) as caught:
            invoke()
        assert caught.value.error["code"] == "size_limit"


@pytest.mark.parametrize("bad", [None, [], {}, {"extra": {}},
    {"input": {"value": text("a"), "sources": {}}},
    {"input": {"value": {"kind": "json", "value": "a"}, "sources": []}},
    {"input": {"value": text("a"), "sources": [], "extra": None}},
    {"input": {"value": {**text("a"), "extra": None}, "sources": []}},
])
def test_malformed_observations_refuse(bad):
    for execute in (execute_encode, execute_decode):
        with pytest.raises(ApiError) as caught:
            execute(None, bad)
        assert caught.value.error["code"] == "invalid_command"


def source_code(runtime, owner, module_name):
    assert isinstance(runtime.sources, FileStore)
    source = Path(importlib.import_module(module_name).__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src" / Path(*module_name.split(".")).with_suffix(".py")
    assert source != candidate.resolve(), "Use an isolated installed wheel target"
    data = source.read_bytes()
    assert data == candidate.read_bytes(), "Installed source must match the candidate"
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    file = command(runtime, "file.reference", {"owner": owner, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == text(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def snapshot(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrence_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": value}})
    return runtime.inspect(node)["body"]["state_revision"]


@contextmanager
def codec_calls():
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name in {"execute_encode", "execute_decode"}:
            calls.append(frame.f_code.co_filename)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


@pytest.mark.parametrize("operation", ["encode", "decode"])
def test_detached_definition_matches_existing_text_contract(tmp_path, operation):
    with open_workspace(tmp_path / "workspace") as runtime:
        owner = page(runtime)
        code = source_code(runtime, owner, "plaina.url_component")
        before = snapshot(runtime)
        body = component_definition(code, operation)
        assert snapshot(runtime) == before
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["defaults"] == {}
        assert len(body["ports"]) == 3
        ports = {port["id"]: port for port in body["ports"]}
        assert ports["input"]["type"] == node_definition(code, "decode_json")["ports"][0]["type"]
        assert ports["value"]["type"] == node_definition(code, "encode_json")["ports"][-1]["type"]
        assert ports["input"]["cardinality"] == "one"
        assert ports["run"]["type"] == {"type": "null"} and ports["run"]["mode"] == "action"
        code["source"].clear()
        body["ports"][0]["type"].clear()
        fresh_code = source_code(runtime, owner, "plaina.url_component")
        assert component_definition(fresh_code, operation)["ports"][0]["type"] == ports["value"]["type"]
        for bad in (None, "form_decode", "ENCODE", StringSubclass(operation)):
            with pytest.raises(ApiError) as caught:
                component_definition(fresh_code, bad)
            assert caught.value.error["code"] == "invalid_declaration"
        assert occurrence_count(runtime) == 0


@pytest.mark.parametrize("operation,original,expected,edited,later", [
    ("encode", "a/b +\u00e9", "a%2Fb%20%2B%C3%A9", "next?", "next%3F"),
    ("decode", "a%2fb%20%2B%C3%A9", "a/b +\u00e9", "%252F", "%2F"),
])
def test_installed_editable_workflow_retains_revisions_and_replays(
        tmp_path, operation, original, expected, edited, later):
    workspace = tmp_path / "workspace"
    prefix = "https://example.invalid/records/"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        text_code = source_code(runtime, owner, "plaina.text")
        codec_code = source_code(runtime, owner, "plaina.url_component")
        library_code = source_code(runtime, owner, "plaina.node_library")
        defs = {"text": put(runtime, text_definition(text_code)),
                "leaf": put(runtime, component_definition(codec_code, operation)),
                "join": put(runtime, text_definition(text_code, "join")),
                "bytes": put(runtime, node_definition(library_code, "encode_text")),
                "json": put(runtime, node_definition(library_code, "decode_json"))}
        refs = edit(runtime, owner, [
            add("text", defs["text"], initial={"text": "draft"}),
            add("leaf", defs["leaf"]), add("join", defs["join"]),
            add("prefix", defs["text"], initial={"text": prefix}),
            add("bytes", defs["bytes"]), add("json", defs["json"]),
        ])["refs"]
        # Decode JSON cannot feed a Text port: its output is generic tagged JSON.
        # Exercise that existing consumer after the decoder's literal Text output.
        edit(runtime, owner, [
            binding(("text", "value"), ("leaf", "input")),
            binding(("leaf", "value"), ("join", "parts"), 1),
            binding(("prefix", "value"), ("join", "parts"), 0),
            binding(("leaf", "value"), ("bytes", "input")),
            binding(("leaf", "value"), ("json", "input")),
        ])
        revision = set_text(runtime, refs["text"], original)
        before = snapshot(runtime)
        input_sources = [{"kind": "state", "ref": refs["text"], "revision": revision},
                         {"kind": "definition", **defs["text"]}]
        assert runtime.evaluate({"node": refs["leaf"], "port": "value"}) == {
            "value": text(expected), "sources": input_sources + [{"kind": "definition", **defs["leaf"]}]}
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == text(prefix + expected)
        assert snapshot(runtime) == before
        assert occurrence_count(runtime) == 0
        original_request = request(runtime, refs["leaf"], "original")
        with codec_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert receipt["error"] is None
        assert len(calls) == 1 and calls[0].startswith("capture:")
        retained = saved(runtime, receipt)
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["definition"] == defs["leaf"]
        consumed = evidence["inputs"]["input"]
        capture = consumed["sources"][-1]
        digest = hashlib.sha256(original.encode("utf-8")).hexdigest()
        assert capture == {"kind": "capture", "ref": capture["ref"], "revision": digest,
                           "sha256": digest, "encoding": "utf-8"}
        assert consumed == {"value": text(original), "sources": input_sources + [capture]}
        assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
            "value": text(original), "sources": [capture]}
        assert retained == {"value": text(expected),
                            "sources": consumed["sources"] + [{"kind": "definition", **defs["leaf"]}]}
        assert evidence["outputs"] == {"value": retained}
        closure = runtime.inspect(evidence["closure"])["body"]
        assert closure["nodes"][refs["leaf"]["object"]]["definition"]["implementation"]["code"] == {
            **codec_code, "entrypoint": "execute_" + operation}
        assert occurrence_count(runtime) == 1
        set_text(runtime, refs["text"], edited)
        later_request = request(runtime, refs["leaf"], "later")
        later_receipt = runtime.invoke(later_request)
        assert saved(runtime, later_receipt)["value"] == text(later)
        assert input_sources[0] not in saved(runtime, later_receipt)["sources"]
        assert saved(runtime, receipt) == retained
        # Adopt the other actual installed entrypoint; old evidence pins its code.
        new_operation = "decode" if operation == "encode" else "encode"
        replacement = put(runtime, component_definition(codec_code, new_operation))
        edit(runtime, owner, [{"kind": "adopt", "child": "leaf", "definition": replacement}])
        set_text(runtime, refs["text"], "%2F" if new_operation == "decode" else "/")
        adopted_request = request(runtime, refs["leaf"], "adopted")
        adopted_receipt = runtime.invoke(adopted_request)
        assert saved(runtime, adopted_receipt)["value"] == text("/" if new_operation == "decode" else "%2F")
        adopted = runtime.inspect(adopted_receipt["refs"]["execution"])["body"]
        assert adopted["definition"] == replacement
        adopted_closure = runtime.inspect(adopted["closure"])["body"]
        assert adopted_closure["nodes"][refs["leaf"]["object"]]["definition"]["implementation"]["code"] == {
            **codec_code, "entrypoint": "execute_" + new_operation}
        assert saved(runtime, receipt) == retained
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with codec_calls() as calls:
            assert saved(runtime, receipt) == retained
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
            assert runtime.invoke(original_request) == receipt
            assert runtime.invoke(later_request) == later_receipt
            assert runtime.invoke(adopted_request) == adopted_receipt
        assert calls == []
        assert snapshot(runtime) == before
        assert occurrence_count(runtime) == 3


@pytest.mark.parametrize("operation,bad,good,expected,code", [
    ("decode", "%FF", "%2B", "+", "invalid_utf8"),
    ("decode", "+", "%252F", "%2F", "invalid_selection"),
    ("encode", "/" * 22000, "next?", "next%3F", "size_limit"),
], ids=["invalid-utf8", "raw-plus", "output-expansion"])
def test_retained_failure_correction_and_compatible_consumers(tmp_path, operation, bad, good, expected, code):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        codec = source_code(runtime, owner, "plaina.url_component")
        producer = put(runtime, text_definition(source_code(runtime, owner, "plaina.text")))
        definition = put(runtime, component_definition(codec, operation))
        library = source_code(runtime, owner, "plaina.node_library")
        json_definition = put(runtime, node_definition(library, "decode_json"))
        bytes_definition = put(runtime, node_definition(library, "encode_text"))
        refs = edit(runtime, owner, [add("text", producer, initial={"text": bad}),
            add("leaf", definition), add("json", json_definition), add("bytes", bytes_definition),
            binding(("text", "value"), ("leaf", "input")),
            binding(("leaf", "value"), ("json", "input")),
            binding(("leaf", "value"), ("bytes", "input"))])["refs"]
        failed_request = request(runtime, refs["leaf"], "bad")
        failure = runtime.invoke(failed_request)
        assert failure["error"] is None and failure["disposition"] == "accepted"
        evidence = runtime.inspect(failure["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == code
        assert evidence["inputs"]["input"]["value"] == text(bad)
        refused = saved(runtime, failure)
        assert refused["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs["text"], good)
        conflict = runtime.invoke(request(runtime, refs["leaf"], "bad", {"input": text(good)}))
        assert conflict["error"]["code"] == "command_conflict"
        corrected_request = request(runtime, refs["leaf"], "corrected")
        corrected = runtime.invoke(corrected_request)
        retained = saved(runtime, corrected)
        assert retained["value"] == text(expected)
        assert runtime.inspect(failure["refs"]["execution"])["body"] == evidence
        # Existing consumers operate with unchanged schemas and literal byte oracles.
        set_text(runtime, refs["text"], "%7B%22path%22%3A%22a%2Fb%22%7D" if operation == "decode" else "a/b")
        before = snapshot(runtime)
        if operation == "decode":
            assert runtime.evaluate({"node": refs["json"], "port": "value"})["value"] == {
                "kind": "json", "value": {"path": "a/b"}}
            assert runtime.evaluate({"node": refs["bytes"], "port": "value"})["value"] == {
                "kind": "json", "value": list(b'{"path":"a/b"}')}
        else:
            assert runtime.evaluate({"node": refs["bytes"], "port": "value"})["value"] == {
                "kind": "json", "value": [97, 37, 50, 70, 98]}
        assert snapshot(runtime) == before
        assert occurrence_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with codec_calls() as calls:
            assert runtime.inspect(failure["refs"]["execution"])["body"] == evidence
            assert saved(runtime, corrected) == retained
            assert runtime.invoke(failed_request) == failure
            assert runtime.invoke(corrected_request) == corrected
        assert calls == [] and snapshot(runtime) == before
        assert occurrence_count(runtime) == 2


def test_documented_composition_and_correction_example():
    guide = (Path(__file__).resolve().parents[1] / "docs" / "url-component.md").read_text(encoding="utf-8")
    for block in guide.split("```python\n")[1:]:
        exec(compile(block.split("```", 1)[0], "docs/url-component.md", "exec"), {})
