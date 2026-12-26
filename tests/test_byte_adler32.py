"""Adler-32 boundaries and retained composition using an installed candidate."""

from copy import deepcopy
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from plaina.api import ApiError
from plaina.byte_adler32 import adler32_definition, adler32_octets, execute_adler32
from plaina.definitions import text_definition
from plaina.math_nodes import math_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from test_base32_nodes import install_candidate
from test_byte_digest import (
    ROOT, assert_only_refusal_recorded, executions, request, retain_module, rows, run_python, set_text,
)
from test_runtime import add, binding, definition, edit, page, port, put, saved, submit


CHECK = [97, 98, 99]
CHECKSUM = 38600999
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
MODULES = ("byte_adler32", "text", "node_library", "math_nodes", "runtime",
           "definitions", "serialization", "api")


def tagged(value):
    return {"kind": "json", "value": value}


def observed(value, sources=None):
    return {"input": {"value": tagged(value), "sources": [] if sources is None else sources}}


def source():
    return {"kind": "state", "ref": {"workspace": "example", "object": "text"}, "revision": "s0"}


@pytest.fixture(scope="module", autouse=True)
def installed_candidate(tmp_path_factory):
    """Keep source checks local and run retained scenarios only in a matching wheel."""
    module = importlib.import_module("plaina.byte_adler32")
    if Path(module.__file__).resolve().is_relative_to(ROOT / "src"):
        assert "PLAINA_ADLER_TARGET" not in os.environ, "Child imported the checkout"
        return install_candidate(tmp_path_factory.mktemp("adler") / "wheel")
    distribution = importlib.metadata.distribution("plaina")
    for name in MODULES:
        installed = Path(importlib.import_module("plaina." + name).__file__).resolve()
        assert not installed.is_relative_to(ROOT / "src")
        assert installed == Path(distribution.locate_file(f"plaina/{name}.py")).resolve()
        if "PLAINA_ADLER_TARGET" in os.environ:
            assert installed.is_relative_to(Path(os.environ["PLAINA_ADLER_TARGET"]).resolve())
        assert installed.read_bytes() == (ROOT / "src/plaina" / (name + ".py")).read_bytes()


def checksum_calls(monkeypatch):
    module = importlib.import_module("plaina.byte_adler32")
    real = module.zlib.adler32
    calls = []

    def observe(data, initial):
        calls.append((data, initial))
        return real(data, initial)

    monkeypatch.setattr(module, "zlib", SimpleNamespace(adler32=observe))
    return calls


def refused(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.error == {"code": code, "message": "Adler-32 rejected",
                                  "refs": [], "evidence": []}


def test_independent_fixed_vectors_and_unsigned_integer():
    # Protocol vectors are literal expectations, never calculated using zlib.
    for octets, expected in (([], 1), ([0], 65537), (CHECK, CHECKSUM),
                             ([87, 105, 107, 105, 112, 101, 100, 105, 97], 300286872),
                             ([255, 0, 128], 58720640)):
        original = octets.copy()
        result = adler32_octets(octets)
        assert result == expected and type(result) is int
        assert 0 <= result <= 4294967295 and octets == original


class ListSubclass(list):
    pass


class IntegerSubclass(int):
    pass


class PortSubclass(str):
    pass


def test_strict_lists_and_malformed_last_members_never_reach_conversion(monkeypatch):
    calls = checksum_calls(monkeypatch)
    module = importlib.import_module("plaina.byte_adler32")

    def forbidden(value):
        pytest.fail("Invalid octets reached byte conversion")

    monkeypatch.setattr(module, "bytes", forbidden, raising=False)
    for bad in (None, True, 7, "private-payload", b"abc", bytearray(b"abc"),
                (97, 98), {0: 97}, ListSubclass([97]), iter([97]), (x for x in [97])):
        refused(lambda: adler32_octets(bad), "invalid_command")
        refused(lambda: execute_adler32(None, observed(bad)), "invalid_command")
    for bad in (True, False, IntegerSubclass(1), -1, 256, 1.0, None,
                "private-payload", [], {}, 10**100):
        octets = [0] * 16383 + [bad]
        original = deepcopy(octets)
        refused(lambda: adler32_octets(octets), "invalid_command")
        refused(lambda: execute_adler32(None, observed(octets)), "invalid_command")
        assert octets == original
    cycle = []
    cycle.append(cycle)
    refused(lambda: adler32_octets(cycle), "invalid_command")
    assert calls == []


def test_snapshots_and_complete_helper_and_direct_envelopes(monkeypatch):
    module = importlib.import_module("plaina.byte_adler32")
    real_encode = module.encode_json
    caller = CHECK.copy()
    direct = observed(CHECK.copy(), [source()])
    original_direct = deepcopy(direct)
    serialized = []
    calls = checksum_calls(monkeypatch)

    def observe(value, *, limits):
        assert limits == LIMITS
        caller[:] = [True, "private-payload"]
        direct["input"]["value"]["value"][:] = [False]
        encoded = real_encode(value, limits=limits)
        serialized.append(encoded)
        return encoded

    monkeypatch.setattr(module, "encode_json", observe)
    assert adler32_octets(caller) == CHECKSUM
    direct["input"]["value"]["value"][:] = CHECK
    assert execute_adler32(None, direct) == {"value": tagged(CHECKSUM)}
    assert serialized == [encode_json(tagged(CHECK)), encode_json(tagged(CHECKSUM)),
                          encode_json(original_direct), encode_json({"value": tagged(CHECKSUM)})]
    assert caller == [True, "private-payload"]
    assert calls == [(b"abc", 1), (b"abc", 1)]


def test_inclusive_count_and_helper_tagged_byte_limits(monkeypatch):
    calls = checksum_calls(monkeypatch)
    assert adler32_octets([0] * 16384) == 1073741825
    assert execute_adler32(None, observed([0] * 16384)) == {"value": tagged(1073741825)}
    exact = [25] + [255] * 16377
    excess = [255] * 16378
    assert len(encode_json(tagged(exact))) == 65536
    assert len(encode_json(tagged(excess))) == 65537
    assert type(adler32_octets(exact)) is int
    assert calls == [(bytes(16384), 1), (bytes(16384), 1), (b"\x19" + b"\xff" * 16377, 1)]
    for octets in (excess, [0] * 16385):
        refused(lambda: adler32_octets(octets), "size_limit")
        refused(lambda: execute_adler32(None, observed(octets)), "size_limit")
    assert len(calls) == 3


def test_entire_direct_request_byte_boundary_includes_every_source(monkeypatch):
    calls = checksum_calls(monkeypatch)
    request = observed(CHECK, [source(), source()])
    request["input"]["sources"][-1]["revision"] = "x"
    padding = 65536 - len(encode_json(request))
    request["input"]["sources"][-1]["revision"] += "x" * padding
    assert len(encode_json(request)) == 65536
    before = deepcopy(request)
    result = execute_adler32(None, request)
    assert result == {"value": tagged(CHECKSUM)} and request == before
    result["value"]["value"] = -1
    request["input"]["sources"][-1]["revision"] += "x"
    assert len(encode_json(request)) == 65537
    refused(lambda: execute_adler32(None, request), "size_limit")
    assert calls == [(b"abc", 1)]


@pytest.mark.parametrize("record", ["observation", "tagged"])
def test_value_key_subclasses_are_rejected_without_comparison(record):
    class CallerKey(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            raise TypeError("private-payload")

    supplied = observed(CHECK)
    observation = supplied["input"]
    fields = observation if record == "observation" else observation["value"]
    fields[CallerKey("value")] = fields.pop("value")
    refused(lambda: execute_adler32(None, supplied), "invalid_command")


@pytest.mark.parametrize("record", ["ports", "observation", "tagged"])
def test_oversized_records_exhaust_the_budget_before_octet_validation(record, monkeypatch):
    calls = checksum_calls(monkeypatch)
    supplied = observed([0])
    observation = supplied["input"]
    fields = {"ports": supplied, "observation": observation, "tagged": observation["value"]}[record]
    fields.update((str(index), None) for index in range(20000))
    refused(lambda: execute_adler32(None, supplied), "size_limit")
    observation["value"]["value"] = [False]
    refused(lambda: execute_adler32(None, supplied), "size_limit")
    assert calls == []


def test_invalid_unicode_in_extra_port_or_replaced_tagged_key(monkeypatch):
    calls = checksum_calls(monkeypatch)
    extra = {**observed(CHECK), "\ud800": None}
    replaced = {"input": {"value": {"kind": "json", "\udfff": CHECK}, "sources": []}}
    for request in (extra, replaced):
        refused(lambda: execute_adler32(None, request), "invalid_utf8")
    assert calls == []


def test_observation_families_sources_unicode_cycles_and_resource_limits(monkeypatch):
    calls = checksum_calls(monkeypatch)
    valid = observed(CHECK, [source()])
    bad_requests = [None, {}, {PortSubclass("input"): valid["input"]},
                    {"other": valid["input"]}, {**valid, "extra": valid["input"]},
                    {"input": {}}, {"input": {"value": tagged(CHECK)}},
                    observed(CHECK, (source(),)), observed(CHECK, [source(), {}])]
    for field, bad in (("kind", "unknown"), ("ref", {"workspace": "example"}),
                       ("revision", 1), ("sha256", "bad"), ("encoding", "utf-16"),
                       ("selection", {"start": -1, "end": 3}), ("extra", "private-payload")):
        metadata = {**source(), field: bad}
        bad_requests.append(observed(CHECK, [source(), metadata]))
    bad_requests += [{"input": {**valid["input"], "extra": True}},
                     {"input": {"value": {"kind": "text", "value": "private-payload"}, "sources": []}},
                     {"input": {"value": {**tagged(CHECK), "extra": True}, "sources": []}}]
    cycle = observed(CHECK)
    cycle["input"]["sources"].append(cycle)
    bad_requests.append(cycle)
    for bad in bad_requests:
        refused(lambda: execute_adler32(None, bad), "invalid_command")
    for malformed in ("\ud800", "\udfff"):
        refused(lambda: execute_adler32(None, {malformed: valid["input"]}), "invalid_utf8")
        metadata = {**source(), "revision": malformed}
        refused(lambda: execute_adler32(None, observed(CHECK, [source(), metadata])), "invalid_utf8")
    nested = []
    for _ in range(16):
        nested = [nested]
    refused(lambda: execute_adler32(None, observed(CHECK, nested)), "size_limit")
    refused(lambda: execute_adler32(None, observed(CHECK, [0] * 32768)), "size_limit")
    assert calls == []


def test_inclusive_direct_depth_and_value_count_limits(monkeypatch):
    calls = checksum_calls(monkeypatch)
    module = importlib.import_module("plaina.byte_adler32")

    def count_values(value):
        if type(value) is dict:
            return 1 + sum(1 + count_values(item) for item in value.values())
        if type(value) is list:
            return 1 + sum(count_values(item) for item in value)
        return 1

    supplied = observed(CHECK)
    supplied["input"]["sources"] = [0] * (32768 - count_values(supplied))
    assert count_values(supplied) == 32768
    # The complete envelope exhausts bytes before values. Widen only bytes to
    # isolate the actual configured value-count boundary with the real codec.
    monkeypatch.setattr(module, "_LIMITS", Limits(max_bytes=131072, max_depth=16, max_values=32768))
    # At the inclusive budget, malformed Sources reach record validation.
    refused(lambda: execute_adler32(None, supplied), "invalid_command")
    supplied["input"]["sources"].append(0)
    assert count_values(supplied) == 32769
    refused(lambda: execute_adler32(None, supplied), "size_limit")
    monkeypatch.setattr(module, "_LIMITS", LIMITS)
    for levels, error in ((16, "invalid_command"), (17, "size_limit")):
        nested = None
        for _ in range(levels - 3):
            nested = [nested]
        supplied = observed(CHECK, [nested])
        refused(lambda: execute_adler32(None, supplied), error)
    from plaina.api import MAX_BYTES, MAX_DEPTH
    assert (MAX_BYTES, MAX_DEPTH) == (1048576, 64)
    assert calls == []


def test_definition_detachment_and_exact_public_port_compatibility():
    code = {"source": {"workspace": "example", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original_code = deepcopy(code)
    body = adler32_definition(code)
    assert body == {"ports": [
        port("input", "in", schema=node_definition(code, "encode_text")["ports"][-1]["type"]),
        port("run", "in", action=True),
        port("value", schema=math_definition(code, "equal")["ports"][1]["type"])],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_adler32"}}}
    other = adler32_definition(code)
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    body["state"]["initial"]["changed"] = True
    assert code == original_code and adler32_definition(code) == other


def test_complete_tagged_output_map_budget(monkeypatch):
    module = importlib.import_module("plaina.byte_adler32")
    # Real checksums are small; lower the leaf budget to discriminate tagged
    # scalar output from the larger complete port map using the real codec.
    scalar = len(encode_json(tagged(CHECKSUM)))
    complete = len(encode_json({"value": tagged(CHECKSUM)}))
    assert len(encode_json(observed(CHECK))) > complete > scalar
    # The request is necessarily larger than output: change the configured budget
    # only after the real checksum calculation, at the output boundary.
    real = module.zlib.adler32

    def calculate(data, initial):
        result = real(data, initial)
        monkeypatch.setattr(module, "_LIMITS", Limits(max_bytes=complete, max_depth=16, max_values=32768))
        return result

    monkeypatch.setattr(module, "zlib", SimpleNamespace(adler32=calculate))
    assert execute_adler32(None, observed(CHECK)) == {"value": tagged(CHECKSUM)}

    def calculate_excess(data, initial):
        result = real(data, initial)
        monkeypatch.setattr(module, "_LIMITS", Limits(max_bytes=complete - 1, max_depth=16, max_values=32768))
        return result

    monkeypatch.setattr(module, "_LIMITS", LIMITS)
    monkeypatch.setattr(module, "zlib", SimpleNamespace(adler32=calculate_excess))
    refused(lambda: execute_adler32(None, observed(CHECK)), "size_limit")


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


def graph(runtime, sink, value="abc"):
    root = page(runtime)
    codes = {name: retain_module(runtime, root, name)
             for name in ("text", "node_library", "byte_adler32", "math_nodes")}
    declarations = {
        "source": put(runtime, text_definition(codes["text"])),
        "encode": put(runtime, node_definition(codes["node_library"], "encode_text")),
        "adler": put(runtime, adler32_definition(codes["byte_adler32"])),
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
        add("source", declarations["source"], initial={"text": value}),
        add("encode", declarations["encode"]), add("adler", declarations["adler"]),
        add("equal", declarations["equal"], {"right": tagged(CHECKSUM)}),
        add("sink", declarations["sink"], {"sink": str(sink)})])["refs"]
    assert executions(runtime) == [] and sink.read_bytes() == b"sentinel|"
    edit(runtime, root, [binding(("source", "value"), ("encode", "input")),
        binding(("encode", "value"), ("adler", "input")),
        binding(("adler", "value"), ("equal", "left")),
        binding(("equal", "value"), ("sink", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert executions(runtime) == [] and sink.read_bytes() == b"sentinel|"
    return refs, declarations, codes


def definition_source(declaration):
    return {"kind": "definition", **declaration}


def editable_composition_retains_original_numeric_evidence_after_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"sentinel|")
    calls = evaluations(monkeypatch)
    with open_workspace(workspace) as runtime:
        refs, declarations, codes = graph(runtime, sink)
        assert calls == []
        before = rows(runtime)
        for _ in range(3):
            assert runtime.evaluate({"node": refs["adler"], "port": "value"})["value"] == tagged(CHECKSUM)
            assert runtime.evaluate({"node": refs["equal"], "port": "value"})["value"] == tagged(True)
            assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert rows(runtime) == before and executions(runtime) == []
        assert sink.read_bytes() == b"sentinel|"
        original_request = request(runtime, refs["adler"], "original")
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        consumed = {"value": tagged(CHECK), "sources": [
            {"kind": "state", "ref": refs["source"], "revision": "s0"},
            definition_source(declarations["source"]), definition_source(declarations["encode"])]}
        original = {"value": tagged(CHECKSUM), "sources": consumed["sources"] + [
            definition_source(declarations["adler"])]}
        assert evidence["status"] == "succeeded" and evidence["dispatch"] == "not_dispatched"
        assert evidence["inputs"] == {"input": consumed}
        assert evidence["definition"] == declarations["adler"]
        assert evidence["outputs"] == {"value": original} and saved(runtime, receipt) == original
        closure = runtime.inspect(evidence["closure"])["body"]["nodes"]
        for key, module, entrypoint in (("source", "text", "plaina.text:text"),
                                       ("encode", "node_library", "execute_encode_text"),
                                       ("adler", "byte_adler32", "execute_adler32")):
            captured = closure[refs[key]["object"]]
            assert captured["definition"]["implementation"]["code"] == {
                **codes[module], "entrypoint": entrypoint}
            assert captured["instance"]["definition"] == declarations[key]
            assert runtime.read({"kind": "capture", "capture": codes[module]["source"]})["value"] == {
                "kind": "text", "value": (ROOT / "src/plaina" / (module + ".py")).read_bytes().decode("utf-8")}
        revision = set_text(runtime, refs["source"], "")
        assert len(executions(runtime)) == 1 and sink.read_bytes() == b"sentinel|"
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["adler"], "port": "value"})["value"] == tagged(1)
        assert runtime.evaluate({"node": refs["equal"], "port": "value"})["value"] == tagged(False)
        assert rows(runtime) == before
        prior_calls = len(calls)
        assert saved(runtime, receipt) == original and runtime.invoke(original_request) == receipt
        assert rows(runtime) == before and len(calls) == prior_calls
    with open_workspace(workspace) as runtime:
        assert saved(runtime, receipt) == original and runtime.invoke(original_request) == receipt
        assert rows(runtime) == before and len(calls) == prior_calls
        assert runtime.evaluate({"node": refs["adler"], "port": "value"})["value"] == tagged(1)
        assert rows(runtime) == before and sink.read_bytes() == b"sentinel|"
        later = submit(runtime, refs["adler"], "fresh")
        later_inputs = runtime.inspect(later["refs"]["execution"])["body"]["inputs"]
        assert later_inputs["input"]["value"] == tagged([])
        later_output = {"value": tagged(1), "sources": [
            {"kind": "state", "ref": refs["source"], "revision": revision},
            definition_source(declarations["source"]), definition_source(declarations["encode"]),
            definition_source(declarations["adler"])]}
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


def admitted_size_failure_fresh_correction_and_sqlite_reopen(tmp_path, monkeypatch):
    octets = [0] * 16385
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"sentinel|")
    calls = evaluations(monkeypatch)
    with open_workspace(workspace) as runtime:
        refs, declarations, _ = graph(runtime, sink, "\x00" * 16385)
        before = rows(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["adler"], "port": "value"})["error"]["code"] == "size_limit"
        assert rows(runtime) == before and executions(runtime) == []
        failed_request = request(runtime, refs["adler"], "failed")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == "size_limit"
        assert evidence["inputs"]["input"] == {"value": tagged(octets), "sources": [
            {"kind": "state", "ref": refs["source"], "revision": "s0"},
            definition_source(declarations["source"]), definition_source(declarations["encode"])]}
        revision = set_text(runtime, refs["source"], "abc")
        before, prior_calls = rows(runtime), len(calls)
        assert runtime.invoke(failed_request) == failed
        assert rows(runtime) == before and len(calls) == prior_calls
        corrected = submit(runtime, refs["adler"], "corrected-fresh-id")
        output = saved(runtime, corrected)
        assert output == {"value": tagged(CHECKSUM), "sources": [
            {"kind": "state", "ref": refs["source"], "revision": revision},
            definition_source(declarations["source"]), definition_source(declarations["encode"]),
            definition_source(declarations["adler"])]}
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        before, prior_calls = rows(runtime), len(calls)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, corrected) == output and runtime.invoke(failed_request) == failed
        assert rows(runtime) == before and len(calls) == prior_calls
        assert len(executions(runtime)) == 2 and sink.read_bytes() == b"sentinel|"


def pre_admission_malformed_later_octet_and_code_identity_refusals(tmp_path, monkeypatch):
    calls = evaluations(monkeypatch)
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = retain_module(runtime, root, "byte_adler32")
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            before = rows(runtime)
            submitted = {"id": "bad-" + field, "op": "definition.put", "args": {
                "body": adler32_definition({**code, field: "0" * 64})}}
            receipt = runtime.invoke(submitted)
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
            assert_only_refusal_recorded(runtime, before, submitted, receipt)
        leaf = put(runtime, adler32_definition(code))
        node = edit(runtime, root, [add("adler", leaf)])["refs"]["adler"]
        for identity, supplied, expected in (
                ("missing", {}, "missing_port"),
                ("wrong-tag", {"input": {"kind": "text", "value": "private-payload"}}, "invalid_command")):
            before = rows(runtime)
            submitted = request(runtime, node, identity, supplied)
            receipt = runtime.invoke(submitted)
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == expected
            assert_only_refusal_recorded(runtime, before, submitted, receipt)
        for index, bad in enumerate(([97, True], [97, 256], [97, "private-payload"])):
            before = rows(runtime)
            submitted = request(runtime, node, "bad-input-" + str(index), {"input": tagged(bad)})
            receipt = runtime.invoke(submitted)
            assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
            assert receipt["error"]["code"] == "invalid_command"
            assert "private-payload" not in json.dumps(receipt)
            assert_only_refusal_recorded(runtime, before, submitted, receipt)
        assert executions(runtime) == [] and calls == []


@pytest.mark.parametrize("scenario", [
    editable_composition_retains_original_numeric_evidence_after_reopen,
    admitted_size_failure_fresh_correction_and_sqlite_reopen,
    pre_admission_malformed_later_octet_and_code_identity_refusals,
], ids=lambda scenario: scenario.__name__)
def test_installed_workspace(scenario, installed_candidate, request, tmp_path, monkeypatch):
    if installed_candidate is None:
        scenario(tmp_path, monkeypatch)
        return
    environment = dict(os.environ, PYTHONPATH=str(installed_candidate),
                       PLAINA_ADLER_TARGET=str(installed_candidate), PYTHONNOUSERSITE="1")
    result = run_python(["-m", "pytest", request.node.nodeid, "-q", "-o", "pythonpath=",
                         "-o", "addopts=", "-p", "no:cacheprovider", "-W", "error"], ROOT, environment)
    assert "1 passed" in result, result
