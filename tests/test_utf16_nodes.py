"""Strict literal vectors and real installed-wheel retained compositions.

Run as a script with a fresh scratch path to build an isolated candidate target.
"""

import hashlib
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from textwrap import dedent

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
    installed = target / "plaina/utf16_nodes.py"
    assert installed.read_bytes() == (ROOT / "src/plaina/utf16_nodes.py").read_bytes()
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
from plaina.definitions import text_definition
import plaina.hex_nodes as hexadecimal
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits
from plaina.sources import FileStore
import plaina.utf16_nodes as codec

# Shared fixtures exercise real commands, SQLite, captured source and effects.
from test_base64_nodes import (
    add, change_state, command, compact, connect, count_evaluations,
    definition_source, edit, evaluate, occurrence_rows, output_request, put, rows,
    sink, source_rows, submission, tagged,
)
from test_base32_nodes import captured_code


def leaf_input(kind, value, order="little"):
    return {"input": {"value": tagged(kind, value), "sources": []},
            "byte_order": {"value": tagged("text", order), "sources": []}}


def rejects(function, *args, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error["code"] == code
    assert caught.value.error["refs"] == caught.value.error["evidence"] == []
    assert "private-payload" not in str(caught.value.error)
    if code != "invalid_declaration":
        assert caught.value.error["message"] == "UTF-16 conversion rejected"


def test_independent_literal_vectors_preserve_bom_nul_crlf_and_decomposed_text():
    vectors = [
        ("", [], []),
        ("A\U0001f680", [65, 0, 61, 216, 128, 222], [0, 65, 216, 61, 222, 128]),
        ("\ufeffA", [255, 254, 65, 0], [254, 255, 0, 65]),
        ("\x00\r\n", [0, 0, 13, 0, 10, 0], [0, 0, 0, 13, 0, 10]),
        ("e\u0301", [101, 0, 1, 3], [0, 101, 3, 1]),
    ]
    for text, little, big in vectors:
        for order, octets in (("little", little), ("big", big)):
            assert codec.encode_utf16(text, order) == octets
            assert codec.decode_utf16(octets, order) == text
            assert codec.execute_encode(None, leaf_input("text", text, order)) == {
                "value": tagged("json", octets)}
            assert codec.execute_decode(None, leaf_input("json", octets, order)) == {
                "value": tagged("text", text)}
    # A BOM-shaped sequence never changes the supplied order or disappears.
    assert codec.decode_utf16([255, 254, 65, 0], "big") == "\ufffe\u4100"
    assert codec.decode_utf16([254, 255, 0, 65], "little") == "\ufffe\u4100"


class StringSubclass(str):
    pass


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


def test_strict_builtin_operands_and_complete_later_octets():
    for text in (None, False, 1, [], {}, b"A", StringSubclass("A")):
        rejects(codec.encode_utf16, text, "little")
        rejects(codec.execute_encode, None, leaf_input("text", text))
    for octets in (None, False, "private-payload", b"A\x00", bytearray(b"A\x00"),
                   (65, 0), iter([65, 0]), ListSubclass([65, 0]), [True],
                   [65, False], [65, IntSubclass(0)], [65, -1], [65, 256],
                   [65, 0.0], [65, None], [65, []], [65, {}], [65, "private-payload\ud800"],
                   [0] * 16384 + [False]):
        rejects(codec.decode_utf16, octets, "little")
        rejects(codec.execute_decode, None, leaf_input("json", octets))
    for order in (None, False, 0, [], {}, b"little", StringSubclass("little"),
                  "", "Little", "BIG", "le", "utf-16", "native", " little", "big\n"):
        rejects(codec.encode_utf16, "A", order)
        rejects(codec.decode_utf16, [65, 0], order)
        rejects(codec.execute_decode, None, leaf_input("json", [65, 0], order))


def test_odd_lone_reversed_and_truncated_surrogates_fail_without_replacement():
    for order, streams in (
        ("little", [[65], [0, 216], [0, 220], [0, 220, 0, 216],
                    [0, 216, 65, 0], [65, 0, 0, 216], [0, 216, 0, 216]]),
        ("big", [[0], [216, 0], [220, 0], [220, 0, 216, 0],
                 [216, 0, 0, 65], [0, 65, 216, 0], [216, 0, 216, 0]]),
    ):
        for octets in streams:
            rejects(codec.decode_utf16, octets, order, code="invalid_utf8")
            rejects(codec.execute_decode, None, leaf_input("json", octets, order), code="invalid_utf8")
    for text in ("\ud800", "private-payload\udfff", "\ud83d\ude80", "A" * 65536 + "\ud800"):
        rejects(codec.encode_utf16, text, "little", code="invalid_utf8")
        rejects(codec.execute_encode, None, leaf_input("text", text), code="invalid_utf8")


def test_raw_octet_utf8_preflight_and_combined_helper_limits():
    assert codec.encode_utf16("A" * 8192, "little") == [65, 0] * 8192
    assert codec.decode_utf16([65, 0] * 8192, "little") == "A" * 8192
    assert codec.encode_utf16("\U0001f680" * 4096, "big") == [216, 61, 222, 128] * 4096
    rejects(codec.encode_utf16, "A" * 8193, "little", code="size_limit")
    rejects(codec.encode_utf16, "\U0001f680" * 4097, "big", code="size_limit")
    rejects(codec.decode_utf16, [0] * 16386, "little", code="size_limit")
    rejects(codec.encode_utf16, "\u0800" * 21846, "little", code="size_limit")
    # Large octet values fit the raw budget but not the combined JSON payload.
    rejects(codec.decode_utf16, [255, 255] * 8192, "little", code="size_limit")
    assert codec.encode_utf16("\x00" * 8192, "little") == [0, 0] * 8192
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_complete_combined_helper_payload_exact_byte_boundary():
    octets = [255, 255] * 8181 + [100, 10]
    supplied = {"input": tagged("json", octets), "byte_order": tagged("text", "little")}
    assert len(compact(supplied)) == 65536
    assert codec.decode_utf16(octets, "little") == "\uffff" * 8181 + "\u0a64"
    # The raw count and isolated octet Value fit; both operands together do not.
    over = [255, 255] * 8181 + [100, 100]
    assert len(compact(tagged("json", over))) < 65536
    assert len(compact({"input": tagged("json", over), "byte_order": tagged("text", "little")})) == 65537
    rejects(codec.decode_utf16, over, "little", code="size_limit")


def test_complete_result_map_exact_byte_boundary_and_one_over():
    # Literal U+FFFF maps to FF FF; the final 2-byte scalar sets the boundary.
    octets = [255, 255] * 8187 + [10, 0]
    assert len(compact({"value": tagged("json", octets)})) == 65536
    assert codec.execute_encode(None, leaf_input("text", "\uffff" * 8187 + "\n")) == {
        "value": tagged("json", octets)}
    over = [255, 255] * 8187 + [100, 0]
    assert len(compact({"value": tagged("json", over)})) == 65537
    assert codec.encode_utf16("\uffff" * 8187 + "d", "little") == over
    rejects(codec.execute_encode, None, leaf_input("text", "\uffff" * 8187 + "d"), code="size_limit")


def test_full_observations_combined_provenance_depth_values_and_detachment():
    request = leaf_input("text", "A\U0001f680")
    original = deepcopy(request)
    result = codec.execute_encode(None, request)
    assert request == original
    request["input"]["value"]["value"] = "changed"
    result["value"]["value"][0] = 0
    assert codec.execute_encode(None, original) == {"value": tagged("json", [65, 0, 61, 216, 128, 222])}
    for operation, kind, value, expected in (
        (codec.execute_encode, "text", "A", tagged("json", [65, 0])),
        (codec.execute_decode, "json", [65, 0], tagged("text", "A")),
    ):
        # Both operands' sources share a single byte budget.
        supplied = leaf_input(kind, value)
        for name in ("input", "byte_order"):
            supplied[name]["sources"] = [{"kind": "state", "ref": {"workspace": "w", "object": "o"},
                                          "revision": "r" * 32000}]
        supplied["byte_order"]["sources"][0]["revision"] += "r" * (65536 - len(compact(supplied)))
        assert len(compact(supplied)) == 65536
        assert operation(None, supplied) == {"value": expected}
        supplied["byte_order"]["sources"][0]["revision"] += "r"
        rejects(operation, None, supplied, code="size_limit")
    # Observe complete metadata, including malformed/unused nested provenance.
    for name in ("input", "byte_order"):
        for bad, code in (({}, "invalid_command"), ("private-payload\ud800", "invalid_utf8")):
            supplied = leaf_input("json", [65, 0])
            supplied[name]["sources"] = [bad]
            rejects(codec.execute_decode, None, supplied, code=code)
        nested = 0
        for _ in range(14):
            nested = [nested]
        supplied = leaf_input("json", [65, 0])
        supplied[name]["sources"] = [nested]
        rejects(codec.execute_decode, None, supplied, code="size_limit")
        supplied[name]["sources"] = [0] * 32768
        assert len(compact(supplied)) > 65536
        rejects(codec.execute_decode, None, supplied, code="size_limit")


def test_malformed_leaf_shapes_and_missing_or_wrong_tagged_order():
    valid = leaf_input("json", [65, 0])
    for supplied in (None, {}, {"input": valid["input"]}, {"byte_order": valid["byte_order"]},
                     {**valid, "run": None}, {**valid, "input": {}},
                     {**valid, "byte_order": {"value": tagged("text", "little")}},
                     {**valid, "byte_order": {"value": tagged("json", "little"), "sources": []}},
                     leaf_input("text", "A")):
        rejects(codec.execute_decode, None, supplied)
    supplied = deepcopy(valid)
    supplied["byte_order"]["value"]["extra"] = True
    rejects(codec.execute_decode, None, supplied)


def test_public_limits_and_preflight_before_bytes_conversion(monkeypatch):
    conversions, budgets = [], []
    real_bytes, real_encode, real_decode = bytes, codec.encode_json, codec.decode_json
    caller = leaf_input("json", [65, 0])

    def convert(value):
        caller["input"]["value"]["value"][0] = 0
        conversions.append(value)
        return real_bytes(value)

    def encode(value, *, limits):
        budgets.append(limits)
        return real_encode(value, limits=limits)

    def decode(value, *, limits):
        budgets.append(limits)
        return real_decode(value, limits=limits)

    monkeypatch.setattr(codec, "bytes", convert, raising=False)
    monkeypatch.setattr(codec, "encode_json", encode)
    monkeypatch.setattr(codec, "decode_json", decode)
    assert codec.execute_decode(None, caller) == {"value": tagged("text", "A")}
    assert conversions == [[65, 0]]
    conversions.clear()
    for octets, code in (([0] * 16386, "size_limit"), ([0] * 16384 + [False], "invalid_command")):
        rejects(codec.decode_utf16, octets, "little", code=code)
        rejects(codec.execute_decode, None, leaf_input("json", octets), code=code)
    request = leaf_input("json", [65, 0])
    request["byte_order"]["sources"] = [{"kind": "state", "ref": {"workspace": "w", "object": "o"},
                                           "revision": "r" * 65536}]
    rejects(codec.execute_decode, None, request, code="size_limit")
    assert conversions == []
    assert budgets and all(limits == Limits(65536, 16, 32768) for limits in budgets)


def test_declarations_match_public_schemas_detach_and_do_no_io(monkeypatch):
    code = {"source": {"workspace": "not-opened", "object": "not-read"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)

    def forbidden(*args, **kwargs):
        pytest.fail("Declaration must not read source")

    for operation in ("encode", "decode"):
        with monkeypatch.context() as guard:
            guard.setattr(Path, "read_bytes", forbidden)
            body = codec.utf16_definition(code, operation)
        assert code == original
        assert body["defaults"] == {}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
            ("input", "in", "value", "one"), ("byte_order", "in", "value", "one"),
            ("run", "in", "action", "one"), ("value", "out", "value", "one")]
        assert body["ports"][2]["type"] == {"type": "null"}
        existing = library.node_definition(code, "encode_text" if operation == "encode" else "decode_text")
        assert body["ports"][0]["type"] == existing["ports"][0]["type"]
        assert body["ports"][-1]["type"] == existing["ports"][-1]["type"]
        assert body["ports"][1]["type"] == text_definition(code)["ports"][0]["type"]
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
        body["ports"][1]["type"]["properties"]["kind"]["const"] = "changed"
        assert body["ports"][0]["type"] == existing["ports"][0]["type"]
        assert body["ports"][-1]["type"] == existing["ports"][-1]["type"]
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        body["implementation"]["code"]["source"]["object"] = "changed"
        assert code == original
        assert codec.utf16_definition(code, operation)["ports"][0]["type"] != body["ports"][0]["type"]
    for operation in (None, [], {}, False, "encode_utf16", "decode_text", "ENCODE", StringSubclass("encode")):
        rejects(codec.utf16_definition, code, operation, code="invalid_declaration")
    for malformed in (None, [], {}, {"source": {"private-payload": []}}, {**code, "entrypoint": "\ud800"}):
        rejects(codec.utf16_definition, malformed, "encode", code="invalid_declaration")


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "UTF-16 protocol"})["refs"]["composition"]
        codes = {"utf16": captured_code(runtime, root, codec),
                 "hex": captured_code(runtime, root, hexadecimal),
                 "text": captured_code(runtime, root, importlib.import_module("plaina.text"))}
        # Verify public capture readback equals actual candidate source bytes.
        for name, code in codes.items():
            observed = runtime.read({"kind": "capture", "capture": code["source"]})
            candidate = ROOT / "src/plaina" / {"utf16": "utf16_nodes.py", "hex": "hex_nodes.py", "text": "text.py"}[name]
            assert observed["value"]["value"].encode("utf-8") == candidate.read_bytes()
        yield runtime, root, codes


def test_installed_editable_hex_composition_retains_both_directions_and_replays(host, tmp_path, monkeypatch):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    sentinel = tmp_path / "effects"
    sentinel.write_bytes(b"unchanged")
    definitions = {
        "text": put(runtime, text_definition(codes["text"])),
        "order": put(runtime, text_definition(codes["text"])),
        "utf16": put(runtime, codec.utf16_definition(codes["utf16"], "encode")),
        "hex": put(runtime, hexadecimal.hex_definition(codes["hex"], "encode")),
        "octets": put(runtime, hexadecimal.hex_definition(codes["hex"], "decode")),
        "plain": put(runtime, codec.utf16_definition(codes["utf16"], "decode")),
        "consumer": put(runtime, text_definition(codes["text"], "join")),
        "sink": sink(runtime, root, codes["hex"], sentinel),
    }
    refs = edit(runtime, root, [add(key, definition,
        {"path": str(sentinel)} if key == "sink" else None,
        {"text": "A\U0001f680"} if key == "text" else {"text": "little"} if key == "order" else None)
        for key, definition in definitions.items()] + [
        connect("text", "utf16"), connect("order", "utf16", "byte_order"), connect("utf16", "hex"),
        connect("hex", "octets"), connect("octets", "plain"), connect("order", "plain", "byte_order"),
        connect("plain", "consumer", "parts"), connect("consumer", "sink")])
    assert occurrence_rows(runtime) == []
    before = rows(runtime)
    for key, value in (("utf16", tagged("json", [65, 0, 61, 216, 128, 222])),
                       ("hex", tagged("text", "41003dd880de")),
                       ("octets", tagged("json", [65, 0, 61, 216, 128, 222])),
                       ("plain", tagged("text", "A\U0001f680")),
                       ("consumer", tagged("text", "A\U0001f680"))):
        assert evaluate(runtime, refs[key])["value"] == value
    assert rows(runtime) == before and sentinel.read_bytes() == b"unchanged"
    states = {key: {"kind": "state", "ref": refs[key],
                   "revision": runtime.inspect(refs[key])["body"]["state_revision"]}
              for key in ("text", "order")}
    graph = runtime.inspect(root)["body"]["graph"]
    retained = []
    for key, expected_input, expected_output in (
        ("utf16", tagged("text", "A\U0001f680"), tagged("json", [65, 0, 61, 216, 128, 222])),
        ("plain", tagged("json", [65, 0, 61, 216, 128, 222]), tagged("text", "A\U0001f680")),
    ):
        args = submission(runtime, refs[key])
        receipt = command(runtime, "execution.submit", args, "retain-" + key)
        assert receipt["disposition"] == "accepted"
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        consumed = execution["inputs"]
        assert consumed["input"]["value"] == expected_input
        assert states["text"] in consumed["input"]["sources"]
        assert consumed["byte_order"]["value"] == tagged("text", "little")
        assert states["order"] in consumed["byte_order"]["sources"]
        assert definition_source(definitions["text"]) in consumed["input"]["sources"]
        assert definition_source(definitions["order"]) in consumed["byte_order"]["sources"]
        saved = runtime.read(output_request(receipt))
        assert saved["value"] == expected_output
        assert definition_source(definitions[key]) in saved["sources"]
        closure = runtime.inspect(execution["closure"])["body"]
        assert closure["nodes"][root["object"]]["definition"]["implementation"] == graph
        for node, operation in (("utf16", "encode"), ("plain", "decode")):
            captured = closure["nodes"][refs[node]["object"]]
            assert captured["instance"]["definition"] == definitions[node]
            assert captured["definition"]["implementation"]["code"] == {
                **codes["utf16"], "entrypoint": "execute_" + operation}
        retained.append((key, args, receipt, execution, saved, closure))
    assert len(occurrence_rows(runtime)) == 2
    change_state(runtime, refs["text"], {"text": "B"})
    change_state(runtime, refs["order"], {"text": "big"})
    after_edit = rows(runtime)
    assert evaluate(runtime, refs["hex"])["value"] == tagged("text", "0042")
    assert evaluate(runtime, refs["consumer"])["value"] == tagged("text", "B")
    for _, _, receipt, _, saved, _ in retained:
        assert runtime.read(output_request(receipt)) == saved
    assert len(occurrence_rows(runtime)) == 2
    assert rows(runtime) == after_edit
    assert runtime.inspect(root)["body"]["graph"] == graph
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        for key, args, receipt, execution, saved, closure in retained:
            assert command(reopened, "execution.submit", args, "retain-" + key) == receipt
            assert reopened.read(output_request(receipt)) == saved
            assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
            assert reopened.inspect(execution["closure"])["body"] == closure
        assert counts == [] and rows(reopened) == before
    assert sentinel.read_bytes() == b"unchanged"


def test_runtime_missing_and_wrong_tag_overrides_refuse_before_admission(host):
    runtime, root, codes = host
    definition = put(runtime, codec.utf16_definition(codes["utf16"], "decode"))
    for index, settings, overrides, expected in (
        (0, {}, {}, "missing_port"),
        (1, {"input": tagged("json", [65, 0])}, {}, "missing_port"),
        (2, {"input": tagged("json", [65, 0]), "byte_order": tagged("json", "little")}, {}, "invalid_result"),
        (3, {}, {"input": tagged("text", "A"), "byte_order": tagged("text", "little")}, "invalid_command"),
        (4, {}, {"input": tagged("json", [65, 0]), "byte_order": tagged("json", "little")}, "invalid_command"),
    ):
        node = edit(runtime, root, [add("target" + str(index), definition, settings)])["target" + str(index)]
        before = source_rows(runtime)
        receipt = runtime.invoke({"id": "refuse-" + str(index), "op": "execution.submit",
                                  "args": submission(runtime, node, overrides)})
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == expected
        assert occurrence_rows(runtime) == [] and source_rows(runtime) == before


def test_byte_order_override_retains_native_failure_and_explicit_big_endian(host, monkeypatch):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    definition = put(runtime, codec.utf16_definition(codes["utf16"], "decode"))
    packet = tagged("json", [254, 255, 0, 65, 216, 61, 222, 128])
    node = edit(runtime, root, [add("decoder", definition, {"input": packet})])["decoder"]
    invalid = submission(runtime, node, {"byte_order": tagged("text", "native")})
    original = command(runtime, "execution.submit", invalid, "native-order")
    assert original["disposition"] == "accepted"
    failed = runtime.inspect(original["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"]["code"] == "invalid_command"
    assert failed["inputs"]["byte_order"]["value"] == tagged("text", "native")
    corrected = submission(runtime, node, {"byte_order": tagged("text", "big")})
    fresh = command(runtime, "execution.submit", corrected, "big-order")
    assert runtime.read(output_request(fresh))["value"] == tagged("text", "\ufeffA\U0001f680")
    assert evaluate(runtime, node)["error"]["code"] == "missing_port"
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert command(reopened, "execution.submit", invalid, "native-order") == original
        assert command(reopened, "execution.submit", corrected, "big-order") == fresh
        assert reopened.inspect(original["refs"]["execution"])["body"] == failed
        assert reopened.read(output_request(fresh))["value"] == tagged("text", "\ufeffA\U0001f680")
        assert counts == [] and rows(reopened) == before


def test_surrogate_failure_remains_original_after_correction_fresh_run_and_reopen(host, monkeypatch):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    producer = put(runtime, text_definition(codes["text"]))
    octets = put(runtime, hexadecimal.hex_definition(codes["hex"], "decode"))
    definition = put(runtime, codec.utf16_definition(codes["utf16"], "decode"))
    refs = edit(runtime, root, [
        add("producer", producer, state={"text": "00d8"}), add("octets", octets),
        add("target", definition, {"byte_order": tagged("text", "little")}),
        connect("producer", "octets"), connect("octets", "target")])
    original = {"kind": "state", "ref": refs["producer"],
                "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]}
    before = rows(runtime)
    assert evaluate(runtime, refs["octets"])["value"] == tagged("json", [0, 216])
    assert evaluate(runtime, refs["target"])["error"]["code"] == "invalid_utf8"
    assert rows(runtime) == before
    args = submission(runtime, refs["target"])
    receipt = command(runtime, "execution.submit", args, "malformed-surrogate")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": "invalid_utf8", "message": "UTF-16 conversion rejected", "refs": [], "evidence": []}
    assert failed["inputs"]["input"]["value"] == tagged("json", [0, 216])
    assert original in failed["inputs"]["input"]["sources"]
    assert definition_source(octets) in failed["inputs"]["input"]["sources"]
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    change_state(runtime, refs["producer"], {"text": "3dd880de"})
    corrected = {**original, "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]}
    assert corrected != original
    assert evaluate(runtime, refs["target"])["value"] == tagged("text", "\U0001f680")
    assert len(occurrence_rows(runtime)) == 1
    fresh = command(runtime, "execution.submit", args, "corrected-surrogate")
    succeeded = runtime.inspect(fresh["refs"]["execution"])["body"]
    assert succeeded["inputs"]["input"]["value"] == tagged("json", [61, 216, 128, 222])
    assert corrected in succeeded["inputs"]["input"]["sources"]
    assert original not in succeeded["inputs"]["input"]["sources"]
    assert runtime.read(output_request(fresh))["value"] == tagged("text", "\U0001f680")
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert reopened.inspect(fresh["refs"]["execution"])["body"] == succeeded
        assert reopened.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert reopened.read(output_request(fresh))["value"] == tagged("text", "\U0001f680")
        assert command(reopened, "execution.submit", args, "malformed-surrogate") == receipt
        assert counts == [] and rows(reopened) == before
        assert len(occurrence_rows(reopened)) == 2


def documented_composition():
    import hashlib
    from pathlib import Path
    import uuid

    from plaina.runtime import open_workspace
    from plaina.definitions import text_definition
    from plaina.utf16_nodes import utf16_definition
    from plaina.hex_nodes import hex_definition
    import plaina.utf16_nodes as utf16
    import plaina.hex_nodes as hexadecimal
    import plaina.text as text_module

    workspace_path = Path.cwd() / "protocol"
    with open_workspace(workspace_path) as runtime:
        def invoke(operation, arguments, identity=None):
            receipt = runtime.invoke({"id": identity or uuid.uuid4().hex,
                                      "op": operation, "args": arguments})
            assert receipt["error"] is None, receipt
            return receipt

        root = invoke("composition.create", {"name": "Protocol text"})["refs"]["composition"]
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None, "Run from an installed wheel"

        def code(module):
            path = Path(module.__file__).resolve()
            file = invoke("file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
            capture = invoke("source.capture", {"file": file})["refs"]["capture"]
            return {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "artifact_sha256": artifact, "entrypoint": "unused"}

        text_code, utf16_code, hex_code = code(text_module), code(utf16), code(hexadecimal)
        bodies = {
            "text": text_definition(text_code),
            "order": text_definition(text_code),
            "encode": utf16_definition(utf16_code, "encode"),
            "hex": hex_definition(hex_code, "encode"),
            "octets": hex_definition(hex_code, "decode"),
            "decode": utf16_definition(utf16_code, "decode"),
            "consumer": text_definition(text_code, "join"),
        }
        edits = []
        for key, body in bodies.items():
            ref = invoke("definition.put", {"body": body})["refs"]["definition"]
            child = {"key": key, "definition": {"ref": ref,
                     "revision": runtime.inspect(ref)["revision"]}, "settings": {}}
            if key in {"text", "order"}:
                child["initial_state"] = {"text": "little" if key == "order" else "A\U0001f680"}
            edits.append({"kind": "add", "child": child})
        for source, target, port in [
            ("text", "encode", "input"), ("order", "encode", "byte_order"),
            ("encode", "hex", "input"), ("hex", "octets", "input"),
            ("octets", "decode", "input"), ("order", "decode", "byte_order"),
            ("decode", "consumer", "parts"),
        ]:
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
        refs = invoke("graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
        assert runtime.evaluate({"node": refs["hex"], "port": "value"})["value"] == {
            "kind": "text", "value": "41003dd880de"}
        assert runtime.evaluate({"node": refs["consumer"], "port": "value"})["value"] == {
            "kind": "text", "value": "A\U0001f680"}
        retained = {}
        for key in ("encode", "decode"):
            args = {"target": {"node": refs[key], "port": "run"},
                    "expected_definition": runtime.inspect(refs[key])["body"]["definition"]["revision"],
                    "inputs": {}, "parent": None}
            receipt = invoke("execution.submit", args, "retain-" + key)
            retained[key] = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                             "port": "value"}
        assert runtime.read(retained["encode"])["value"] == {
            "kind": "json", "value": [65, 0, 61, 216, 128, 222]}
        assert runtime.read(retained["decode"])["value"] == {"kind": "text", "value": "A\U0001f680"}

    with open_workspace(workspace_path) as reopened:
        assert reopened.read(retained["decode"])["value"] == {"kind": "text", "value": "A\U0001f680"}


def test_documented_public_composition(tmp_path, monkeypatch):
    guide = ROOT / "docs/utf16-nodes.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    assert example == dedent(inspect.getsource(documented_composition).split("\n", 1)[1])
    monkeypatch.chdir(tmp_path)
    documented_composition()
