"""Literal codec oracles and installed retained-source workspace compositions.

Run this file as a script with a fresh scratch directory to build/install the
candidate, then run pytest with the printed target directory on PYTHONPATH.
"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid


ROOT = Path(__file__).resolve().parents[1]


def install_candidate(scratch):
    """Build a copied candidate and install only into task-owned directories."""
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
    installed = target / "plaina/bzip2_nodes.py"
    candidate = ROOT / "src/plaina/bzip2_nodes.py"
    assert installed.read_bytes() == candidate.read_bytes()
    evidence = {"wheel": str(wheel), "target": str(target),
                "artifact_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "module_sha256": hashlib.sha256(installed.read_bytes()).hexdigest()}
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps(evidence, indent=2))
    return target


if __name__ == "__main__":
    install_candidate(sys.argv[1])
    raise SystemExit


import base64
from copy import deepcopy
import bz2
import importlib
import inspect
import random
from textwrap import dedent
import tracemalloc
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
import plaina.base64_nodes as base64_nodes
from plaina.definitions import text_definition
import plaina.bzip2_nodes as codec
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits
from plaina.sources import FileStore

# Existing real FileStore/Runtime fixture operations; no validation or persistence
# is replaced. Import helpers explicitly so unrelated tests are not collected.
from test_base64_nodes import (
    add, authored, captured_code, change_state, command, compact, connect,
    count_evaluations, definition_source, edit, evaluate, occurrence_rows,
    output_request, put, rows, sink, source_rows, state_producer, submission, tagged,
)


# Fixed protocol streams, independent of the product compressor.
HELLO = bytes.fromhex("425a68363141592653591931653d00000081000244a000219a68334d07338bb9229c28480c98b29e80")
EMPTY = bytes.fromhex("425a683617724538509000000000")


def rejects(function, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        function(value)
    assert caught.value.error["code"] == code
    assert caught.value.error["refs"] == caught.value.error["evidence"] == []
    assert "private-payload" not in str(caught.value.error)


def leaf_input(octets, sources=None):
    return {"input": {"value": tagged("json", octets), "sources": sources or []}}


def independent_member(data, level=6):
    """Supply fixtures through the separate incremental compressor API."""
    compressor = bz2.BZ2Compressor(level)
    return list(compressor.compress(data) + compressor.flush())


def independent_decode(data):
    decoder = bz2.BZ2Decompressor()
    result = decoder.decompress(data, max_length=16385)
    assert decoder.eof and decoder.unused_data == b""
    return result


def test_fixed_vectors_empty_streams_and_independent_readback(monkeypatch):
    assert independent_decode(HELLO) == b"hello"
    assert codec.decompress_octets(list(HELLO)) == [104, 101, 108, 108, 111]
    assert codec.decompress_octets(list(EMPTY)) == []
    rejects(codec.decompress_octets, [])
    compressions = []
    real_compress = bz2.compress

    def compress(data, *, compresslevel):
        compressions.append(compresslevel)
        return real_compress(data, compresslevel=compresslevel)

    monkeypatch.setattr(bz2, "compress", compress)
    for data in [b"hello", b"", b"\x00\xff\x10\r\n"]:
        supplied = list(data)
        before = supplied.copy()
        first = codec.compress_octets(supplied)
        assert type(first) is list and all(type(value) is int for value in first)
        assert first == codec.compress_octets(supplied)
        assert supplied == before
        stream = bytes(first)
        assert stream[:4] == b"BZh6"
        assert independent_decode(stream) == data
        first.append(17)
        assert codec.decompress_octets(list(stream)) == before
    assert compressions == [6] * 6
    for level in range(1, 10):
        supplied = independent_member(b"hello", level)
        assert bytes(supplied[:4]) == b"BZh" + str(level).encode("ascii")
        assert codec.decompress_octets(supplied) == list(b"hello")


def test_complete_headers_blocks_trailers_and_single_stream_policy():
    for length in range(len(HELLO)):
        rejects(codec.decompress_octets, list(HELLO[:length]))
    rejects(codec.decompress_octets, list(HELLO[:3] + b"0" + HELLO[4:]))
    for position in [0, 4, 10, 20, -5]:
        damaged = bytearray(HELLO)
        damaged[position] ^= 1
        rejects(codec.decompress_octets, list(damaged))
    # Every possible single trailing octet, including NUL, is refused.
    for suffix in [bytes([value]) for value in range(256)] + [b"private-payload", EMPTY, HELLO]:
        rejects(codec.decompress_octets, list(HELLO + suffix))
        rejects(codec.decompress_octets, list(EMPTY + suffix))


def test_complete_builtin_octets_precede_conversion(monkeypatch):
    class ListSubclass(list):
        pass

    class IntSubclass(int):
        pass

    def forbidden(*args, **kwargs):
        pytest.fail("Invalid complete input reached byte conversion")

    monkeypatch.setattr(codec, "bytes", forbidden, raising=False)
    invalid = [None, False, "private-payload", b"hello", (0,), ListSubclass([0]),
               [0, True], [0, IntSubclass(1)], [0, -1], [0, 256], [0, 1.0],
               [0, {}], [0, "\ud800"], [0] * 16384 + [True], list(EMPTY) + [False]]
    for function in [codec.compress_octets, codec.decompress_octets]:
        for value in invalid:
            rejects(function, value)
        rejects(function, [0] * 16385, "size_limit")


def test_raw_input_output_and_compact_json_boundaries():
    assert independent_decode(bytes(codec.compress_octets([0] * 16384))) == b"\x00" * 16384
    rejects(codec.compress_octets, [0] * 16385, "size_limit")
    assert codec.decompress_octets(independent_member(b"\x00" * 16384)) == [0] * 16384
    rejects(codec.decompress_octets, independent_member(b"\x00" * 16385), "size_limit")
    # Exact compressed input count reaches protocol validation, not a count error.
    rejects(codec.decompress_octets, [0] * 16384)
    rejects(codec.decompress_octets, [0] * 16385, "size_limit")
    exact_input = [255] * 16383 + [10]
    assert len(compact(exact_input)) == 65536
    assert independent_decode(bytes(codec.compress_octets(exact_input))) == bytes(exact_input)
    excessive = [255] * 16383 + [100]
    assert len(compact(excessive)) == 65537
    for function in [codec.compress_octets, codec.decompress_octets]:
        rejects(function, excessive, "size_limit")
    exact_output = [255] * 16377 + [10]
    assert len(compact(tagged("json", exact_output))) == 65536
    assert codec.decompress_octets(independent_member(bytes(exact_output))) == exact_output
    excessive_output = [255] * 16377 + [100]
    assert len(compact(tagged("json", excessive_output))) == 65537
    rejects(codec.decompress_octets, independent_member(bytes(excessive_output)), "size_limit")
    # Incompressible supplied data fit the raw request but bzip2 framing crosses
    # the raw result ceiling. The independently generated member establishes it.
    noise = random.Random(228).randbytes(16384)
    assert len(independent_member(noise)) > 16384
    rejects(codec.compress_octets, list(noise), "size_limit")
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_bomb_allocation_ceiling_uses_real_streaming_decoder(monkeypatch):
    bomb = independent_member(b"x" * (8 * 1024 * 1024))
    assert len(bomb) < 16384
    real_decoder = bz2.BZ2Decompressor
    calls = []

    class Decoder:
        def __init__(self, *args, **kwargs):
            self.actual = real_decoder(*args, **kwargs)

        def decompress(self, data, max_length=-1):
            assert 0 < max_length <= 16385, "Unbounded expansion request"
            result = self.actual.decompress(data, max_length)
            calls.append((max_length, len(result)))
            return result

        def __getattr__(self, name):
            assert name != "flush", "No unbounded expanded read is permitted"
            return getattr(self.actual, name)

    monkeypatch.setattr(bz2, "BZ2Decompressor", Decoder)
    tracemalloc.start()
    try:
        rejects(codec.decompress_octets, bomb, "size_limit")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert calls == [(16385, 16385)]
    assert peak < 2 * 1024 * 1024  # the 8 MiB expanded body was never allocated


def test_complete_leaf_request_result_and_source_budgets(monkeypatch):
    boundaries = []
    real_encode = codec.encode_json

    def encode(value, *, limits):
        boundaries.append(limits)
        return real_encode(value, limits=limits)

    monkeypatch.setattr(codec, "encode_json", encode)
    exact = leaf_input([255] * 16369 + [0])
    assert len(compact(exact)) == 65536
    assert independent_decode(bytes(codec.execute_compress(None, exact)["value"]["value"])) == bytes(
        exact["input"]["value"]["value"])
    over = leaf_input([255] * 16369 + [10])
    assert len(compact(over)) == 65537
    rejects(lambda value: codec.execute_compress(None, value), over, "size_limit")
    result = [255] * 16374 + [10, 0]
    assert len(compact({"value": tagged("json", result)})) == 65536
    assert codec.execute_decompress(None, leaf_input(independent_member(bytes(result)))) == {
        "value": tagged("json", result)}
    too_big = [255] * 16374 + [100, 0]
    assert len(compact({"value": tagged("json", too_big)})) == 65537
    supplied = independent_member(bytes(too_big))
    assert codec.decompress_octets(supplied) == too_big
    rejects(lambda value: codec.execute_decompress(None, value), leaf_input(supplied), "size_limit")
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    request = leaf_input(list(HELLO), [source])
    source["revision"] += "r" * (65536 - len(compact(request)))
    assert len(compact(request)) == 65536
    assert codec.execute_decompress(None, request) == {"value": tagged("json", list(b"hello"))}
    source["revision"] += "r"
    rejects(lambda value: codec.execute_decompress(None, value), request, "size_limit")
    small_source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    rejects(lambda value: codec.execute_decompress(None, value),
            leaf_input(list(HELLO), [small_source] * 3000), "size_limit")
    nested = []
    for _ in range(16):
        nested = [nested]
    rejects(lambda value: codec.execute_decompress(None, value), leaf_input(list(HELLO), nested), "size_limit")
    assert boundaries and all(value == Limits(65536, 16, 32768) for value in boundaries)


def test_leaf_envelopes_and_detachment():
    request = leaf_input(list(HELLO))
    before = deepcopy(request)
    result = codec.execute_decompress(None, request)
    assert request == before
    request["input"]["value"]["value"][0] = 0
    assert result == {"value": tagged("json", list(b"hello"))}
    result["value"]["value"][0] = 0
    assert codec.execute_decompress(None, before) == {"value": tagged("json", list(b"hello"))}
    invalid = [None, {}, {"input": {}}, {"input": {"value": tagged("json", [])}},
               {"input": {"value": tagged("text", "private-payload"), "sources": []}},
               leaf_input([0, True]), leaf_input([], [{}]),
               {"input": {"value": tagged("json", []), "sources": [], "extra": 0}},
               {"input": {"value": {**tagged("json", []), "extra": 0}, "sources": []}}]
    for function in [codec.execute_compress, codec.execute_decompress]:
        for value in invalid:
            rejects(lambda request: function(None, request), value)


def test_complete_metadata_validation_and_public_value_count_boundary():
    cyclic = []
    cyclic.append(cyclic)
    for bad in [cyclic, [object()], [float("nan")], [float("inf")]]:
        for function in [codec.execute_compress, codec.execute_decompress]:
            rejects(lambda value: function(None, value), leaf_input(list(HELLO), bad))
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "\ud800"}
    for function in [codec.execute_compress, codec.execute_decompress]:
        rejects(lambda value: function(None, value), leaf_input(list(HELLO), [source]), "invalid_utf8")
    # Isolate the shared bounded-detachment boundary: actual Observation sources
    # require structured records and therefore reach the byte budget earlier.
    assert codec._copy([0] * 32767) == [0] * 32767  # list plus members = 32768
    rejects(codec._copy, [0] * 32768, "size_limit")


@pytest.mark.parametrize("execute,octets,expected", [
    (codec.execute_compress, list(b"hello"), independent_member(b"hello")),
    (codec.execute_decompress, independent_member(b"hello", level=1), list(b"hello")),
])
def test_capture_selection_decimal_limit(execute, octets, expected):
    digits = sys.get_int_max_str_digits()
    assert digits > 0
    source = {"kind": "capture", "ref": {"workspace": "w", "object": "o"}, "revision": "r",
              "selection": {"start": 0, "end": 10 ** (digits - 1)}}
    request = leaf_input(octets, [source])
    assert execute(None, request) == {"value": tagged("json", expected)}
    source["selection"]["end"] = 10 ** digits
    rejects(lambda value: execute(None, value), request, "size_limit")
    assert sys.get_int_max_str_digits() == digits


@pytest.mark.parametrize("operation", ["compress", "decompress"])
def test_detached_declarations_match_existing_octet_ports(operation, monkeypatch):
    code = {"source": {"workspace": "not-opened", "object": "not-read"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}

    def forbidden(*args, **kwargs):
        pytest.fail("Declaration construction must not read source")

    with monkeypatch.context() as guard:
        guard.setattr(Path, "read_bytes", forbidden)
        body = codec.bzip2_definition(code, operation)
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
        ("input", "in", "value", "one"), ("run", "in", "action", "one"), ("value", "out", "value", "one")]
    assert body["ports"][1]["type"] == {"type": "null"}
    octets = base64_nodes.base64_definition(code, "encode")["ports"][0]["type"]
    assert body["ports"][0]["type"] == body["ports"][-1]["type"] == octets
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
    body["implementation"]["code"]["source"]["object"] = "mutated"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "mutated"
    assert code["source"]["object"] == "not-read"
    assert body["ports"][-1]["type"] == octets
    assert codec.bzip2_definition(code, operation)["ports"][0]["type"] == octets


def test_invalid_factory_arguments_are_payload_free():
    for operation in [None, [], False, "encode", "DECOMPRESS"]:
        rejects(lambda value: codec.bzip2_definition({}, value), operation, "invalid_declaration")
    cycle = []
    cycle.append(cycle)
    for code in [None, [], {}, cycle, {"source": {"private-payload": []}}, {"entrypoint": "\ud800"}]:
        rejects(lambda value: codec.bzip2_definition(value, "compress"), code, "invalid_declaration")


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Bzip2 protocol"})["refs"]["composition"]
        modules = {"codec": codec, "base64": base64_nodes, "library": library,
                   "text": importlib.import_module("plaina.text")}
        codes = {name: captured_code(runtime, root, module) for name, module in modules.items()}
        installed = Path(codec.__file__).resolve()
        receipt = json.loads((installed.parent.parent / "plaina-0.1.0.dist-info/direct_url.json").read_text())
        wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
        assert runtime.describe()["artifact_sha256"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
        assert codes["codec"]["sha256"] == hashlib.sha256(installed.read_bytes()).hexdigest()
        yield runtime, root, codes


def test_request_body_composition_retains_exact_evidence_and_reopens(host, tmp_path, monkeypatch):
    runtime, root, codes = host
    path = runtime.workspace.path
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"idle")
    definitions = {
        "text": put(runtime, text_definition(codes["text"])),
        "utf8": put(runtime, library.node_definition(codes["library"], "encode_text")),
        "bzip2": put(runtime, codec.bzip2_definition(codes["codec"], "compress")),
        "base64": put(runtime, base64_nodes.base64_definition(codes["base64"], "encode")),
        "unbase64": put(runtime, base64_nodes.base64_definition(codes["base64"], "decode")),
        "unbzip2": put(runtime, codec.bzip2_definition(codes["codec"], "decompress")),
        "decoded": put(runtime, library.node_definition(codes["library"], "decode_text")),
        "sink": sink(runtime, root, codes["base64"], sentinel)}
    refs = edit(runtime, root, [add(key, definition,
        {"path": str(sentinel)} if key == "sink" else None,
        {"text": "hello"} if key == "text" else None)
        for key, definition in definitions.items()] + [connect(a, b) for a, b in [
            ("text", "utf8"), ("utf8", "bzip2"), ("bzip2", "base64"), ("base64", "sink"),
            ("base64", "unbase64"), ("unbase64", "unbzip2"), ("unbzip2", "decoded")]])
    assert occurrence_rows(runtime) == []
    before = rows(runtime)
    state = {"kind": "state", "ref": refs["text"],
             "revision": runtime.inspect(refs["text"])["body"]["state_revision"]}
    compressed = evaluate(runtime, refs["bzip2"])
    assert independent_decode(bytes(compressed["value"]["value"])) == b"hello"
    assert compressed["sources"] == [state] + [definition_source(definitions[k]) for k in ["text", "utf8", "bzip2"]]
    transport = evaluate(runtime, refs["base64"])
    assert independent_decode(base64.b64decode(transport["value"]["value"], validate=True)) == b"hello"
    assert evaluate(runtime, refs["decoded"])["value"] == tagged("text", "hello")
    assert rows(runtime) == before and sentinel.read_bytes() == b"idle"
    sources_before = source_rows(runtime)
    counts = count_evaluations(monkeypatch, runtime)
    args = submission(runtime, refs["bzip2"])
    receipt = command(runtime, "execution.submit", args, "bzip2-request")
    assert [name for _, name in counts] == ["plaina.text:text", "execute_encode_text", "execute_compress"]
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    consumed = {"input": {"value": tagged("json", list(b"hello")),
        "sources": [state, definition_source(definitions["text"]), definition_source(definitions["utf8"])]}}
    assert execution["status"] == "succeeded" and execution["inputs"] == consumed
    closure = runtime.inspect(execution["closure"])["body"]["nodes"]
    for key, module, entry in [("text", "text", "plaina.text:text"),
                               ("utf8", "library", "execute_encode_text"), ("bzip2", "codec", "execute_compress")]:
        assert closure[refs[key]["object"]]["definition"]["implementation"]["code"] == {
            **codes[module], "entrypoint": entry}
    assert execution["definition"] == definitions["bzip2"]
    topology = runtime.inspect(root)["body"]
    assert closure[root["object"]]["instance"]["definition"] == topology["definition"]
    assert closure[root["object"]]["definition"]["implementation"] == topology["graph"]
    saved = runtime.read(output_request(receipt))
    assert saved == compressed
    decode_args = submission(runtime, refs["unbzip2"])
    decoded_receipt = command(runtime, "execution.submit", decode_args, "bzip2-decode")
    decoded_saved = runtime.read(output_request(decoded_receipt))
    decoded_evidence = runtime.inspect(decoded_receipt["refs"]["execution"])["body"]
    assert decoded_saved["value"] == tagged("json", list(b"hello"))
    assert decoded_evidence["definition"] == definitions["unbzip2"]
    assert decoded_evidence["inputs"] == {"input": {
        "value": compressed["value"], "sources": transport["sources"] + [
            definition_source(definitions["unbase64"])]}}
    decoded_closure = runtime.inspect(decoded_evidence["closure"])["body"]["nodes"]
    assert decoded_closure == closure
    assert decoded_closure[refs["unbzip2"]["object"]]["definition"]["implementation"]["code"] == {
        **codes["codec"], "entrypoint": "execute_decompress"}
    assert len(occurrence_rows(runtime)) == 2 and source_rows(runtime) == sources_before
    change_state(runtime, refs["text"], {"text": "caf\u00e9 / \u6771\u4eac\r\nnext\r\n"})
    before = rows(runtime)
    assert independent_decode(bytes(evaluate(runtime, refs["bzip2"])["value"]["value"])) == "caf\u00e9 / \u6771\u4eac\r\nnext\r\n".encode("utf-8")
    revised_transport = evaluate(runtime, refs["base64"])["value"]["value"]
    assert independent_decode(base64.b64decode(revised_transport, validate=True)) == (
        "caf\u00e9 / \u6771\u4eac\r\nnext\r\n".encode("utf-8"))
    assert evaluate(runtime, refs["decoded"])["value"] == tagged("text", "caf\u00e9 / \u6771\u4eac\r\nnext\r\n")
    assert rows(runtime) == before and len(occurrence_rows(runtime)) == 2
    counts.clear()
    assert command(runtime, "execution.submit", args, "bzip2-request") == receipt
    assert runtime.read(output_request(receipt)) == saved and counts == []
    conflict = runtime.invoke({"id": "bzip2-request", "op": "execution.submit",
        "args": submission(runtime, refs["base64"])})
    assert conflict["error"]["code"] == "command_conflict"
    fresh = command(runtime, "execution.submit", args, "bzip2-revised-request")
    changed = runtime.read(output_request(fresh))
    assert changed != saved and independent_decode(bytes(changed["value"]["value"])) == "caf\u00e9 / \u6771\u4eac\r\nnext\r\n".encode("utf-8")
    runtime.close()
    with open_workspace(path) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.read(output_request(receipt)) == saved
        assert reopened.read(output_request(fresh)) == changed
        assert reopened.read(output_request(decoded_receipt)) == decoded_saved
        assert reopened.inspect(decoded_receipt["refs"]["execution"])["body"] == decoded_evidence
        assert command(reopened, "execution.submit", decode_args, "bzip2-decode") == decoded_receipt
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        assert command(reopened, "execution.submit", args, "bzip2-request") == receipt
        assert counts == [] and rows(reopened) == before
        assert len(occurrence_rows(reopened)) == 3 and source_rows(reopened) == sources_before
    assert sentinel.read_bytes() == b"idle"


def octet_sink(runtime, root, code, path):
    body = codec.bzip2_definition(code, "decompress")
    body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    return authored(runtime, root, '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(b"UNEXPECTED EFFECT")
    return {"value": inputs["input"]}
''', body)


@pytest.mark.parametrize("bad,error", [
    (list(HELLO[:-5] + b"\x00" * 5), "invalid_command"),
    (independent_member(b"x" * 16385), "size_limit"),
])
def test_supplied_response_failure_correction_and_retention_across_reopen(host, tmp_path, monkeypatch, bad, error):
    runtime, root, codes = host
    path = runtime.workspace.path
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"idle")
    body = codec.bzip2_definition(codes["codec"], "decompress")
    producer = state_producer(runtime, root, codes["base64"], body["ports"][0]["type"], tagged("json", bad))
    definitions = {"producer": producer, "bzip2": put(runtime, body),
        "text": put(runtime, library.node_definition(codes["library"], "decode_text")),
        "sink": octet_sink(runtime, root, codes["codec"], sentinel)}
    refs = edit(runtime, root, [add(key, definition, {"path": str(sentinel)} if key == "sink" else None)
        for key, definition in definitions.items()] + [connect("producer", "bzip2"),
        connect("bzip2", "text"), connect("bzip2", "sink")])
    before = rows(runtime)
    assert evaluate(runtime, refs["bzip2"])["error"]["code"] == error
    assert rows(runtime) == before and occurrence_rows(runtime) == []
    consumed = {"input": {"value": tagged("json", bad), "sources": [
        {"kind": "state", "ref": refs["producer"],
         "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]}, definition_source(producer)]}}
    args = submission(runtime, refs["bzip2"])
    receipt = command(runtime, "execution.submit", args, "failed-response")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"]["code"] == error and failed["inputs"] == consumed
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    sources_before = source_rows(runtime)
    runtime.close()
    with open_workspace(path) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert command(reopened, "execution.submit", args, "failed-response") == receipt
        assert reopened.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert counts == [] and rows(reopened) == before
        conflict = reopened.invoke({"id": "failed-response", "op": "execution.submit",
            "args": submission(reopened, refs["bzip2"], {"input": tagged("json", list(HELLO))})})
        assert conflict["error"]["code"] == "command_conflict"
        assert counts == [] and rows(reopened) == before
        change_state(reopened, refs["producer"], {"data": tagged("json", list(HELLO))})
        assert len(occurrence_rows(reopened)) == 1
        before = rows(reopened)
        assert evaluate(reopened, refs["text"])["value"] == tagged("text", "hello")
        assert rows(reopened) == before
        fresh = command(reopened, "execution.submit", args, "corrected-response")
        saved = reopened.read(output_request(fresh))
        assert saved["value"] == tagged("json", list(b"hello"))
        assert saved["sources"][-1] == definition_source(definitions["bzip2"])
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
    with open_workspace(path) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.read(output_request(fresh)) == saved
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert command(reopened, "execution.submit", args, "corrected-response") == fresh
        assert counts == [] and rows(reopened) == before
        assert len(occurrence_rows(reopened)) == 2 and source_rows(reopened) == sources_before
    assert sentinel.read_bytes() == b"idle"


def test_runtime_refuses_missing_wrong_tags_and_invalid_later_octets_before_admission(host):
    runtime, root, codes = host
    definitions = {operation: put(runtime, codec.bzip2_definition(codes["codec"], operation))
                   for operation in ["compress", "decompress"]}
    for operation, definition in definitions.items():
        for settings, inputs, error in [({}, {}, "missing_port"),
                ({"input": tagged("text", "private-payload")}, {}, "invalid_result"),
                ({}, {"input": tagged("text", "private-payload")}, "invalid_command"),
                ({"input": tagged("json", [0, True])}, {}, "invalid_result"),
                ({"input": tagged("json", [0, 256])}, {}, "invalid_result")]:
            key = "target-" + uuid.uuid4().hex
            target = edit(runtime, root, [add(key, definition, settings)])[key]
            before = source_rows(runtime)
            refused = runtime.invoke({"id": uuid.uuid4().hex, "op": "execution.submit",
                "args": submission(runtime, target, inputs)})
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == error
            assert "private-payload" not in str(refused)
            assert occurrence_rows(runtime) == [] and source_rows(runtime) == before


def test_real_source_and_installed_artifact_mismatches_refuse(host):
    runtime, _, codes = host
    body = codec.bzip2_definition(codes["codec"], "decompress")
    put(runtime, body)
    for damage, error in [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version"),
                          ("source", "capture_missing")]:
        damaged = deepcopy(body)
        damaged["implementation"]["code"][damage] = (
            {**codes["codec"]["source"], "object": "missing-capture"} if damage == "source" else "0" * 64)
        before = source_rows(runtime)
        refused = runtime.invoke({"id": uuid.uuid4().hex, "op": "definition.put", "args": {"body": damaged}})
        assert refused["error"]["code"] == error and refused["refs"] == {}
        assert occurrence_rows(runtime) == [] and source_rows(runtime) == before


def test_retained_external_supply_never_replays_the_producer(host, tmp_path, monkeypatch):
    runtime, root, codes = host
    path = runtime.workspace.path
    calls = tmp_path / "producer-calls"
    body = codec.bzip2_definition(codes["codec"], "decompress")
    body["ports"] = body["ports"][1:]  # explicit run and octet value, no input
    body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    supplier = authored(runtime, root, '''from pathlib import Path
def execute(context, inputs):
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    with Path(settings["calls"]).open("ab") as stream:
        stream.write(b"produced once\\n")
    return {"value": {"kind": "json", "value": settings["response"]}}
''', body)
    decoder = put(runtime, codec.bzip2_definition(codes["codec"], "decompress"))
    refs = edit(runtime, root, [add("external", supplier, {"calls": str(calls), "response": list(HELLO)}),
        add("bzip2", decoder), connect("external", "bzip2")])
    assert evaluate(runtime, refs["bzip2"])["error"]["code"] == "activation_required"
    assert occurrence_rows(runtime) == [] and not calls.exists()
    supplied = command(runtime, "execution.submit", submission(runtime, refs["external"]), "supply-response")
    response = runtime.read(output_request(supplied))
    assert response["value"] == tagged("json", list(HELLO))
    # Explicitly supplying retained octets bypasses current-value resolution of
    # the effectful producer; it does not create an implicit producer activation.
    args = submission(runtime, refs["bzip2"], {"input": response["value"]})
    receipt = command(runtime, "execution.submit", args, "inspect-supplied-response")
    saved = runtime.read(output_request(receipt))
    assert saved["value"] == tagged("json", list(b"hello"))
    evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert evidence["inputs"] == {"input": {"value": response["value"], "sources": []}}
    runtime.close()
    with open_workspace(path) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.read(output_request(supplied)) == response
        assert reopened.read(output_request(receipt)) == saved
        assert command(reopened, "execution.submit", args, "inspect-supplied-response") == receipt
        assert counts == [] and rows(reopened) == before
        fresh = command(reopened, "execution.submit", args, "inspect-supplied-again")
        assert reopened.read(output_request(fresh)) == saved
        assert [entry for _, entry in counts] == ["execute_decompress"]
        assert len(occurrence_rows(reopened)) == 3
    assert calls.read_bytes() == b"produced once\n"


def _helper_example():
    import bz2
    from plaina.bzip2_nodes import compress_octets, decompress_octets

    hello = list(bytes.fromhex(
        "425a68363141592653591931653d00000081000244a000219a68334d07338bb9229c28480c98b29e80"))
    assert decompress_octets(hello) == [104, 101, 108, 108, 111]
    compressed = compress_octets([104, 101, 108, 108, 111])
    decoder = bz2.BZ2Decompressor()
    assert decoder.decompress(bytes(compressed), max_length=16385) == b"hello"
    assert decoder.eof and not decoder.unused_data
    assert compress_octets([104, 101, 108, 108, 111]) == compressed
    assert compress_octets([]) and decompress_octets(compress_octets([])) == []


def _composition_example():
    import hashlib
    import importlib
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from uuid import uuid4

    from plaina.definitions import text_definition
    from plaina.runtime import open_workspace
    import plaina.base64_nodes as base64
    import plaina.bzip2_nodes as bzip2
    import plaina.node_library as library

    with TemporaryDirectory() as scratch:
        path = Path(scratch) / "workspace"
        with open_workspace(path) as runtime:
            def command(op, args, identity=None):
                receipt = runtime.invoke({"id": identity or uuid4().hex, "op": op, "args": args})
                assert receipt["error"] is None, receipt
                return receipt

            root = command("composition.create", {"name": "Bzip2 transport"})["refs"]["composition"]

            def code(module):
                source = Path(module.__file__).resolve()
                file = command("file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
                capture = command("source.capture", {"file": file})["refs"]["capture"]
                return {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                        "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}

            text_code = code(importlib.import_module("plaina.text"))
            library_code, bzip2_code, base64_code = code(library), code(bzip2), code(base64)
            bodies = {
                "text": text_definition(text_code),
                "utf8": library.node_definition(library_code, "encode_text"),
                "compress": bzip2.bzip2_definition(bzip2_code, "compress"),
                "encode64": base64.base64_definition(base64_code, "encode"),
                "decode64": base64.base64_definition(base64_code, "decode"),
                "decompress": bzip2.bzip2_definition(bzip2_code, "decompress"),
                "decoded": library.node_definition(library_code, "decode_text"),
            }
            definitions, edits = {}, []
            for key, body in bodies.items():
                ref = command("definition.put", {"body": body})["refs"]["definition"]
                definitions[key] = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
                child = {"key": key, "definition": definitions[key], "settings": {}}
                if key == "text":
                    child["initial_state"] = {"text": "hello"}
                edits.append({"kind": "add", "child": child})
            keys = list(bodies)
            for source, target in zip(keys, keys[1:]):
                edits.append({"kind": "connect", "binding": {
                    "source": {"child": source, "port": "value"},
                    "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}})
            refs = command("graph.edit", {"composition": root,
                "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
            assert runtime.evaluate({"node": refs["decoded"], "port": "value"})["value"] == {
                "kind": "text", "value": "hello"}

            args = {"target": {"node": refs["decompress"], "port": "run"},
                    "expected_definition": definitions["decompress"]["revision"], "inputs": {}, "parent": None}
            receipt = command("execution.submit", args, "retain-decoded-1")
            execution = receipt["refs"]["execution"]
            assert runtime.inspect(execution)["body"]["status"] == "succeeded"
            request = {"kind": "execution_output", "execution": execution, "port": "value"}
            saved = runtime.read(request)
            assert saved["value"] == {"kind": "json", "value": [104,101,108,108,111]}
        with open_workspace(path) as reopened:
            assert reopened.read(request) == saved
            assert reopened.invoke({"id": "retain-decoded-1", "op": "execution.submit", "args": args}) == receipt


def test_documented_helper_example():
    guide = ROOT / "docs/bzip2-nodes.md"
    examples = guide.read_text(encoding="utf-8").split("```python\n")[1:]
    assert len(examples) == 2
    for example, function in zip(examples, (_helper_example, _composition_example), strict=True):
        source, fence, _ = example.partition("```")
        assert fence
        assert source == dedent(inspect.getsource(function).split("\n", 1)[1])
    _helper_example()
    _composition_example()
