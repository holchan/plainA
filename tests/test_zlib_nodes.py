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
    for name in ("pyproject.toml", "README.md", "LICENSE"):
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
    installed = target / "plaina/zlib_nodes.py"
    candidate = ROOT / "src/plaina/zlib_nodes.py"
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


from copy import deepcopy
import gzip
import importlib
import random
import tracemalloc
from urllib.parse import urlsplit
from urllib.request import url2pathname
from zipfile import ZipFile
import zlib

import pytest

from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
from plaina.definitions import text_definition
import plaina.hex_nodes as hex_nodes
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits
from plaina.sources import FileStore
import plaina.zlib_nodes as codec

# Real FileStore/Runtime operations shared with the other protocol codec tests.
# These helpers do not replace persistence, graph validation or source loading.
from test_base64_nodes import (
    add, captured_code, change_state, command, compact, connect,
    count_evaluations, definition_source, edit, evaluate, occurrence_rows,
    output_request, put, rows, source_rows, submission, tagged,
)
from test_hex_nodes import sink


EMPTY = [120, 156, 3, 0, 0, 0, 0, 1]
ABC = [120, 156, 75, 76, 74, 6, 0, 2, 77, 1, 39]


def rejects(function, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        function(value)
    assert caught.value.error["code"] == code
    assert caught.value.error["refs"] == caught.value.error["evidence"] == []
    assert "private-payload" not in str(caught.value.error)
    if code != "invalid_declaration":
        assert caught.value.error["message"] == "Zlib conversion rejected"


def leaf_input(octets, sources=None):
    return {"input": {"value": tagged("json", octets),
                      "sources": [] if sources is None else sources}}


def supplied_stream(data, *, wbits=15, dictionary=None):
    """Author fixtures with the stdlib streaming API, independently of the leaf."""
    options = {} if dictionary is None else {"zdict": dictionary}
    encoder = zlib.compressobj(level=6, wbits=wbits, **options)
    return list(encoder.compress(data) + encoder.flush())


def test_literal_vectors_and_independent_encoded_readback(monkeypatch):
    assert codec.decode_zlib(EMPTY) == []
    assert codec.decode_zlib(ABC) == [97, 98, 99]
    real_compress = zlib.compress
    calls = []

    def compress(data, *, level, wbits):
        calls.append((level, wbits))
        return real_compress(data, level=level, wbits=wbits)

    monkeypatch.setattr(zlib, "compress", compress)
    for data in [b"", b"abc", b"\x00\xff\x10\r\n"]:
        octets = list(data)
        encoded = codec.encode_zlib(octets)
        assert type(encoded) is list and all(type(item) is int for item in encoded)
        assert octets == list(data)
        assert encoded == codec.encode_zlib(octets)
        assert zlib.decompress(bytes(encoded), wbits=15) == data
        single = zlib.decompressobj(wbits=15)
        assert single.decompress(bytes(encoded)) == data
        assert single.eof and single.unused_data == single.unconsumed_tail == b""
        encoded[0] = 0
        assert codec.decode_zlib(supplied_stream(data)) == list(data)
    assert calls == [(6, 15)] * 6


def test_only_one_complete_dictionary_free_rfc1950_stream():
    for length in range(len(ABC)):
        rejects(codec.decode_zlib, ABC[:length])
    for position in [0, 1, 2, -1]:  # header, DEFLATE body and Adler-32
        damaged = ABC.copy()
        damaged[position] ^= 1
        rejects(codec.decode_zlib, damaged)
    for suffix in [[0], list(b"private-payload"), EMPTY, ABC]:
        rejects(codec.decode_zlib, ABC + suffix)
        rejects(codec.decode_zlib, EMPTY + suffix)
    for other_wrapper in [list(gzip.compress(b"abc")), supplied_stream(b"abc", wbits=-15)]:
        rejects(codec.decode_zlib, other_wrapper)
    dictionary = b"private-payload abc dictionary"
    supplied = supplied_stream(b"abc", dictionary=dictionary)
    assert supplied[1] & 0x20  # FDICT: independently establish dictionary demand
    decoder = zlib.decompressobj(wbits=15, zdict=dictionary)
    assert decoder.decompress(bytes(supplied)) == b"abc" and decoder.eof
    rejects(codec.decode_zlib, supplied)


def test_complete_builtin_octets_are_validated_before_conversion(monkeypatch):
    class ListSubclass(list):
        pass

    class IntSubclass(int):
        pass

    def forbidden(*args, **kwargs):
        pytest.fail("Invalid complete input reached byte conversion")

    monkeypatch.setattr(codec, "bytes", forbidden, raising=False)
    invalid = [None, False, "private-payload", b"abc", (0,), ListSubclass([0]),
               [0, True], [0, IntSubclass(1)], [0, -1], [0, 256], [0, 1.0],
               [0, {}], [0, "\ud800"], [0] * 16384 + [True], EMPTY + [False]]
    for function in [codec.encode_zlib, codec.decode_zlib]:
        for value in invalid:
            rejects(function, value)
        rejects(function, [0] * 16385, "size_limit")


def test_raw_and_compact_json_input_output_boundaries():
    assert zlib.decompress(bytes(codec.encode_zlib([0] * 16384))) == b"\0" * 16384
    assert codec.decode_zlib(supplied_stream(b"\0" * 16384)) == [0] * 16384
    rejects(codec.encode_zlib, [0] * 16385, "size_limit")
    rejects(codec.decode_zlib, supplied_stream(b"\0" * 16385), "size_limit")
    exact = [255] * 16383 + [10]
    assert len(compact(exact)) == 65536
    assert zlib.decompress(bytes(codec.encode_zlib(exact))) == bytes(exact)
    excessive = [255] * 16383 + [100]
    assert len(compact(excessive)) == 65537
    for function in [codec.encode_zlib, codec.decode_zlib]:
        rejects(function, excessive, "size_limit")
    result = [255] * 16377 + [10]
    assert len(compact(tagged("json", result))) == 65536
    assert codec.decode_zlib(supplied_stream(bytes(result))) == result
    too_big = [255] * 16377 + [100]
    assert len(compact(tagged("json", too_big))) == 65537
    rejects(codec.decode_zlib, supplied_stream(bytes(too_big)), "size_limit")
    # Stored DEFLATE framing makes incompressible input exceed the output limit.
    noise = random.Random(228).randbytes(16384)
    exact_compressed = supplied_stream(noise[:16373])
    assert len(exact_compressed) == 16384
    assert len(codec.encode_zlib(list(noise[:16373]))) == 16384
    assert codec.decode_zlib(exact_compressed) == list(noise[:16373])
    assert len(supplied_stream(noise[:16374])) == 16385
    rejects(codec.encode_zlib, list(noise[:16374]), "size_limit")
    rejects(codec.decode_zlib, supplied_stream(noise[:16374]), "size_limit")
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_bomb_is_independently_large_but_decode_allocation_is_capped(monkeypatch):
    bomb = supplied_stream(b"x" * (8 * 1024 * 1024))
    assert len(bomb) < 16384
    assert len(zlib.decompress(bytes(bomb))) == 8 * 1024 * 1024
    real_decoder = zlib.decompressobj
    calls = []

    class Decoder:
        def __init__(self, *, wbits):
            assert wbits == 15
            self.actual = real_decoder(wbits=wbits)

        def decompress(self, data, max_length=0):
            assert 0 < max_length <= 16385, "Unbounded expansion request"
            result = self.actual.decompress(data, max_length)
            calls.append((max_length, len(result)))
            return result

        def __getattr__(self, name):
            assert name != "flush", "An unbounded flush could expand the remainder"
            return getattr(self.actual, name)

    monkeypatch.setattr(zlib, "decompressobj", Decoder)
    tracemalloc.start()
    try:
        rejects(codec.decode_zlib, bomb, "size_limit")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert calls == [(16385, 16385)]
    assert peak < 2 * 1024 * 1024


def test_complete_leaf_request_result_and_observation_budgets(monkeypatch):
    boundaries = []
    real_encode, real_decode = codec.encode_json, codec.decode_json

    def encode(value, *, limits):
        boundaries.append(limits)
        return real_encode(value, limits=limits)

    def decode(value, *, limits):
        boundaries.append(limits)
        return real_decode(value, limits=limits)

    monkeypatch.setattr(codec, "encode_json", encode)
    monkeypatch.setattr(codec, "decode_json", decode)
    exact = leaf_input([255] * 16369 + [0])
    assert len(compact(exact)) == 65536
    assert zlib.decompress(bytes(codec.execute_encode(None, exact)["value"]["value"])) == bytes(
        exact["input"]["value"]["value"])
    over = leaf_input([255] * 16369 + [10])
    assert len(compact(over)) == 65537
    rejects(lambda value: codec.execute_encode(None, value), over, "size_limit")
    result = [255] * 16374 + [10, 0]
    assert len(compact({"value": tagged("json", result)})) == 65536
    assert codec.execute_decode(None, leaf_input(supplied_stream(bytes(result)))) == {
        "value": tagged("json", result)}
    too_big = [255] * 16374 + [100, 0]
    assert len(compact({"value": tagged("json", too_big)})) == 65537
    assert codec.decode_zlib(supplied_stream(bytes(too_big))) == too_big
    rejects(lambda value: codec.execute_decode(None, value),
            leaf_input(supplied_stream(bytes(too_big))), "size_limit")
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    request = leaf_input(EMPTY, [source])
    source["revision"] += "r" * (65536 - len(compact(request)))
    assert len(compact(request)) == 65536
    assert codec.execute_decode(None, request) == {"value": tagged("json", [])}
    source["revision"] += "r"
    rejects(lambda value: codec.execute_decode(None, value), request, "size_limit")
    nested = []
    for _ in range(16):
        nested = [nested]
    rejects(lambda value: codec.execute_decode(None, value), leaf_input(EMPTY, nested), "size_limit")
    source["revision"] = "r"
    rejects(lambda value: codec.execute_encode(None, value), leaf_input([], [source] * 3000), "size_limit")
    assert boundaries and all(value == Limits(65536, 16, 32768) for value in boundaries)


def test_leaf_envelopes_detachment_and_empty_path_validation():
    request = leaf_input(ABC.copy())
    before = deepcopy(request)
    result = codec.execute_decode(None, request)
    assert request == before
    request["input"]["value"]["value"][0] = 0
    assert result == {"value": tagged("json", [97, 98, 99])}
    result["value"]["value"][0] = 0
    assert codec.execute_decode(None, before) == {"value": tagged("json", [97, 98, 99])}
    invalid = [None, {}, {"input": {}}, {"input": {"value": tagged("json", [])}},
               {"input": {"value": tagged("text", "private-payload"), "sources": []}},
               leaf_input([0, True]), leaf_input([], [{}]), leaf_input(EMPTY, [{}]),
               leaf_input([], [{"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": ""}]),
               leaf_input([], [float("nan")]), leaf_input([], [object()]),
               {"input": {"value": tagged("json", []), "sources": [], "extra": 0}},
               {"input": {"value": {**tagged("json", []), "extra": 0}, "sources": []}}]
    for function in [codec.execute_encode, codec.execute_decode]:
        for value in invalid:
            rejects(lambda request: function(None, request), value)


def test_invalid_observation_keys_are_rejected_without_caller_comparisons():
    class InvalidKey(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            raise RuntimeError("private-payload")

    for execute, octets in [(codec.execute_encode, []), (codec.execute_decode, EMPTY)]:
        request = {"input": {"value": tagged("json", octets), InvalidKey("sources"): []}}
        rejects(lambda value: execute(None, value), request)


def test_declarations_match_octet_schema_detach_and_perform_no_io(monkeypatch):
    import builtins
    import socket

    code = {"source": {"workspace": "not-opened", "object": "not-read"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    expected = library.node_definition(code, "encode_text")["ports"][-1]["type"]

    def forbidden(*args, **kwargs):
        pytest.fail("Pure codec attempted I/O")

    with monkeypatch.context() as guard:
        guard.setattr(builtins, "open", forbidden)
        guard.setattr(Path, "open", forbidden)
        guard.setattr(socket, "socket", forbidden)
        guard.setattr(subprocess, "Popen", forbidden)
        assert codec.decode_zlib(ABC) == [97, 98, 99]
        assert zlib.decompress(bytes(codec.encode_zlib([]))) == b""
        assert codec.execute_decode(None, leaf_input(ABC)) == {"value": tagged("json", [97, 98, 99])}
        encoded = codec.execute_encode(None, leaf_input([]))
        assert zlib.decompress(bytes(encoded["value"]["value"])) == b""
        for operation in ["encode", "decode"]:
            body = codec.zlib_definition(code, operation)
            assert body["defaults"] == {}
            assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
            assert body["execution"] == {"behavior": "pure", "effects": []}
            assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
                ("input", "in", "value", "one"), ("run", "in", "action", "one"), ("value", "out", "value", "one")]
            assert body["ports"][1]["type"] == {"type": "null"}
            assert body["ports"][0]["type"] == body["ports"][-1]["type"] == expected
            assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
            body["implementation"]["code"]["source"]["object"] = "mutated"
            body["ports"][0]["type"]["properties"]["kind"]["const"] = "mutated"
            assert code["source"]["object"] == "not-read"
            assert body["ports"][-1]["type"] == expected
            assert codec.zlib_definition(code, operation)["ports"][0]["type"] == expected


def test_invalid_factory_arguments_are_payload_free():
    for operation in [None, [], False, "compress", "DECODE"]:
        rejects(lambda value: codec.zlib_definition({}, value), operation, "invalid_declaration")
    for code in [None, [], {}, {"source": {"private-payload": []}},
                 {"entrypoint": "private-payload\ud800"}, {"source": object()}]:
        rejects(lambda value: codec.zlib_definition(value, "encode"), code, "invalid_declaration")


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Zlib protocol"})["refs"]["composition"]
        modules = {"codec": codec, "hex": hex_nodes, "library": library,
                   "text": importlib.import_module("plaina.text")}
        codes = {name: captured_code(runtime, root, module) for name, module in modules.items()}
        installed = Path(codec.__file__).resolve()
        receipt = json.loads((installed.parent.parent / "plaina-0.1.0.dist-info/direct_url.json").read_text())
        wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
        assert runtime.describe()["artifact_sha256"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
        with ZipFile(wheel) as archive:
            for name, module in modules.items():
                path = Path(module.__file__).resolve()
                packaged = archive.read(path.relative_to(installed.parent.parent).as_posix())
                observed = runtime.read({"kind": "capture", "capture": codes[name]["source"]})
                assert observed["value"]["value"].encode("utf-8") == path.read_bytes() == packaged
                assert observed["sources"][-1]["sha256"] == codes[name]["sha256"]
        yield runtime, root, codes


def protocol_graph(runtime, root, codes, sentinel, hex_text):
    definitions = {
        "text": put(runtime, text_definition(codes["text"])),
        "hex": put(runtime, hex_nodes.hex_definition(codes["hex"], "decode")),
        "zlib": put(runtime, codec.zlib_definition(codes["codec"], "decode")),
        "plain": put(runtime, library.node_definition(codes["library"], "decode_text")),
        "join": put(runtime, text_definition(codes["text"], "join")),
        "sink": sink(runtime, root, codes["hex"], sentinel)}
    refs = edit(runtime, root, [
        add(key, definition, {"path": str(sentinel)} if key == "sink" else None,
            {"text": hex_text} if key == "text" else None)
        for key, definition in definitions.items()] + [
            connect("text", "hex"), connect("hex", "zlib"), connect("zlib", "plain"),
            connect("plain", "join", "parts"), connect("join", "sink")])
    return definitions, refs


def test_hex_zlib_text_join_retains_revisions_and_two_results_across_reopen(host, tmp_path, monkeypatch):
    runtime, root, codes = host
    path = runtime.workspace.path
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"idle")
    definitions, refs = protocol_graph(runtime, root, codes, sentinel, bytes(ABC).hex())
    assert occurrence_rows(runtime) == []
    state = {"kind": "state", "ref": refs["text"],
             "revision": runtime.inspect(refs["text"])["body"]["state_revision"]}
    chain = ["text", "hex", "zlib", "plain", "join"]
    before = rows(runtime)
    assert evaluate(runtime, refs["zlib"]) == {"value": tagged("json", [97, 98, 99]),
        "sources": [state] + [definition_source(definitions[k]) for k in chain[:3]]}
    preview = evaluate(runtime, refs["join"])
    assert preview == {"value": tagged("text", "abc"),
        "sources": [state] + [definition_source(definitions[k]) for k in chain]}
    assert rows(runtime) == before and sentinel.read_bytes() == b"idle"
    sources_before = source_rows(runtime)
    counts = count_evaluations(monkeypatch, runtime)
    args = submission(runtime, refs["join"])
    receipt = command(runtime, "execution.submit", args, "retain-abc")
    assert [entry for _, entry in counts] == ["plaina.text:text", "execute_decode",
        "execute_decode", "execute_decode_text", "plaina.text:join"]
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded"
    assert execution["inputs"] == {"parts": {"value": tagged("json", [tagged("text", "abc")]),
        "sources": preview["sources"][:-1]}}
    closure = runtime.inspect(execution["closure"])["body"]["nodes"]
    for key, module, entry in [("text", "text", "plaina.text:text"), ("hex", "hex", "execute_decode"),
            ("zlib", "codec", "execute_decode"), ("plain", "library", "execute_decode_text"),
            ("join", "text", "plaina.text:join")]:
        assert closure[refs[key]["object"]]["definition"]["implementation"]["code"] == {
            **codes[module], "entrypoint": entry}
    saved = runtime.read(output_request(receipt))
    assert saved == preview and len(occurrence_rows(runtime)) == 1
    octet_receipt = command(runtime, "execution.submit", submission(runtime, refs["zlib"]), "retain-octets")
    octet_execution = runtime.inspect(octet_receipt["refs"]["execution"])["body"]
    assert octet_execution["inputs"] == {"input": {"value": tagged("json", ABC),
        "sources": [state] + [definition_source(definitions[k]) for k in chain[:2]]}}
    octet_saved = runtime.read(output_request(octet_receipt))
    assert octet_saved["value"] == tagged("json", [97, 98, 99])
    change_state(runtime, refs["text"], {"text": bytes(supplied_stream(b"xyz")).hex()})
    before = rows(runtime)
    assert evaluate(runtime, refs["join"])["value"] == tagged("text", "xyz")
    assert rows(runtime) == before and len(occurrence_rows(runtime)) == 2
    fresh = command(runtime, "execution.submit", args, "retain-xyz")
    changed = runtime.read(output_request(fresh))
    assert changed["value"] == tagged("text", "xyz")
    assert changed["sources"][0] != state
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
    runtime.close()
    with open_workspace(path) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.read(output_request(receipt)) == saved
        assert reopened.read(output_request(fresh)) == changed
        assert reopened.read(output_request(octet_receipt)) == octet_saved
        assert reopened.inspect(octet_receipt["refs"]["execution"])["body"] == octet_execution
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        assert command(reopened, "execution.submit", args, "retain-abc") == receipt
        assert counts == [] and rows(reopened) == before
        assert len(occurrence_rows(reopened)) == 3 and source_rows(reopened) == sources_before
    assert sentinel.read_bytes() == b"idle"


def test_checksum_failure_correction_and_exact_old_replay(host, tmp_path, monkeypatch):
    runtime, root, codes = host
    path = runtime.workspace.path
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"idle")
    bad = ABC.copy()
    bad[-1] ^= 1
    definitions, refs = protocol_graph(runtime, root, codes, sentinel, bytes(bad).hex())
    before = rows(runtime)
    assert evaluate(runtime, refs["join"])["error"]["code"] == "invalid_command"
    assert rows(runtime) == before and occurrence_rows(runtime) == []
    args = submission(runtime, refs["zlib"])
    receipt = command(runtime, "execution.submit", args, "failed-checksum")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"]["code"] == "invalid_command"
    assert failed["inputs"] == {"input": {"value": tagged("json", bad), "sources": [
        {"kind": "state", "ref": refs["text"],
         "revision": runtime.inspect(refs["text"])["body"]["state_revision"]},
        definition_source(definitions["text"]), definition_source(definitions["hex"])]}}
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    runtime.close()
    with open_workspace(path) as reopened:
        change_state(reopened, refs["text"], {"text": bytes(ABC).hex()})
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert command(reopened, "execution.submit", args, "failed-checksum") == receipt
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert reopened.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert counts == [] and rows(reopened) == before
        conflict = reopened.invoke({"id": "failed-checksum", "op": "execution.submit",
            "args": submission(reopened, refs["join"])})
        assert conflict["error"]["code"] == "command_conflict"
        assert len(occurrence_rows(reopened)) == 1
        fresh = command(reopened, "execution.submit", args, "corrected-checksum")
        saved = reopened.read(output_request(fresh))
        assert saved["value"] == tagged("json", [97, 98, 99])
        assert saved["sources"][0] != failed["inputs"]["input"]["sources"][0]
        assert evaluate(reopened, refs["join"])["value"] == tagged("text", "abc")
    with open_workspace(path) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.read(output_request(fresh)) == saved
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert command(reopened, "execution.submit", args, "failed-checksum") == receipt
        assert counts == [] and rows(reopened) == before
        assert len(occurrence_rows(reopened)) == 2
    assert sentinel.read_bytes() == b"idle"


def test_retained_encode_and_runtime_refusals_use_real_validation(host):
    runtime, root, codes = host
    definitions = {operation: put(runtime, codec.zlib_definition(codes["codec"], operation))
                   for operation in ["encode", "decode"]}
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
    target = edit(runtime, root, [add("encode", definitions["encode"], {
        "input": tagged("json", [97, 98, 99])})])["encode"]
    receipt = command(runtime, "execution.submit", submission(runtime, target))
    assert zlib.decompress(bytes(runtime.read(output_request(receipt))["value"]["value"])) == b"abc"
    body = codec.zlib_definition(codes["codec"], "decode")
    for damage, error in [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version"),
                          ("source", "capture_missing")]:
        damaged = deepcopy(body)
        damaged["implementation"]["code"][damage] = (
            {**codes["codec"]["source"], "object": "missing-capture"} if damage == "source" else "0" * 64)
        refused = runtime.invoke({"id": uuid.uuid4().hex, "op": "definition.put", "args": {"body": damaged}})
        assert refused["error"]["code"] == error and refused["refs"] == {}


def test_documented_composition_and_checksum_recovery(tmp_path):
    document = (ROOT / "docs/zlib-nodes.md").read_text(encoding="utf-8")
    example = document.split("<!-- zlib-composition-example -->", 1)[1].split(
        "```python\n", 1)[1].split("```", 1)[0]
    script = tmp_path / "example.py"
    script.write_text(example, encoding="utf-8")
    # Child imports the same installed wheel; its workspace lives outside source.
    environment = dict(os.environ, PYTHONPATH=str(Path(codec.__file__).resolve().parent.parent))
    completed = subprocess.run([sys.executable, "-B", "-W", "error", str(script)], cwd=tmp_path,
        env=environment, capture_output=True, text=True, timeout=60)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stderr == ""
