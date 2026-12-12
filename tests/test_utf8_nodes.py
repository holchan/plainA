"""Strict literal vectors and real installed-wheel retained compositions.

Run as a script with a fresh scratch path to build an isolated candidate target.
"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def install_candidate(scratch):
    """Build a copied source tree without changing the shared dependency cache."""
    scratch = Path(scratch).resolve()
    scratch.mkdir(parents=True, exist_ok=False)
    project = scratch / "candidate"
    project.mkdir()
    for name in ("pyproject.toml", "README.md"):
        shutil.copy2(ROOT / name, project / name)
    shutil.copytree(ROOT / "src", project / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info"))
    wheels, target = scratch / "wheels", scratch / "target"
    temporary = scratch / "temporary"
    temporary.mkdir()
    environment = dict(os.environ, TMP=str(temporary), TEMP=str(temporary),
                       PIP_CACHE_DIR=str(scratch / "pip-cache"))
    subprocess.run([sys.executable, "-B", "-m", "pip", "wheel", "--no-index", "--no-deps",
                    "--no-build-isolation", "--wheel-dir", str(wheels), str(project)],
                   cwd=scratch, env=environment, check=True)
    wheel, = wheels.glob("*.whl")
    subprocess.run([sys.executable, "-B", "-m", "pip", "install", "--no-index", "--no-deps",
                    "--target", str(target), str(wheel)], cwd=scratch, env=environment, check=True)
    installed = target / "plaina/utf8_nodes.py"
    assert installed.read_bytes() == (ROOT / "src/plaina/utf8_nodes.py").read_bytes()
    evidence = {"wheel": str(wheel), "target": str(target),
                "artifact_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "module_sha256": hashlib.sha256(installed.read_bytes()).hexdigest()}
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    install_candidate(sys.argv[1])
    raise SystemExit


import importlib
from copy import deepcopy

import pytest

from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
import plaina.base64_nodes as transport
from plaina.definitions import text_definition
import plaina.hex_nodes as hexadecimal
from plaina.runtime import open_workspace
from plaina.serialization import Limits
from plaina.sources import FileStore
import plaina.utf8_nodes as codec

# Reuse real workspace operations and independent SQLite/effect oracles from the
# required companion suite; no runtime validation or persistence is substituted.
from test_base64_nodes import (
    add, captured_code, change_state, command, compact, connect, count_evaluations,
    definition_source, edit, evaluate, occurrence_rows, output_request, put, rows,
    sink, source_rows, state_producer, submission, tagged,
)


def leaf_input(kind, value, sources=None):
    return {"input": {"value": tagged(kind, value), "sources": [] if sources is None else sources}}


def rejects(operation, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        operation(value)
    assert caught.value.error["code"] == code
    assert caught.value.error["refs"] == caught.value.error["evidence"] == []
    assert "private-payload" not in str(caught.value.error)
    if code != "invalid_declaration":
        assert caught.value.error["message"] == "UTF-8 conversion rejected"


def test_literal_vectors_preserve_bom_nul_crlf_and_unicode_without_normalization():
    for text, octets in [
        ("", []), ("A\u00e9\U0001f9ed\r\n", [65, 195, 169, 240, 159, 167, 173, 13, 10]),
        ("\x00", [0]), ("\ufeffA", [239, 187, 191, 65]),
        ("e\u0301", [101, 204, 129]), ("\"\\\n", [34, 92, 10]),
    ]:
        original = octets.copy()
        assert codec.encode_utf8(text) == octets
        assert codec.decode_utf8(octets) == text
        result = codec.encode_utf8(text)
        assert type(result) is list and all(type(item) is int for item in result)
        result.append(42)
        assert octets == original
        assert type(codec.decode_utf8(octets)) is str


class StringSubclass(str):
    pass


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


def test_complete_strict_builtin_types_and_invalid_later_members():
    for value in [None, False, 0, [], b"abc", StringSubclass("abc")]:
        rejects(codec.encode_utf8, value)
    for value in [None, False, "private-payload", b"abc", bytearray(b"abc"), (65,),
                  iter([65]), ListSubclass([65]), [True], [65, False], [65, IntSubclass(1)],
                  [65, -1], [65, 256], [65, 1.0], [65, None], [65, []], [65, {}],
                  [65, "private-payload\ud800"], [0] * 16384 + [False]]:
        rejects(codec.decode_utf8, value)
    for value in ["\ud800", "private-payload\udfff", "\ud83e\udded", "a" * 65536 + "\ud800"]:
        rejects(codec.encode_utf8, value, "invalid_utf8")


def test_strict_invalid_utf8_never_replaces_or_accepts_a_prefix():
    for octets in [[192, 175], [237, 160, 128], [128], [195], [240, 159, 167],
                   [244, 144, 128, 128], [255], [65, 195, 169, 128]]:
        rejects(codec.decode_utf8, octets, "invalid_utf8")
        rejects(lambda request: codec.execute_decode(None, request),
                leaf_input("json", octets), "invalid_utf8")


def test_raw_octet_and_tagged_helper_budgets_are_independent():
    assert codec.encode_utf8("a" * 16384) == [97] * 16384
    assert codec.decode_utf8([97] * 16384) == "a" * 16384
    assert codec.encode_utf8("\u00e9" * 8000 + "a" * 384) == [195, 169] * 8000 + [97] * 384
    rejects(codec.encode_utf8, "a" * 16385, "size_limit")
    rejects(codec.encode_utf8, "\u00e9" * 8000 + "a" * 385, "size_limit")
    rejects(codec.decode_utf8, [97] * 16385, "size_limit")
    exact = [195, 169] * 8188 + [10, 100]
    assert len(compact(tagged("json", exact))) == 65536
    assert codec.encode_utf8("\u00e9" * 8188 + "\nd") == exact
    assert codec.decode_utf8(exact) == "\u00e9" * 8188 + "\nd"
    over = [195, 169] * 8188 + [100, 100]
    assert len(compact(tagged("json", over))) == 65537
    rejects(codec.encode_utf8, "\u00e9" * 8188 + "dd", "size_limit")
    rejects(codec.decode_utf8, over, "size_limit")
    # Escaping expands Text requests even while the raw UTF-8 count would fit.
    rejects(codec.encode_utf8, "\x00" * 12000, "size_limit")
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_complete_request_and_result_byte_boundaries():
    exact = leaf_input("json", [195, 169] * 8184 + [100, 0])
    assert len(compact(exact)) == 65536
    assert codec.execute_decode(None, exact) == {"value": tagged("text", "\u00e9" * 8184 + "d\x00")}
    over = leaf_input("json", [195, 169] * 8184 + [100, 10])
    assert len(compact(over)) == 65537
    rejects(lambda request: codec.execute_decode(None, request), over, "size_limit")
    octets = [195, 169] * 8187 + [10, 0]
    assert len(compact({"value": tagged("json", octets)})) == 65536
    assert codec.execute_encode(None, leaf_input("text", "\u00e9" * 8187 + "\n\x00")) == {
        "value": tagged("json", octets)}
    assert len(compact({"value": tagged("json", [195, 169] * 8187 + [100, 0])})) == 65537
    assert codec.encode_utf8("\u00e9" * 8187 + "d\x00") == [195, 169] * 8187 + [100, 0]
    rejects(lambda request: codec.execute_encode(None, request),
            leaf_input("text", "\u00e9" * 8187 + "d\x00"), "size_limit")


def test_complete_envelope_shape_detachment_and_provenance_budgets():
    inputs = leaf_input("text", "\u00e9")
    original = deepcopy(inputs)
    first = codec.execute_encode(None, inputs)
    assert inputs == original
    inputs["input"]["value"]["value"] = "changed"
    first["value"]["value"][0] = 0
    assert codec.execute_encode(None, original) == {"value": tagged("json", [195, 169])}
    supplied = leaf_input("json", [195, 169])
    decoded = codec.execute_decode(None, supplied)
    supplied["input"]["value"]["value"][0] = 0
    assert decoded == {"value": tagged("text", "\u00e9")}
    for request in [None, {}, {"input": {}}, {"input": {"value": tagged("json", [65])}},
                    leaf_input("text", "A"), leaf_input("json", [65], [{}]),
                    {"input": {"value": {"kind": "json", "value": [65], "extra": 0}, "sources": []}},
                    {**leaf_input("json", [65]), "run": None}]:
        rejects(lambda value: codec.execute_decode(None, value), request)
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    for operation, kind, value, expected in [
        (codec.execute_encode, "text", "A", tagged("json", [65])),
        (codec.execute_decode, "json", [65], tagged("text", "A")),
    ]:
        retained = deepcopy(source)
        request = leaf_input(kind, value, [retained])
        retained["revision"] += "r" * (65536 - len(compact(request)))
        assert len(compact(request)) == 65536
        assert operation(None, request) == {"value": expected}
        retained["revision"] += "r"
        rejects(lambda request: operation(None, request), request, "size_limit")
    # Exhaust the value budget during preflight, before encoding byte output.
    values = leaf_input("text", "A", [source] * 3000)
    assert len(compact(values)) > 65536
    rejects(lambda request: codec.execute_encode(None, request), values, "size_limit")
    nested = 0
    for _ in range(13):
        nested = [nested]
    rejects(lambda request: codec.execute_decode(None, request),
            leaf_input("json", [65], [nested]))
    rejects(lambda request: codec.execute_decode(None, request),
            leaf_input("json", [65], [[nested]]), "size_limit")


def test_public_serialization_codecs_receive_exact_limits_and_detached_octets(monkeypatch):
    conversions, budgets = [], []
    real_encode, real_decode = codec.encode_text, codec.decode_text
    real_json = codec.encode_json
    caller = leaf_input("json", [195, 169])

    def encode(value, *, limits):
        conversions.append(("encode", value, limits))
        return real_encode(value, limits=limits)

    def decode(value, *, limits):
        caller["input"]["value"]["value"][0] = 0
        conversions.append(("decode", value, limits))
        return real_decode(value, limits=limits)

    def encode_json(value, *, limits):
        budgets.append(limits)
        return real_json(value, limits=limits)

    monkeypatch.setattr(codec, "encode_text", encode)
    monkeypatch.setattr(codec, "decode_text", decode)
    monkeypatch.setattr(codec, "encode_json", encode_json)
    assert codec.execute_decode(None, caller) == {"value": tagged("text", "\u00e9")}
    assert codec.execute_encode(None, leaf_input("text", "\u00e9")) == {"value": tagged("json", [195, 169])}
    assert conversions == [("decode", b"\xc3\xa9", Limits(16384, 16, 32768)),
                           ("encode", "\u00e9", Limits(16384, 16, 32768))]
    assert budgets and all(budget == Limits(65536, 16, 32768) for budget in budgets)


def test_declarations_match_existing_ports_detach_and_do_no_io(monkeypatch):
    code = {"source": {"workspace": "not-opened", "object": "not-read"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)

    def forbidden(*args, **kwargs):
        pytest.fail("Declaration must not read source")

    for operation in ["encode", "decode"]:
        with monkeypatch.context() as guard:
            guard.setattr(Path, "read_bytes", forbidden)
            body = codec.utf8_definition(code, operation)
        assert code == original
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["defaults"] == {}
        assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
            ("input", "in", "value", "one"), ("run", "in", "action", "one"), ("value", "out", "value", "one")]
        assert body["ports"][1]["type"] == {"type": "null"}
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
        text_port, octet_port = (0, 2) if operation == "encode" else (2, 0)
        assert body["ports"][text_port]["type"] == text_definition(code)["ports"][0]["type"]
        for definition in [transport.base64_definition(code, "encode"), hexadecimal.hex_definition(code, "encode")]:
            assert body["ports"][octet_port]["type"] == definition["ports"][0]["type"]
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        body["implementation"]["code"]["source"]["object"] = "changed"
        assert code == original
        assert codec.utf8_definition(code, operation)["ports"][0]["type"] != body["ports"][0]["type"]
    for operation in [None, [], {}, False, "encode_utf8", "decode_text", "ENCODE", StringSubclass("encode")]:
        rejects(lambda value: codec.utf8_definition(code, value), operation, "invalid_declaration")
    for malformed in [None, [], {}, {"source": {"private-payload": []}}]:
        rejects(lambda value: codec.utf8_definition(value, "encode"), malformed, "invalid_declaration")


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "UTF-8 composition"})["refs"]["composition"]
        codes = {"utf8": captured_code(runtime, root, codec),
                 "base64": captured_code(runtime, root, transport),
                 "text": captured_code(runtime, root, importlib.import_module("plaina.text"))}
        yield runtime, root, codes


@pytest.mark.parametrize("text,octets,wire", [
    ("\u00e9", [195, 169], "w6k="),
    ("A\u00e9\U0001f9ed\r\n", [65, 195, 169, 240, 159, 167, 173, 13, 10], "QcOp8J+nrQ0K"),
])
def test_installed_text_protocol_join_template_retention_and_reopen(host, tmp_path, monkeypatch, text, octets, wire):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    sentinel = tmp_path / "effect"
    sentinel.write_bytes(b"unchanged")
    definitions = {
        "text": put(runtime, text_definition(codes["text"])),
        "utf8": put(runtime, codec.utf8_definition(codes["utf8"], "encode")),
        "encode": put(runtime, transport.base64_definition(codes["base64"], "encode")),
        "decode": put(runtime, transport.base64_definition(codes["base64"], "decode")),
        "plain": put(runtime, codec.utf8_definition(codes["utf8"], "decode")),
        "join": put(runtime, text_definition(codes["text"], "join")),
        "template": put(runtime, text_definition(codes["text"], "template")),
        "sink": sink(runtime, root, codes["base64"], sentinel)}
    refs = edit(runtime, root, [add(key, definition,
        {"path": str(sentinel)} if key == "sink" else {"values": tagged("json", {})} if key == "template" else None,
        {"text": text} if key == "text" else None) for key, definition in definitions.items()] + [
        connect("text", "utf8"), connect("utf8", "encode"), connect("encode", "decode"),
        connect("decode", "plain"), connect("plain", "join", "parts"),
        connect("join", "template", "pattern"), connect("template", "sink")])
    assert occurrence_rows(runtime) == []
    before = rows(runtime)
    sources_before = source_rows(runtime)
    state = {"kind": "state", "ref": refs["text"],
             "revision": runtime.inspect(refs["text"])["body"]["state_revision"]}
    for key, expected in [("utf8", tagged("json", octets)), ("encode", tagged("text", wire)),
                          ("decode", tagged("json", octets)), ("plain", tagged("text", text)),
                          ("join", tagged("text", text)), ("template", tagged("text", text))]:
        assert evaluate(runtime, refs[key])["value"] == expected
    assert rows(runtime) == before and sentinel.read_bytes() == b"unchanged"
    retained_leaves = []
    for key, expected_input, expected_output in [
        ("utf8", tagged("text", text), tagged("json", octets)),
        ("plain", tagged("json", octets), tagged("text", text)),
    ]:
        leaf_args = submission(runtime, refs[key])
        leaf_receipt = command(runtime, "execution.submit", leaf_args, "retain-leaf-" + key)
        consumed_leaf = runtime.inspect(leaf_receipt["refs"]["execution"])["body"]["inputs"]
        leaf_output = runtime.read(output_request(leaf_receipt))
        assert consumed_leaf["input"]["value"] == expected_input
        assert consumed_leaf["input"]["sources"][0] == state
        if key == "utf8":
            retained_source = consumed_leaf["input"]["sources"][-1]
            assert retained_source["kind"] == "capture"
            assert retained_source["sha256"] == hashlib.sha256(bytes(octets)).hexdigest()
            assert runtime.read({"kind": "capture", "capture": retained_source["ref"]})["value"] == tagged("text", text)
        assert leaf_output == {"value": expected_output,
            "sources": consumed_leaf["input"]["sources"] + [definition_source(definitions[key])]}
        retained_leaves.append((key, leaf_args, leaf_receipt, consumed_leaf, leaf_output))
    counts = count_evaluations(monkeypatch, runtime)
    args = submission(runtime, refs["template"])
    receipt = command(runtime, "execution.submit", args, "retain-utf8")
    assert receipt["disposition"] == "accepted"
    assert [name for _, name in counts] == ["plaina.text:text", "execute_encode", "execute_encode",
        "execute_decode", "execute_decode", "plaina.text:join", "plaina.text:template"]
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded"
    consumed = execution["inputs"]
    expected_sources = [state] + [definition_source(definitions[key]) for key in
                                  ["text", "utf8", "encode", "decode", "plain", "join"]]
    retained_source = consumed["pattern"]["sources"][-1]
    assert retained_source["kind"] == "capture"
    assert retained_source["sha256"] == hashlib.sha256(bytes(octets)).hexdigest()
    assert runtime.read({"kind": "capture", "capture": retained_source["ref"]})["value"] == tagged("text", text)
    expected_sources.append(retained_source)
    assert consumed["pattern"] == {"value": tagged("text", text), "sources": expected_sources}
    saved = runtime.read(output_request(receipt))
    assert saved == {"value": tagged("text", text),
                     "sources": expected_sources + [definition_source(definitions["template"])]}
    closure = runtime.inspect(execution["closure"])["body"]["nodes"]
    for key, operation in [("utf8", "encode"), ("plain", "decode")]:
        assert closure[refs[key]["object"]]["definition"]["implementation"]["code"] == {
            **codes["utf8"], "entrypoint": "execute_" + operation}
    retained_sources = source_rows(runtime)
    assert retained_sources != sources_before  # Runtime retains Text on explicit submission.
    change_state(runtime, refs["text"], {"text": "later"})
    assert len(occurrence_rows(runtime)) == 3
    after_edit = rows(runtime)
    assert evaluate(runtime, refs["template"])["value"] == tagged("text", "later")
    assert rows(runtime) == after_edit
    counts.clear()
    assert command(runtime, "execution.submit", args, "retain-utf8") == receipt
    assert runtime.read(output_request(receipt)) == saved
    assert runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"] == consumed
    for key, leaf_args, leaf_receipt, consumed_leaf, leaf_output in retained_leaves:
        assert command(runtime, "execution.submit", leaf_args, "retain-leaf-" + key) == leaf_receipt
        assert runtime.read(output_request(leaf_receipt)) == leaf_output
        assert runtime.inspect(leaf_receipt["refs"]["execution"])["body"]["inputs"] == consumed_leaf
    assert counts == [] and rows(runtime) == after_edit
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.read(output_request(receipt)) == saved
        assert reopened.inspect(receipt["refs"]["execution"])["body"]["inputs"] == consumed
        assert command(reopened, "execution.submit", args, "retain-utf8") == receipt
        for key, leaf_args, leaf_receipt, consumed_leaf, leaf_output in retained_leaves:
            assert command(reopened, "execution.submit", leaf_args, "retain-leaf-" + key) == leaf_receipt
            assert reopened.read(output_request(leaf_receipt)) == leaf_output
            assert reopened.inspect(leaf_receipt["refs"]["execution"])["body"]["inputs"] == consumed_leaf
        assert counts == [] and rows(reopened) == before
        assert source_rows(reopened) == retained_sources
        fresh = command(reopened, "execution.submit", args, "retain-later")
        assert reopened.read(output_request(fresh))["value"] == tagged("text", "later")
        assert reopened.read(output_request(receipt)) == saved
        assert len(occurrence_rows(reopened)) == 4
    assert sentinel.read_bytes() == b"unchanged"


def test_invalid_utf8_occurrence_remains_failed_after_correction_replay_and_reopen(host, monkeypatch):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    body = codec.utf8_definition(codes["utf8"], "decode")
    producer = state_producer(runtime, root, codes["base64"], body["ports"][0]["type"], tagged("json", [195]))
    target = put(runtime, body)
    refs = edit(runtime, root, [add("producer", producer), add("target", target), connect("producer", "target")])
    before = rows(runtime)
    assert evaluate(runtime, refs["target"])["error"]["code"] == "invalid_utf8"
    assert rows(runtime) == before
    args = submission(runtime, refs["target"])
    receipt = command(runtime, "execution.submit", args, "invalid-utf8")
    assert receipt["disposition"] == "accepted"
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": "invalid_utf8", "message": "UTF-8 conversion rejected", "refs": [], "evidence": []}
    assert failed["inputs"]["input"]["value"] == tagged("json", [195])
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    change_state(runtime, refs["producer"], {"data": tagged("json", [195, 169])})
    assert len(occurrence_rows(runtime)) == 1
    fresh = command(runtime, "execution.submit", args, "corrected-utf8")
    assert runtime.read(output_request(fresh))["value"] == tagged("text", "\u00e9")
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert reopened.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert reopened.read(output_request(fresh))["value"] == tagged("text", "\u00e9")
        assert command(reopened, "execution.submit", args, "invalid-utf8") == receipt
        assert counts == [] and rows(reopened) == before
        assert len(occurrence_rows(reopened)) == 2


def test_documented_helper_example():
    guide = ROOT / "docs/utf8-nodes.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})
