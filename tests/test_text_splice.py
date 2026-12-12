"""Literal splice behavior and retained installed Runtime composition."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.text_splice import execute_splice, splice_definition, splice_text
from test_runtime import add, binding, command, edit, page, port, put, saved, submit


TEXT = "A\U0001f9ede\u0301Z\r\n\x00"
REVISED = "AXe\u0301Z\r\n\x00"
OCTETS = b"AXe\xcc\x81Z\r\n\x00"
TEXT_TYPE = {"type": "object", "required": ["kind", "value"],
    "additionalProperties": False,
    "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
START_TYPE = {"type": "object", "required": ["kind", "value"],
    "additionalProperties": False,
    "properties": {"kind": {"const": "json"}, "value": {"type": "integer", "minimum": 0}}}
COUNT_TYPE = {"type": "object", "required": ["kind", "value"],
    "additionalProperties": False,
    "properties": {"kind": {"const": "json"},
                   "value": {"type": "integer", "minimum": 0, "maximum": 65536}}}


def tagged(value, kind="json"):
    return {"kind": kind, "value": value}


def inputs(value=TEXT, start=1, delete_count=1, replacement="X"):
    return {"input": tagged(value, "text"), "start": tagged(start),
            "delete_count": tagged(delete_count), "replacement": tagged(replacement, "text")}


def observations(*args):
    return {key: {"value": value, "sources": []} for key, value in inputs(*args).items()}


def assert_error(invoke, code):
    with pytest.raises(ApiError) as caught:
        invoke()
    assert caught.value.error == {"code": code, "message": {
        "invalid_command": "Text splice requires strict text and nonnegative integer selectors",
        "invalid_utf8": "Text splice requires strict Unicode",
        "size_limit": "Text splice exceeds resource limits"}[code], "refs": [], "evidence": []}


@pytest.mark.parametrize("value,start,count,replacement,expected,octets", [
    ("abcdef", 2, 2, "XY", "abXYef", b"abXYef"),
    ("abcdef", 2, 65536, "XY", "abXY", b"abXY"),
    ("abc", 3, 1, "XY", "abcXY", b"abcXY"),
    ("abc", (1 << 256) - 1, 65536, "XY", "abcXY", b"abcXY"),
    ("abc", 1, 0, "XY", "aXYbc", b"aXYbc"),
    ("abc", 1, 1, "", "ac", b"ac"),
    ("", 0, 65536, "X", "X", b"X"),
    (TEXT, 1, 1, "X", REVISED, OCTETS),
    ("e\u0301/\u00e9", 1, 1, "${literal}", "e${literal}/\u00e9", b"e${literal}/\xc3\xa9"),
    ("\r\n\x00", 1, 1, "\n\r", "\r\n\r\x00", b"\r\n\r\x00"),
])
def test_literal_codepoint_splices(value, start, count, replacement, expected, octets):
    assert splice_text(value, start, count, replacement) == expected
    result = execute_splice(None, observations(value, start, count, replacement))
    assert result == {"value": tagged(expected, "text")}
    assert result["value"]["value"].encode("utf-8") == octets


class StringSubclass(str):
    pass


class IntegerSubclass(int):
    pass


def test_strict_payload_families_and_selectors_without_coercion():
    cyclic = []
    cyclic.append(cyclic)
    for field in (0, 3):
        for invalid in (None, b"private", StringSubclass("private"), [], {}, cyclic,
                        float("nan"), float("inf"), ("private",), object()):
            args = ["abc", 0, 0, "X"]
            args[field] = invalid
            assert_error(lambda: splice_text(*args), "invalid_command")
            assert_error(lambda: execute_splice(None, observations(*args)), "invalid_command")
    for field in (1, 2):
        for invalid in (True, False, IntegerSubclass(1), 1.0, "1", -1, None):
            args = ["abc", 0, 0, "X"]
            args[field] = invalid
            assert_error(lambda: splice_text(*args), "invalid_command")
            assert_error(lambda: execute_splice(None, observations(*args)), "invalid_command")


def test_complete_request_validation_even_when_deleting_everything_or_appending():
    for args, code in [
        (("private\ud800", 0, 65536, ""), "invalid_utf8"),
        (("abc", (1 << 256) - 1, 0, "\udfffprivate"), "invalid_utf8"),
        (("abc", 1 << 256, 0, ""), "size_limit"),
        (("abc", 0, 65537, ""), "size_limit"),
        (("", 0, 1 << 100000, ""), "size_limit"),
        (("a" * 65537, 0, 65536, ""), "size_limit"),
        (("a" * 65536, 0, 65536, ""), "size_limit"),
        (("", 0, 0, "a" * 65536), "size_limit"),
        (("", 0, 0, "\U0001f9ed" * 16385), "size_limit"),
        (("\x00" * 11000, 0, 65536, ""), "size_limit"),
        (("abc", 999, 0, '"' * 33000), "size_limit"),
    ]:
        assert_error(lambda: splice_text(*args), code)
        assert_error(lambda: execute_splice(None, observations(*args)), code)


def test_exact_combined_request_budget_bounds_output_and_detaches():
    # Independent compact JSON wire oracle; include every tag and selector.
    overhead = len(json.dumps(inputs("", 0, 0, ""), ensure_ascii=False,
                              separators=(",", ":")).encode("utf-8"))
    assert overhead == 152
    value, replacement = "a" * 32000, "b" * (65536 - overhead - 32000)
    supplied = observations(value, 0, 0, replacement)
    original = deepcopy(supplied)
    result = execute_splice(None, supplied)
    assert result == {"value": tagged(replacement + value, "text")}
    assert len(json.dumps(result["value"], separators=(",", ":")).encode()) == 65410
    assert supplied == original
    supplied["replacement"]["value"]["value"] = "changed"
    result["value"]["value"] = "changed"
    assert execute_splice(None, original) == {"value": tagged(replacement + value, "text")}
    assert_error(lambda: splice_text(value, 0, 0, replacement + "b"), "size_limit")
    # Escaping and multibyte UTF-8 count exactly, even for unused/deleted data.
    escaped = "\x00" * 1000 + "\U0001f9ed" * 1000
    extra = 65536 - overhead - 10000
    assert splice_text(escaped, 0, 0, "x" * extra) == "x" * extra + escaped
    assert_error(lambda: splice_text(escaped, 0, 0, "x" * (extra + 1)), "size_limit")


def test_direct_leaf_refuses_malformed_envelopes_and_later_inputs():
    changes = [lambda x: x.pop("replacement"), lambda x: x.update(extra={}),
        lambda x: x.update(start=tagged(1)),
        lambda x: x["input"].update(sources=()),
        lambda x: x["input"]["value"].update(kind="json"),
        lambda x: x["delete_count"]["value"].update(kind="text"),
        lambda x: x["replacement"]["value"].update(extra=True),
        lambda x: x["replacement"]["value"].update(kind=StringSubclass("text"))]
    for change in changes:
        supplied = observations("abc", 999, 0, "")
        change(supplied)
        assert_error(lambda: execute_splice(None, supplied), "invalid_command")


def snapshot(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


@contextmanager
def splice_calls():
    calls, previous = [], sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "execute_splice":
            calls.append(frame.f_code.co_filename)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def source_code(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "An isolated installed candidate wheel is required"
    receipt = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    wheel_url = urlsplit(receipt["url"])
    assert wheel_url.scheme == "file" and wheel_url.netloc == ""
    wheel = Path(url2pathname(wheel_url.path))
    assert wheel.suffix == ".whl" and hashlib.sha256(wheel.read_bytes()).hexdigest() == artifact
    source = Path(importlib.import_module(module).__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src" / Path(*module.split(".")).with_suffix(".py")
    data = source.read_bytes()
    assert source != candidate.resolve() and data == candidate.read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"), "text")
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def authored_code(runtime, root, name, source):
    file = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    return {"source": capture, "sha256": hashlib.sha256(source.encode()).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"}


def request(runtime, node, identity, supplied=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": supplied or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_state(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": value})
    return runtime.inspect(node)["body"]["state_revision"]


def state_source(node, revision="s0"):
    return {"kind": "state", "ref": node, "revision": revision}


def definition_source(declaration):
    return {"kind": "definition", **declaration}


def declarations(runtime, root):
    text = source_code(runtime, root, "plaina.text")
    splice = source_code(runtime, root, "plaina.text_splice")
    library = source_code(runtime, root, "plaina.node_library")
    before, original = snapshot(runtime), deepcopy(splice)
    body = splice_definition(splice)
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["ports"] == [port("input", "in", schema=TEXT_TYPE),
        port("start", "in", schema=START_TYPE), port("delete_count", "in", schema=COUNT_TYPE),
        port("replacement", "in", schema=TEXT_TYPE), port("value", schema=TEXT_TYPE),
        port("run", "in", action=True)]
    assert body["implementation"]["code"] == {**splice, "entrypoint": "execute_splice"}
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    assert splice == original and splice_definition(splice)["ports"][0]["type"] == TEXT_TYPE
    assert snapshot(runtime) == before
    return {"text": put(runtime, text_definition(text)),
            "splice": put(runtime, splice_definition(splice)),
            "encode": put(runtime, node_definition(library, "encode_text"))}, splice


def selector_definition(runtime, root):
    code = authored_code(runtime, root, "selectors.py", '''def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    state = observation["value"]["value"]
    return {key: {"value": {"kind": "json", "value": state[key]}, "sources": observation["sources"]}
            for key in ("start", "delete_count")}
''')
    return put(runtime, {"ports": [port("start", schema=START_TYPE), port("delete_count", schema=COUNT_TYPE)],
        "defaults": {}, "execution": {"behavior": "pure", "effects": []},
        "state": {"schema": {"type": "object", "additionalProperties": False,
            "required": ["start", "delete_count"], "properties": {
                "start": {"type": "integer", "minimum": 0},
                "delete_count": {"type": "integer", "minimum": 0, "maximum": 65536}}},
            "initial": {"start": 1, "delete_count": 1}},
        "implementation": {"kind": "python", "code": code}})


def sink_definition(runtime, root):
    code = authored_code(runtime, root, "sink.py", '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''')
    return put(runtime, {"ports": [port("input", "in"), port("value"), port("run", "in", action=True)],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "python", "code": code}})


def graph(runtime, sink, value=TEXT, replacement="X"):
    root = page(runtime)
    defs, code = declarations(runtime, root)
    defs["selector"] = selector_definition(runtime, root)
    effect = sink_definition(runtime, root)
    refs = edit(runtime, root, [add("text", defs["text"], initial={"text": value}),
        add("replacement", defs["text"], initial={"text": replacement}),
        add("selector", defs["selector"]), add("splice", defs["splice"]),
        add("encode", defs["encode"]), add("sink", effect, {"path": str(sink)}),
        binding(("text", "value"), ("splice", "input")),
        binding(("replacement", "value"), ("splice", "replacement")),
        binding(("selector", "start"), ("splice", "start")),
        binding(("selector", "delete_count"), ("splice", "delete_count")),
        binding(("splice", "value"), ("encode", "input")),
        binding(("splice", "value"), ("sink", "input"))])["refs"]
    assert occurrences(runtime) == 0 and sink.read_bytes() == b"sink sentinel\x00\r\n"
    return refs, defs, code


def test_installed_wired_composition_retains_exact_revisions_across_reopen(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"sink sentinel\x00\r\n")
    with open_workspace(workspace) as runtime:
        refs, defs, code = graph(runtime, sink)
        before = snapshot(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["splice"], "port": "value"}) == {
                "value": tagged(REVISED, "text"), "sources": [
                    state_source(refs["text"]), definition_source(defs["text"]),
                    state_source(refs["selector"]), definition_source(defs["selector"]),
                    state_source(refs["replacement"]), definition_source(defs["splice"])]}
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == tagged(list(OCTETS))
        assert snapshot(runtime) == before and occurrences(runtime) == 0
        original_request = request(runtime, refs["splice"], "first")
        with splice_calls() as calls:
            first = runtime.invoke(original_request)
        assert len(calls) == 1 and calls[0].startswith("capture:")
        assert first["disposition"] == "accepted" and first["error"] is None
        original = saved(runtime, first)
        evidence = runtime.inspect(first["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["definition"] == defs["splice"]
        assert evidence["parent"] is None and evidence["outputs"]["value"] == original
        closure = runtime.inspect(evidence["closure"])["body"]
        assert closure["nodes"][refs["splice"]["object"]]["definition"]["implementation"]["code"] == {
            **code, "entrypoint": "execute_splice"}
        for name, text, node in (("input", TEXT, "text"), ("replacement", "X", "replacement")):
            observation = evidence["inputs"][name]
            capture = observation["sources"][-1]
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            assert capture == {"kind": "capture", "ref": capture["ref"], "encoding": "utf-8",
                               "revision": digest, "sha256": digest}
            assert observation == {"value": tagged(text, "text"), "sources": [
                state_source(refs[node]), definition_source(defs["text"]), capture]}
            assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
                "value": tagged(text, "text"), "sources": [capture]}
        for name in ("start", "delete_count"):
            assert evidence["inputs"][name] == {"value": tagged(1), "sources": [
                state_source(refs["selector"]), definition_source(defs["selector"])]}
        assert original == {"value": tagged(REVISED, "text"), "sources": [
            state_source(refs["selector"]), definition_source(defs["selector"])] +
            evidence["inputs"]["input"]["sources"] + [state_source(refs["replacement"]),
            evidence["inputs"]["replacement"]["sources"][-1], definition_source(defs["splice"])]}
        assert len(snapshot(runtime)["source_captures"]) == len(before["source_captures"]) + 2
        assert occurrences(runtime) == 1 and sink.read_bytes() == b"sink sentinel\x00\r\n"
        returned = saved(runtime, first)
        returned["value"]["value"] = "tampered"
        returned["sources"][0].clear()
        assert saved(runtime, first) == original
        set_state(runtime, refs["text"], {"text": "abcdef"})
        replacement_revision = set_state(runtime, refs["replacement"], {"text": "XY"})
        selector_revision = set_state(runtime, refs["selector"], {"start": 2, "delete_count": 2})
        before = snapshot(runtime)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == tagged([97, 98, 88, 89, 101, 102])
        assert snapshot(runtime) == before and occurrences(runtime) == 1
        second = submit(runtime, refs["splice"], "second")
        latest = saved(runtime, second)
        assert latest["value"] == tagged("abXYef", "text")
        assert state_source(refs["selector"], selector_revision) in latest["sources"]
        assert state_source(refs["replacement"], replacement_revision) in latest["sources"]
        assert saved(runtime, first) == original
        assert runtime.inspect(first["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with splice_calls() as calls:
            assert saved(runtime, first) == original
            assert saved(runtime, second) == latest
            assert runtime.inspect(first["refs"]["execution"])["body"] == evidence
            assert runtime.invoke(original_request) == first
            conflict = deepcopy(original_request)
            conflict["args"]["inputs"] = {"replacement": tagged("other", "text")}
            assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert calls == [] and snapshot(runtime) == before and occurrences(runtime) == 2
        source = (Path(__file__).resolve().parents[1] / "src/plaina/text_splice.py").read_bytes()
        retained = runtime.read({"kind": "capture", "capture": code["source"]})["value"]
        # Decode bytes directly so the oracle preserves checkout CR/LF exactly.
        assert retained == tagged(source.decode("utf-8"), "text")
        assert hashlib.sha256(retained["value"].encode("utf-8")).hexdigest() == code["sha256"]
        assert sink.read_bytes() == b"sink sentinel\x00\r\n"


@pytest.mark.parametrize("supplied,error", [
    ({}, "missing_port"),
    ({key: value for key, value in inputs().items() if key != "replacement"}, "missing_port"),
    ({**inputs(), "input": tagged("private")}, "invalid_command"),
    ({**inputs(), "replacement": tagged("private")}, "invalid_command"),
    ({**inputs(), "start": tagged(True)}, "invalid_command"),
    ({**inputs(), "delete_count": tagged(65537)}, "invalid_command"),
])
def test_runtime_refuses_missing_and_wrong_inputs_before_admission(tmp_path, supplied, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, splice_definition(source_code(runtime, root, "plaina.text_splice")))
        node = edit(runtime, root, [add("splice", leaf)])["refs"]["splice"]
        captures = snapshot(runtime)["source_captures"]
        with splice_calls() as calls:
            receipt = runtime.invoke(request(runtime, node, "invalid", supplied))
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == error and "private" not in json.dumps(receipt)
        assert calls == [] and occurrences(runtime) == 0
        assert snapshot(runtime)["source_captures"] == captures


def test_oversized_insertion_retains_failure_and_fresh_correction_across_reopen(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"sink sentinel\x00\r\n")
    with open_workspace(workspace) as runtime:
        refs, _, _ = graph(runtime, sink, "private" + "a" * 32000, "b" * 34000)
        before = snapshot(runtime)
        assert runtime.evaluate({"node": refs["splice"], "port": "value"}) == {"error": {
            "code": "size_limit", "message": "Text splice exceeds resource limits", "refs": [], "evidence": []}}
        assert snapshot(runtime) == before and occurrences(runtime) == 0
        failed_request = request(runtime, refs["splice"], "oversized")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == "size_limit" and "private" not in json.dumps(evidence["error"])
        assert evidence["inputs"]["replacement"]["value"] == tagged("b" * 34000, "text")
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        set_state(runtime, refs["text"], {"text": "abcdef"})
        set_state(runtime, refs["replacement"], {"text": "XY"})
        set_state(runtime, refs["selector"], {"start": 2, "delete_count": 2})
        corrected = submit(runtime, refs["splice"], "corrected")
        assert saved(runtime, corrected)["value"] == tagged("abXYef", "text")
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with splice_calls() as calls:
            assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
            assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
            assert saved(runtime, corrected)["value"] == tagged("abXYef", "text")
            assert runtime.invoke(failed_request) == failed
        assert calls == [] and snapshot(runtime) == before and occurrences(runtime) == 2
        assert sink.read_bytes() == b"sink sentinel\x00\r\n"


@pytest.mark.parametrize("start,count,error", [(1.0, 0, "invalid_command"),
    (0, 0.0, "invalid_command"), (1 << 256, 0, "size_limit")])
def test_runtime_admissible_selector_still_fails_strict_leaf_validation(tmp_path, start, count, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, splice_definition(source_code(runtime, root, "plaina.text_splice")))
        node = edit(runtime, root, [add("splice", leaf)])["refs"]["splice"]
        receipt = runtime.invoke(request(runtime, node, "strict", inputs("abc", start, count, "X")))
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == error
        assert occurrences(runtime) == 1


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_source_and_artifact_mismatches_refuse_publication(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = source_code(runtime, root, "plaina.text_splice")
        code[field] = "0" * 64
        receipt = runtime.invoke({"id": "invalid-code", "op": "definition.put", "args": {"body": splice_definition(code)}})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert occurrences(runtime) == 0
