"""Literal protocol field oracles and real installed-wheel/FileStore/SQLite evidence.

Build first: python -B tests/test_octet_fields.py <fresh-task-scratch>
Run pytest with that scratch directory's target on PYTHONPATH.
"""

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import importlib.metadata
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from textwrap import dedent
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]


def install_candidate(scratch):
    """Build exact copied sources and install outside the shared dependency cache."""
    scratch = Path(scratch).resolve()
    scratch.mkdir(parents=True, exist_ok=False)
    project = scratch / "candidate"
    project.mkdir()
    for name in ("pyproject.toml", "README.md"):
        shutil.copy2(ROOT / name, project / name)
    shutil.copytree(ROOT / "src", project / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info"))
    temporary = scratch / "temporary"
    temporary.mkdir()
    environment = dict(os.environ, TMP=str(temporary), TEMP=str(temporary),
                       PIP_CACHE_DIR=str(scratch / "pip-cache"))
    wheels, target = scratch / "wheels", scratch / "target"
    subprocess.run([sys.executable, "-B", "-m", "pip", "wheel", "--no-index", "--no-deps",
                    "--no-build-isolation", "--wheel-dir", str(wheels), str(project)],
                   cwd=scratch, env=environment, check=True)
    wheel, = wheels.glob("*.whl")
    subprocess.run([sys.executable, "-B", "-m", "pip", "install", "--no-index", "--no-deps",
                    "--no-compile", "--target", str(target), str(wheel)],
                   cwd=scratch, env=environment, check=True)
    evidence = {"target": str(target), "wheel": str(wheel),
                "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "module_sha256": hashlib.sha256((target / "plaina/octet_fields.py").read_bytes()).hexdigest()}
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    install_candidate(sys.argv[1])
    raise SystemExit


import pytest

from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
from plaina.definitions import text_definition
import plaina.hex_nodes as hex_nodes
import plaina.math_nodes as math_nodes
import plaina.octet_fields as fields
import plaina.text as text_module
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore
from test_runtime import add, binding, edit, page, put, saved, JSON
from test_octet_bitwise import (capture, change, definition_source, evaluate, request,
                               rows, state_source, SENTINEL)


def tagged(value):
    return {"kind": "json", "value": value}


def observed(value, sources=None):
    return {"value": tagged(value), "sources": [] if sources is None else sources}


def inputs(octets, offset, width, **extra):
    return {name: observed(value) for name, value in
            {"input": octets, "offset": offset, "width": width, **extra}.items()}


def compact(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def rejects(code, function, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code, "message": "Octet field request rejected",
                                  "refs": [], "evidence": []}


class IntSubclass(int):
    pass


class ListSubclass(list):
    pass


class FloatSubclass(float):
    pass


def test_independent_msb_vectors_and_detached_results():
    # Authored bit strings specify both the selected integer and complete output.
    for bits, offset, width, value, expected, extracted in [
        ("1011001001101100", 3, 7, 0, "1010000000101100", 73),
        ("1011001001101100", 3, 7, 127, "1011111111101100", 73),
        ("1011001001101100", 0, 16, 0x1234, "0001001000110100", 0xB26C),
        ("0000000000000000", 7, 2, 3, "0000000110000000", 0),
        ("1111111111111111", 5, 9, 0x101, "1111110000000111", 511),
        ("1011001001101100", 15, 1, 1, "1011001001101101", 0),
    ]:
        original = [int(bits[index:index + 8], 2) for index in range(0, len(bits), 8)]
        expected_octets = [int(expected[index:index + 8], 2) for index in range(0, len(expected), 8)]
        assert fields.extract_field(original, offset, width) == extracted
        result = fields.replace_field(original, offset, width, value)
        assert result == expected_octets
        assert fields.extract_field(expected_octets, offset, width) == value
        assert original == [int(bits[:8], 2), int(bits[8:], 2)]
        assert result is not original
    assert fields.extract_field([255] * 32, 0, 256) == 2**256 - 1
    assert fields.replace_field([0] * 32, 0, 256, 2**256 - 1) == [255] * 32
    # The largest unaligned selection spans 33 octets; keep both outside bits.
    assert fields.replace_field([255] * 33, 7, 256, 0) == [254] + [0] * 31 + [1]
    supplied = inputs([178, 108], 3, 7, replacement=0)
    before = deepcopy(supplied)
    result = fields.execute_replace(None, supplied)
    assert result == {"value": tagged([160, 44])}
    result["value"]["value"][0] = 0
    assert supplied == before
    assert fields.execute_extract(None, inputs([178, 108], 3, 7)) == {"value": tagged(73)}


def test_complete_payload_validation_precedes_selection_and_never_coerces():
    cycle = []
    cycle.append(cycle)
    for bad in [None, False, "private-payload", b"bytes", (0,), ListSubclass([0]),
                [True], [0, IntSubclass(1)], [0, -1], [0, 256], [0, 1.0],
                [0, None], [0, {}], [0, []], [0, object()], [0, float("inf")],
                [0, float("nan")], cycle]:
        rejects("invalid_command", fields.extract_field, bad, 0, 1)
        rejects("invalid_command", fields.replace_field, bad, -1, 0, 0)
    for selector in [None, False, 1.0, "1", [], {}, -1]:
        rejects("invalid_selection", fields.extract_field, [0], selector, 1)
        rejects("invalid_selection", fields.replace_field, [0], 0, selector, 0)
    for offset, width in [(0, 0), (0, 257), (8, 1), (7, 2), (2**256, 1)]:
        rejects("invalid_selection", fields.extract_field, [0], offset, width)
    rejects("invalid_selection", fields.extract_field, [], 0, 1)
    rejects("invalid_selection", fields.replace_field, [], 0, 1, 0)
    for value in [None, False, 1.0, "1", [], {}, -1, 128, 2**256]:
        rejects("invalid_selection", fields.replace_field, [178, 108], 3, 7, value)
    for value in [IntSubclass(0), FloatSubclass(0), float("inf"), float("nan")]:
        rejects("invalid_command", fields.replace_field, [0], 0, 1, value)
        rejects("invalid_command", fields.extract_field, [0], value, 1)
    rejects("invalid_command", fields.extract_field, [0], 0, IntSubclass(1))
    rejects("invalid_command", fields.replace_field, [0, 0, True], 0, 1, 0)
    rejects("invalid_command", fields.execute_replace, None, inputs([0, 0, True], 0, 1, replacement=0))
    rejects("invalid_utf8", fields.extract_field, [0, "private\udfff"], 0, 1)
    rejects("invalid_utf8", fields.replace_field, [0], {"unused": "private\ud800"}, 1, 0)


def test_complete_observations_sources_and_unused_data_are_validated():
    valid = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    for bad in [None, {}, {"input": observed([0])}, {**inputs([0], 0, 1), "extra": None},
                {**inputs([0], 0, 1), "width": {"value": tagged(1)}},
                {**inputs([0], 0, 1), "width": {"value": {"kind": "text", "value": "1"}, "sources": []}}]:
        rejects("invalid_command", fields.execute_extract, None, bad)
    for source in [{}, {**valid, "revision": False}, {**valid, "kind": "unknown"},
                   {**valid, "extra": "private"}, {**valid, "ref": {"workspace": "w"}}]:
        supplied = inputs([0], 0, 1)
        supplied["width"]["sources"] = [valid, source]
        rejects("invalid_command", fields.execute_extract, None, supplied)
    for unused, code in [("private\ud800", "invalid_utf8"), (float("nan"), "invalid_command"),
                         (object(), "invalid_command")]:
        supplied = inputs([0], 0, 1)
        supplied["width"]["sources"] = [valid, {**valid, "unused": unused}]
        rejects(code, fields.execute_extract, None, supplied)
    supplied = inputs([0], 0, 1)
    supplied["width"]["sources"].append(supplied)
    rejects("invalid_command", fields.execute_extract, None, supplied)


def test_inclusive_octet_limit_and_exact_complete_request_byte_boundaries():
    assert fields.extract_field([0] * 16384, 131071, 1) == 0
    assert fields.replace_field([0] * 16384, 131071, 1, 1) == [0] * 16383 + [1]
    assert fields.execute_replace(None, inputs([0] * 16384, 131071, 1, replacement=1)) == {
        "value": tagged([0] * 16383 + [1])}
    rejects("size_limit", fields.extract_field, [0] * 16385, 0, 1)
    rejects("size_limit", fields.execute_extract, None, inputs([0] * 16385, 0, 1))
    # Independent compact JSON oracle: tags and all direct operands count.
    octets = [255] * 16384
    direct = {"input": tagged(octets), "offset": tagged(0), "width": tagged(1),
              "replacement": tagged(0)}
    excess = len(compact(direct)) - 65536
    octets[:excess // 2] = [0] * (excess // 2)
    if excess % 2:
        octets[excess // 2] = 10
    assert len(compact(direct)) == 65536
    assert fields.replace_field(octets, 0, 1, 0) == octets
    octets[0] = 10
    assert len(compact(direct)) == 65537
    rejects("size_limit", fields.replace_field, octets, 0, 1, 0)

    supplied = inputs([0], 0, 1)
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"},
              "revision": '"\\\n' * 50}
    supplied["width"]["sources"].append(source)
    source["revision"] += "r" * (65536 - len(compact(supplied)))
    assert len(compact(supplied)) == 65536
    assert fields.execute_extract(None, supplied) == {"value": tagged(0)}
    source["revision"] += "r"
    rejects("size_limit", fields.execute_extract, None, supplied)
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_depth_and_value_limits_cover_unused_observation_metadata():
    limits = Limits(max_bytes=65536, max_depth=16, max_values=32768)
    supplied = inputs([0], 0, 1)
    # Unused metadata still contributes to the complete request's value budget.
    supplied["unused"] = [None] * 32768
    with pytest.raises(SerializationError) as caught:
        encode_json(supplied, limits=limits)
    assert caught.value.code == "value_limit"
    rejects("size_limit", fields.execute_extract, None, supplied)
    for depth, expected in [(16, "invalid_selection"), (17, "size_limit")]:
        nested = 0
        for _ in range(depth - 2):
            nested = [nested]
        rejects(expected, fields.extract_field, [0], nested, 1)


@pytest.fixture(scope="module", autouse=True)
def installed_candidate():
    distribution = importlib.metadata.distribution("plaina")
    direct = json.loads(distribution.read_text("direct_url.json"))
    location = urlsplit(direct["url"])
    assert location.scheme == "file"
    path = unquote(location.path)
    wheel = Path(path.lstrip("/") if os.name == "nt" else path)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert direct["archive_info"]["hashes"]["sha256"] == digest
    for module in (fields, hex_nodes, math_nodes, text_module):
        installed = Path(module.__file__).resolve()
        assert not installed.is_relative_to(ROOT / "src")
        assert installed.read_bytes() == (ROOT / "src/plaina" / installed.name).read_bytes()
    return digest


@pytest.fixture
def host(tmp_path, installed_candidate):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        assert isinstance(runtime.sources, FileStore)
        root = page(runtime)
        codes = {key: capture(runtime, root, Path(module.__file__).resolve()) for key, module in
                 [("fields", fields), ("hex", hex_nodes), ("math", math_nodes), ("text", text_module)]}
        yield runtime, root, codes


def test_detached_pure_definitions_use_exact_existing_schemas(host, monkeypatch):
    runtime, _, codes = host
    code = deepcopy(codes["fields"])
    assert code["entrypoint"] == "unused"
    missing_entrypoint = {key: value for key, value in code.items() if key != "entrypoint"}
    for operation in ("extract", "replace"):
        before = rows(runtime)
        rejects("invalid_declaration", fields.field_definition, missing_entrypoint, operation)
        rejects("invalid_declaration", fields.field_definition, {**code, "entrypoint": ""}, operation)
        with monkeypatch.context() as guard:
            guard.setattr(Path, "read_bytes", lambda *args: pytest.fail("Factory read source"))
            body = fields.field_definition(code, operation)
        assert rows(runtime) == before
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        ports = {port["id"]: port for port in body["ports"]}
        names = ["input", "offset", "width"] + (["replacement"] if operation == "replace" else [])
        assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
            *[(name, "in", "value", "one") for name in names],
            ("run", "in", "action", "one"), ("value", "out", "value", "one")]
        octets = hex_nodes.hex_definition(code, "encode")["ports"][0]["type"]
        number = math_nodes.math_definition(code, "add")["ports"][-1]["type"]
        assert ports["input"]["type"] == octets
        assert ports["offset"]["type"] == ports["width"]["type"] == JSON
        assert ports["run"]["type"] == {"type": "null"}
        assert ports["value"]["type"] == (octets if operation == "replace" else number)
        if operation == "replace":
            assert ports["replacement"]["type"] == number
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
        with evaluations() as calls:
            put(runtime, body)
        assert calls == []
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "mutated"
        body["implementation"]["code"]["source"]["object"] = "mutated"
        assert code == codes["fields"]
        assert fields.field_definition(code, operation)["ports"][0]["type"] == octets
    for operation in (None, [], False, "EXTRACT", "unsupported"):
        rejects("invalid_declaration", fields.field_definition, {}, operation)
    for code in (None, {}, [], {"source": "private-payload"}):
        rejects("invalid_declaration", fields.field_definition, code, "extract")


def test_source_artifact_mismatch_and_pre_admission_refusals(host):
    runtime, root, codes = host
    body = fields.field_definition(codes["fields"], "replace")
    definition = put(runtime, body)
    node = edit(runtime, root, [add("replace", definition)])["refs"]["replace"]
    for field, error in [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")]:
        damaged = deepcopy(body)
        damaged["implementation"]["code"][field] = "0" * 64
        refused = runtime.invoke({"id": field, "op": "definition.put", "args": {"body": damaged}})
        assert refused["error"]["code"] == error and refused["refs"] == {}
    valid = {"input": tagged([178, 108]), "offset": tagged(3), "width": tagged(7), "replacement": tagged(0)}
    for index, (overrides, error) in enumerate([
        ({}, "missing_port"), ({**valid, "input": {"kind": "text", "value": "b26c"}}, "invalid_command"),
        ({**valid, "input": tagged([178, 108, True])}, "invalid_command"),
        ({**valid, "input": tagged([178, 108, 256])}, "invalid_command"),
        ({**valid, "input": tagged([178, 108, 1.5])}, "invalid_command"),
        ({**valid, "replacement": tagged(False)}, "invalid_command")]):
        receipt = runtime.invoke(request(runtime, node, "refused-" + str(index), overrides))
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert receipt["refs"] == {}
    assert rows(runtime)["executions"] == []


def test_integral_float_in_unselected_suffix_retains_failure_after_correction(host):
    runtime, root, codes = host
    definition = put(runtime, fields.field_definition(codes["fields"], "replace"))
    node = edit(runtime, root, [add("replace", definition)])["refs"]["replace"]
    supplied = {"input": tagged([178, 108, 1.0]), "offset": tagged(3),
                "width": tagged(7), "replacement": tagged(0)}
    original = request(runtime, node, "float-suffix", supplied)
    receipt = runtime.invoke(original)
    assert receipt["disposition"] == "accepted" and receipt["error"] is None
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"]["code"] == "invalid_command"
    assert failed["inputs"] == inputs([178, 108, 1.0], 3, 7, replacement=0)
    assert type(failed["inputs"]["input"]["value"]["value"][2]) is float
    assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
    assert len(rows(runtime)["executions"]) == 1

    corrected = {**supplied, "input": tagged([178, 108, 1])}
    fresh = runtime.invoke(request(runtime, node, "integer-suffix", corrected))
    assert saved(runtime, fresh)["value"] == tagged([160, 44, 1])
    assert runtime.invoke(original) == receipt
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
    assert len(rows(runtime)["executions"]) == 2


@contextmanager
def evaluations():
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name in {
                "execute_extract", "execute_replace", "execute_encode", "execute_decode",
                "execute_equal", "text", "execute_sentinel"}:
            calls.append(frame.f_code.co_name)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def test_installed_hex_compositions_retention_correction_and_sqlite_reopen(host, tmp_path):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    sentinel = tmp_path / "effects"
    sentinel.write_bytes(b"sentinel\n")
    sink_source = tmp_path / "sentinel.py"
    sink_source.write_text(SENTINEL, encoding="utf-8", newline="\n")
    sink_code = capture(runtime, root, sink_source)
    sink_body = hex_nodes.hex_definition(codes["hex"], "encode")
    sink_body["ports"][0]["type"] = sink_body["ports"][-1]["type"]
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink_body["implementation"]["code"] = {**sink_code, "entrypoint": "execute_sentinel"}
    definitions = {"text": put(runtime, text_definition(codes["text"])),
        "decode": put(runtime, hex_nodes.hex_definition(codes["hex"], "decode")),
        "extract": put(runtime, fields.field_definition(codes["fields"], "extract")),
        "replace": put(runtime, fields.field_definition(codes["fields"], "replace")),
        "compare": put(runtime, math_nodes.math_definition(codes["math"], "equal")),
        "encode": put(runtime, hex_nodes.hex_definition(codes["hex"], "encode")),
        "sink": put(runtime, sink_body)}
    nodes = edit(runtime, root, [
        add("text", definitions["text"], initial={"text": "b26c"}),
        add("decode", definitions["decode"]),
        add("extract", definitions["extract"], {"offset": tagged(3), "width": tagged(7)}),
        add("replace", definitions["replace"], {"offset": tagged(3), "width": tagged(7), "replacement": tagged(0)}),
        add("compare", definitions["compare"], {"right": tagged(73)}),
        add("encode", definitions["encode"]),
        add("sink", definitions["sink"], {"path": str(sentinel)}),
        *[binding((a, "value"), (b, port)) for a, b, port in [
            ("text", "decode", "input"), ("decode", "extract", "input"),
            ("extract", "compare", "left"), ("decode", "replace", "input"),
            ("replace", "encode", "input"), ("encode", "sink", "input")]]])["refs"]
    change(runtime, nodes["text"], "B26C")
    change(runtime, nodes["text"], "b26c")
    before = rows(runtime)
    for _ in range(2):
        assert evaluate(runtime, nodes["extract"])["value"] == tagged(73)
        assert evaluate(runtime, nodes["compare"])["value"] == tagged(True)
        assert evaluate(runtime, nodes["replace"])["value"] == tagged([160, 44])
        assert evaluate(runtime, nodes["encode"])["value"] == {"kind": "text", "value": "a02c"}
    assert rows(runtime) == before and before["executions"] == []
    assert sentinel.read_bytes() == b"sentinel\n"
    state = state_source(runtime, nodes["text"])
    consumed = inputs([178, 108], 3, 7, replacement=0)
    consumed["input"]["sources"] = [state, definition_source(definitions["text"]),
                                      definition_source(definitions["decode"])]
    original_request = request(runtime, nodes["replace"], "retain-original")
    with evaluations() as calls:
        receipt = runtime.invoke(original_request)
    assert receipt["error"] is None and receipt["disposition"] == "accepted"
    assert calls == ["text", "execute_decode", "execute_replace"]
    body = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert body["status"] == "succeeded" and body["inputs"] == consumed
    retained = saved(runtime, receipt)
    assert retained == {"value": tagged([160, 44]), "sources": consumed["input"]["sources"] + [
        definition_source(definitions["replace"])]}
    assert hex_nodes.encode_hex(retained["value"]["value"]) == "a02c"
    assert len(rows(runtime)["executions"]) == 1
    closure = runtime.inspect(body["closure"])["body"]["nodes"]
    for key, code_key, entry in [("text", "text", "plaina.text:text"), ("decode", "hex", "execute_decode"),
                                ("replace", "fields", "execute_replace")]:
        assert closure[nodes[key]["object"]]["definition"]["implementation"]["code"] == {
            **codes[code_key], "entrypoint": entry}
        assert closure[nodes[key]["object"]]["instance"]["definition"] == definitions[key]
    detached = saved(runtime, receipt)
    detached["value"]["value"][0] = 0
    assert saved(runtime, receipt) == retained

    # Syntactically valid octets, but the selected field no longer fits.
    change(runtime, nodes["text"], "ff")
    before = rows(runtime)
    assert evaluate(runtime, nodes["replace"])["error"]["code"] == "invalid_selection"
    assert rows(runtime) == before
    failed_request = request(runtime, nodes["replace"], "retain-failure")
    failed_receipt = runtime.invoke(failed_request)
    assert failed_receipt["disposition"] == "accepted" and failed_receipt["error"] is None
    failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"]["code"] == "invalid_selection"
    assert failed["inputs"]["input"] == observed([255], [state_source(runtime, nodes["text"]),
        definition_source(definitions["text"]), definition_source(definitions["decode"])])
    assert saved(runtime, failed_receipt)["error"]["code"] == "execution_unsuccessful"
    change(runtime, nodes["text"], "ffff")
    fresh_request = request(runtime, nodes["replace"], "retain-correction")
    fresh_receipt = runtime.invoke(fresh_request)
    corrected = saved(runtime, fresh_receipt)
    assert corrected["value"] == tagged([224, 63])
    fresh_body = runtime.inspect(fresh_receipt["refs"]["execution"])["body"]
    assert fresh_body["inputs"]["input"] == observed([255, 255], [state_source(runtime, nodes["text"]),
        definition_source(definitions["text"]), definition_source(definitions["decode"])])
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
    assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
    assert len(rows(runtime)["executions"]) == 3 and sentinel.read_bytes() == b"sentinel\n"
    extraction_request = request(runtime, nodes["extract"], "retain-extraction")
    extraction_receipt = runtime.invoke(extraction_request)
    extraction = runtime.inspect(extraction_receipt["refs"]["execution"])["body"]
    assert extraction["status"] == "succeeded"
    assert extraction["inputs"] == {name: observation for name, observation in fresh_body["inputs"].items()
                                       if name != "replacement"}
    extracted = saved(runtime, extraction_receipt)
    assert extracted == {"value": tagged(127), "sources": fresh_body["inputs"]["input"]["sources"] + [
        definition_source(definitions["extract"])]}
    extraction_closure = runtime.inspect(extraction["closure"])["body"]["nodes"]
    pinned = extraction_closure[nodes["extract"]["object"]]
    assert pinned["instance"]["definition"] == definitions["extract"]
    assert pinned["definition"]["implementation"]["code"] == {**codes["fields"], "entrypoint": "execute_extract"}
    assert len(rows(runtime)["executions"]) == 4
    runtime.close()
    with open_workspace(workspace) as reopened:
        before = rows(reopened)
        with evaluations() as calls:
            assert saved(reopened, receipt) == retained
            assert saved(reopened, fresh_receipt) == corrected
            assert saved(reopened, failed_receipt)["error"]["code"] == "execution_unsuccessful"
            assert reopened.inspect(receipt["refs"]["execution"])["body"] == body
            assert reopened.inspect(failed_receipt["refs"]["execution"])["body"] == failed
            assert reopened.inspect(fresh_receipt["refs"]["execution"])["body"] == fresh_body
            assert saved(reopened, extraction_receipt) == extracted
            assert reopened.inspect(extraction_receipt["refs"]["execution"])["body"] == extraction
            for original, expected in [(original_request, receipt), (failed_request, failed_receipt),
                                       (fresh_request, fresh_receipt), (extraction_request, extraction_receipt)]:
                assert reopened.invoke(original) == expected
        assert calls == [] and rows(reopened) == before
        for code in codes.values():
            observation = reopened.read({"kind": "capture", "capture": code["source"]})
            assert hashlib.sha256(observation["value"]["value"].encode("utf-8")).hexdigest() == code["sha256"]
        assert sentinel.read_bytes() == b"sentinel\n"
        effect_request = request(reopened, nodes["sink"], "explicit-sentinel")
        effect = reopened.invoke(effect_request)
        assert effect["error"] is None
        assert reopened.inspect(effect["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sentinel.read_bytes() == b"sentinel\nEFFECT\n"
        assert reopened.invoke(effect_request) == effect
        assert sentinel.read_bytes() == b"sentinel\nEFFECT\n"


def documented_literal_example():
    from plaina.octet_fields import extract_field, replace_field
    from plaina.hex_nodes import decode_hex, encode_hex
    from plaina.math_nodes import calculate

    packet = decode_hex("b26c")
    assert extract_field(packet, 3, 7) == 73
    assert calculate("equal", extract_field(packet, 3, 7), 73) is True
    assert replace_field(packet, 3, 7, 0) == [160, 44]
    assert encode_hex(replace_field(packet, 3, 7, 0)) == "a02c"
    assert packet == [178, 108]


def test_documented_literal_example():
    guide = ROOT / "docs/octet-fields.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    body = inspect.getsource(documented_literal_example).split("\n", 1)[1]
    assert example == dedent(body)
    documented_literal_example()
