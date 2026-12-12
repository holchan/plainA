"""Literal oracles and installed source captures across real runtime reopen."""

from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import shutil
import tracemalloc
from urllib.parse import urlparse
from urllib.request import url2pathname

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.text_translate import execute_translate, translate_text, translation_definition
from test_runtime import JSON, TEXT, add, binding, definition, edit, page, port, put, saved, submit
from test_text_replace import (
    assert_input_capture, assert_only_refusal_recorded, execution_rows, request,
    retain_module, rows, run_python, set_text,
)
from test_text_trim import evaluation_calls

ROOT = Path(__file__).resolve().parents[1]
MAP = {"a": "b", "b": "X", "c": ""}
_UNSET = object()


def tagged(value, kind="text"):
    return {"kind": kind, "value": value}


def supplied(text="abca", mapping=_UNSET):
    return {"input": tagged(text), "mapping": tagged(MAP.copy() if mapping is _UNSET else mapping, "json")}


def observations(text="abca", mapping=_UNSET):
    return {key: {"value": value, "sources": []} for key, value in supplied(text, mapping).items()}


def wire(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    for name in ("text_translate", "text", "node_library", "definitions", "runtime", "serialization"):
        path = Path(importlib.import_module("plaina." + name).__file__).resolve()
        assert not path.is_relative_to(ROOT / "src"), "Use an isolated installed candidate"
        assert path.read_bytes() == (ROOT / "src/plaina" / (name + ".py")).read_bytes()
    receipt = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    wheel = Path(url2pathname(urlparse(receipt["url"]).path))
    with open_workspace(tmp_path_factory.mktemp("translate-artifact") / "workspace") as runtime:
        assert runtime.describe()["artifact_sha256"] == hashlib.sha256(wheel.read_bytes()).hexdigest()


def test_build_and_install_exact_candidate_in_owned_target(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    shutil.copytree(ROOT / "src", source / "src", ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"))
    for name in ("pyproject.toml", "README.md"):
        shutil.copyfile(ROOT / name, source / name)
    run_python(["-I", "-c", "from setuptools.build_meta import build_wheel; build_wheel('wheels')"], source)
    wheel, = (source / "wheels").glob("*.whl")
    target = tmp_path / "target"
    run_python(["-m", "pip", "install", "--no-index", "--no-deps", "--no-compile",
                "--target", str(target), str(wheel)], tmp_path)
    result = json.loads(run_python(["-c", '''
import json
from pathlib import Path
from plaina.runtime import open_workspace
import plaina.text_translate as module
with open_workspace('workspace') as runtime:
    artifact = runtime.describe()['artifact_sha256']
print(json.dumps({'module': str(Path(module.__file__).resolve()), 'artifact': artifact,
    'value': module.translate_text('abca', {'a':'b','b':'X','c':''})}))
'''], tmp_path, {**os.environ, "PYTHONPATH": str(target), "PYTHONNOUSERSITE": "1"}))
    assert result["value"] == "bXb"
    assert result["artifact"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert Path(result["module"]).is_relative_to(target)
    for candidate in (ROOT / "src/plaina").rglob("*.py"):
        assert (target / "plaina" / candidate.relative_to(ROOT / "src/plaina")).read_bytes() == candidate.read_bytes()


def error(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.error["code"] == code
    assert caught.value.error["refs"] == [] and caught.value.error["evidence"] == []
    assert "private-payload" not in str(caught.value)


def test_independently_authored_simultaneous_literal_oracles():
    for text, mapping, expected in [
        ("abca", MAP, "bXb"),
        ("a", {"a": "aaa", "z": "unused"}, "aaa"),
        ("a\r\n\x00za", {"a": "b"}, "b\r\n\x00zb"),
        ("a\r\n\x00", {"\r": "R", "\n": "N", "\x00": ""}, "aRN"),
        ("\U0001f9ed/e\u0301/\u00e9", {"\U0001f9ed": "e\u0301", "e": "E"}, "e\u0301/E\u0301/\u00e9"),
        ("\u00e9/e\u0301", {"\u0301": "!", "\u00e9": "?"}, "?/e!"),
        ("$.[a]", {"$": "${next}\\1", ".": "*"}, "${next}\\1*[a]"),
        ("\r\n\x00\U0001f9ed", {}, "\r\n\x00\U0001f9ed"), ("", MAP, ""),
    ]:
        assert translate_text(text, mapping) == expected
        inputs = observations(text, mapping)
        before = deepcopy(inputs)
        output = execute_translate(None, inputs)
        assert output == {"value": tagged(expected)} and inputs == before
        output["value"]["value"] = "tampered"
        assert execute_translate(None, inputs) == {"value": tagged(expected)}


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


def test_all_unused_members_and_unsupported_values_are_validated():
    cycle = {}
    cycle["a"] = cycle
    invalid = [None, [], b"private-payload", DictSubclass(a="b"),
        {"": "b"}, {"ab": "b"}, {"e\u0301": "b"}, {1: "b"},
        {StringSubclass("a"): "b"}, {"z": StringSubclass("private-payload")},
        {"z": None}, {"z": 1}, {"z": True}, {"z": []}, {"z": {}},
        {"z": b"private-payload"}, {"z": object()}, {"z": float("nan")},
        {"z": float("inf")}, {"z": float("-inf")}, cycle,
        {"workspace": "w", "object": "unread-reference"}]
    for mapping in invalid:
        for text in ("", "a"):
            error(lambda: translate_text(text, mapping), "invalid_command")
            error(lambda: execute_translate(None, observations(text, mapping)), "invalid_command")
    for text in (None, False, 1, [], {}, StringSubclass("private-payload"), b"private-payload"):
        error(lambda: translate_text(text, {}), "invalid_command")
    for text, mapping in [("private-payload\ud800", {}), ("", {"\udfff": ""}),
                           ("a", {"a": "", "z": "private-payload\ud800"})]:
        error(lambda: translate_text(text, mapping), "invalid_utf8")
        error(lambda: execute_translate(None, observations(text, mapping)), "invalid_utf8")


def test_inclusive_mapping_count_and_complete_tagged_request_bytes():
    mapping = {chr(0x1000 + i): "" for i in range(256)}
    assert translate_text("unchanged", mapping) == "unchanged"
    mapping["a"] = ""
    error(lambda: translate_text("", mapping), "size_limit")
    for fragment in ("x", "\x00"):
        # Padding makes the complete escaped request exactly the inclusive bound.
        count, padding = divmod(65536 - len(wire(supplied("", {}))), len(wire(fragment)) - 2)
        text = fragment * count + "x" * padding
        assert len(wire(supplied(text, {}))) == 65536
        assert translate_text(text, {}) == text
        assert execute_translate(None, observations(text, {})) == {"value": tagged(text)}
        error(lambda: translate_text(text + "x", {}), "size_limit")
        error(lambda: execute_translate(None, observations(text + "x", {})), "size_limit")


def test_repeated_insertions_preflight_raw_and_escaped_output_boundaries():
    for replacement in ("x" * 32755, "\x00" * 5459 + "x", "\U0001f9ed" * 8188 + "xxx"):
        expected = replacement + replacement
        assert len(wire(tagged(expected))) == 65536
        assert translate_text("aa", {"a": replacement}) == expected
        error(lambda: translate_text("aa", {"a": replacement + "x"}), "size_limit")
    # Raw output itself reaches/exceeds 65536; the result envelope also counts.
    for replacement in ("x" * 32768, "x" * 32769, "\U0001f9ed" * 8192):
        error(lambda: translate_text("aa", {"a": replacement}), "size_limit")
    error(lambda: translate_text("a" * 1000, {"a": "\x00" * 1000}), "size_limit")


def test_large_expansion_is_refused_before_allocating_the_output():
    # Both operands fit together; a premature join would allocate 900 MB.
    text, replacement = "a" * 30000, "x" * 30000
    tracemalloc.start()
    try:
        error(lambda: translate_text(text, {"a": replacement}), "size_limit")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 2_000_000


def test_provenance_retains_ordinary_observation_budgets():
    inputs = observations()
    inputs["mapping"]["sources"] = [{"kind": "state", "ref": {
        "workspace": "w", "object": "source-" + str(i) + "x" * 100}, "revision": "s0"}
        for i in range(1000)]
    assert len(wire(inputs)) > 65536
    before = deepcopy(inputs)
    assert execute_translate(None, inputs) == {"value": tagged("bXb")}
    assert inputs == before


def test_later_operands_depth_values_and_malformed_observations():
    for bad, code in [("private-payload\ud800", "invalid_utf8"),
                      (float("nan"), "invalid_command"), (b"private-payload", "invalid_command")]:
        inputs = observations()
        inputs["unused"] = {"value": tagged(bad, "json"), "sources": []}
        error(lambda: execute_translate(None, inputs), code)
    cycle = {}
    cycle["a"] = cycle
    inputs = observations()
    inputs["unused"] = {"value": tagged(cycle, "json"), "sources": []}
    error(lambda: execute_translate(None, inputs), "invalid_command")
    for mutate in (lambda x: x.pop("mapping"), lambda x: x["input"].update(sources=()),
                   lambda x: x["mapping"]["value"].update(kind="text"),
                   lambda x: x["mapping"]["value"].update(extra=True),
                   lambda x: x["input"].update(sources=[{"kind": "capture"}])):
        inputs = observations()
        mutate(inputs)
        error(lambda: execute_translate(None, inputs), "invalid_command")
    error(lambda: execute_translate(None, DictSubclass(observations())), "invalid_command")
    # Count includes object keys, tags and containers: 15 fixed values + n.
    assert translate_text("", {"z": ""}) == ""
    for n, code in ((16369, "invalid_command"), (16370, "size_limit")):
        error(lambda: translate_text("", {"z": [0] * n}), code)
    # Outer request, tagged mapping, mapping object + 13 lists = depth 16.
    value = 0
    for _ in range(13):
        value = [value]
    error(lambda: translate_text("", {"z": value}), "invalid_command")
    error(lambda: translate_text("", {"z": [value]}), "size_limit")


def test_detached_declaration_uses_exact_public_schemas():
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    before = deepcopy(code)
    body = translation_definition(code)
    assert body == {"ports": [port("input", "in", TEXT), port("mapping", "in", JSON),
        port("value", schema=TEXT), port("run", "in", action=True)], "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_translate"}}}
    assert body["ports"][1]["type"] == node_definition(code, "decode_json")["ports"][-1]["type"]
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    assert body["ports"][2]["type"] == TEXT and code == before
    assert translation_definition(code)["ports"][0]["type"] == TEXT


def graph(runtime, sink):
    root = page(runtime)
    codes = {name: retain_module(runtime, root, name) for name in ("text", "text_translate", "node_library")}
    defs = {"text": put(runtime, text_definition(codes["text"])),
            "translate": put(runtime, translation_definition(codes["text_translate"])),
            "decode": put(runtime, node_definition(codes["node_library"], "decode_json")),
            "join": put(runtime, text_definition(codes["text"], "join"))}
    defs["sink"] = definition(runtime, runtime.sources, '''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)['body']['settings']['sink']
    with Path(path).open('ab') as stream:
        stream.write(inputs['input']['value']['value'].encode('utf-8'))
    return {'value': inputs['input']}
''', [port("run", "in", action=True), port("input", "in"), port("value")],
        behavior="explicit", effects=["local_commit"])
    assert execution_rows(runtime) == [] and sink.read_bytes() == b"sentinel|"
    refs = edit(runtime, root, [add("text", defs["text"], initial={"text": "draft"}),
        add("map_text", defs["text"], initial={"text": '{"a":"b","b":"X","c":""}'}),
        add("decode", defs["decode"]), add("translate", defs["translate"]),
        add("suffix", defs["text"], initial={"text": "end"}), add("join", defs["join"], {"separator": "|"}),
        add("sink", defs["sink"], {"sink": str(sink)})])["refs"]
    assert execution_rows(runtime) == [] and sink.read_bytes() == b"sentinel|"
    edit(runtime, root, [binding(("text", "value"), ("translate", "input")),
        binding(("map_text", "value"), ("decode", "input")), binding(("decode", "value"), ("translate", "mapping")),
        binding(("translate", "value"), ("join", "parts"), 0), binding(("suffix", "value"), ("join", "parts"), 1),
        binding(("join", "value"), ("sink", "input"))])
    assert execution_rows(runtime) == [] and sink.read_bytes() == b"sentinel|"
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    return refs, defs, codes


def test_installed_editable_graph_retains_corrections_failures_and_replay(tmp_path, monkeypatch):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"sentinel|")
    calls = evaluation_calls(monkeypatch)
    with open_workspace(workspace) as runtime:
        refs, defs, codes = graph(runtime, sink)
        assert calls == []
        set_text(runtime, refs["text"], "abca")
        text_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        state = lambda name, revision="s0": {"kind": "state", "ref": refs[name], "revision": revision}
        decl = lambda name: {"kind": "definition", **defs[name]}
        before = rows(runtime)
        for _ in range(3):
            assert runtime.evaluate({"node": refs["join"], "port": "value"}) == {
                "value": tagged("bXb|end"), "sources": [state("text", text_revision), decl("text"),
                    state("map_text"), decl("decode"), decl("translate"), state("suffix"), decl("join")]}
            assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert rows(runtime) == before and execution_rows(runtime) == [] and sink.read_bytes() == b"sentinel|"
        original_request = request(runtime, refs["translate"], "original")
        receipt = runtime.invoke(original_request)
        original = saved(runtime, receipt)
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["definition"] == defs["translate"]
        assert evidence["inputs"]["input"]["value"] == tagged("abca")
        assert evidence["inputs"]["mapping"] == {"value": tagged(MAP, "json"), "sources": [
            state("map_text"), decl("text"), decl("decode")]}
        assert evidence["inputs"]["input"]["sources"][:2] == [state("text", text_revision), decl("text")]
        assert_input_capture(runtime, evidence["inputs"]["input"], "abca")
        assert original == {"value": tagged("bXb"), "sources": [state("text", text_revision), decl("text"),
            evidence["inputs"]["input"]["sources"][-1], state("map_text"), decl("decode"), decl("translate")]}
        closure = runtime.inspect(evidence["closure"])["body"]["nodes"]
        for name, module, entrypoint in (("text", "text", "plaina.text:text"),
                ("translate", "text_translate", "execute_translate"), ("decode", "node_library", "execute_decode_json")):
            assert closure[refs[name]["object"]]["definition"]["implementation"]["code"] == {
                **codes[module], "entrypoint": entrypoint}
        assert len(execution_rows(runtime)) == 1 and sink.read_bytes() == b"sentinel|"
        # A later unused member is still a semantic failure after admission.
        malformed = {**MAP, "z": 42}
        set_text(runtime, refs["map_text"], json.dumps(malformed))
        before = rows(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["translate"], "port": "value"})["error"]["code"] == "invalid_command"
        assert rows(runtime) == before and len(execution_rows(runtime)) == 1
        failed_request = request(runtime, refs["translate"], "malformed-unused")
        failed_receipt = runtime.invoke(failed_request)
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed_receipt["error"] is None and failed_receipt["disposition"] == "accepted"
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_command"
        assert failed["inputs"]["mapping"]["value"] == tagged(malformed, "json")
        corrected_map = {**MAP, "z": "!"}
        set_text(runtime, refs["map_text"], json.dumps(corrected_map))
        map_revision = runtime.inspect(refs["map_text"])["body"]["state_revision"]
        corrected = submit(runtime, refs["translate"], "corrected-map")
        corrected_output = saved(runtime, corrected)
        corrected_body = runtime.inspect(corrected["refs"]["execution"])["body"]
        assert corrected_output["value"] == tagged("bXb")
        assert corrected_body["inputs"]["mapping"] == {"value": tagged(corrected_map, "json"),
            "sources": [state("map_text", map_revision), decl("text"), decl("decode")]}
        set_text(runtime, refs["text"], "zaba\r\n\x00")
        later = submit(runtime, refs["translate"], "later-text")
        latest = saved(runtime, later)
        assert latest["value"] == tagged("!bXb\r\n\x00")
        assert saved(runtime, receipt) == original
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert sink.read_bytes() == b"sentinel|" and len(execution_rows(runtime)) == 4
        # The connected sink performs a real effect only on its own Run.
        sink_request = request(runtime, refs["sink"], "publish")
        sink_receipt = runtime.invoke(sink_request)
        assert saved(runtime, sink_receipt)["value"] == tagged("!bXb\r\n\x00|end")
        assert sink.read_bytes() == b"sentinel|!bXb\r\n\x00|end"
        tampered = saved(runtime, corrected)
        tampered["value"]["value"] = "tampered"
        tampered["sources"][0]["ref"].clear()
        assert saved(runtime, corrected) == corrected_output
    with open_workspace(workspace) as runtime:
        before, count = rows(runtime), len(calls)
        assert saved(runtime, receipt) == original and saved(runtime, later) == latest
        assert saved(runtime, corrected) == corrected_output
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(corrected["refs"]["execution"])["body"] == corrected_body
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert saved(runtime, failed_receipt)["error"]["code"] == "execution_unsuccessful"
        for req, expected in ((original_request, receipt), (failed_request, failed_receipt), (sink_request, sink_receipt)):
            assert runtime.invoke(req) == expected
        assert rows(runtime) == before and len(calls) == count and len(execution_rows(runtime)) == 5
        assert sink.read_bytes() == b"sentinel|!bXb\r\n\x00|end"


def test_admission_refusal_and_admitted_expansion_failure_survive_reopen(tmp_path, monkeypatch):
    calls = evaluation_calls(monkeypatch)
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        declaration = put(runtime, translation_definition(retain_module(runtime, root, "text_translate")))
        node = edit(runtime, root, [add("translate", declaration)])["refs"]["translate"]
        for i, inputs in enumerate(({}, {"input": tagged("private-payload")},
                {"input": tagged("private-payload", "json"), "mapping": tagged({}, "json")})):
            before = rows(runtime)
            req = request(runtime, node, "refusal-" + str(i), inputs)
            receipt = runtime.invoke(req)
            assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
            assert receipt["error"]["code"] in ("missing_port", "invalid_command")
            assert_only_refusal_recorded(runtime, before, req, receipt)
            assert execution_rows(runtime) == [] and calls == []
        req = request(runtime, node, "expansion", supplied("a" * 100, {"a": "\x00" * 1000}))
        receipt = runtime.invoke(req)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "size_limit"
        corrected = submit(runtime, node, "small-expansion", supplied("aa", {"a": "bb"}))
        assert saved(runtime, corrected)["value"] == tagged("bbbb")
        conflict = runtime.invoke(request(runtime, node, "expansion", supplied()))
        assert conflict["error"]["code"] == "command_conflict"
    with open_workspace(workspace) as runtime:
        before, count = rows(runtime), len(calls)
        assert runtime.invoke(req) == receipt
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert saved(runtime, corrected)["value"] == tagged("bbbb")
        assert rows(runtime) == before and len(calls) == count and len(execution_rows(runtime)) == 2


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_source_digest_and_artifact_refusal(tmp_path, field, code):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        pin = retain_module(runtime, root, "text_translate")
        pin[field] = "0" * 64
        before = rows(runtime)
        req = {"id": "bad-pin", "op": "definition.put", "args": {"body": translation_definition(pin)}}
        receipt = runtime.invoke(req)
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == code
        assert_only_refusal_recorded(runtime, before, req, receipt)
        assert execution_rows(runtime) == []
