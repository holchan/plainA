"""Literal codec oracles and installed retained-source workspace compositions.

Run this file as a script with a fresh scratch directory to build/install the
candidate, then run pytest with the printed target directory on PYTHONPATH.
"""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname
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
    installed = target / "plaina/integer_radix.py"
    candidate = ROOT / "src/plaina/integer_radix.py"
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
import plaina.integer_radix as codec
from plaina.definitions import text_definition
import plaina.math_nodes as arithmetic
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.serialization import Limits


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
    receipt = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
    assert artifact == hashlib.sha256(wheel.read_bytes()).hexdigest()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    return {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Exact integers"})["refs"]["composition"]
        codes = {"codec": captured_code(runtime, root, codec),
                 "math": captured_code(runtime, root, arithmetic),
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
    body = codec.radix_definition(code, operation)
    body["ports"] = [p for p in body["ports"] if p["id"] != "base"]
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
    body = codec.radix_definition(code, "encode")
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


def rejects(function, *args, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        function(*args)
    error = caught.value.error
    assert error["code"] == code
    assert error["refs"] == error["evidence"] == []
    assert "private-payload" not in str(error)
    if code != "invalid_declaration":
        assert error["message"] == "Integer radix conversion rejected"


def leaf_input(kind, value, base=16):
    return {"input": {"value": tagged(kind, value), "sources": []},
            "base": {"value": tagged("json", base), "sources": []}}


class IntegerSubclass(int):
    pass


class TextSubclass(str):
    pass


class DictSubclass(dict):
    pass


def test_literal_vectors_and_exact_large_integers():
    vectors = [(255, 16, "ff"), (-5, 2, "-101"), (0, 36, "0"), (35, 36, "z"),
               (255, 2, "11111111"), (255, 10, "255"), (-255, 16, "-ff"),
               (-255, 10, "-255"), (1295, 36, "zz"), (36, 36, "10"),
               (9007199254740993, 10, "9007199254740993"),
               (9007199254740993, 16, "20000000000001"),
               (9007199254740993, 36, "2gosa7pa2gx")]
    for value, base, text in vectors:
        encoded = codec.encode_integer(value, base)
        decoded = codec.decode_integer(text, base)
        assert encoded == text and type(encoded) is str
        assert decoded == value and type(decoded) is int
    for base in range(2, 37):
        assert codec.encode_integer(0, base) == "0"
        assert codec.decode_integer("0", base) == 0
        assert codec.encode_integer(base, base) == "10"
        assert codec.decode_integer("10", base) == base


def test_256_bit_boundaries_and_text_length_limits():
    maximum = (1 << 256) - 1
    decimal = "115792089237316195423570985008687907853269984665640564039457584007913129639935"
    for base, text in [(2, "1" * 256), (10, decimal), (16, "f" * 64)]:
        for sign in (1, -1):
            expected = ("-" if sign < 0 else "") + text
            assert codec.encode_integer(sign * maximum, base) == expected
            assert codec.decode_integer(expected, base) == sign * maximum
    for value in [1 << 256, -(1 << 256), 1 << 100000]:
        rejects(codec.encode_integer, value, 16, code="size_limit")
    for text, base in [("1" + "0" * 256, 2), ("-1" + "0" * 256, 2),
                       ("1" + "0" * 64, 16), (decimal[:-1] + "6", 10)]:
        rejects(codec.decode_integer, text, base, code="size_limit")
    # A long invalid/canonical-looking string must be refused, never truncated.
    rejects(codec.decode_integer, "1" * 258, 2, code="size_limit")
    rejects(codec.decode_integer, "-" + "1" * 257, 2, code="size_limit")


def test_strict_canonicality_and_no_coercion():
    for text in ["", "-", "+1", " 1", "1 ", "1\n", "FF", "00", "01", "-0", "-00",
                 "0x10", "0b10", "1_0", "1.0", "ffz", "fF", "--1", "-+1",
                 "\uff11", "\u0661", "\u22121", "1\x00", "private-payload"]:
        rejects(codec.decode_integer, text, 16)
    assert codec.decode_integer("1e2", 16) == 482
    for text, base in [("2", 2), ("z", 35), ("a", 10), ("1012", 2)]:
        rejects(codec.decode_integer, text, base)
    for value in [None, True, False, 1.0, float("inf"), float("nan"), "1", b"1",
                  [], {}, (1,), IntegerSubclass(1), TextSubclass("1")]:
        rejects(codec.encode_integer, value, 16)
    for value in [None, True, 1, 1.0, b"ff", bytearray(b"ff"), [], {}, TextSubclass("ff")]:
        rejects(codec.decode_integer, value, 16)
    for base in [None, False, True, 0, 1, 37, -2, 16.0, "16", IntegerSubclass(16), []]:
        rejects(codec.encode_integer, 255, base)
        rejects(codec.decode_integer, "ff", base)
    for text in ["\ud800", "101\udfff", "1" * 258 + "\ud800"]:
        rejects(codec.decode_integer, text, 2, code="invalid_utf8")


def test_complete_combined_request_refuses_unused_later_data():
    request = leaf_input("json", 255)
    assert codec.execute_encode(None, request) == {"value": tagged("text", "ff")}
    assert codec.execute_decode(None, leaf_input("text", "-101", 2)) == {"value": tagged("json", -5)}
    cycle = []
    cycle.append(cycle)
    for bad, code in [(object(), "invalid_command"), (float("nan"), "invalid_command"),
                      (cycle, "invalid_command"), (TextSubclass("private-payload"), "invalid_command"),
                      ("private-payload\ud800", "invalid_utf8")]:
        supplied = deepcopy(request)
        supplied["unused"] = {"later": bad}
        rejects(codec.execute_encode, None, supplied, code=code)
        supplied = deepcopy(request)
        supplied["base"]["sources"].append(bad)
        rejects(codec.execute_encode, None, supplied, code=code)
    for supplied in [None, {}, DictSubclass(request), {"input": request["input"]},
                     leaf_input("text", "255"), leaf_input("json", True),
                     leaf_input("json", 255, False)]:
        rejects(codec.execute_encode, None, supplied)
    supplied = deepcopy(request)
    supplied["input"]["value"]["extra"] = 1
    rejects(codec.execute_encode, None, supplied)
    supplied = deepcopy(request)
    supplied["base"]["value"]["kind"] = "text"
    rejects(codec.execute_encode, None, supplied)
    supplied = deepcopy(request)
    supplied["base"]["sources"] = [{}]
    rejects(codec.execute_encode, None, supplied)


def test_combined_byte_depth_and_value_budgets():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    request = leaf_input("text", "ff")
    request["base"]["sources"] = [source]
    compact = lambda value: json.dumps(value, separators=(",", ":")).encode("utf-8")
    source["revision"] += "r" * (65536 - len(compact(request)))
    assert len(compact(request)) == 65536
    assert codec.execute_decode(None, request) == {"value": tagged("json", 255)}
    source["revision"] += "r"
    assert len(compact(request)) == 65537
    rejects(codec.execute_decode, None, request, code="size_limit")
    request = leaf_input("json", 255)
    request["base"]["sources"] = [{"kind": "state", "ref": {"workspace": "w", "object": "o"},
                                    "revision": "r"}] * 1300
    rejects(codec.execute_encode, None, request, code="size_limit")
    nested = 0
    for _ in range(17):
        nested = [nested]
    request = leaf_input("json", 255)
    request["unused"] = nested
    rejects(codec.execute_encode, None, request, code="size_limit")
    request = leaf_input("json", 255)
    request["unused"] = [0] * 16384
    assert len(compact(request)) < 65536
    rejects(codec.execute_encode, None, request, code="size_limit")
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_public_serialization_detaches_before_conversion_and_validates_output(monkeypatch):
    boundaries, transformations = [], []
    real_encode, real_decode, real_convert = codec.encode_json, codec.decode_json, codec._convert
    request = leaf_input("json", 255)
    original = deepcopy(request)

    def encode(value, *, limits):
        boundaries.append(("encode", limits, deepcopy(value)))
        return real_encode(value, limits=limits)

    def decode(value, *, limits):
        boundaries.append(("decode", limits, value))
        return real_decode(value, limits=limits)

    def convert(operation, value, base):
        transformations.append((operation, value, base))
        request["input"]["value"]["value"] = 0
        request["base"]["value"]["value"] = 2
        return real_convert(operation, value, base)

    monkeypatch.setattr(codec, "encode_json", encode)
    monkeypatch.setattr(codec, "decode_json", decode)
    monkeypatch.setattr(codec, "_convert", convert)
    assert codec.execute_encode(None, request) == {"value": tagged("text", "ff")}
    assert transformations == [("encode", 255, 16)]
    assert [(kind, limits) for kind, limits, _ in boundaries] == [
        (kind, Limits(65536, 16, 16384)) for kind in ["encode", "decode"] * 2]
    assert boundaries[0][2] == original
    assert boundaries[2][2] == {"value": tagged("text", "ff")}
    boundaries.clear()
    transformations.clear()
    original["base"]["sources"] = ["private-payload\udfff"]
    rejects(codec.execute_encode, None, original, code="invalid_utf8")
    assert transformations == []


def test_factory_detaches_and_matches_existing_text_and_numeric_schemas(monkeypatch):
    code = {"source": {"workspace": "w", "object": "retained"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}

    def forbidden(*args, **kwargs):
        pytest.fail("Declaration factory must not read source")

    for operation in ["encode", "decode"]:
        with monkeypatch.context() as guard:
            guard.setattr(Path, "read_bytes", forbidden)
            body = codec.radix_definition(code, operation)
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
            ("input", "in", "value", "one"), ("base", "in", "value", "one"),
            ("run", "in", "action", "one"), ("value", "out", "value", "one")]
        assert body["ports"][2]["type"] == {"type": "null"}
        number = arithmetic.math_definition(code, "add")["ports"][-1]["type"]
        text = text_definition(code)["ports"][0]["type"]
        assert body["ports"][0]["type"] == (number if operation == "encode" else text)
        assert body["ports"][1]["type"] == number
        assert body["ports"][-1]["type"] == (text if operation == "encode" else number)
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "mutated"
        body["implementation"]["code"]["source"]["object"] = "mutated"
        assert codec.radix_definition(code, operation)["ports"][0]["type"] != body["ports"][0]["type"]
        assert code["source"]["object"] == "retained"
    for operation in [None, False, [], "ENCODE", "encode_integer", TextSubclass("encode")]:
        rejects(codec.radix_definition, code, operation, code="invalid_declaration")
    for bad in [None, {}, [], DictSubclass(code), {**code, "extra": "private-payload"}]:
        rejects(codec.radix_definition, bad, "encode", code="invalid_declaration")


def test_real_source_and_artifact_mismatches_refuse_publication(host):
    runtime, _, codes = host
    body = codec.radix_definition(codes["codec"], "decode")
    put(runtime, body)
    capture = runtime.read({"kind": "capture", "capture": codes["codec"]["source"]})
    assert capture["value"]["value"].encode("utf-8") == Path(codec.__file__).read_bytes()
    assert capture["sources"][-1]["sha256"] == codes["codec"]["sha256"]
    for field, error in [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")]:
        damaged = deepcopy(body)
        damaged["implementation"]["code"][field] = "0" * 64
        before = rows(runtime)
        receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": "definition.put", "args": {"body": damaged}})
        assert receipt["error"]["code"] == error and receipt["refs"] == {}
        assert occurrence_rows(runtime) == [] and source_rows(runtime) == {
            key: value for key, value in before.items() if key.startswith("source_")}


def test_missing_and_wrong_tags_refuse_before_admission(host):
    runtime, root, codes = host
    for operation in ["encode", "decode"]:
        definition = put(runtime, codec.radix_definition(codes["codec"], operation))
        good = tagged("json", 255) if operation == "encode" else tagged("text", "ff")
        wrong = tagged("text", "private-payload") if operation == "encode" else tagged("json", 255)
        for index, settings in enumerate([{}, {"input": good}, {"base": tagged("json", 16)}]):
            node = edit(runtime, root, [add(operation + str(index), definition, settings)])[operation + str(index)]
            before = source_rows(runtime)
            receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": "execution.submit",
                                      "args": submission(runtime, node)})
            assert receipt["error"]["code"] == "missing_port" and receipt["refs"] == {}
            assert occurrence_rows(runtime) == [] and source_rows(runtime) == before
        node = edit(runtime, root, [add(operation + "wrong", definition)])[operation + "wrong"]
        for overrides in [{"input": wrong, "base": tagged("json", 16)},
                          {"input": good, "base": tagged("text", "16")}]:
            before = source_rows(runtime)
            receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": "execution.submit",
                                      "args": submission(runtime, node, overrides)})
            assert receipt["error"]["code"] == "invalid_command" and receipt["refs"] == {}
            assert "private-payload" not in str(receipt)
            assert occurrence_rows(runtime) == [] and source_rows(runtime) == before


@pytest.mark.parametrize("operation", ["encode", "decode"])
def test_retained_compositions_edit_replay_and_reopen_exact_evidence(host, tmp_path, monkeypatch, operation):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"idle sink")
    body = codec.radix_definition(codes["codec"], operation)
    if operation == "encode":
        producer = state_producer(runtime, root, codes["codec"], body["ports"][0]["type"],
                                  tagged("json", 9007199254740993))
        consumer = put(runtime, text_definition(codes["text"], "join"))
        initial, revised = 9007199254740993, 9007199254740995
        expected, changed = tagged("text", "20000000000001"), tagged("text", "20000000000003")
        consumer_port, consumer_settings = "parts", {"separator": ""}
    else:
        producer = put(runtime, text_definition(codes["text"]))
        consumer = put(runtime, arithmetic.math_definition(codes["math"], "add"))
        initial, revised = "20000000000001", "20000000000003"
        expected, changed = tagged("json", 9007199254740993), tagged("json", 9007199254740995)
        consumer_port, consumer_settings = "left", {"right": tagged("json", 2)}
    definitions = {"producer": producer, "codec": put(runtime, body), "consumer": consumer,
                   "sink": sink(runtime, root, codes["codec"], sentinel, operation)}
    assert occurrence_rows(runtime) == []
    refs = edit(runtime, root, [
        add("producer", producer, state={"text": initial} if operation == "decode" else None),
        add("codec", definitions["codec"], {"base": tagged("json", 16)}),
        add("consumer", consumer, consumer_settings),
        add("sink", definitions["sink"], {"path": str(sentinel)}),
        connect("producer", "codec"), connect("codec", "consumer", consumer_port),
        connect("consumer", "sink")])
    # A state edit before the first run also creates no occurrence.
    change_state(runtime, refs["producer"], {"data": tagged("json", initial)} if operation == "encode"
                 else {"text": initial})
    assert occurrence_rows(runtime) == []
    state = {"kind": "state", "ref": refs["producer"],
             "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]}
    before = rows(runtime)
    preview = evaluate(runtime, refs["codec"])
    assert preview == {"value": expected, "sources": [state, definition_source(producer),
                                                       definition_source(definitions["codec"])]}
    assert evaluate(runtime, refs["consumer"])["value"] == (
        expected if operation == "encode" else tagged("json", 9007199254740995))
    assert rows(runtime) == before and occurrence_rows(runtime) == []
    assert sentinel.read_bytes() == b"idle sink"
    counts = count_evaluations(monkeypatch, runtime)
    args = submission(runtime, refs["codec"])
    request = {"id": "retain-original", "op": "execution.submit", "args": deepcopy(args)}
    receipt = runtime.invoke(request)
    assert receipt["error"] is None and receipt["disposition"] == "accepted"
    assert [entry for _, entry in counts] == ["execute" if operation == "encode" else "plaina.text:text",
                                             "execute_" + operation]
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded" and execution["definition"] == definitions["codec"]
    sources = [state, definition_source(producer)]
    if operation == "decode":
        capture_source = execution["inputs"]["input"]["sources"][-1]
        capture = runtime.read({"kind": "capture", "capture": capture_source["ref"]})
        assert capture["value"] == tagged("text", initial)
        assert capture_source == capture["sources"][-1]
        assert capture_source["sha256"] == hashlib.sha256(initial.encode("utf-8")).hexdigest()
        sources += capture["sources"]
    assert execution["inputs"] == {
        "input": {"value": tagged("json" if operation == "encode" else "text", initial), "sources": sources},
        "base": {"value": tagged("json", 16), "sources": []}}
    closure = runtime.inspect(execution["closure"])["body"]["nodes"]
    assert closure[refs["codec"]["object"]]["definition"]["implementation"]["code"] == {
        **codes["codec"], "entrypoint": "execute_" + operation}
    assert closure[refs["producer"]["object"]]["instance"]["definition"] == producer
    saved = runtime.read(output_request(receipt))
    assert saved == {"value": expected, "sources": sources + [definition_source(definitions["codec"])]}
    assert len(occurrence_rows(runtime)) == 1
    request["args"]["target"]["port"] = "mutated"
    detached_output = runtime.read(output_request(receipt))
    detached_output["value"]["value"] = "mutated"
    change_state(runtime, refs["producer"], {"data": tagged("json", revised)} if operation == "encode"
                 else {"text": revised})
    after_edit = rows(runtime)
    assert evaluate(runtime, refs["codec"])["value"] == changed
    assert rows(runtime) == after_edit and len(occurrence_rows(runtime)) == 1
    counts.clear()
    before = rows(runtime)
    assert command(runtime, "execution.submit", args, "retain-original") == receipt
    assert runtime.read(output_request(receipt)) == saved
    assert counts == [] and rows(runtime) == before
    conflict = runtime.invoke({"id": "retain-original", "op": "execution.submit",
        "args": {**args, "inputs": {"base": tagged("json", 10)}}})
    assert conflict["error"]["code"] == "command_conflict"
    fresh = command(runtime, "execution.submit", args, "retain-revised")
    revised_saved = runtime.read(output_request(fresh))
    assert revised_saved["value"] == changed
    assert revised_saved["sources"][0]["revision"] != state["revision"]
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.read(output_request(receipt)) == saved
        assert reopened.read(output_request(fresh)) == revised_saved
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        assert command(reopened, "execution.submit", args, "retain-original") == receipt
        assert counts == [] and rows(reopened) == before
        assert len(occurrence_rows(reopened)) == 2
    assert sentinel.read_bytes() == b"idle sink"


@pytest.mark.parametrize("bad,corrected,error", [("20000000000001g", "20000000000001", "invalid_command"),
                                               ("1" + "0" * 64, "ff", "size_limit")])
def test_failed_digit_or_magnitude_and_fresh_correction_survive_reopen(host, tmp_path, monkeypatch,
                                                                    bad, corrected, error):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    sentinel = tmp_path / "sink"
    sentinel.write_bytes(b"failure idle sink")
    producer = put(runtime, text_definition(codes["text"]))
    decoder = put(runtime, codec.radix_definition(codes["codec"], "decode"))
    consumer = put(runtime, arithmetic.math_definition(codes["math"], "add"))
    sink_definition = sink(runtime, root, codes["codec"], sentinel, "decode")
    refs = edit(runtime, root, [add("producer", producer, state={"text": bad}),
        add("decoder", decoder, {"base": tagged("json", 16)}),
        add("consumer", consumer, {"right": tagged("json", 1)}),
        add("sink", sink_definition, {"path": str(sentinel)}), connect("producer", "decoder"),
        connect("decoder", "consumer", "left"), connect("consumer", "sink")])
    before = rows(runtime)
    assert evaluate(runtime, refs["decoder"])["error"]["code"] == error
    assert rows(runtime) == before and occurrence_rows(runtime) == []
    args = submission(runtime, refs["decoder"])
    receipt = command(runtime, "execution.submit", args, "failed-radix")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": error, "message": "Integer radix conversion rejected", "refs": [], "evidence": []}
    assert failed["inputs"]["input"]["value"] == tagged("text", bad)
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    change_state(runtime, refs["producer"], {"text": corrected})
    fresh = command(runtime, "execution.submit", args, "corrected-radix")
    saved = runtime.read(output_request(fresh))
    assert saved["value"] == tagged("json", 9007199254740993 if corrected.startswith("2") else 255)
    assert runtime.inspect(fresh["refs"]["execution"])["body"]["status"] == "succeeded"
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert reopened.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert reopened.read(output_request(fresh)) == saved
        assert command(reopened, "execution.submit", args, "failed-radix") == receipt
        assert counts == [] and rows(reopened) == before
        assert len(occurrence_rows(reopened)) == 2
    assert sentinel.read_bytes() == b"failure idle sink"


def test_documented_literal_example():
    guide = ROOT / "docs/integer-radix.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})
