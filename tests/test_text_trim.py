"""Explicit edge trimming through installed code, real Runtime and persistence."""

from copy import deepcopy
import hashlib
import importlib
import json
import os
from pathlib import Path
import shutil

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.text_trim import execute_trim, trim_definition, trim_text
from test_runtime import add, binding, definition, edit, page, port, put, saved, submit
from test_text_replace import (
    assert_input_capture, assert_only_refusal_recorded, execution_rows, request,
    retain_module, rows, run_python, set_text, tagged,
)

ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
INVALID = "Text trim requires text, nonempty characters and left/right/both"


@pytest.fixture(autouse=True)
def installed_candidate():
    for name in ("text_trim", "text", "node_library", "definitions", "runtime", "serialization"):
        installed = Path(importlib.import_module("plaina." + name).__file__).resolve()
        assert not installed.is_relative_to(ROOT / "src"), "Use an isolated wheel on PYTHONPATH"
        assert installed.read_bytes() == (ROOT / "src/plaina" / (name + ".py")).read_bytes()


def test_build_and_install_exact_candidate_in_owned_target(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    shutil.copytree(ROOT / "src", source / "src", ignore=shutil.ignore_patterns(
        "*.egg-info", "__pycache__"))
    for name in ("pyproject.toml", "README.md"):
        shutil.copyfile(ROOT / name, source / name)
    run_python(["-I", "-c", "from setuptools.build_meta import build_wheel; build_wheel('wheels')"], source)
    wheel, = (source / "wheels").glob("*.whl")
    target = tmp_path / "target"
    run_python(["-m", "pip", "install", "--no-index", "--no-deps", "--no-compile",
                "--target", str(target), str(wheel)], tmp_path)
    probe = run_python(["-c", '''
import json
from pathlib import Path
import plaina.text_trim as module
from plaina.runtime import open_workspace
with open_workspace('probe-workspace') as runtime:
    artifact = runtime.describe()['artifact_sha256']
    assert artifact is not None
print(json.dumps({'module': str(Path(module.__file__).resolve()), 'artifact': artifact,
                  'value': module.trim_text('abXYba', 'ab', 'both')}))
'''], tmp_path, {**os.environ, "PYTHONPATH": str(target), "PYTHONNOUSERSITE": "1"})
    observed = json.loads(probe)
    assert observed["artifact"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert observed["value"] == "XY"
    assert Path(observed["module"]).is_relative_to(target)
    assert Path(observed["module"]).read_bytes() == (ROOT / "src/plaina/text_trim.py").read_bytes()


def test_literal_edge_membership_oracles():
    # Expected text is authored independently, including actual control characters.
    cases = [
        (" \tAda \r\n", " \t\r\n", "both", "Ada"),
        (" \tAda \r\n", " \t\r\n", "left", "Ada \r\n"),
        (" \tAda \r\n", " \t\r\n", "right", " \tAda"),
        ("abXYba", "ab", "both", "XY"),
        ("baXYab", "aabb", "both", "XY"),
        ("aXabYb", "ab", "both", "XabY"),
        ("\x00\r\nA\x00B\r\n\x00", "\x00\r\n", "both", "A\x00B"),
        ("\U0001f9ed\u0301e\u0301/é\U0001f9ed", "\U0001f9ed\u0301", "both", "e\u0301/é"),
        ("é|e\u0301", "é", "both", "|e\u0301"),
        (".*[Ada].*", ".*[]", "both", "Ada"),
        (" \tAda \r\n", "x", "both", " \tAda \r\n"),
        ("ZabXYbaZ", "ab", "both", "ZabXYbaZ"),
        ("", "a", "both", ""),
        ("abba", "ab", "left", ""),
        ("abba", "ab", "right", ""),
        ("abba", "ab", "both", ""),
    ]
    for value, characters, side, expected in cases:
        assert trim_text(value, characters, side) == expected


class StringSubclass(str):
    pass


def assert_error(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    message = INVALID if code == "invalid_command" else "Text trim rejected: " + code
    assert caught.value.error == {"code": code, "message": message, "refs": [], "evidence": []}


def test_whole_request_validation_including_empty_and_all_trimmed_input():
    for value in ("", "aaa"):
        for index in range(3):
            for bad in (None, False, 7, b"private", [], {}, StringSubclass("private")):
                arguments = [value, "a", "both"]
                arguments[index] = bad
                assert_error(lambda: trim_text(*arguments), "invalid_command")
        for bad_side in ("", "Both", " left", "left/right", "\ud800"):
            assert_error(lambda: trim_text(value, "a", bad_side), "invalid_command")
        assert_error(lambda: trim_text(value, "", "both"), "invalid_command")
        for bad_characters, code in (("\ud800", "invalid_utf8"), ("\udfff", "invalid_utf8"),
                                     ("a" * 257, "size_limit")):
            assert_error(lambda: trim_text(value, bad_characters, "both"), code)
    for value, code in (("\ud800", "invalid_utf8"), ("\udfff", "invalid_utf8"),
                        ("x" * 65537, "size_limit"), ("\U0001f9ed" * 16385, "size_limit")):
        assert_error(lambda: trim_text(value, "x", "both"), code)


def test_inclusive_character_count_and_combined_escaped_wire_limits():
    assert trim_text("aXa", "a" * 256, "both") == "X"
    assert trim_text("\U0001f9edX\U0001f9ed", "\U0001f9ed" * 256, "both") == "X"
    assert_error(lambda: trim_text("", "\U0001f9ed" * 257, "both"), "size_limit")
    # Independently authored compact wires: 43 bytes for left/both, 44 for right.
    assert len(b'{"input":"","characters":"x","side":"both"}') == 43
    assert len(b'{"kind":"text","value":""}') == 26
    assert trim_text("a" * 65493, "x", "both") == "a" * 65493
    assert trim_text("a" * 65493, "x", "left") == "a" * 65493
    assert trim_text("a" * 65492, "x", "right") == "a" * 65492
    # Escaping is part of aggregate admission even when raw UTF-8 is small.
    assert trim_text("\x00" * 10915 + "aaa", "x", "both") == "\x00" * 10915 + "aaa"
    assert trim_text("\r\n" * 16373 + "a", "x", "both") == "\r\n" * 16373 + "a"
    assert trim_text("\U0001f9ed" * 16373 + "a", "x", "both") == "\U0001f9ed" * 16373 + "a"
    for value, side in (("a" * 65494, "both"), ("a" * 65493, "right"),
                        ("\x00" * 10915 + "aaaa", "both"),
                        ("\r\n" * 16373 + "aa", "both"),
                        ("\U0001f9ed" * 16373 + "aa", "both"),
                        ("x" * 65536, "both"), ("a" * 65511, "both")):
        assert_error(lambda: trim_text(value, "x", side), "size_limit")
    # An output-overflow-only request is unreachable: deletion cannot increase
    # escaped bytes, and request overhead is at least 17 bytes larger than output.
    # Public result validation still bounds every complete tagged result.
    result = execute_trim(None, observations("a" * 65493, "x", "both"))
    assert encode_json(result["value"], limits=LIMITS) == b'{"kind":"text","value":"' + b"a" * 65493 + b'"}'


def observations(value="abXYba", characters="ab", side="both"):
    return {key: {"value": tagged(item), "sources": []}
            for key, item in zip(("input", "characters", "side"), (value, characters, side))}


def test_leaf_shape_validation_and_nested_detachment():
    invalid = [None, {}, {**observations(), "extra": {}},
               {**observations(), "side": {"value": tagged("both")}},
               {**observations(), "side": {"value": tagged("both"), "sources": {}}}]
    for envelope in ({"kind": "json", "value": "both"},
                     {"kind": "text", "value": "both", "extra": True},
                     {"kind": "text", "value": 7},
                     {"kind": StringSubclass("text"), "value": "both"}):
        invalid.append({**observations(), "side": {"value": envelope, "sources": []}})
    for inputs in invalid:
        before = deepcopy(inputs)
        assert_error(lambda: execute_trim(None, inputs), "invalid_command")
        assert inputs == before
    inputs = observations()
    original = deepcopy(inputs)
    result = execute_trim(None, inputs)
    assert result == {"value": {"kind": "text", "value": "XY"}}
    result["value"]["value"] = "edited"
    assert execute_trim(None, inputs) == {"value": tagged("XY")}
    inputs["characters"]["value"]["value"] = "changed"
    assert original == observations()
    code = {"source": {"workspace": "example", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original_code = deepcopy(code)
    body = trim_definition(code)
    assert body == {"ports": [port("input", "in"), port("characters", "in"), port("side", "in"),
                              port("run", "in", action=True), port("value")],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_trim"}}}
    other = trim_definition(code)
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    body["state"]["initial"]["edit"] = True
    assert code == original_code and trim_definition(code) == other


def evaluation_calls(monkeypatch):
    """Observe genuine installed/retained leaves without replacing evaluation."""
    module = importlib.import_module("plaina.runtime")
    load, calls = module.load_leaf, []

    def observe(code, source):
        function = load(code, source)

        def execute(context, inputs):
            calls.append((code["entrypoint"], context.execution))
            return function(context, inputs)
        return execute

    monkeypatch.setattr(module, "load_leaf", observe)
    return calls


def graph(runtime, sink, *, value=" \t北\U0001f9ed\r\nA \r\n", characters=" \t\r\n", side="both"):
    root = page(runtime)
    codes = {name: retain_module(runtime, root, name) for name in ("text", "text_trim", "node_library")}
    declarations = {"text": put(runtime, text_definition(codes["text"])),
        "trim": put(runtime, trim_definition(codes["text_trim"])),
        "join": put(runtime, text_definition(codes["text"], "join")),
        "encode": put(runtime, node_definition(codes["node_library"], "encode_text"))}
    # The scratch sink really writes the supplied octets; only its action may do so.
    declarations["sink"] = definition(runtime, runtime.sources, '''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(bytes(inputs["input"]["value"]["value"]))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in", schema={}), port("value", schema={})],
        behavior="explicit", effects=["local_commit"])
    assert execution_rows(runtime) == [] and sink.read_bytes() == b"sink-sentinel|"
    refs = edit(runtime, root, [
        add("source", declarations["text"], initial={"text": value}),
        add("characters", declarations["text"], initial={"text": characters}),
        add("side", declarations["text"], initial={"text": side}),
        add("suffix", declarations["text"], initial={"text": "|done\r\n"}),
        add("trim", declarations["trim"]), add("join", declarations["join"]),
        add("encode", declarations["encode"]), add("sink", declarations["sink"], {"sink": str(sink)})])["refs"]
    assert execution_rows(runtime) == [] and sink.read_bytes() == b"sink-sentinel|"
    edit(runtime, root, [binding(("source", "value"), ("trim", "input")),
        binding(("characters", "value"), ("trim", "characters")),
        binding(("side", "value"), ("trim", "side")),
        binding(("trim", "value"), ("join", "parts"), 0),
        binding(("suffix", "value"), ("join", "parts"), 1),
        binding(("join", "value"), ("encode", "input")), binding(("encode", "value"), ("sink", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert execution_rows(runtime) == [] and sink.read_bytes() == b"sink-sentinel|"
    return refs, declarations, codes


def state_source(ref, revision="s0"):
    return {"kind": "state", "ref": ref, "revision": revision}


def definition_source(declaration):
    return {"kind": "definition", **declaration}


def test_text_trim_join_encode_retention_correction_reopen_and_replay(tmp_path, monkeypatch):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"sink-sentinel|")
    calls = evaluation_calls(monkeypatch)
    installed_sources = {Path(importlib.import_module("plaina." + name).__file__):
        (ROOT / "src/plaina" / (name + ".py")).read_bytes()
        for name in ("text", "text_trim", "node_library")}
    octets = [229, 140, 151, 240, 159, 167, 173, 13, 10, 65, 124, 100, 111, 110, 101, 13, 10]
    with open_workspace(workspace) as runtime:
        refs, declarations, codes = graph(runtime, sink)
        assert calls == []
        # Pure preview has complete, independently specified ordered provenance.
        trim_sources = [state_source(refs["source"]), definition_source(declarations["text"]),
                        state_source(refs["characters"]), state_source(refs["side"]),
                        definition_source(declarations["trim"])]
        report_sources = trim_sources + [state_source(refs["suffix"]), definition_source(declarations["join"])]
        before = rows(runtime)
        for _ in range(3):
            assert runtime.evaluate({"node": refs["trim"], "port": "value"}) == {
                "value": tagged("北\U0001f9ed\r\nA"), "sources": trim_sources}
            assert runtime.evaluate({"node": refs["join"], "port": "value"}) == {
                "value": tagged("北\U0001f9ed\r\nA|done\r\n"), "sources": report_sources}
            assert runtime.evaluate({"node": refs["encode"], "port": "value"}) == {
                "value": {"kind": "json", "value": octets},
                "sources": report_sources + [definition_source(declarations["encode"])]}
            assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert rows(runtime) == before and execution_rows(runtime) == []
        assert sink.read_bytes() == b"sink-sentinel|"
        original_request = request(runtime, refs["trim"], "original")
        calls_before = len(calls)
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert calls[calls_before:] == [("plaina.text:text", None)] * 3 + [
            ("execute_trim", receipt["refs"]["execution"])]
        original = saved(runtime, receipt)
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["error"] is None
        assert evidence["definition"] == declarations["trim"]
        assert evidence["outputs"] == {"value": original}
        assert len(execution_rows(runtime)) == 1
        # Persisted maps use canonical key order; each Observation keeps source order.
        assert list(evidence["inputs"]) == ["characters", "input", "side"]
        for key, producer, value in (("input", "source", " \t北\U0001f9ed\r\nA \r\n"),
                                     ("characters", "characters", " \t\r\n"), ("side", "side", "both")):
            observation = evidence["inputs"][key]
            assert observation["value"] == tagged(value)
            assert observation["sources"][:2] == [state_source(refs[producer]), definition_source(declarations["text"])]
            assert len(observation["sources"]) == 3
            assert_input_capture(runtime, observation, value)
        assert original == {"value": tagged("北\U0001f9ed\r\nA"), "sources": [
            state_source(refs["characters"]), definition_source(declarations["text"]),
            evidence["inputs"]["characters"]["sources"][-1],
            state_source(refs["source"]), evidence["inputs"]["input"]["sources"][-1],
            state_source(refs["side"]), evidence["inputs"]["side"]["sources"][-1],
            definition_source(declarations["trim"])]}
        closure = runtime.inspect(evidence["closure"])["body"]["nodes"]
        for node, module, entrypoint in (("source", "text", "plaina.text:text"),
                                         ("trim", "text_trim", "execute_trim"),
                                         ("encode", "node_library", "execute_encode_text")):
            assert closure[refs[node]["object"]]["definition"]["implementation"]["code"] == {
                **codes[module], "entrypoint": entrypoint}
        assert sink.read_bytes() == b"sink-sentinel|"
        # Revise each ordinary producer independently through real revision CAS.
        prior_executions = execution_rows(runtime)
        set_text(runtime, refs["side"], "left")
        assert execution_rows(runtime) == prior_executions
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["trim"], "port": "value"})["value"] == tagged("北\U0001f9ed\r\nA \r\n")
        assert rows(runtime) == before
        left = submit(runtime, refs["trim"], "retain-left")
        assert saved(runtime, left)["value"] == tagged("北\U0001f9ed\r\nA \r\n")
        set_text(runtime, refs["side"], "right")
        right = submit(runtime, refs["trim"], "retain-right")
        assert saved(runtime, right)["value"] == tagged(" \t北\U0001f9ed\r\nA")
        set_text(runtime, refs["characters"], "A \r\n")
        changed = submit(runtime, refs["trim"], "retain-characters-edit")
        assert saved(runtime, changed)["value"] == tagged(" \t北\U0001f9ed")
        for key in ("characters", "side"):
            assert saved(runtime, changed)["sources"].count(state_source(
                refs[key], runtime.inspect(refs[key])["body"]["state_revision"])) == 1
            consumed = runtime.inspect(changed["refs"]["execution"])["body"]["inputs"][key]
            assert consumed["sources"][:2] == [state_source(
                refs[key], runtime.inspect(refs[key])["body"]["state_revision"]),
                definition_source(declarations["text"])]
        assert runtime.inspect(changed["refs"]["execution"])["body"]["inputs"]["input"]["value"] == tagged(
            " \t北\U0001f9ed\r\nA \r\n")
        set_text(runtime, refs["source"], "AA\r\n")
        empty = submit(runtime, refs["trim"], "retain-empty")
        assert saved(runtime, empty)["value"] == tagged("")
        assert runtime.inspect(empty["refs"]["execution"])["body"]["status"] == "succeeded"
        # Restore a literal known report, then separately authorize its publication.
        set_text(runtime, refs["source"], "北\U0001f9ed\r\nA")
        set_text(runtime, refs["characters"], "x")
        sink_request = request(runtime, refs["sink"], "publish-report")
        sink_receipt = runtime.invoke(sink_request)
        assert saved(runtime, sink_receipt)["value"] == {"kind": "json", "value": octets}
        assert sink.read_bytes() == b"sink-sentinel|\xe5\x8c\x97\xf0\x9f\xa7\xad\r\nA|done\r\n"
        assert len(execution_rows(runtime)) == 6
        # Nested returned objects never alias persisted originals.
        tampered = saved(runtime, receipt)
        tampered["value"]["value"] = "edited"
        tampered["sources"][0]["ref"].clear()
        detached_definition = runtime.inspect(declarations["trim"]["ref"])
        detached_definition["body"]["implementation"]["code"]["source"].clear()
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        before, calls_before = rows(runtime), len(calls)
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert saved(runtime, empty)["value"] == tagged("")
        assert runtime.invoke(original_request) == receipt
        assert runtime.invoke(sink_request) == sink_receipt
        conflict = deepcopy(original_request)
        conflict["args"]["inputs"] = {"side": tagged("left")}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert rows(runtime) == before and len(calls) == calls_before
        assert len(execution_rows(runtime)) == 6
        for key, value in (("input", " \t北\U0001f9ed\r\nA \r\n"),
                           ("characters", " \t\r\n"), ("side", "both")):
            assert_input_capture(runtime, evidence["inputs"][key], value)
        for name, code in codes.items():
            assert runtime.read({"kind": "capture", "capture": code["source"]})["value"] == tagged(
                (ROOT / "src/plaina" / (name + ".py")).read_bytes().decode("utf-8"))
        assert sink.read_bytes() == b"sink-sentinel|\xe5\x8c\x97\xf0\x9f\xa7\xad\r\nA|done\r\n"
        assert all(path.read_bytes() == data for path, data in installed_sources.items())


def test_real_pre_admission_refusals_never_reach_trim(tmp_path, monkeypatch):
    calls = evaluation_calls(monkeypatch)
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        declaration = put(runtime, trim_definition(retain_module(runtime, root, "text_trim")))
        node = edit(runtime, root, [add("trim", declaration)])["refs"]["trim"]
        good = {"input": tagged("private"), "characters": tagged("x"), "side": tagged("both")}
        cases = [({}, "missing_port"), ({"input": tagged("private")}, "missing_port")]
        for key in good:
            cases.append(({**good, key: {"kind": "json", "value": "private"}}, "invalid_command"))
        cases.append(({**good, "side": {"kind": "text", "value": 7}}, "invalid_command"))
        for index, (inputs, error) in enumerate(cases):
            before = rows(runtime)
            submitted = request(runtime, node, "refused-" + str(index), inputs)
            receipt = runtime.invoke(submitted)
            assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
            assert receipt["error"]["code"] == error
            assert "private" not in json.dumps(receipt)
            assert calls == [] and execution_rows(runtime) == []
            if type(inputs.get("side", {}).get("value")) is int:
                assert rows(runtime) == before
            else:
                assert_only_refusal_recorded(runtime, before, submitted, receipt)


@pytest.mark.parametrize("value,characters,side,error,producer,correction,expected", [
    ("", "x", "Both", "invalid_command", "side", "both", ""),
    ("xxx", "", "both", "invalid_command", "characters", "x", ""),
    ("", "x" * 257, "both", "size_limit", "characters", "x", ""),
    ("a" * 65494, "x", "both", "size_limit", "source", "a", "a"),
    ("\x00" * 10915 + "aaaa", "x", "both", "size_limit", "source", "\x00a", "\x00a"),
    ("a" * 65511, "x", "both", "size_limit", "source", "a", "a"),
], ids=["invalid-later-side", "empty-set", "character-count", "combined-one-over",
        "aggregate-escaping", "oversized-tagged-output-also-exceeds-request"])
def test_actual_leaf_failures_corrected_explicitly_survive_reopen(
        tmp_path, monkeypatch, value, characters, side, error, producer, correction, expected):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"sink-sentinel|")
    calls = evaluation_calls(monkeypatch)
    with open_workspace(workspace) as runtime:
        refs, _, _ = graph(runtime, sink, value=value, characters=characters,
                           side="both" if side == "Both" else side)
        assert calls == []
        if side == "Both":
            before = rows(runtime)
            assert runtime.evaluate({"node": refs["trim"], "port": "value"})["value"] == tagged("")
            assert rows(runtime) == before
            set_text(runtime, refs["side"], "Both")
        before = rows(runtime)
        for _ in range(2):
            refusal = runtime.evaluate({"node": refs["trim"], "port": "value"})
            assert refusal == {"error": {"code": error,
                "message": INVALID if error == "invalid_command" else "Text trim rejected: " + error,
                "refs": [], "evidence": []}}
        assert rows(runtime) == before and execution_rows(runtime) == []
        assert sink.read_bytes() == b"sink-sentinel|"
        failed_request = request(runtime, refs["trim"], "accepted-failure")
        calls_before = len(calls)
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        assert calls[calls_before:][-1] == ("execute_trim", failed["refs"]["execution"])
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == error
        assert evidence["inputs"]["input"]["value"] == tagged(value)
        assert_input_capture(runtime, evidence["inputs"]["input"], value)
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs[producer], correction)
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["trim"], "port": "value"})["value"] == tagged(expected)
        assert rows(runtime) == before
        succeeded = submit(runtime, refs["trim"], "corrected-fresh-command")
        assert saved(runtime, succeeded)["value"] == tagged(expected)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert len(execution_rows(runtime)) == 2 and sink.read_bytes() == b"sink-sentinel|"
    with open_workspace(workspace) as runtime:
        before, calls_before = rows(runtime), len(calls)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, succeeded)["value"] == tagged(expected)
        assert runtime.invoke(failed_request) == failed
        assert rows(runtime) == before and len(calls) == calls_before
        assert sink.read_bytes() == b"sink-sentinel|"


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_genuine_digest_and_artifact_refusal(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = retain_module(runtime, root, "text_trim")
        code[field] = "0" * 64
        before = rows(runtime)
        submitted = {"id": "bad-pin", "op": "definition.put", "args": {"body": trim_definition(code)}}
        receipt = runtime.invoke(submitted)
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert_only_refusal_recorded(runtime, before, submitted, receipt)
        assert execution_rows(runtime) == []
