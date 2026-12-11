"""Literal codec oracles and installed retained-source workspace compositions.

Run this file as a script with a fresh scratch directory to build/install the
candidate, then run pytest with the printed target directory on PYTHONPATH.
"""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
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
    installed = target / "plaina/hex_nodes.py"
    candidate = ROOT / "src/plaina/hex_nodes.py"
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


import importlib
from copy import deepcopy

import pytest

from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
import plaina.hex_nodes as codec
from plaina.definitions import text_definition
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.serialization import Limits


def rejects(operation, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        operation(value)
    assert caught.value.error["code"] == code
    assert caught.value.error["refs"] == caught.value.error["evidence"] == []
    assert "private-payload" not in str(caught.value.error)
    if code != "invalid_declaration":
        assert caught.value.error["message"] == "Hex conversion rejected"


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


class StringSubclass(str):
    pass


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def leaf_input(kind, value, sources=None):
    return {"input": {"value": {"kind": kind, "value": value},
                      "sources": [] if sources is None else sources}}


def test_literal_vectors_all_octets_and_detached_results():
    for octets, text in [([], ""), ([0, 15, 16, 255], "000f10ff"),
                         ([97, 98, 99], "616263"), ([0, 255, 16], "00ff10")]:
        original = octets.copy()
        encoded = codec.encode_hex(octets)
        decoded = codec.decode_hex(text)
        assert encoded == text and type(encoded) is str
        assert decoded == original and type(decoded) is list
        assert all(type(item) is int for item in decoded)
        decoded.append(17)
        assert octets == original
    assert codec.decode_hex("000F10fF") == [0, 15, 16, 255]
    # Complete literal wire, independent of the converter and any second hex codec.
    wire = (
        "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
        "202122232425262728292a2b2c2d2e2f303132333435363738393a3b3c3d3e3f"
        "404142434445464748494a4b4c4d4e4f505152535455565758595a5b5c5d5e5f"
        "606162636465666768696a6b6c6d6e6f707172737475767778797a7b7c7d7e7f"
        "808182838485868788898a8b8c8d8e8f909192939495969798999a9b9c9d9e9f"
        "a0a1a2a3a4a5a6a7a8a9aaabacadaeafb0b1b2b3b4b5b6b7b8b9babbbcbdbebf"
        "c0c1c2c3c4c5c6c7c8c9cacbcccdcecfd0d1d2d3d4d5d6d7d8d9dadbdcdddedf"
        "e0e1e2e3e4e5e6e7e8e9eaebecedeeeff0f1f2f3f4f5f6f7f8f9fafbfcfdfeff")
    assert codec.encode_hex(list(range(256))) == wire
    assert codec.decode_hex(wire) == list(range(256))


def test_strict_types_complete_later_members_and_suffixes():
    for value in [None, False, 0, "private-payload", b"abc", bytearray(b"abc"),
                  (1, 2), iter([0, 1]), ListSubclass([0]), [False], [0, True],
                  [0, IntSubclass(1)], [0, -1], [0, 256], [0, 1.0],
                  [0, "private-payload"], [0, None], [0, []], [0, {}], [0, "\ud800"]]:
        rejects(codec.encode_hex, value)
    for value in [None, [], b"00", StringSubclass("00"), "0", "000", "0x00", "0Xff",
                  " 00", "00 ", "00\t", "00\r\n", "00:ff", "00-ff", "00_ff", "00\x00",
                  "00private-payload", "00gg", "00ff[]", "\uff10\uff10", "\u0430a", "\u00e9"]:
        rejects(codec.decode_hex, value)
    for value in ["\ud800", "00\udfff", "00" * 16384 + "\ud800"]:
        rejects(codec.decode_hex, value, "invalid_utf8")
    rejects(codec.encode_hex, [0] * 16384 + ["private-payload"])
    rejects(codec.decode_hex, "00" * 16384 + "gg")


def test_raw_count_raw_text_and_independent_json_budgets():
    assert codec.encode_hex([0] * 16384) == "00" * 16384
    assert codec.decode_hex("00" * 16384) == [0] * 16384
    rejects(codec.encode_hex, [0] * 16385, "size_limit")
    rejects(codec.decode_hex, "00" * 16385, "size_limit")
    # Raw Text's exact/one-over budgets cannot bypass the earlier decoded count.
    for length in [65536, 65537]:
        rejects(codec.decode_hex, "0" * length, "size_limit")
    exact_request = [255] * 16383 + [10]
    assert len(compact(exact_request)) == 65536
    assert codec.encode_hex(exact_request) == "ff" * 16383 + "0a"
    over_request = [255] * 16383 + [100]
    assert len(compact(over_request)) == 65537
    rejects(codec.encode_hex, over_request, "size_limit")
    exact_result = [255] * 16377 + [10]
    assert len(compact(tagged("json", exact_result))) == 65536
    assert codec.decode_hex("ff" * 16377 + "0a") == exact_result
    assert len(compact(tagged("json", [255] * 16377 + [100]))) == 65537
    rejects(codec.decode_hex, "ff" * 16377 + "64", "size_limit")
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_complete_leaf_request_and_output_wrapper_limits():
    exact = leaf_input("json", [255] * 16369 + [0])
    assert len(compact(exact)) == 65536
    assert codec.execute_encode(None, exact) == {"value": tagged("text", "ff" * 16369 + "00")}
    over = leaf_input("json", [255] * 16369 + [10])
    assert len(compact(over)) == 65537
    rejects(lambda value: codec.execute_encode(None, value), over, "size_limit")
    octets = [255] * 16374 + [10, 0]
    assert len(compact({"value": tagged("json", octets)})) == 65536
    assert codec.execute_decode(None, leaf_input("text", "ff" * 16374 + "0a00")) == {
        "value": tagged("json", octets)}
    assert len(compact({"value": tagged("json", [255] * 16374 + [100, 0])})) == 65537
    # The helper's tagged result fits; the leaf's additional output map does not.
    assert codec.decode_hex("ff" * 16374 + "6400") == [255] * 16374 + [100, 0]
    rejects(lambda value: codec.execute_decode(None, value),
            leaf_input("text", "ff" * 16374 + "6400"), "size_limit")


def test_leaf_shape_nested_detachment_and_provenance_budget():
    inputs = leaf_input("json", [0, 15, 16, 255])
    before = deepcopy(inputs)
    first = codec.execute_encode(None, inputs)
    assert inputs == before
    inputs["input"]["value"]["value"][1] = 0
    assert first == {"value": tagged("text", "000f10ff")}
    supplied = leaf_input("text", "000F10fF")
    result = codec.execute_decode(None, supplied)
    result["value"]["value"][0] = 99
    assert codec.execute_decode(None, supplied) == {"value": tagged("json", [0, 15, 16, 255])}
    for value in [None, {}, {"input": {}}, {"input": {"value": tagged("text", "00")}},
                  leaf_input("json", "00"), leaf_input("text", "00", [{}]),
                  {"input": {"value": {"kind": "text", "value": "00", "extra": 0}, "sources": []}}]:
        rejects(lambda request: codec.execute_decode(None, request), value)
    # Valid public Source records count toward the complete request budget.
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    request = leaf_input("text", "00", [source])
    padding = 65536 - len(compact(request))
    source["revision"] += "r" * padding
    assert len(compact(request)) == 65536
    assert codec.execute_decode(None, request) == {"value": tagged("json", [0])}
    source["revision"] += "r"
    rejects(lambda value: codec.execute_decode(None, value), request, "size_limit")


def test_public_limits_and_preflight_precede_real_conversion(monkeypatch):
    boundaries, conversions = [], []
    real_encode, real_decode = codec.encode_json, codec.decode_json
    caller = [0, 15, 16, 255]

    def encode(value, *, limits):
        boundaries.append(("encode", limits))
        return real_encode(value, limits=limits)

    def decode(value, *, limits):
        boundaries.append(("decode", limits))
        return real_decode(value, limits=limits)

    class ObservedBytes:
        def __new__(cls, value):
            conversions.append(("encode", value.copy()))
            caller[1] = 99  # After serialization; the actual codec sees detached data.
            return bytes(value)

        @staticmethod
        def fromhex(value):
            conversions.append(("decode", value))
            return bytes.fromhex(value)

    monkeypatch.setattr(codec, "encode_json", encode)
    monkeypatch.setattr(codec, "decode_json", decode)
    monkeypatch.setattr(codec, "bytes", ObservedBytes, raising=False)
    rejects(codec.encode_hex, [0] * 16384 + [True])
    rejects(codec.encode_hex, [0] * 16385, "size_limit")
    rejects(codec.decode_hex, "00" * 16384 + "gg")
    rejects(codec.decode_hex, "00" * 16385, "size_limit")
    assert conversions == []
    assert codec.encode_hex(caller) == "000f10ff"
    assert codec.decode_hex("000F10fF") == [0, 15, 16, 255]
    assert conversions == [("encode", [0, 15, 16, 255]), ("decode", "000F10fF")]
    assert boundaries == [(kind, Limits(65536, 16, 32768))
                          for kind in ["encode", "decode"] * 4]
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    # Admissible Source records still exhaust the complete request's resources.
    rejects(lambda request: codec.execute_decode(None, request),
            leaf_input("text", "00", [source] * 3000), "size_limit")


def test_documented_literal_helper_example():
    guide = ROOT / "docs/hex-nodes.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})

def command(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def connect(source, target, port="input"):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def tagged(kind, value):
    return {"kind": kind, "value": value}


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def submission(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": inputs or {}, "parent": None}


def output_request(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def rows(runtime):
    """Independent full-row snapshots, including immutable bytes, for every table."""
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        tables = database.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: database.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall()
                for name, in tables}


def occurrence_rows(runtime):
    return rows(runtime)["executions"]


def source_rows(runtime):
    return {key: value for key, value in rows(runtime).items() if key.startswith("source_")}


def captured_code(runtime, root, module):
    path = Path(module.__file__).resolve()
    assert path.read_bytes() == (ROOT / "src/plaina" / path.name).read_bytes()
    assert not path.is_relative_to(ROOT / "src")
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Install the candidate wheel into a task-owned target"
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    return {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Transport"})["refs"]["composition"]
        codes = {"codec": captured_code(runtime, root, codec),
                 "library": captured_code(runtime, root, library),
                 "text": captured_code(runtime, root, importlib.import_module("plaina.text"))}
        yield runtime, root, codes


def authored(runtime, root, source, body):
    file = command(runtime, "file.create", {"owner": root, "relative_path": uuid.uuid4().hex + ".py",
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    body["implementation"]["code"] = {"source": capture,
        "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(), "entrypoint": "execute",
        "artifact_sha256": runtime.describe()["artifact_sha256"]}
    return put(runtime, body)


def sink(runtime, root, code, path, operation="encode"):
    body = codec.hex_definition(code, operation)
    body["ports"][0]["type"] = body["ports"][-1]["type"]
    body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    source = '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(b"UNEXPECTED SINK EFFECT")
    return {"value": inputs["input"]}
'''
    return authored(runtime, root, source, body)


def state_producer(runtime, root, code, output_schema, initial):
    body = codec.hex_definition(code, "encode")
    body["ports"] = [{"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
                      "type": output_schema}]
    body["state"] = {"schema": {"type": "object", "required": ["data"],
        "additionalProperties": False, "properties": {"data": output_schema}}, "initial": {"data": initial}}
    source = '''def execute(context, inputs):
    observed = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": observed["value"]["value"]["data"], "sources": observed["sources"]}}
'''
    return authored(runtime, root, source, body)


def change_state(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": value})


def definition_source(definition):
    return {"kind": "definition", **definition}


def count_evaluations(monkeypatch, runtime):
    """Count actual delegated leaves; all validation and persistence stay real."""
    counts = []
    original = runtime._leaf

    def load(code):
        function = original(code)

        def execute(context, inputs):
            counts.append((code["sha256"], code["entrypoint"]))
            return function(context, inputs)

        return execute

    monkeypatch.setattr(runtime, "_leaf", load)
    return counts


@pytest.mark.parametrize("operation", ["encode", "decode"])
def test_declarations_detach_nested_schemas_code_and_do_no_io(operation, monkeypatch):
    code = {"source": {"workspace": "not-opened", "object": "not-read"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "never-executed"}

    def forbidden(*args, **kwargs):
        pytest.fail("Declaration factory must not read or load source")

    with monkeypatch.context() as guard:
        guard.setattr(Path, "read_bytes", forbidden)
        body = codec.hex_definition(code, operation)
    assert body["defaults"] == {}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
        ("input", "in", "value", "one"), ("run", "in", "action", "one"), ("value", "out", "value", "one")]
    assert body["ports"][1]["type"] == {"type": "null"}
    existing = library.node_definition(code, "encode_text" if operation == "encode" else "decode_text")
    assert body["ports"][0]["type"] == existing["ports"][-1]["type"]
    assert body["ports"][-1]["type"] == existing["ports"][0]["type"]
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
    body["implementation"]["code"]["source"]["object"] = "mutated"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "mutated"
    assert code["source"]["object"] == "not-read"
    assert codec.hex_definition(code, operation)["ports"][0]["type"] == existing["ports"][-1]["type"]
    code["source"]["workspace"] = "mutated"
    assert body["implementation"]["code"]["source"]["workspace"] == "not-opened"


@pytest.mark.parametrize("operation", [None, [], {}, False, "encode_hex", "decode_text", "ENCODE", StringSubclass("encode")])
def test_unsupported_operations_are_payload_free(operation):
    rejects(lambda value: codec.hex_definition({}, value), operation, "invalid_declaration")


@pytest.mark.parametrize("code", [None, [], {}, {"source": {"private-payload": []}}])
def test_malformed_code_records_refuse_without_source_access(code):
    rejects(lambda value: codec.hex_definition(value, "encode"), code, "invalid_declaration")


@pytest.mark.parametrize("operation,settings,overrides,error", [
    ("encode", {}, {}, "missing_port"), ("decode", {}, {}, "missing_port"),
    ("encode", {"input": tagged("text", "private-payload")}, {}, "invalid_result"),
    ("decode", {"input": tagged("json", [0])}, {}, "invalid_result"),
    ("encode", {}, {"input": tagged("text", "private-payload")}, "invalid_command"),
    ("decode", {}, {"input": tagged("json", [0])}, "invalid_command"),
    ("encode", {"input": tagged("json", [0, 256])}, {}, "invalid_result"),
    ("encode", {"input": tagged("json", [0, True])}, {}, "invalid_result"),
    ("encode", {"input": tagged("json", [0, {}])}, {}, "invalid_result"),
])
def test_runtime_refuses_bad_tags_and_later_members_before_admission(host, operation, settings, overrides, error):
    runtime, root, codes = host
    definition = put(runtime, codec.hex_definition(codes["codec"], operation))
    node = edit(runtime, root, [add("target", definition, settings)])["target"]
    before = source_rows(runtime)
    receipt = runtime.invoke({"id": "refused", "op": "execution.submit",
        "args": submission(runtime, node, overrides)})
    assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
    assert receipt["error"]["code"] == error
    assert "private-payload" not in str(receipt)
    assert occurrence_rows(runtime) == [] and source_rows(runtime) == before


@pytest.mark.parametrize("operation,value", [("decode", "private-payload\ud800"),
                                            ("encode", [0, "private-payload\udfff"])])
def test_invalid_unicode_cannot_bypass_real_command_admission(host, operation, value):
    runtime, root, codes = host
    definition = put(runtime, codec.hex_definition(codes["codec"], operation))
    kind = "text" if operation == "decode" else "json"
    before = runtime.inspect(root)
    sources_before = source_rows(runtime)
    refused = runtime.invoke({"id": "invalid-unicode", "op": "graph.edit", "args": {
        "composition": root, "expected_revision": before["body"]["graph_revision"],
        "edits": [add("invalid", definition, {"input": tagged(kind, value)})]}})
    assert refused["error"]["code"] == "invalid_utf8"
    assert "private-payload" not in str(refused)
    assert runtime.inspect(root) == before
    assert occurrence_rows(runtime) == [] and source_rows(runtime) == sources_before


@pytest.mark.parametrize("damage,error", [("digest", "integrity_error"), ("artifact", "invalid_version"),
                                          ("source", "capture_missing")])
def test_real_source_digest_and_installed_artifact_refusals(host, damage, error):
    runtime, _, codes = host
    body = codec.hex_definition(codes["codec"], "decode")
    # First publish a real valid declaration so caching cannot bypass validation.
    put(runtime, body)
    if damage == "digest":
        body["implementation"]["code"]["sha256"] = "0" * 64
    elif damage == "artifact":
        body["implementation"]["code"]["artifact_sha256"] = "0" * 64
    else:
        body["implementation"]["code"]["source"]["object"] = "absent-capture"
    before = source_rows(runtime)
    refused = runtime.invoke({"id": "damaged-definition", "op": "definition.put", "args": {"body": body}})
    assert refused["error"]["code"] == error and refused["refs"] == {}
    assert occurrence_rows(runtime) == [] and source_rows(runtime) == before


@pytest.mark.parametrize("direction", ["encode", "decode"])
def test_text_composition_retains_only_selected_leaf_and_reopens_exact_evidence(
        host, tmp_path, monkeypatch, direction):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"effect sentinel\r\n")
    definitions = {
        "text": put(runtime, text_definition(codes["text"])),
        "utf8": put(runtime, library.node_definition(codes["library"], "encode_text")),
        "encode": put(runtime, codec.hex_definition(codes["codec"], "encode")),
        "decode": put(runtime, codec.hex_definition(codes["codec"], "decode")),
        "plain": put(runtime, library.node_definition(codes["library"], "decode_text")),
        "sink": sink(runtime, root, codes["codec"], sentinel)}
    assert occurrence_rows(runtime) == []
    refs = edit(runtime, root, [
        add(key, definition, {"path": str(sentinel)} if key == "sink" else None,
            {"text": "abc"} if key == "text" else None)
        for key, definition in definitions.items()] + [connect(a, b) for a, b in
            [("text", "utf8"), ("utf8", "encode"), ("encode", "decode"),
             ("decode", "plain"), ("plain", "sink")]])
    assert occurrence_rows(runtime) == []
    state = {"kind": "state", "ref": refs["text"],
             "revision": runtime.inspect(refs["text"])["body"]["state_revision"]}
    chain = ["text", "utf8", "encode", "decode", "plain"]
    before = rows(runtime)
    for _ in range(2):
        for key, expected in [("utf8", tagged("json", [97, 98, 99])),
                              ("encode", tagged("text", "616263")),
                              ("decode", tagged("json", [97, 98, 99])),
                              ("plain", tagged("text", "abc"))]:
            assert evaluate(runtime, refs[key]) == {"value": expected, "sources": [state] + [
                definition_source(definitions[k]) for k in chain[:chain.index(key) + 1]]}
    assert rows(runtime) == before and sentinel.read_bytes() == b"effect sentinel\r\n"
    # The source pin is backed by actual installed bytes and retained readback.
    for name in ("text", "library", "codec"):
        observed = runtime.read({"kind": "capture", "capture": codes[name]["source"]})
        assert observed["value"]["value"].encode("utf-8") == Path({
            "text": importlib.import_module("plaina.text"), "library": library,
            "codec": codec}[name].__file__).read_bytes()
        assert observed["sources"][-1]["ref"] == codes[name]["source"]
        assert observed["sources"][-1]["sha256"] == codes[name]["sha256"]
    sources_before = source_rows(runtime)
    counts = count_evaluations(monkeypatch, runtime)
    args = submission(runtime, refs[direction])
    request = {"id": "retain-original", "op": "execution.submit", "args": deepcopy(args)}
    receipt = runtime.invoke(request)
    assert receipt["error"] is None and receipt["disposition"] == "accepted"
    selected = chain[:chain.index(direction) + 1]
    entries = {"text": "plaina.text:text", "utf8": "execute_encode_text",
               "encode": "execute_encode", "decode": "execute_decode"}
    assert [entry for _, entry in counts] == [entries[k] for k in selected]
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded"
    assert execution["target"] == {"node": refs[direction], "port": "run"}
    closure = runtime.inspect(execution["closure"])["body"]["nodes"]
    for key in selected:
        code_name = "text" if key == "text" else "library" if key == "utf8" else "codec"
        assert closure[refs[key]["object"]]["definition"]["implementation"]["code"] == {
            **codes[code_name], "entrypoint": entries[key]}
    consumed_sources = [state] + [definition_source(definitions[k]) for k in selected[:-1]]
    if direction == "decode":
        capture_source = execution["inputs"]["input"]["sources"][-1]
        capture = runtime.read({"kind": "capture", "capture": capture_source["ref"]})
        assert capture["value"] == tagged("text", "616263")
        assert capture_source == capture["sources"][-1]
        assert capture_source["sha256"] == hashlib.sha256(b"616263").hexdigest()
        consumed_sources += capture["sources"]
    else:
        assert source_rows(runtime) == sources_before
    consumed = {"input": {"value": tagged("json", [97, 98, 99]) if direction == "encode"
                           else tagged("text", "616263"), "sources": consumed_sources}}
    assert execution["inputs"] == consumed
    saved = {"value": tagged("text", "616263") if direction == "encode" else tagged("json", [97, 98, 99]),
             "sources": consumed_sources + [definition_source(definitions[direction])]}
    assert runtime.read(output_request(receipt)) == saved
    assert all(s.get("sha256") != hashlib.sha256(b"abc").hexdigest() for s in saved["sources"])
    assert len(occurrence_rows(runtime)) == 1
    # Detached accepted command, saved reads and inspected evidence remain independent.
    request["args"]["target"]["port"] = "mutated"
    detached = runtime.read(output_request(receipt))
    detached["value"]["value"] = "mutated"
    detached["sources"][0]["revision"] = "mutated"
    inspected = runtime.inspect(receipt["refs"]["execution"])
    inspected["body"]["inputs"]["input"]["value"]["value"] = "mutated"
    change_state(runtime, refs["text"], {"text": "xyz"})
    assert len(occurrence_rows(runtime)) == 1
    new_state = {"kind": "state", "ref": refs["text"],
                 "revision": runtime.inspect(refs["text"])["body"]["state_revision"]}
    assert new_state != state
    after_edit = rows(runtime)
    for _ in range(2):
        fresh_preview = evaluate(runtime, refs[direction])
        assert fresh_preview["value"] == (tagged("text", "78797a") if direction == "encode"
                                          else tagged("json", [120, 121, 122]))
        assert fresh_preview["sources"][0] == new_state
    assert rows(runtime) == after_edit
    counts.clear()
    before = rows(runtime)
    assert command(runtime, "execution.submit", args, "retain-original") == receipt
    assert runtime.read(output_request(receipt)) == saved
    assert counts == [] and rows(runtime) == before
    conflict = runtime.invoke({"id": "retain-original", "op": "execution.submit",
        "args": submission(runtime, refs["decode" if direction == "encode" else "encode"])})
    assert conflict["error"]["code"] == "command_conflict"
    fresh = command(runtime, "execution.submit", args, "retain-revised")
    changed_output = runtime.read(output_request(fresh))
    assert changed_output["value"] == fresh_preview["value"]
    assert runtime.inspect(fresh["refs"]["execution"])["body"]["inputs"]["input"]["sources"][0] == new_state
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        reads = []
        original_read = reopened.sources.read

        def read(request):
            reads.append(deepcopy(request))
            return original_read(request)

        monkeypatch.setattr(reopened.sources, "read", read)
        before = rows(reopened)
        assert reopened.read(output_request(receipt)) == saved
        assert reopened.read(output_request(fresh)) == changed_output
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        assert command(reopened, "execution.submit", args, "retain-original") == receipt
        assert counts == reads == [] and rows(reopened) == before
        assert len(occurrence_rows(reopened)) == 2
    assert sentinel.read_bytes() == b"effect sentinel\r\n"


def test_binary_hex_is_valid_even_when_existing_utf8_decoder_refuses(host):
    runtime, root, codes = host
    decoder = put(runtime, codec.hex_definition(codes["codec"], "decode"))
    plain = put(runtime, library.node_definition(codes["library"], "decode_text"))
    refs = edit(runtime, root, [add("decode", decoder, {"input": tagged("text", "00ff10")}),
        add("plain", plain), connect("decode", "plain")])
    before = rows(runtime)
    for _ in range(2):
        assert evaluate(runtime, refs["decode"])["value"] == tagged("json", [0, 255, 16])
        assert evaluate(runtime, refs["plain"])["error"]["code"] == "invalid_utf8"
    assert rows(runtime) == before
    receipt = command(runtime, "execution.submit", submission(runtime, refs["decode"]), "binary")
    assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
    assert runtime.read(output_request(receipt))["value"] == tagged("json", [0, 255, 16])
    assert len(occurrence_rows(runtime)) == 1


@pytest.mark.parametrize("operation,bad,corrected,expected,error", [
    ("decode", "616263gg", "616263", [97, 98, 99], "invalid_command"),
    ("decode", "ff" * 16377 + "64", "00ff10", [0, 255, 16], "size_limit"),
    ("decode", "00" * 16385, "", [], "size_limit"),
    ("decode", "ff" * 16374 + "6400", "00", [0], "size_limit"),
    ("encode", [255] * 16383 + [100], [0, 15, 16, 255], "000f10ff", "size_limit"),
    ("encode", [255] * 16369 + [0], [], "", "size_limit"),
], ids=["invalid-suffix", "tagged-result-budget", "octet-count", "output-map-budget",
        "raw-input-budget", "combined-request-budget"])
def test_admissible_leaf_failures_correct_same_producer_and_preserve_failed_evidence(
        host, tmp_path, monkeypatch, operation, bad, corrected, expected, error):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"failure sentinel")
    body = codec.hex_definition(codes["codec"], operation)
    kind = "text" if operation == "decode" else "json"
    producer = state_producer(runtime, root, codes["codec"], body["ports"][0]["type"], tagged(kind, bad))
    target = put(runtime, body)
    sink_definition = sink(runtime, root, codes["codec"], sentinel, operation)
    refs = edit(runtime, root, [add("producer", producer), add("target", target),
        add("sink", sink_definition, {"path": str(sentinel)}),
        connect("producer", "target"), connect("target", "sink")])
    assert occurrence_rows(runtime) == []
    before = rows(runtime)
    for _ in range(2):
        assert evaluate(runtime, refs["target"])["error"]["code"] == error
    assert rows(runtime) == before
    counts = count_evaluations(monkeypatch, runtime)
    args = submission(runtime, refs["target"])
    receipt = command(runtime, "execution.submit", args, "failed-hex")
    assert receipt["disposition"] == "accepted"
    assert [name for _, name in counts] == ["execute", "execute_" + operation]
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": error, "message": "Hex conversion rejected", "refs": [], "evidence": []}
    assert failed["inputs"]["input"]["value"] == tagged(kind, bad)
    assert failed["inputs"]["input"]["sources"][0] == {
        "kind": "state", "ref": refs["producer"],
        "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]}
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    assert len(occurrence_rows(runtime)) == 1
    change_state(runtime, refs["producer"], {"data": tagged(kind, corrected)})
    before = rows(runtime)
    assert evaluate(runtime, refs["target"])["value"] == tagged("json" if operation == "decode" else "text", expected)
    assert rows(runtime) == before
    fresh = command(runtime, "execution.submit", args, "corrected-hex")
    saved = runtime.read(output_request(fresh))
    assert saved["value"] == tagged("json" if operation == "decode" else "text", expected)
    assert runtime.inspect(fresh["refs"]["execution"])["body"]["status"] == "succeeded"
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert reopened.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert reopened.read(output_request(fresh)) == saved
        assert command(reopened, "execution.submit", args, "failed-hex") == receipt
        assert counts == [] and rows(reopened) == before
        assert len(occurrence_rows(reopened)) == 2
    assert sentinel.read_bytes() == b"failure sentinel"


def test_original_captured_hex_provenance_does_not_become_octet_digest(host, tmp_path):
    runtime, root, codes = host
    path = tmp_path / "transport.txt"
    path.write_bytes(b"00ff10")
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    body = codec.hex_definition(codes["codec"], "decode")
    body["ports"] = [{"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
                      "type": body["ports"][0]["type"]}]
    body["execution"] = {"behavior": "read", "effects": ["local_read"]}
    source = '''def execute(context, inputs):
    capture = context.runtime.inspect(context.instance)["body"]["settings"]["capture"]
    return {"value": context.runtime.read({"kind": "capture", "capture": capture})}
'''
    producer = authored(runtime, root, source, body)
    decoder = put(runtime, codec.hex_definition(codes["codec"], "decode"))
    encoder = put(runtime, codec.hex_definition(codes["codec"], "encode"))
    refs = edit(runtime, root, [add("source", producer, {"capture": capture}), add("decode", decoder),
        add("encode", encoder), connect("source", "decode"), connect("decode", "encode")])
    before = source_rows(runtime)
    decoded = evaluate(runtime, refs["decode"])
    assert decoded["value"] == tagged("json", [0, 255, 16])
    original = runtime.read({"kind": "capture", "capture": capture})
    assert decoded["sources"] == original["sources"] + [definition_source(producer), definition_source(decoder)]
    assert original["sources"][0]["sha256"] == hashlib.sha256(b"00ff10").hexdigest()
    assert all(source.get("sha256") != hashlib.sha256(b"\x00\xff\x10").hexdigest() for source in decoded["sources"])
    receipt = command(runtime, "execution.submit", submission(runtime, refs["encode"]), "retain-derived")
    assert runtime.read(output_request(receipt))["value"] == tagged("text", "00ff10")
    assert source_rows(runtime) == before and path.read_bytes() == b"00ff10"
