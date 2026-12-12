"""CRC32 vectors, strict boundaries and retained installed-wheel composition."""

from copy import deepcopy
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from plaina.api import ApiError
from plaina.byte_crc32 import crc32_definition, crc32_octets, execute_crc32
from plaina.byte_digest import digest_definition
from plaina.definitions import text_definition
from plaina.math_nodes import math_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from test_byte_digest import (
    ROOT, assert_only_refusal_recorded, executions, request, retain_module, rows, set_text,
)
from test_runtime import add, binding, definition, edit, page, port, put, saved, submit


CHECK = [49, 50, 51, 52, 53, 54, 55, 56, 57]
CHECKSUM = 3421780262
ABC = 891568578
MODULES = ("byte_crc32", "byte_digest", "text", "node_library", "math_nodes", "runtime",
           "definitions", "serialization")


def tagged(value):
    return {"kind": "json", "value": value}


@pytest.fixture(autouse=True)
def installed_candidate():
    for name in MODULES:
        installed = Path(importlib.import_module("plaina." + name).__file__).resolve()
        assert not installed.is_relative_to(ROOT / "src"), "Use an isolated wheel target on PYTHONPATH"
        assert installed.read_bytes() == (ROOT / "src/plaina" / (name + ".py")).read_bytes()


def checksum_calls(monkeypatch):
    module = importlib.import_module("plaina.byte_crc32")
    real_crc32 = module.zlib.crc32
    calls = []

    def observe(data, initial):
        calls.append((data, initial))
        return real_crc32(data, initial)

    monkeypatch.setattr(module, "zlib", SimpleNamespace(crc32=observe))
    return calls


def test_independent_fixed_vectors_and_unsigned_integer():
    # Literal IEEE vectors; expected values are never calculated with zlib.
    for octets, expected in (([], 0), (CHECK, CHECKSUM), ([97, 98, 99], ABC),
                             ([0], 3523407757), ([255, 0, 128], 2892066527)):
        original = octets.copy()
        result = crc32_octets(octets)
        assert result == expected and type(result) is int
        assert 0 <= result <= 4294967295 and octets == original


class ListSubclass(list):
    pass


class IntegerSubclass(int):
    pass


def test_nonlists_and_malformed_later_members_refused_before_conversion(monkeypatch):
    calls = checksum_calls(monkeypatch)
    module = importlib.import_module("plaina.byte_crc32")

    def forbidden_conversion(value):
        pytest.fail("Invalid octets reached byte conversion")

    monkeypatch.setattr(module, "bytes", forbidden_conversion, raising=False)
    for bad in (None, True, 7, "private-payload", b"abc", bytearray(b"abc"),
                (97, 98), {0: 97}, ListSubclass([97]), iter([97]), (x for x in [97])):
        with pytest.raises(ApiError) as caught:
            crc32_octets(bad)
        assert caught.value.error == {"code": "invalid_command",
            "message": "CRC32 requires integer octets", "refs": [], "evidence": []}
    for bad in (True, False, IntegerSubclass(1), -1, 256, 1.0, None,
                "private-payload", [], {}, 10**100):
        octets = [255] * 16383 + [bad]
        original = deepcopy(octets)
        with pytest.raises(ApiError) as caught:
            crc32_octets(octets)
        assert caught.value.error == {"code": "invalid_command",
            "message": "CRC32 requires integer octets", "refs": [], "evidence": []}
        assert octets == original
    assert calls == []


def test_snapshot_and_complete_tagged_input_output_budgets(monkeypatch):
    module = importlib.import_module("plaina.byte_crc32")
    real_encode = module.encode_json
    caller = CHECK.copy()
    serialized = []
    calls = checksum_calls(monkeypatch)

    def observe(value, *, limits):
        assert limits == Limits(max_bytes=65536, max_depth=16, max_values=32768)
        if type(value["value"]) is list:
            caller[:] = [True, "private-payload"]
        encoded = real_encode(value, limits=limits)
        serialized.append(encoded)
        return encoded

    monkeypatch.setattr(module, "encode_json", observe)
    assert crc32_octets(caller) == CHECKSUM
    assert caller == [True, "private-payload"]
    assert serialized == [b'{"kind":"json","value":[49,50,51,52,53,54,55,56,57]}',
                          b'{"kind":"json","value":3421780262}']
    assert calls == [(b"123456789", 0)]


def test_inclusive_count_and_complete_envelope_byte_limits(monkeypatch):
    calls = checksum_calls(monkeypatch)
    assert type(crc32_octets([0] * 16384)) is int
    # Envelope is 24 bytes beyond the compact array. These fit at 65535/65536.
    exact = [25] + [255] * 16377
    below = [2] + [255] * 16377
    assert len(encode_json(tagged(below))) == 65535
    assert len(encode_json(tagged(exact))) == 65536
    for octets in (below, exact):
        assert type(crc32_octets(octets)) is int
    assert calls == [(bytes(16384), 0), (b"\x02" + b"\xff" * 16377, 0),
                     (b"\x19" + b"\xff" * 16377, 0)]
    for octets in ([255] * 16378, [0] * 16385):
        with pytest.raises(ApiError) as caught:
            crc32_octets(octets)
        assert caught.value.error["code"] == "size_limit"
        assert caught.value.error["refs"] == caught.value.error["evidence"] == []
    assert len(encode_json(tagged([255] * 16378))) == 65537
    assert len(calls) == 3


def test_leaf_envelopes_detachment_and_existing_port_contracts():
    inputs = {"input": {"value": tagged(CHECK.copy()), "sources": []}}
    original = deepcopy(inputs)
    result = execute_crc32(None, inputs)
    assert result == {"value": tagged(CHECKSUM)} and inputs == original
    result["value"]["value"] = -1
    inputs["input"]["value"]["value"].clear()
    assert execute_crc32(None, original) == {"value": tagged(CHECKSUM)}
    for bad in (None, {}, {"input": {}}, {"input": {"value": CHECK}},
                {"input": {"value": {"kind": "text", "value": "private-payload"}}},
                {"input": {"value": {**tagged(CHECK), "extra": True}}}):
        before = deepcopy(bad)
        with pytest.raises(ApiError) as caught:
            execute_crc32(None, bad)
        assert caught.value.error["code"] == "invalid_command"
        assert "private-payload" not in str(caught.value) and bad == before
    code = {"source": {"workspace": "example", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original_code = deepcopy(code)
    body = crc32_definition(code)
    assert body == {"ports": [
        port("input", "in", schema=digest_definition(code)["ports"][0]["type"]),
        port("run", "in", action=True),
        port("value", schema=math_definition(code, "equal")["ports"][1]["type"])],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_crc32"}}}
    other = crc32_definition(code)
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    body["state"]["initial"]["changed"] = True
    assert code == original_code and crc32_definition(code) == other


def test_complete_output_envelope_budget_refuses_without_truncation(monkeypatch):
    module = importlib.import_module("plaina.byte_crc32")
    calls = checksum_calls(monkeypatch)
    # Real CRC32 output is always small. Reduce only this leaf's byte budget
    # to exercise its output boundary with the real serializer, not a fake.
    assert len(encode_json(tagged([0]))) == 27
    assert len(encode_json(tagged(3523407757))) == 34
    monkeypatch.setattr(module, "_LIMITS", Limits(max_bytes=34, max_depth=16, max_values=32768))
    assert execute_crc32(None, {"input": {"value": tagged([0])}}) == {
        "value": tagged(3523407757)}
    monkeypatch.setattr(module, "_LIMITS", Limits(max_bytes=33, max_depth=16, max_values=32768))
    with pytest.raises(ApiError) as caught:
        execute_crc32(None, {"input": {"value": tagged([0])}})
    assert caught.value.error == {"code": "size_limit", "message": "CRC32 rejected: size_limit",
                                   "refs": [], "evidence": []}
    assert calls == [(b"\x00", 0), (b"\x00", 0)]


def evaluations(monkeypatch):
    module = importlib.import_module("plaina.runtime")
    load = module.load_leaf
    calls = []

    def observe(code, source):
        function = load(code, source)

        def execute(context, inputs):
            calls.append((code["entrypoint"], context.execution))
            return function(context, inputs)
        return execute

    monkeypatch.setattr(module, "load_leaf", observe)
    return calls


def graph(runtime, sink, value=None):
    root = page(runtime)
    codes = {name: retain_module(runtime, root, name)
             for name in ("text", "node_library", "byte_crc32", "math_nodes")}
    crc_body = crc32_definition(codes["byte_crc32"])
    decoder = node_definition(codes["node_library"], "decode_json")
    # Decode JSON is editable: narrow its generic output to this protocol's
    # octet schema. Runtime validates actual decoded values against it.
    decoder["ports"][-1]["type"] = deepcopy(crc_body["ports"][0]["type"])
    declarations = {
        "source": put(runtime, text_definition(codes["text"])),
        "decode": put(runtime, decoder),
        "crc": put(runtime, crc_body),
        "equal": put(runtime, math_definition(codes["math_nodes"], "equal")),
        "sink": definition(runtime, runtime.sources, '''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(str(inputs["input"]["value"]["value"]).encode("ascii"))
    return {"value": inputs["input"]["value"]}
''', [port("run", "in", action=True), port("input", "in", schema={}),
      port("value", schema={})], behavior="explicit", effects=["local_commit"])}
    assert executions(runtime) == [] and sink.read_bytes() == b"sentinel|"
    refs = edit(runtime, root, [
        add("source", declarations["source"], initial={"text": json.dumps(CHECK) if value is None else value}),
        add("decode", declarations["decode"]), add("crc", declarations["crc"]),
        add("equal", declarations["equal"], {"right": tagged(CHECKSUM)}),
        add("sink", declarations["sink"], {"sink": str(sink)})])["refs"]
    assert executions(runtime) == [] and sink.read_bytes() == b"sentinel|"
    edit(runtime, root, [binding(("source", "value"), ("decode", "input")),
        binding(("decode", "value"), ("crc", "input")),
        binding(("crc", "value"), ("equal", "left")),
        binding(("equal", "value"), ("sink", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert executions(runtime) == [] and sink.read_bytes() == b"sentinel|"
    return refs, declarations, codes


def definition_source(declaration):
    return {"kind": "definition", **declaration}


def test_editable_composition_retains_original_numeric_evidence_after_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"sentinel|")
    calls = evaluations(monkeypatch)
    with open_workspace(workspace) as runtime:
        refs, declarations, codes = graph(runtime, sink)
        assert calls == []
        before = rows(runtime)
        for _ in range(3):
            assert runtime.evaluate({"node": refs["crc"], "port": "value"})["value"] == tagged(CHECKSUM)
            assert runtime.evaluate({"node": refs["equal"], "port": "value"})["value"] == tagged(True)
            assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert rows(runtime) == before and executions(runtime) == []
        assert sink.read_bytes() == b"sentinel|"
        original_request = request(runtime, refs["crc"], "original")
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        consumed = {"value": tagged(CHECK), "sources": [
            {"kind": "state", "ref": refs["source"], "revision": "s0"},
            definition_source(declarations["source"]), definition_source(declarations["decode"])]}
        original = {"value": tagged(CHECKSUM), "sources": consumed["sources"] + [
            definition_source(declarations["crc"])]}
        assert evidence["status"] == "succeeded" and evidence["dispatch"] == "not_dispatched"
        assert evidence["inputs"] == {"input": consumed}
        assert evidence["definition"] == declarations["crc"]
        assert evidence["outputs"] == {"value": original} and saved(runtime, receipt) == original
        closure = runtime.inspect(evidence["closure"])["body"]["nodes"]
        for key, module, entrypoint in (("source", "text", "plaina.text:text"),
                                       ("decode", "node_library", "execute_decode_json"),
                                       ("crc", "byte_crc32", "execute_crc32")):
            captured = closure[refs[key]["object"]]
            assert captured["definition"]["implementation"]["code"] == {
                **codes[module], "entrypoint": entrypoint}
            assert captured["instance"]["definition"] == declarations[key]
            assert runtime.read({"kind": "capture", "capture": codes[module]["source"]})["value"] == {
                "kind": "text", "value": (ROOT / "src/plaina" / (module + ".py")).read_bytes().decode("utf-8")}
        revision = set_text(runtime, refs["source"], "[97,98,99]")
        assert len(executions(runtime)) == 1 and sink.read_bytes() == b"sentinel|"
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["equal"], "port": "value"})["value"] == tagged(False)
        assert rows(runtime) == before
        later = submit(runtime, refs["crc"], "fresh")
        later_output = {"value": tagged(ABC), "sources": [
            {"kind": "state", "ref": refs["source"], "revision": revision},
            definition_source(declarations["source"]), definition_source(declarations["decode"]),
            definition_source(declarations["crc"])]}
        assert saved(runtime, later) == later_output
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        mutated = saved(runtime, receipt)
        mutated["value"]["value"] = -1
        mutated["sources"][0]["ref"].clear()
        assert saved(runtime, receipt) == original
    with open_workspace(workspace) as runtime:
        before, prior_calls = rows(runtime), len(calls)
        assert saved(runtime, receipt) == original and saved(runtime, later) == later_output
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(evidence["closure"])["body"]["nodes"] == closure
        assert runtime.invoke(original_request) == receipt
        conflict = deepcopy(original_request)
        conflict["args"]["inputs"] = {"input": tagged([])}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert rows(runtime) == before and len(calls) == prior_calls
        assert len(executions(runtime)) == 2 and sink.read_bytes() == b"sentinel|"
        # Demonstrate that this connected real effect requires its own Run.
        effect = submit(runtime, refs["sink"], "deliberate-effect")
        assert saved(runtime, effect)["value"] == tagged(False)
        assert sink.read_bytes() == b"sentinel|False"


@pytest.mark.parametrize("octets", [[0] * 16385, [255] * 16378], ids=["count", "tagged-bytes"])
def test_admitted_size_failure_fresh_correction_and_sqlite_reopen(tmp_path, monkeypatch, octets):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"sentinel|")
    calls = evaluations(monkeypatch)
    with open_workspace(workspace) as runtime:
        refs, declarations, _ = graph(runtime, sink, json.dumps(octets))
        before = rows(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["crc"], "port": "value"})["error"]["code"] == "size_limit"
        assert rows(runtime) == before and executions(runtime) == []
        failed_request = request(runtime, refs["crc"], "failed")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == "size_limit"
        assert evidence["inputs"]["input"] == {"value": tagged(octets), "sources": [
            {"kind": "state", "ref": refs["source"], "revision": "s0"},
            definition_source(declarations["source"]), definition_source(declarations["decode"])]}
        revision = set_text(runtime, refs["source"], json.dumps(CHECK))
        before, prior_calls = rows(runtime), len(calls)
        assert runtime.invoke(failed_request) == failed
        assert rows(runtime) == before and len(calls) == prior_calls
        corrected = submit(runtime, refs["crc"], "corrected-fresh-id")
        output = saved(runtime, corrected)
        assert output == {"value": tagged(CHECKSUM), "sources": [
            {"kind": "state", "ref": refs["source"], "revision": revision},
            definition_source(declarations["source"]), definition_source(declarations["decode"]),
            definition_source(declarations["crc"])]}
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        before, prior_calls = rows(runtime), len(calls)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, corrected) == output and runtime.invoke(failed_request) == failed
        assert rows(runtime) == before and len(calls) == prior_calls
        assert len(executions(runtime)) == 2 and sink.read_bytes() == b"sentinel|"


def test_pre_admission_malformed_later_octet_and_code_identity_refusals(tmp_path, monkeypatch):
    calls = evaluations(monkeypatch)
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = retain_module(runtime, root, "byte_crc32")
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            before = rows(runtime)
            submitted = {"id": "bad-" + field, "op": "definition.put", "args": {
                "body": crc32_definition({**code, field: "0" * 64})}}
            receipt = runtime.invoke(submitted)
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
            assert_only_refusal_recorded(runtime, before, submitted, receipt)
        leaf = put(runtime, crc32_definition(code))
        node = edit(runtime, root, [add("crc", leaf)])["refs"]["crc"]
        for index, bad in enumerate(([97, True], [97, 256], [97, "private-payload"])):
            before = rows(runtime)
            submitted = request(runtime, node, "bad-input-" + str(index), {"input": tagged(bad)})
            receipt = runtime.invoke(submitted)
            assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
            assert receipt["error"]["code"] == "invalid_command"
            assert "private-payload" not in json.dumps(receipt)
            assert_only_refusal_recorded(runtime, before, submitted, receipt)
        assert executions(runtime) == [] and calls == []
