"""Independent RFC fixtures and retained, installed FileStore/Runtime workflows."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
import sys

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.json_pointer as pointer
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore
from test_runtime import add, binding, command, edit, page, put, saved


LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
TOKENS = ["a/b", "~key", "0", ""]
POINTER = "/a~1b/~0key/0/"


def tagged(value, kind="json"):
    return {"kind": kind, "value": value}


def rejects(function, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        function(value)
    assert caught.value.error == error(code)


def error(code):
    return {"code": code, "message": "JSON Pointer conversion rejected: " + code,
            "refs": [], "evidence": []}


@pytest.mark.parametrize("tokens,text", [
    ([], ""), (TOKENS, POINTER), ([""], "/"), (["~1"], "/~01"),
    (["01", "-", "001", "1.0"], "/01/-/001/1.0"),
    ([" ", "%2F", "\x00", "é", "e\u0301", "🚀"], "/ /%2F/\x00/é/e\u0301/🚀"),
    (["~", "/", "~0", "~01", "#", "a\r\nb"], "/~0/~1/~00/~001/#/a\r\nb")])
def test_independent_literal_encodings_and_decodings(tokens, text):
    assert pointer.encode_pointer(deepcopy(tokens)) == text
    actual = pointer.decode_pointer(text)
    assert actual == tokens and all(type(token) is str for token in actual)
    actual.append("caller edit")
    assert pointer.decode_pointer(text) == tokens


class StringSubclass(str):
    pass


class ListSubclass(list):
    pass


class IntegerSubclass(int):
    pass


def test_encode_rejects_complete_nonliteral_payloads_without_coercion():
    cycle = []
    cycle.append(cycle)
    for value in (None, False, 0, {}, (), b"private-payload", "private-payload",
                  ListSubclass(["ok"]), [StringSubclass("private-payload")],
                  [True], [0], [IntegerSubclass(0)], [0.0], [None], [b"later"],
                  ["ok", {"later": object()}], ["ok", float("nan")],
                  ["ok", float("inf")], ["ok", float("-inf")], cycle):
        rejects(pointer.encode_pointer, value)
    rejects(pointer.encode_pointer, ["ok", "\ud800"], "invalid_utf8")
    rejects(pointer.encode_pointer, ["ok", {"unused": "\udfff"}], "invalid_utf8")


def test_decode_rejects_nontext_fragments_and_invalid_later_escapes():
    for value in (None, False, 0, [], {}, b"/a", StringSubclass("/a"),
                  "a", "private-payload", "#", "#/a", "#%2Fa", "/~", "/~2",
                  "/ok/private-payload~", "/ok/~a", "/~0/~1/~9"):
        rejects(pointer.decode_pointer, value)
    rejects(pointer.decode_pointer, "/ok/\udfff", "invalid_utf8")


def test_token_count_and_whole_request_byte_boundaries():
    assert pointer.encode_pointer([""] * 32) == "/" * 32
    assert pointer.decode_pointer("/" * 32) == [""] * 32
    rejects(pointer.encode_pointer, [""] * 33, "size_limit")
    rejects(pointer.decode_pointer, "/" * 33, "size_limit")
    # The input name, tag, list and JSON punctuation count toward the budget.
    encode_overhead = len(encode_json({"input": tagged([""])}))
    length = 65536 - encode_overhead
    assert pointer.encode_pointer(["a" * length]) == "/" + "a" * length
    rejects(pointer.encode_pointer, ["a" * (length + 1)], "size_limit")
    decode_overhead = len(encode_json({"input": tagged("/", "text")}))
    length = 65536 - decode_overhead
    assert pointer.decode_pointer("/" + "a" * length) == ["a" * length]
    rejects(pointer.decode_pointer, "/" + "a" * (length + 1), "size_limit")
    # The input fits, but escaping the complete output exceeds its own budget.
    assert len(encode_json({"input": tagged(["~" * 32768])}, limits=LIMITS)) < 65536
    rejects(pointer.encode_pointer, ["~" * 32768], "size_limit")
    # A 32-token result adds list/string punctuation even when no escaping grows.
    text = "/" * 32
    text += "a" * (65536 - len(encode_json({"input": tagged(text, "text")})))
    assert len(encode_json({"input": tagged(text, "text")}, limits=LIMITS)) == 65536
    rejects(pointer.decode_pointer, text, "size_limit")
    # NUL is one code point but six bytes in tagged JSON, in both directions.
    rejects(pointer.encode_pointer, ["\x00" * 11000], "size_limit")
    rejects(pointer.decode_pointer, "/" + "\x00" * 11000, "size_limit")


def test_complete_unused_data_and_depth_value_number_budgets():
    nested = "later"
    for _ in range(16):
        nested = [nested]
    for value in (["ok", nested], ["ok", [None] * 16384], ["ok", 10 ** 5000]):
        rejects(pointer.encode_pointer, value, "size_limit")


@pytest.mark.parametrize("execute,kind,payload", [
    (pointer.execute_encode, "json", TOKENS), (pointer.execute_decode, "text", POINTER)])
def test_direct_leaf_validates_tagged_request_and_returns_detached_value(execute, kind, payload):
    inputs = {"input": {"value": tagged(deepcopy(payload), kind), "sources": []}}
    expected = tagged(POINTER, "text") if kind == "json" else tagged(TOKENS)
    assert execute(None, inputs) == {"value": expected}
    for invalid in ({}, {"input": None}, {"input": {}},
                    {"input": {"value": tagged(payload, "ref"), "sources": []}},
                    {"input": {"value": {"value": payload}, "sources": []}},
                    {"input": {"value": {**tagged(payload, kind), "extra": object()}, "sources": []}},
                    {"input": {"value": tagged(payload, kind), "sources": ()}}):
        rejects(lambda value: execute(None, value), invalid)


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        tables = database.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(database.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


@contextmanager
def calls():
    observed = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name in ("encode_pointer", "decode_pointer"):
            observed.append(frame.f_code.co_filename)

    sys.setprofile(observe)
    try:
        yield observed
    finally:
        sys.setprofile(previous)


def code(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    source = Path(module.__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src" / Path(*module.__name__.split(".")).with_suffix(".py")
    assert source != candidate.resolve() and source.read_bytes() == candidate.read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    metadata = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    assert artifact == metadata["archive_info"]["hashes"]["sha256"]
    assert artifact is not None
    data = source.read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"), "text")
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def request(runtime, node, identity, supplied=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": supplied or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def change_text(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})


def sink_definition(runtime, root, path, captured):
    source = '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
'''
    file = command(runtime, "file.create", {"owner": root, "relative_path": "sink.py",
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    body = pointer.pointer_definition(captured, "decode")
    body["ports"][-1]["type"] = deepcopy(body["ports"][0]["type"])
    body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    body["implementation"]["code"] = {"source": capture, "sha256": hashlib.sha256(source.encode()).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"}
    path.write_bytes(b"untouched sink\x00\r\n")
    return put(runtime, body)


def graph(runtime, root, operation, text, sink):
    captured = code(runtime, root, pointer)
    text_code = code(runtime, root, importlib.import_module("plaina.text"))
    library_code = code(runtime, root, library)
    definitions = {"text": put(runtime, text_definition(text_code)),
                   "target": put(runtime, pointer.pointer_definition(captured, operation)),
                   "json": put(runtime, library.node_definition(library_code,
                       "encode_json" if operation == "decode" else "decode_json")),
                   "sink": sink_definition(runtime, root, sink, captured)}
    edits = [add(name, definition, {"path": str(sink)} if name == "sink" else {},
                 {"text": text} if name == "text" else None)
             for name, definition in definitions.items()]
    order = ["text", "target", "json", "sink"] if operation == "decode" else ["text", "json", "target", "sink"]
    edits += [binding((left, "value"), (right, "input")) for left, right in zip(order, order[1:])]
    nodes = edit(runtime, root, edits)["refs"]
    return nodes, definitions, captured


@pytest.mark.parametrize("operation", ["encode", "decode"])
def test_factory_detachment_schemas_and_real_identity_refusals(tmp_path, operation):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        captured = code(runtime, root, pointer)
        original = deepcopy(captured)
        before = rows(runtime)
        with calls() as observed:
            body = pointer.pointer_definition(captured, operation)
            assert observed == []
        assert rows(runtime) == before and occurrences(runtime) == 0
        reference = library.node_definition(captured, "encode_json" if operation == "encode" else "decode_json")
        assert body["ports"] == reference["ports"]
        assert body["defaults"] == {} and body["state"] == reference["state"]
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"]["code"] == {**captured, "entrypoint": "execute_" + operation}
        body["implementation"]["code"]["source"].clear()
        body["ports"][0]["type"].clear()
        assert captured == original
        body = pointer.pointer_definition(captured, operation)
        valid = put(runtime, body)
        for field, refusal in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            wrong = deepcopy(body)
            wrong["implementation"]["code"][field] = "f" * 64
            receipt = runtime.invoke({"id": "bad-" + field, "op": "definition.put", "args": {"body": wrong}})
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == refusal
            assert receipt["refs"] == {} and runtime.inspect(valid["ref"])["body"] == body
    for unknown in ("lookup", "encode_pointer", None, False, StringSubclass("encode")):
        with pytest.raises(ApiError) as caught:
            pointer.pointer_definition({}, unknown)
        assert caught.value.error["code"] == "invalid_declaration"


@pytest.mark.parametrize("operation,text,expected,edited,later", [
    ("decode", POINTER, TOKENS, "/01/~01/%2F/", ["01", "~1", "%2F", ""]),
    ("encode", '["a/b","~key","0",""]', POINTER, '["01","~1","%2F",""]', "/01/~01/%2F/")])
def test_installed_composition_retention_edit_replay_and_reopen(tmp_path, operation, text, expected, edited, later):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    with calls() as observed:
        with open_workspace(workspace) as runtime:
            root = page(runtime)
            nodes, definitions, captured = graph(runtime, root, operation, text, sink)
            assert observed == [] and occurrences(runtime) == 0
            assert sink.read_bytes() == b"untouched sink\x00\r\n"
            before = rows(runtime)
            preview = evaluate(runtime, nodes["target"])
            assert preview["value"] == tagged(expected, "text" if operation == "encode" else "json")
            if operation == "decode":
                assert evaluate(runtime, nodes["json"])["value"] == tagged('["a/b","~key","0",""]', "text")
            assert evaluate(runtime, nodes["sink"])["error"]["code"] == "activation_required"
            assert rows(runtime) == before and occurrences(runtime) == 0
            original_request = request(runtime, nodes["target"], "original")
            receipt = runtime.invoke(original_request)
            assert receipt["error"] is None
            retained = saved(runtime, receipt)
            assert retained["value"] == preview["value"]
            execution = runtime.inspect(receipt["refs"]["execution"])["body"]
            sources = [{"kind": "state", "ref": nodes["text"], "revision": "s0"},
                       {"kind": "definition", **definitions["text"]}]
            if operation == "encode":
                sources += [{"kind": "definition", **definitions["json"]}]
            else:
                # Explicit consumption captures Text bytes; pure preview does not.
                capture = execution["inputs"]["input"]["sources"][-1]
                digest = hashlib.sha256(POINTER.encode("utf-8")).hexdigest()
                assert capture == {"kind": "capture", "ref": capture["ref"],
                                   "encoding": "utf-8", "revision": digest, "sha256": digest}
                assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
                    "value": tagged(POINTER, "text"), "sources": [capture]}
                sources += [capture]
            assert execution["inputs"] == {"input": {"value": tagged(
                TOKENS if operation == "encode" else POINTER, "json" if operation == "encode" else "text"),
                "sources": sources}}
            assert retained["sources"] == sources + [{"kind": "definition", **definitions["target"]}]
            assert execution["definition"] == definitions["target"]
            assert execution["status"] == "succeeded" and execution["outputs"] == {"value": retained}
            assert runtime.inspect(definitions["target"]["ref"])["body"]["implementation"]["code"] == {
                **captured, "entrypoint": "execute_" + operation}
            closure = runtime.inspect(execution["closure"])["body"]
            assert closure["nodes"][nodes["target"]["object"]]["definition"]["implementation"]["code"] == {
                **captured, "entrypoint": "execute_" + operation}
            change_text(runtime, nodes["text"], edited)
            assert occurrences(runtime) == 1
            fresh_request = request(runtime, nodes["target"], "edited")
            fresh = runtime.invoke(fresh_request)
            newer = saved(runtime, fresh)
            assert newer["value"] == tagged(later, "text" if operation == "encode" else "json")
            revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
            assert newer["sources"][0] == {"kind": "state", "ref": nodes["text"], "revision": revision}
            assert newer["sources"][0] != retained["sources"][0]
            before, count = rows(runtime), len(observed)
            assert saved(runtime, receipt) == retained
            assert runtime.invoke(original_request) == receipt
            assert len(observed) == count and rows(runtime) == before
        with open_workspace(workspace) as runtime:
            before, count = rows(runtime), len(observed)
            assert saved(runtime, receipt) == retained
            assert saved(runtime, fresh) == newer
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
            assert runtime.invoke(original_request) == receipt
            assert runtime.invoke(fresh_request) == fresh
            conflict = deepcopy(original_request)
            conflict["args"]["inputs"] = {"input": tagged([], "json")}
            assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
            assert len(observed) == count and rows(runtime) == before
            assert occurrences(runtime) == 2 and sink.read_bytes() == b"untouched sink\x00\r\n"


@pytest.mark.parametrize("operation", ["encode", "decode"])
def test_missing_wrong_tags_refuse_before_admission(tmp_path, operation):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        declaration = put(runtime, pointer.pointer_definition(code(runtime, root, pointer), operation))
        node = edit(runtime, root, [add("target", declaration)])["refs"]["target"]
        wrong = tagged("private-payload", "text") if operation == "encode" else tagged([])
        with calls() as observed:
            for identity, supplied, refusal in (("missing", {}, "missing_port"),
                    ("wrong", {"input": wrong}, "invalid_command"),
                    ("no-tag", {"input": {"value": []}}, "invalid_command")):
                receipt = runtime.invoke(request(runtime, node, identity, supplied))
                assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == refusal
                assert receipt["refs"] == {}
            assert observed == [] and occurrences(runtime) == 0


@pytest.mark.parametrize("operation,text,refusal,corrected,expected", [
    ("decode", "/ok/private-payload~2", "invalid_command", "/ok/~01", ["ok", "~1"]),
    ("decode", "/" + "a" * 65501, "size_limit", "/01", ["01"]),
    ("encode", '["ok",false]', "invalid_command", '["ok","0"]', "/ok/0"),
    ("encode", '["' + "~" * 32768 + '"]', "size_limit", '["~"]', "/~0"),
    ("encode", '["' + "a" * 65500 + '"]', "size_limit", '[]', "")],
    ids=["later-escape", "decode-request-budget", "nonstring-token", "encode-expansion", "encode-request-budget"])
def test_invalid_payload_retains_failure_then_fresh_correction_and_reopen(
        tmp_path, operation, text, refusal, corrected, expected):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    with open_workspace(workspace) as runtime:
        nodes, definitions, _ = graph(runtime, page(runtime), operation, text, sink)
        before = rows(runtime)
        assert evaluate(runtime, nodes["target"])["error"] == error(refusal)
        assert rows(runtime) == before and occurrences(runtime) == 0
        original_request = request(runtime, nodes["target"], "invalid")
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == error(refusal)
        assert failed["definition"] == definitions["target"]
        assert failed["inputs"]["input"]["value"] == tagged(
            json.loads(text) if operation == "encode" else text, "json" if operation == "encode" else "text")
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change_text(runtime, nodes["text"], corrected)
        assert occurrences(runtime) == 1
        fresh_request = request(runtime, nodes["target"], "corrected")
        fresh = runtime.invoke(fresh_request)
        result = saved(runtime, fresh)
        assert result["value"] == tagged(expected, "text" if operation == "encode" else "json")
        assert runtime.inspect(fresh["refs"]["execution"])["body"]["status"] == "succeeded"
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
    with open_workspace(workspace) as runtime, calls() as observed:
        before = rows(runtime)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, fresh) == result
        assert runtime.invoke(original_request) == receipt
        assert runtime.invoke(fresh_request) == fresh
        assert observed == [] and rows(runtime) == before
        assert occurrences(runtime) == 2 and sink.read_bytes() == b"untouched sink\x00\r\n"


def test_documented_workflow(tmp_path):
    guide = Path(__file__).resolve().parents[1] / "docs" / "json-pointer.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    namespace = {}
    exec(compile(example, str(guide), "exec"), namespace)
    namespace["demo"](tmp_path / "workspace")
