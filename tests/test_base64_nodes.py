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
    installed = target / "plaina/base64_nodes.py"
    candidate = ROOT / "src/plaina/base64_nodes.py"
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
import importlib
import io
import zipfile
import zlib

import pytest

from plaina.api import ApiError
import plaina.archives as archives
import plaina.base64_nodes as codec
from plaina.definitions import text_definition
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.sources import FileStore


def rejects(operation, value, code="invalid_command", message=None):
    with pytest.raises(ApiError) as caught:
        operation(value)
    assert caught.value.error["code"] == code
    assert caught.value.error["refs"] == caught.value.error["evidence"] == []
    assert "private-payload" not in str(caught.value.error)
    if message:
        assert message in caught.value.error["message"]


@pytest.mark.parametrize("octets,text", [
    ([], ""), ([0, 255, 16], "AP8Q"), ([102], "Zg=="),
    ([102, 111], "Zm8="), ([102, 111, 111], "Zm9v"),
    ([251], "+w=="), ([255], "/w=="), ([0, 13, 10], "AA0K"),
])
def test_literal_vectors_types_and_detachment(octets, text):
    original = octets.copy()
    encoded = codec.encode_base64(octets)
    decoded = codec.decode_base64(text)
    assert encoded == text and type(encoded) is str
    assert decoded == original and type(decoded) is list
    assert all(type(item) is int for item in decoded)
    assert decoded is not octets
    decoded.append(17)
    assert octets == original


def test_documented_literal_helper_example():
    guide = ROOT / "docs/base64-nodes.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


class StringSubclass(str):
    pass


@pytest.mark.parametrize("value", [
    None, False, 0, "private-payload", b"abc", bytearray(b"abc"), (1, 2),
    {0, 1}, iter([0, 1]), ListSubclass([0]), [False], [0, True], [IntSubclass(1)],
    [0, -1], [0, 256], [0, 1.0], [0, "private-payload"], [0, None],
    [0, []], [0, {"nested": "private-payload"}], [0, "\ud800"],
])
def test_encode_rejects_types_and_later_members(value):
    rejects(codec.encode_base64, value)


@pytest.mark.parametrize("value", [
    None, [], b"Zg==", StringSubclass("Zg=="), "Zh==", "Zm9=", "Zg", "Zg=", "Zg===",
    "=Zg=", "====", "Zm9v=", "Zg==Zg==", "Zg=={}", "Zm9v[]", "Zg==private-payload",
    " Zg==", "Zg==\n", "Zg==\r\n", "Z g==", "Zg==\t", "Zg==\x00", "-w==", "_w==",
    "data:application/octet-stream;base64,Zg==", "é", "\ud800", "Zg==\udfff",
])
def test_decode_rejects_noncanonical_complete_documents(value):
    rejects(codec.decode_base64, value)


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def test_independent_raw_count_and_json_expansion_boundaries():
    zeroes = [0] * 16384
    assert len(compact(zeroes)) == 32769
    assert codec.encode_base64(zeroes) == "A" * 21846 + "=="
    assert codec.decode_base64("A" * 21846 + "==") == zeroes
    rejects(codec.encode_base64, zeroes + [0], "size_limit", "raw octet count")
    rejects(codec.decode_base64, "A" * 21847 + "=", "size_limit", "raw octet count")
    exact = [255] * 16383 + [10]
    text = "/" * 21844 + "Cg=="
    assert len(exact) == 16384 and len(compact(exact)) == 65536
    assert codec.encode_base64(exact) == text
    assert codec.decode_base64(text) == exact
    excessive = [255] * 16383 + [100]
    assert len(compact(excessive)) == 65537
    rejects(codec.encode_base64, excessive, "size_limit", "compact JSON")
    rejects(codec.decode_base64, "/" * 21844 + "ZA==", "size_limit", "compact JSON")
    # Text's raw UTF-8 budget and its compact-JSON quotes are separate bounds.
    rejects(codec.decode_base64, "A" * 65537, "size_limit", "UTF-8 bytes")
    rejects(codec.decode_base64, "A" * 65536, "size_limit", "compact JSON")
    rejects(codec.decode_base64, "A" * 65532, "size_limit", "raw octet count")
    # An invalid suffix never becomes truncated success, even after a full budget.
    rejects(codec.encode_base64, zeroes + ["private-payload"])
    rejects(codec.decode_base64, "A" * 65532 + "\ud800")


def test_nested_leaf_input_and_result_are_detached():
    observation = {"value": {"kind": "json", "value": [0, 255, 16]}, "sources": []}
    inputs = {"input": observation}
    result = codec.execute_encode(None, inputs)
    assert result == {"value": {"kind": "text", "value": "AP8Q"}}
    observation["value"]["value"][1] = 0
    assert result["value"]["value"] == "AP8Q"
    supplied = {"input": {"value": {"kind": "text", "value": "AP8Q"}, "sources": []}}
    first = codec.execute_decode(None, supplied)
    first["value"]["value"][1] = 0
    assert codec.execute_decode(None, supplied) == {"value": {"kind": "json", "value": [0, 255, 16]}}
    for invalid in ([0, True], [0, {"nested": "private-payload"}], [0, "\ud800"]):
        rejects(lambda value: codec.execute_encode(None, {"input": {
            "value": {"kind": "json", "value": value}, "sources": []}}), invalid)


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
    body = codec.base64_definition(code, operation)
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
    body = codec.base64_definition(code, "encode")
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
        body = codec.base64_definition(code, operation)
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
    assert codec.base64_definition(code, operation)["ports"][0]["type"] == existing["ports"][-1]["type"]
    code["source"]["workspace"] = "mutated"
    assert body["implementation"]["code"]["source"]["workspace"] == "not-opened"


@pytest.mark.parametrize("operation", [None, [], {}, False, "encode_base64", "decode_text", "ENCODE", StringSubclass("encode")])
def test_unsupported_operations_are_payload_free(operation):
    rejects(lambda value: codec.base64_definition({}, value), operation, "invalid_declaration")


@pytest.mark.parametrize("code", [None, [], {}, {"source": {"private-payload": []}}])
def test_malformed_code_records_refuse_without_source_access(code):
    rejects(lambda value: codec.base64_definition(value, "encode"), code, "invalid_declaration")


# Literal UTF-8 octets and base64 spellings; no codec computes expected answers.
TEXT_CASES = [
    ("é\x00🚀\r\n", [195, 169, 0, 240, 159, 154, 128, 13, 10], "w6kA8J+agA0K"),
    ("", [], ""), ("\x00\r\n", [0, 13, 10], "AA0K"),
]


@pytest.mark.parametrize("text,octets,base64_text", TEXT_CASES)
def test_text_composition_capture_edit_replay_and_actual_reopen(host, tmp_path, monkeypatch, text, octets, base64_text):
    runtime, root, codes = host
    path = runtime.workspace.path
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"effect sentinel\r\n")
    definitions = {
        "text": put(runtime, text_definition(codes["text"])),
        "utf8": put(runtime, library.node_definition(codes["library"], "encode_text")),
        "encode": put(runtime, codec.base64_definition(codes["codec"], "encode")),
        "decode": put(runtime, codec.base64_definition(codes["codec"], "decode")),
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
    for key, expected in [("utf8", tagged("json", octets)), ("encode", tagged("text", base64_text)),
                          ("decode", tagged("json", octets)), ("plain", tagged("text", text))]:
        observed = evaluate(runtime, refs[key])
        assert observed["value"] == expected
        if key in {"utf8", "decode"}:
            actual_octets = observed["value"]["value"]
            assert type(actual_octets) is list and all(type(item) is int for item in actual_octets)
            assert bytes(actual_octets) == text.encode("utf-8", "strict")
        chain = ["text", "utf8", "encode", "decode", "plain"]
        assert observed["sources"] == [state] + [definition_source(definitions[k]) for k in chain[:chain.index(key) + 1]]
    assert rows(runtime) == before
    assert sentinel.read_bytes() == b"effect sentinel\r\n"
    # Check actual retained code-source observations, in consumption order.
    for name in ("text", "library", "codec"):
        observed = runtime.read({"kind": "capture", "capture": codes[name]["source"]})
        assert hashlib.sha256(observed["value"]["value"].encode()).hexdigest() == codes[name]["sha256"]
        assert observed["sources"][-1]["ref"] == codes[name]["source"]
    sources_before = source_rows(runtime)
    counts = count_evaluations(monkeypatch, runtime)
    args = submission(runtime, refs["encode"])
    receipt = command(runtime, "execution.submit", args, "retain-transport")
    assert [entry for _, entry in counts] == ["plaina.text:text", "execute_encode_text", "execute_encode"]
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded"
    closure = runtime.inspect(execution["closure"])["body"]["nodes"]
    for key, code_name, entrypoint in [("text", "text", "plaina.text:text"),
                                      ("utf8", "library", "execute_encode_text"),
                                      ("encode", "codec", "execute_encode")]:
        assert closure[refs[key]["object"]]["definition"]["implementation"]["code"] == {
            **codes[code_name], "entrypoint": entrypoint}
    consumed = execution["inputs"]
    assert consumed == {"input": {"value": tagged("json", octets),
        "sources": [state, definition_source(definitions["text"]), definition_source(definitions["utf8"])]}}
    saved = runtime.read(output_request(receipt))
    assert saved == {"value": tagged("text", base64_text),
        "sources": consumed["input"]["sources"] + [definition_source(definitions["encode"])]}
    assert len(occurrence_rows(runtime)) == 1
    assert source_rows(runtime) == sources_before  # no capture or File minted
    change_state(runtime, refs["text"], {"text": "foo"})
    after_edit = rows(runtime)
    assert evaluate(runtime, refs["encode"])["value"] == tagged("text", "Zm9v")
    assert rows(runtime) == after_edit
    assert len(occurrence_rows(runtime)) == 1
    counts.clear()
    replay_before = rows(runtime)
    assert command(runtime, "execution.submit", args, "retain-transport") == receipt
    assert runtime.read(output_request(receipt)) == saved
    assert counts == [] and rows(runtime) == replay_before
    conflicting = runtime.invoke({"id": "retain-transport", "op": "execution.submit",
        "args": submission(runtime, refs["decode"])})
    assert conflicting["error"]["code"] == "command_conflict"
    fresh = command(runtime, "execution.submit", args, "retain-changed")
    assert runtime.read(output_request(fresh))["value"] == tagged("text", "Zm9v")
    assert runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"] == consumed
    runtime.close()
    with open_workspace(path) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.read(output_request(receipt)) == saved
        assert reopened.inspect(receipt["refs"]["execution"])["body"]["inputs"] == consumed
        assert command(reopened, "execution.submit", args, "retain-transport") == receipt
        assert counts == [] and rows(reopened) == before
        assert evaluate(reopened, refs["plain"])["value"] == tagged("text", "foo")
        assert len(occurrence_rows(reopened)) == 2
        assert source_rows(reopened) == sources_before
    assert sentinel.read_bytes() == b"effect sentinel\r\n"


def test_binary_transport_succeeds_but_is_not_utf8_or_parsed_json(host):
    runtime, root, codes = host
    encode = put(runtime, codec.base64_definition(codes["codec"], "encode"))
    decode = put(runtime, codec.base64_definition(codes["codec"], "decode"))
    plain = put(runtime, library.node_definition(codes["library"], "decode_text"))
    refs = edit(runtime, root, [add("encode", encode, {"input": tagged("json", [0, 255, 16])}),
        add("decode", decode), add("plain", plain), connect("encode", "decode"), connect("decode", "plain")])
    before = rows(runtime)
    assert evaluate(runtime, refs["encode"])["value"] == tagged("text", "AP8Q")
    assert evaluate(runtime, refs["decode"])["value"] == tagged("json", [0, 255, 16])
    assert evaluate(runtime, refs["plain"])["error"]["code"] == "invalid_utf8"
    assert rows(runtime) == before
    receipt = command(runtime, "execution.submit", submission(runtime, refs["decode"]), "binary")
    assert runtime.read(output_request(receipt))["value"] == tagged("json", [0, 255, 16])
    failure = command(runtime, "execution.submit", submission(runtime, refs["plain"]), "not-utf8")
    assert runtime.inspect(failure["refs"]["execution"])["body"]["error"]["code"] == "invalid_utf8"
    # Literal JSON document octets remain octets; the transport never parses it.
    assert codec.decode_base64("bnVsbA==") == [110, 117, 108, 108]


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
    definition = put(runtime, codec.base64_definition(codes["codec"], operation))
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
    definition = put(runtime, codec.base64_definition(codes["codec"], operation))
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
    ("decode", "Zh==", "Zg==", [102], "invalid_command"),
    ("decode", "/" * 21844 + "ZA==", "AP8Q", [0, 255, 16], "size_limit"),
    ("decode", "A" * 21847 + "=", "", [], "size_limit"),
    ("encode", [255] * 16383 + [100], [102], "Zg==", "size_limit"),
])
def test_failed_transform_retains_null_output_and_correct_then_submit_recovery(
        host, tmp_path, operation, bad, corrected, expected, error):
    runtime, root, codes = host
    path = runtime.workspace.path
    sink_path = tmp_path / "sink"
    sink_path.write_bytes(b"sentinel")
    body = codec.base64_definition(codes["codec"], operation)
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
    body = codec.base64_definition(codes["codec"], "decode")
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


def test_archive_export_whole_container_transport_and_no_implicit_effects(host, tmp_path, monkeypatch):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    original = tmp_path / "original.txt"
    original.write_bytes(b"caf\xc3\xa9\x00\r\n")
    file = command(runtime, "file.reference", {"owner": root, "path": str(original)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    export_body = archives.archive_definition({**captured_code(runtime, root, archives),
                                             "entrypoint": "execute_export"}, "export")
    export = put(runtime, export_body)
    selections = [{"name": "研究/café.txt", "capture": capture}]
    producer = state_producer(runtime, root, codes["codec"], export_body["ports"][1]["type"],
                              tagged("json", selections))
    decoder = put(runtime, codec.base64_definition(codes["codec"], "decode"))
    encoder = put(runtime, codec.base64_definition(codes["codec"], "encode"))
    sink_path = tmp_path / "effect"
    sink_path.write_bytes(b"effect sentinel")
    sink_definition = sink(runtime, root, codes["codec"], sink_path)
    refs = edit(runtime, root, [add("selections", producer), add("export", export), add("decode", decoder),
        add("encode", encoder), add("sink", sink_definition, {"path": str(sink_path)}),
        connect("selections", "export", "selections"), connect("export", "decode"),
        connect("decode", "encode"), connect("encode", "sink")])
    assert occurrence_rows(runtime) == []
    before = rows(runtime)
    export_text = evaluate(runtime, refs["export"])
    result = evaluate(runtime, refs["decode"])
    assert result["value"]["kind"] == "json"
    octets = result["value"]["value"]
    assert type(octets) is list and all(type(item) is int and 0 <= item <= 255 for item in octets)
    container = bytes(octets)
    assert container[:4] == b"PK\x03\x04"
    assert container == base64.b64decode(export_text["value"]["value"], validate=True)
    with zipfile.ZipFile(io.BytesIO(container)) as archive:
        assert archive.namelist() == ["研究/café.txt"]
        assert archive.read("研究/café.txt") == b"caf\xc3\xa9\x00\r\n"
        assert archive.getinfo("研究/café.txt").CRC == zlib.crc32(b"caf\xc3\xa9\x00\r\n")
        assert archive.testzip() is None
    original_sources = runtime.read({"kind": "capture", "capture": capture})["sources"]
    assert result["sources"] == original_sources + [
        {"kind": "state", "ref": refs["selections"],
         "revision": runtime.inspect(refs["selections"])["body"]["state_revision"]},
        definition_source(producer), definition_source(export), definition_source(decoder)]
    assert rows(runtime) == before
    assert original.read_bytes() == b"caf\xc3\xa9\x00\r\n" and sink_path.read_bytes() == b"effect sentinel"
    counts = count_evaluations(monkeypatch, runtime)
    sources_before = source_rows(runtime)
    args = submission(runtime, refs["encode"])
    receipt = command(runtime, "execution.submit", args, "retain-container")
    assert [name for _, name in counts] == ["execute", "execute_export", "execute_decode", "execute_encode"]
    saved = runtime.read(output_request(receipt))
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    consumed = execution["inputs"]
    assert execution["status"] == "succeeded" and consumed == {"input": result}
    assert saved["value"] == export_text["value"]
    assert saved["sources"] == result["sources"] + [definition_source(encoder)]
    assert source_rows(runtime) == sources_before and len(occurrence_rows(runtime)) == 1
    assert all(source.get("sha256") != hashlib.sha256(container).hexdigest() for source in saved["sources"])
    change_state(runtime, refs["selections"], {"data": tagged("json", [
        {"name": "renamed.txt", "capture": capture}])})
    before = rows(runtime)
    changed = evaluate(runtime, refs["decode"])
    assert changed["value"] != result["value"]
    assert rows(runtime) == before and len(occurrence_rows(runtime)) == 1
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        reads = []
        real_read = reopened.sources.read

        def read(request):
            reads.append(request)
            return real_read(request)

        monkeypatch.setattr(reopened.sources, "read", read)
        before = rows(reopened)
        assert reopened.read(output_request(receipt)) == saved
        assert reopened.inspect(receipt["refs"]["execution"])["body"]["inputs"] == consumed
        assert command(reopened, "execution.submit", args, "retain-container") == receipt
        assert counts == reads == [] and rows(reopened) == before
        fresh = command(reopened, "execution.submit", args, "retain-new-container")
        assert reopened.read(output_request(fresh))["value"] != saved["value"]
        assert reopened.read(output_request(receipt)) == saved
        assert source_rows(reopened) == sources_before and len(occurrence_rows(reopened)) == 2
    assert original.read_bytes() == b"caf\xc3\xa9\x00\r\n" and sink_path.read_bytes() == b"effect sentinel"


def test_original_captured_base64_provenance_does_not_become_octet_digest(host, tmp_path):
    runtime, root, codes = host
    path = tmp_path / "transport.txt"
    path.write_bytes(b"AP8Q")
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    body = codec.base64_definition(codes["codec"], "decode")
    body["ports"] = [{"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
                      "type": body["ports"][0]["type"]}]
    body["execution"] = {"behavior": "read", "effects": ["local_read"]}
    source = '''def execute(context, inputs):
    capture = context.runtime.inspect(context.instance)["body"]["settings"]["capture"]
    return {"value": context.runtime.read({"kind": "capture", "capture": capture})}
'''
    producer = authored(runtime, root, source, body)
    decoder = put(runtime, codec.base64_definition(codes["codec"], "decode"))
    encoder = put(runtime, codec.base64_definition(codes["codec"], "encode"))
    refs = edit(runtime, root, [add("source", producer, {"capture": capture}), add("decode", decoder),
        add("encode", encoder), connect("source", "decode"), connect("decode", "encode")])
    before = source_rows(runtime)
    decoded = evaluate(runtime, refs["decode"])
    assert decoded["value"] == tagged("json", [0, 255, 16])
    original = runtime.read({"kind": "capture", "capture": capture})
    assert decoded["sources"] == original["sources"] + [definition_source(producer), definition_source(decoder)]
    assert original["sources"][0]["sha256"] == hashlib.sha256(b"AP8Q").hexdigest()
    assert all(source.get("sha256") != hashlib.sha256(b"\x00\xff\x10").hexdigest() for source in decoded["sources"])
    receipt = command(runtime, "execution.submit", submission(runtime, refs["encode"]), "retain-derived")
    assert runtime.read(output_request(receipt))["value"] == tagged("text", "AP8Q")
    assert source_rows(runtime) == before and path.read_bytes() == b"AP8Q"
