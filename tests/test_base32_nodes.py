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
    installed = target / "plaina/base32_nodes.py"
    candidate = ROOT / "src/plaina/base32_nodes.py"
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
import importlib.metadata
from urllib.parse import urlsplit
from urllib.request import url2pathname
import zipfile

import pytest

from plaina.api import ApiError
import plaina.base32_nodes as codec
from plaina.definitions import text_definition
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.sources import FileStore


def rejects(operation, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        operation(value)
    assert caught.value.error["code"] == code
    assert caught.value.error["refs"] == caught.value.error["evidence"] == []
    assert "private-payload" not in str(caught.value.error)


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


@pytest.mark.parametrize("octets,text", [
    ([], ""), ([102], "MY======"), ([102, 111], "MZXQ===="),
    ([102, 111, 111], "MZXW6==="), ([102, 111, 111, 98], "MZXW6YQ="),
    ([102, 111, 111, 98, 97], "MZXW6YTB"),
    ([102, 111, 111, 98, 97, 114], "MZXW6YTBOI======"), ([0, 255], "AD7Q===="),
])
def test_literal_rfc_vectors_and_detached_results(octets, text):
    original = octets.copy()
    encoded = codec.encode_base32(octets)
    decoded = codec.decode_base32(text)
    assert type(encoded) is str and encoded == text
    assert type(decoded) is list and decoded == original
    assert all(type(item) is int for item in decoded)
    decoded.append(17)
    assert octets == original


def test_rejects_noncanonical_spelling_and_non_builtin_types():
    for text in (None, [], b"MY======", StringSubclass("MY======"),
                 "my======", "My======", "MZ======", "MZXR====", "MZXW7===", "MZXW6YR=",
                 "MY", "MY=====", "MY=======", "MZXW6YTB=", "========", "=MY=====",
                 "MY======MY======", "MY======{}", "MY======private-payload",
                 " MY======", "MY======\n", "MY======\r\n", "M Y=====", "MY======\t",
                 "MY======\x00", "M0======", "M1======", "M8======", "M9======",
                 "M+======", "M/======", "data:base32,MY======", "é"):
        rejects(codec.decode_base32, text)
    for text in ("\ud800", "MY======\udfff", "A" * 65536 + "\ud800"):
        rejects(codec.decode_base32, text, "invalid_utf8")
    for octets in (None, False, 0, "private-payload", b"abc", bytearray(b"abc"),
                   (0, 1), {0, 1}, iter([0]), ListSubclass([0]), [IntSubclass(1)],
                   [False], [0, True], [0, -1], [0, 256], [0, 1.0], [0, None],
                   [0, "private-payload"], [0, []], [0, {}]):
        rejects(codec.encode_base32, octets)


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def leaf_inputs(kind, value, sources=None):
    return {"input": {"value": tagged(kind, value), "sources": [] if sources is None else sources}}


def test_raw_count_tagged_expansion_and_decoder_allocation_boundaries(monkeypatch):
    zeroes = [0] * 16384
    assert codec.encode_base32(zeroes) == "A" * 26215 + "="
    assert codec.decode_base32("A" * 26215 + "=") == zeroes
    rejects(codec.encode_base32, zeroes + [0], "size_limit")
    rejects(codec.decode_base32, "A" * 26216, "size_limit")  # 16385 raw bytes
    # Every member is checked even after the raw-count budget is exhausted.
    rejects(codec.encode_base32, zeroes + ["private-payload"])
    exact = [255] * 16377 + [10]
    text = "7" * 26203 + "QU==="
    assert len(compact(tagged("json", exact))) == 65536
    assert codec.encode_base32(exact) == text
    assert codec.decode_base32(text) == exact
    excessive = [255] * 16377 + [100]
    assert len(compact(tagged("json", excessive))) == 65537
    rejects(codec.encode_base32, excessive, "size_limit")
    rejects(codec.decode_base32, "7" * 26203 + "WI===", "size_limit")

    # No standard-library decoder allocation before supplied UTF-8/tagged bounds.
    def forbidden(*args, **kwargs):
        pytest.fail("Oversized text reached the decoder")

    with monkeypatch.context() as guard:
        guard.setattr(codec.base64, "b32decode", forbidden)
        for supplied in ("A" * 65537, "A" * 65536, "é" * 32769):
            rejects(codec.decode_base32, supplied, "size_limit")


def test_complete_leaf_input_output_budgets_and_detachment():
    exact_input = [255] * 16369 + [1]
    supplied = leaf_inputs("json", exact_input)
    assert len(compact(supplied)) == 65536
    assert codec.execute_encode(None, supplied)["value"]["value"] == "7" * 26190 + "YB"
    supplied["input"]["value"]["value"][-1] = 10
    assert len(compact(supplied)) == 65537
    rejects(lambda value: codec.execute_encode(None, value), supplied, "size_limit")

    exact_output = [255] * 16374 + [10, 0]
    text = "7" * 26198 + "YKAA======"
    assert len(compact({"value": tagged("json", exact_output)})) == 65536
    assert codec.execute_decode(None, leaf_inputs("text", text)) == {"value": tagged("json", exact_output)}
    rejects(lambda value: codec.execute_decode(None, leaf_inputs("text", value)),
            "7" * 26198 + "3EAA======", "size_limit")
    # A direct tagged result fits where the complete leaf result does not.
    assert codec.decode_base32("7" * 26198 + "3EAA======") == [255] * 16374 + [100, 0]

    inputs = leaf_inputs("json", [0, 255])
    result = codec.execute_encode(None, inputs)
    inputs["input"]["value"]["value"][0] = 1
    assert result == {"value": tagged("text", "AD7Q====")}
    supplied = leaf_inputs("text", "AD7Q====")
    first = codec.execute_decode(None, supplied)
    first["value"]["value"][0] = 1
    assert codec.execute_decode(None, supplied) == {"value": tagged("json", [0, 255])}


def test_direct_leaf_envelopes_validate_tags_sources_and_combined_budgets():
    for supplied in ({}, [], DictSubclass(leaf_inputs("json", [0])),
                     {"input": {"value": tagged("json", [0])}},
                     leaf_inputs("text", "MY======"), leaf_inputs("json", [0, True]),
                     leaf_inputs("json", ListSubclass([0])),
                     leaf_inputs("json", [0], [{}]),
                     leaf_inputs("json", [0], ListSubclass([]))):
        rejects(lambda value: codec.execute_encode(None, value), supplied)
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    # Valid individual Source records can still exceed the complete-input budget.
    rejects(lambda value: codec.execute_encode(None, value),
            leaf_inputs("json", [0], [source] * 2000), "size_limit")
    deep = []
    for _ in range(17):
        deep = [deep]
    rejects(lambda value: codec.execute_decode(None, value),
            leaf_inputs("text", "", deep), "size_limit")
    rejects(lambda value: codec.execute_decode(None, value),
            leaf_inputs("text", "", [None] * 32768), "size_limit")


def test_factory_refuses_unsupported_operations_and_malformed_code():
    for operation in (None, [], {}, False, "encode_base32", "decode_text", "ENCODE", StringSubclass("encode")):
        rejects(lambda value: codec.base32_definition({}, value), operation, "invalid_declaration")
    for code in (None, [], {}, {"source": {"private-payload": []}}):
        rejects(lambda value: codec.base32_definition(value, "encode"), code, "invalid_declaration")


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
    distribution = importlib.metadata.distribution("plaina")
    receipt = json.loads(distribution.read_text("direct_url.json"))
    assert artifact == receipt["archive_info"]["hashes"]["sha256"]
    location = urlsplit(receipt["url"])
    assert location.scheme == "file" and location.netloc in {"", "localhost"}
    wheel = Path(url2pathname(location.path))
    assert artifact == hashlib.sha256(wheel.read_bytes()).hexdigest()
    member = "plaina/" + path.name
    assert path == Path(distribution.locate_file(member)).resolve()
    with zipfile.ZipFile(wheel) as archive:
        assert archive.read(member) == path.read_bytes()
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
    body = codec.base32_definition(code, operation)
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
    body = codec.base32_definition(code, "encode")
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
        body = codec.base32_definition(code, operation)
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
    assert codec.base32_definition(code, operation)["ports"][0]["type"] == existing["ports"][-1]["type"]
    code["source"]["workspace"] = "mutated"
    assert body["implementation"]["code"]["source"]["workspace"] == "not-opened"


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
    definition = put(runtime, codec.base32_definition(codes["codec"], operation))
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
    definition = put(runtime, codec.base32_definition(codes["codec"], operation))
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


@pytest.mark.parametrize("operation,bad,corrected,expected,error", [
    ("decode", "MZ======", "MY======", [102], "invalid_command"),
    ("decode", "7" * 26198 + "3EAA======", "AD7RA===", [0, 255, 16], "size_limit"),
    ("decode", "A" * 26216, "", [], "size_limit"),
    ("encode", [255] * 16369 + [10], [102], "MY======", "size_limit"),
])
def test_failed_transform_retains_null_output_and_correct_then_submit_recovery(
        host, tmp_path, operation, bad, corrected, expected, error):
    runtime, root, codes = host
    path = runtime.workspace.path
    sink_path = tmp_path / "sink"
    sink_path.write_bytes(b"sentinel")
    body = codec.base32_definition(codes["codec"], operation)
    kind = "text" if operation == "decode" else "json"
    producer = state_producer(runtime, root, codes["codec"], body["ports"][0]["type"], tagged(kind, bad))
    target = put(runtime, body)
    sink_definition = sink(runtime, root, codes["codec"], sink_path, operation)
    refs = edit(runtime, root, [add("producer", producer), add("target", target),
        add("sink", sink_definition, {"path": str(sink_path)}), connect("producer", "target"), connect("target", "sink")])
    before = rows(runtime)
    assert evaluate(runtime, refs["target"])["error"]["code"] == error
    assert rows(runtime) == before
    args = submission(runtime, refs["target"])
    receipt = command(runtime, "execution.submit", args, "failed-codec")
    assert receipt["disposition"] == "accepted"
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"]["code"] == error
    assert failed["inputs"]["input"]["value"] == tagged(kind, bad)
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    change_state(runtime, refs["producer"], {"data": tagged(kind, corrected)})
    assert len(occurrence_rows(runtime)) == 1
    fresh = command(runtime, "execution.submit", args, "corrected-codec")
    output = runtime.read(output_request(fresh))
    assert output["value"] == tagged("json" if operation == "decode" else "text", expected)
    output["value"]["value"] = "mutated read"
    assert runtime.read(output_request(fresh))["value"]["value"] == expected
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
    runtime.close()
    with open_workspace(path) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert reopened.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert reopened.read(output_request(fresh))["value"]["value"] == expected
        assert command(reopened, "execution.submit", args, "failed-codec") == receipt
        assert len(occurrence_rows(reopened)) == 2
    assert sink_path.read_bytes() == b"sentinel"


@pytest.mark.parametrize("damage,error", [("digest", "integrity_error"), ("artifact", "invalid_version"),
                                          ("source", "capture_missing")])
def test_real_source_digest_and_installed_artifact_refusals(host, damage, error):
    runtime, _, codes = host
    body = codec.base32_definition(codes["codec"], "decode")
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


@pytest.mark.parametrize("operation,text,octets,transport", [
    ("encode", "é\x00🚀\r\n", [195, 169, 0, 240, 159, 154, 128, 13, 10], "YOUQB4E7TKAA2CQ="),
    ("decode", "é\x00🚀\r\n", [195, 169, 0, 240, 159, 154, 128, 13, 10], "YOUQB4E7TKAA2CQ="),
    ("encode", "", [], ""), ("decode", "\x00\r\n", [0, 13, 10], "AAGQU==="),
])
def test_text_chain_retains_both_directions_revisions_replay_and_reopen(
        host, tmp_path, monkeypatch, operation, text, octets, transport):
    runtime, root, codes = host
    path = runtime.workspace.path
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"effect sentinel\r\n")
    definitions = {
        "text": put(runtime, text_definition(codes["text"])),
        "utf8": put(runtime, library.node_definition(codes["library"], "encode_text")),
        "encode": put(runtime, codec.base32_definition(codes["codec"], "encode")),
        "decode": put(runtime, codec.base32_definition(codes["codec"], "decode")),
        "plain": put(runtime, library.node_definition(codes["library"], "decode_text")),
        "sink": sink(runtime, root, codes["codec"], sentinel)}
    refs = edit(runtime, root, [add(key, definition, {"path": str(sentinel)} if key == "sink" else None,
                                  {"text": text} if key == "text" else None)
        for key, definition in definitions.items()] + [connect(a, b) for a, b in
            [("text", "utf8"), ("utf8", "encode"), ("encode", "decode"), ("decode", "plain"), ("plain", "sink")]])
    assert occurrence_rows(runtime) == []
    before = rows(runtime)
    state = {"kind": "state", "ref": refs["text"],
             "revision": runtime.inspect(refs["text"])["body"]["state_revision"]}
    chain = ["text", "utf8", "encode", "decode", "plain"]
    for key, expected in [("utf8", tagged("json", octets)), ("encode", tagged("text", transport)),
                          ("decode", tagged("json", octets)), ("plain", tagged("text", text))]:
        observed = evaluate(runtime, refs[key])
        assert observed == {"value": expected, "sources": [state] + [
            definition_source(definitions[k]) for k in chain[:chain.index(key) + 1]]}
    assert rows(runtime) == before and sentinel.read_bytes() == b"effect sentinel\r\n"
    for code in codes.values():
        observed = runtime.read({"kind": "capture", "capture": code["source"]})
        assert hashlib.sha256(observed["value"]["value"].encode("utf-8")).hexdigest() == code["sha256"]
        assert observed["sources"][-1]["ref"] == code["source"]
        assert code["artifact_sha256"] == runtime.describe()["artifact_sha256"]
    counts = count_evaluations(monkeypatch, runtime)
    args = submission(runtime, refs[operation])
    receipt = command(runtime, "execution.submit", args, "retain-transport")
    entries = ["plaina.text:text", "execute_encode_text", "execute_encode"]
    if operation == "decode":
        entries.append("execute_decode")
    assert [entry for _, entry in counts] == entries
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded"
    assert execution["definition"] == definitions[operation]
    closure = runtime.inspect(execution["closure"])["body"]["nodes"]
    pinned = [("text", "text", "plaina.text:text"), ("utf8", "library", "execute_encode_text"),
              ("encode", "codec", "execute_encode")]
    if operation == "decode":
        pinned.append(("decode", "codec", "execute_decode"))
    for key, code_name, entrypoint in pinned:
        assert closure[refs[key]["object"]]["definition"]["implementation"]["code"] == {
            **codes[code_name], "entrypoint": entrypoint}
    consumed = execution["inputs"]
    upstream = ["text", "utf8"] + (["encode"] if operation == "decode" else [])
    expected_sources = [state] + [definition_source(definitions[k]) for k in upstream]
    if operation == "decode":
        capture_source = consumed["input"]["sources"][-1]
        digest = hashlib.sha256(transport.encode("ascii")).hexdigest()
        assert capture_source == {"kind": "capture", "ref": capture_source["ref"],
                                  "revision": digest, "sha256": digest, "encoding": "utf-8"}
        assert runtime.read({"kind": "capture", "capture": capture_source["ref"]}) == {
            "value": tagged("text", transport), "sources": [capture_source]}
        expected_sources.append(capture_source)
    assert consumed == {"input": {"value": tagged("json", octets) if operation == "encode" else tagged("text", transport),
        "sources": expected_sources}}
    saved = runtime.read(output_request(receipt))
    assert saved == {"value": tagged("text", transport) if operation == "encode" else tagged("json", octets),
                     "sources": consumed["input"]["sources"] + [definition_source(definitions[operation])]}
    assert len(occurrence_rows(runtime)) == 1
    change_state(runtime, refs["text"], {"text": "foo"})
    after_edit = rows(runtime)
    assert evaluate(runtime, refs[operation])["value"] == (
        tagged("text", "MZXW6===") if operation == "encode" else tagged("json", [102, 111, 111]))
    assert rows(runtime) == after_edit and len(occurrence_rows(runtime)) == 1
    counts.clear()
    before = rows(runtime)
    assert command(runtime, "execution.submit", args, "retain-transport") == receipt
    assert runtime.read(output_request(receipt)) == saved
    assert counts == [] and rows(runtime) == before
    conflict = runtime.invoke({"id": "retain-transport", "op": "execution.submit",
        "args": submission(runtime, refs["decode" if operation == "encode" else "encode"])})
    assert conflict["error"]["code"] == "command_conflict"
    fresh = command(runtime, "execution.submit", args, "retain-changed")
    assert runtime.read(output_request(fresh))["value"] == (
        tagged("text", "MZXW6===") if operation == "encode" else tagged("json", [102, 111, 111]))
    runtime.close()
    with open_workspace(path) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.read(output_request(receipt)) == saved
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        assert command(reopened, "execution.submit", args, "retain-transport") == receipt
        assert reopened.read(output_request(fresh))["value"] != saved["value"]
        assert counts == [] and rows(reopened) == before
        assert evaluate(reopened, refs["plain"])["value"] == tagged("text", "foo")
        assert len(occurrence_rows(reopened)) == 2
    assert sentinel.read_bytes() == b"effect sentinel\r\n"


def test_documented_helper_example():
    guide = ROOT / "docs/base32-nodes.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})
