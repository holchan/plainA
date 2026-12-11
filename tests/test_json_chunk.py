"""Literal batch oracles and real installed-source retention/recovery boundaries."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
import json
import math
from pathlib import Path
import sqlite3
import sys
import uuid

import pytest

from plaina import json_chunk as chunk, json_flatten, node_library as library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore

LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MESSAGE = "JSON chunk request rejected"


def tagged(value):
    return {"kind": "json", "value": value}


def rejected(values, size, code):
    with pytest.raises(ApiError) as caught:
        chunk.chunk_values(values, size)
    assert caught.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


@pytest.mark.parametrize("values,size,expected", [
    ([], 1, []), ([], 1024, []),
    (["a", "b", "c", "d", "e"], 2, [["a", "b"], ["c", "d"], ["e"]]),
    (["a", "b", "c", "d"], 2, [["a", "b"], ["c", "d"]]),
    (["a", "b", "c"], 1, [["a"], ["b"], ["c"]]),
    (["a", "b"], 1024, [["a", "b"]]),
    ([[1, 2], [], [[3]], None, False], 2, [[[1, 2], []], [[[3]], None], [False]]),
])
def test_all_batches_have_literal_expected_order(values, size, expected):
    assert chunk.chunk_values(values, size) == expected


def test_detachment_unicode_duplicates_opaque_values_and_numeric_signs():
    cell = {"caf\u00e9\U0001f680": [None, False, 0, 0.0, -0.0],
            "kind": "ref", "value": {"workspace": "absent", "object": "not-read"}}
    values = [cell, cell, ["nested"]]
    result = chunk.chunk_values(values, 1)
    assert result == [[cell], [cell], [["nested"]]]
    scalars = result[0][0]["caf\u00e9\U0001f680"]
    assert scalars[0] is None and scalars[1] is False
    assert type(scalars[2]) is int
    assert type(scalars[3]) is float and math.copysign(1, scalars[3]) == 1
    assert type(scalars[4]) is float and math.copysign(1, scalars[4]) == -1
    result[0][0]["caf\u00e9\U0001f680"].append("changed")
    assert result[1][0] == cell
    cell["value"]["object"] = "edited input"
    assert result[1][0]["value"]["object"] == "not-read"
    assert chunk.chunk_values([-0.0, 0.0, 0, False], 4) == [[-0.0, 0.0, 0, False]]


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


@pytest.mark.parametrize("values", [None, {}, (), "private-payload", ListSubclass([1])])
def test_only_builtin_array_is_admitted(values):
    rejected(values, 1, "invalid_command")


@pytest.mark.parametrize("size", [0, -1, 1025, True, False, 1.0, "1", None, IntSubclass(1), 1 << 256])
@pytest.mark.parametrize("values", [[], ["first"]])
def test_size_is_required_builtin_integer_in_range(values, size):
    rejected(values, size, "invalid_command")


@pytest.mark.parametrize("later,code", [
    (object(), "invalid_command"), ((1,), "invalid_command"),
    ({1: "private-payload"}, "invalid_command"),
    (ListSubclass([1]), "invalid_command"), (IntSubclass(1), "invalid_command"),
    (float("nan"), "invalid_command"), (float("inf"), "invalid_command"),
    ({"private-payload": "\ud800"}, "invalid_utf8"), ({"\udfff": 0}, "invalid_utf8"),
    ("x" * 65536, "size_limit"), (10 ** 5000, "size_limit"),
], ids=["object", "tuple", "key", "list-subclass", "int-subclass", "nan", "inf",
        "surrogate-value", "surrogate-key", "bytes", "integer-conversion"])
@pytest.mark.parametrize("size", [1, 1024])
def test_complete_later_member_is_validated_before_any_batch(later, code, size):
    previous = chunk.chunk_values([{"kept": [False]}], 1)
    values = ["first", later]
    rejected(values, size, code)
    assert values[0] == "first" and values[1] is later
    assert previous == [[{"kept": [False]}]]


def test_cycles_and_exact_member_limit():
    cycle = []
    cycle.append(cycle)
    rejected(["first", cycle], 1024, "invalid_command")
    assert cycle[0] is cycle and len(cycle) == 1
    assert chunk.chunk_values([None] * 1024, 1024) == [[None] * 1024]
    assert chunk.chunk_values([False] * 1024, 1) == [[False]] * 1024
    rejected([None] * 1025, 1024, "size_limit")


def test_exact_request_and_tagged_output_byte_boundaries():
    # Compact request overhead is 27 bytes; complete tagged output needs 30.
    payload = "x" * 65506
    assert len(encode_json(tagged([[payload]]), limits=LIMITS)) == 65536
    assert chunk.chunk_values([payload], 1024) == [[payload]]
    encode_json({"values": [payload + "x"], "size": 1024}, limits=LIMITS)
    rejected([payload + "x"], 1024, "size_limit")  # output is one byte over
    request_payload = "x" * 65509
    assert len(encode_json({"values": [request_payload], "size": 1024}, limits=LIMITS)) == 65536
    rejected([request_payload], 1024, "size_limit")  # request fits, output does not
    with pytest.raises(SerializationError, match="byte_limit"):
        encode_json({"values": [request_payload + "x"], "size": 1024}, limits=LIMITS)
    rejected([request_payload + "x"], 1024, "size_limit")
    # Many singleton batches also charge their punctuation, not just their cells.
    cells = ["x" * 59] * 1023 + ["x" * 34]
    assert len(encode_json(tagged([[v] for v in cells]), limits=LIMITS)) == 65536
    assert chunk.chunk_values(cells, 1) == [["x" * 59]] * 1023 + [["x" * 34]]
    cells[-1] += "x"
    rejected(cells, 1, "size_limit")


def test_exact_request_and_added_output_depth_and_value_boundaries():
    nested = 0
    for _ in range(13):
        nested = [nested]
    assert chunk.chunk_values([nested], 1024) == [[nested]]  # 16 output containers
    encode_json({"values": [[nested]], "size": 1024}, limits=LIMITS)  # request depth 16
    rejected([[nested]], 1024, "size_limit")  # output depth 17
    with pytest.raises(SerializationError, match="depth_limit"):
        encode_json({"values": [[[nested]]], "size": 1024}, limits=LIMITS)
    rejected([[[nested]]], 1024, "size_limit")
    # Request has five structural occurrences; output has six (one batch).
    rows = [[0] * 14 for _ in range(1024)]
    rows[0].extend([0] * 1018)  # 16378 cell occurrences + six output = 16384
    assert chunk.chunk_values(rows, 1024) == [rows]
    rows[0].append(0)
    encode_json({"values": rows, "size": 1024}, limits=LIMITS)  # exactly 16384 request
    rejected(rows, 1024, "size_limit")
    rows[0].append(0)
    with pytest.raises(SerializationError, match="value_limit"):
        encode_json({"values": rows, "size": 1024}, limits=LIMITS)
    rejected(rows, 1024, "size_limit")


def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def code(runtime, root, module=None, data=None, name=None):
    data = Path(module.__file__).read_bytes() if module else data
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run against an isolated installed candidate wheel"
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": name or Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert isinstance(runtime.sources, FileStore)
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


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


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def submission(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": inputs or {}, "parent": None}


def output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def snapshot(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return tuple(database.iterdump())


def execution_ids(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        objects = database.execute("SELECT id FROM objects WHERE kind='execution' ORDER BY id").fetchall()
        assert objects == database.execute("SELECT id FROM executions ORDER BY id").fetchall()
        assert database.execute("SELECT * FROM slots").fetchall() == []
        return {row[0] for row in objects}


def set_text(runtime, node, text):
    revision = runtime.inspect(node)["body"]["state_revision"]
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": revision, "value": {"text": text}})


@contextmanager
def leaf_calls():
    """Observe actual evaluation/loading without replacing Runtime or source reads."""
    calls = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name in (
                "_leaf", "evaluate", "load_leaf", "chunk_values", "execute_text", "execute_decode_json"):
            calls.append(frame.f_code.co_name)

    sys.setprofile(observe)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


@pytest.fixture
def graph(tmp_path):
    candidate = Path(__file__).resolve().parents[1] / "src/plaina/json_chunk.py"
    assert Path(chunk.__file__).resolve() != candidate.resolve()
    assert Path(chunk.__file__).read_bytes() == candidate.read_bytes()
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Complete batches"})["refs"]["composition"]
        yield runtime, root, code(runtime, root, chunk)


def test_detached_ordinary_declaration_and_inert_construction(graph):
    runtime, _, captured = graph
    before, original = snapshot(runtime), deepcopy(captured)
    with leaf_calls() as calls:
        body = chunk.chunk_definition(captured)
        assert calls == []
    generic = library.node_definition(captured, "select")["ports"][0]["type"]
    assert body == {
        "ports": [{"id": key, "direction": direction, "type": schema,
                   "cardinality": "one", "mode": mode}
                  for key, direction, schema, mode in (
                      ("input", "in", generic, "value"), ("size", "in", generic, "value"),
                      ("run", "in", {"type": "null"}, "action"), ("value", "out", generic, "value"))],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**original, "entrypoint": "execute_chunk"}}}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert captured == original
    assert chunk.chunk_definition(captured)["ports"][1]["type"] == generic
    assert snapshot(runtime) == before and execution_ids(runtime) == set()


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_source_digest_and_artifact_refusals(graph, field, error):
    runtime, _, captured = graph
    body = chunk.chunk_definition(captured)
    body["implementation"]["code"][field] = "0" * 64
    result = runtime.invoke({"id": "invalid-code", "op": "definition.put", "args": {"body": body}})
    assert result["disposition"] == "rejected" and result["error"]["code"] == error
    assert execution_ids(runtime) == set()


@pytest.mark.parametrize("inputs,error,retained_receipt", [
    ({}, "missing_port", True), ({"input": tagged([])}, "missing_port", True),
    ({"size": tagged(2)}, "missing_port", True),
    ({"input": {"kind": "text", "value": "private-payload"}, "size": tagged(2)}, "invalid_command", True),
    ({"input": tagged([]), "size": {"kind": "text", "value": "2"}}, "invalid_command", True),
    ({"input": {"value": []}, "size": tagged(2)}, "invalid_command", False),
])
def test_wrong_or_missing_tagged_inputs_refuse_before_admission(graph, inputs, error, retained_receipt):
    runtime, root, captured = graph
    node = edit(runtime, root, [add("chunk", put(runtime, chunk.chunk_definition(captured)))])["chunk"]
    before = snapshot(runtime)
    result = runtime.invoke({"id": "refused", "op": "execution.submit", "args": submission(runtime, node, inputs)})
    assert result["disposition"] == "rejected" and result["refs"] == {}
    assert result["error"]["code"] == error and "private-payload" not in str(result)
    after = snapshot(runtime)
    assert set(before) <= set(after)
    if retained_receipt:
        assert len(set(after) - set(before)) == 2
        assert {row.split(' VALUES')[0] for row in set(after) - set(before)} == {
            'INSERT INTO "commands"', 'INSERT INTO "receipts"'}
    else:
        assert after == before  # malformed Command is rejected before receipt persistence
    assert execution_ids(runtime) == set()


@pytest.mark.parametrize("value,size,expected", [
    ([], 2, []), ([1, 2, 3, 4], 2, [[1, 2], [3, 4]]),
    ([1, 2, 3], 2, [[1, 2], [3]]), ([1, 2], 1, [[1], [2]]),
    ([[1], [], False], 1024, [[[1], [], False]]),
    ([None, False, 0, 0.0, -0.0, "\u00e9\U0001f680"], 3, [[None, False, 0], [0.0, -0.0, "\u00e9\U0001f680"]]),
])
def test_installed_leaf_preview_and_explicit_retention(graph, value, size, expected):
    runtime, root, captured = graph
    node = edit(runtime, root, [add("chunk", put(runtime, chunk.chunk_definition(captured)),
        {"input": tagged(value), "size": tagged(size)})])["chunk"]
    before = snapshot(runtime)
    for _ in range(2):
        assert preview(runtime, node)["value"] == tagged(expected)
    assert snapshot(runtime) == before and execution_ids(runtime) == set()
    receipt = command(runtime, "execution.submit", submission(runtime, node))
    saved = runtime.read(output(receipt))
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded" and execution["outputs"] == {"value": saved}
    assert saved["value"] == tagged(expected)
    if size == 3:
        scalars = saved["value"]["value"]
        assert scalars[0][0] is None and scalars[0][1] is False and type(scalars[0][2]) is int
        assert type(scalars[1][0]) is float and math.copysign(1, scalars[1][0]) == 1
        assert type(scalars[1][1]) is float and math.copysign(1, scalars[1][1]) == -1
    saved["value"]["value"].append("changed read")
    assert runtime.read(output(receipt))["value"] == tagged(expected)
    assert execution_ids(runtime) == {receipt["refs"]["execution"]["object"]}


def workflow(runtime, root, captured, sink_source, sink_value):
    library_code = code(runtime, root, library)
    definitions = {op: put(runtime, library.node_definition(library_code, op))
                   for op in ("decode_json", "select", "encode_json")}
    definitions["text"] = put(runtime, text_definition(code(runtime, root, importlib.import_module("plaina.text"))))
    definitions["chunk"] = put(runtime, chunk.chunk_definition(captured))
    definitions["flatten"] = put(runtime, json_flatten.flatten_definition(code(runtime, root, json_flatten)))
    source = ("from pathlib import Path\n"
        f"with Path({str(sink_source)!r}).open('ab') as stream: stream.write(b'load')\n"
        "def execute(context, inputs):\n"
        f"    with Path({str(sink_value)!r}).open('ab') as stream:\n"
        "        stream.write(inputs['input']['value']['value'].encode('utf-8'))\n"
        "    return {'value': inputs['input']}\n").encode()
    sink = library.node_definition(code(runtime, root, data=source, name="sink.py"), "encode_json")
    sink["implementation"]["code"]["entrypoint"] = "execute"
    sink["ports"][0]["type"] = deepcopy(sink["ports"][-1]["type"])
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    definitions["sink"] = put(runtime, sink)
    refs = edit(runtime, root, [
        add("text", definitions["text"], state={"text": "[]"}),
        add("size_text", definitions["text"], state={"text": "1"}),
        add("decode", definitions["decode_json"]), add("size_decode", definitions["decode_json"]),
        add("chunk", definitions["chunk"]), add("select", definitions["select"], {"path": tagged([1, 0])}),
        add("encode", definitions["encode_json"]), add("flatten", definitions["flatten"]),
        add("sink", definitions["sink"])])
    edit(runtime, root, [wire("text", "decode"), wire("size_text", "size_decode"),
        wire("decode", "chunk"), wire("size_decode", "chunk", "size"), wire("chunk", "select"),
        wire("select", "encode"), wire("chunk", "flatten"), wire("encode", "sink")])
    return refs, definitions


def test_editable_composition_retains_consumption_and_reopens_without_evaluation(graph, tmp_path):
    runtime, root, captured = graph
    source_sink, value_sink = tmp_path / "loaded", tmp_path / "written"
    source_sink.write_bytes(b"source-preimage")
    value_sink.write_bytes(b"value-preimage")
    with leaf_calls() as calls:
        refs, definitions = workflow(runtime, root, captured, source_sink, value_sink)
        set_text(runtime, refs["text"], '["a","b","c","d","e"]')
        set_text(runtime, refs["size_text"], "2")
        assert calls == [] and execution_ids(runtime) == set()
        source_preimages = {Path(module.__file__): Path(module.__file__).read_bytes()
                            for module in (chunk, library, json_flatten, importlib.import_module("plaina.text"))}
        before = snapshot(runtime)
        for _ in range(2):
            assert preview(runtime, refs["chunk"])["value"] == tagged([["a", "b"], ["c", "d"], ["e"]])
            assert preview(runtime, refs["select"])["value"] == tagged("c")
            assert preview(runtime, refs["encode"])["value"] == {"kind": "text", "value": '"c"'}
            assert preview(runtime, refs["flatten"])["value"] == tagged(["a", "b", "c", "d", "e"])
            assert preview(runtime, refs["sink"])["error"]["code"] == "activation_required"
        assert calls and snapshot(runtime) == before and execution_ids(runtime) == set()
        args = submission(runtime, refs["chunk"])
        receipt = command(runtime, "execution.submit", args, "original-chunks")
        saved = runtime.read(output(receipt))
        original = runtime.inspect(receipt["refs"]["execution"])["body"]
        def_source = lambda name: {"kind": "definition", **definitions[name]}
        array_sources = [{"kind": "state", "ref": refs["text"],
            "revision": runtime.inspect(refs["text"])["body"]["state_revision"]},
            def_source("text"), def_source("decode_json")]
        size_sources = [{"kind": "state", "ref": refs["size_text"],
            "revision": runtime.inspect(refs["size_text"])["body"]["state_revision"]},
            def_source("text"), def_source("decode_json")]
        assert original["inputs"] == {
            "input": {"value": tagged(["a", "b", "c", "d", "e"]), "sources": array_sources},
            "size": {"value": tagged(2), "sources": size_sources}}
        assert saved == {"value": tagged([["a", "b"], ["c", "d"], ["e"]]),
            "sources": array_sources + [size_sources[0], def_source("chunk")]}
        assert original["status"] == "succeeded" and original["definition"] == definitions["chunk"]
        assert original["outputs"] == {"value": saved}
        assert execution_ids(runtime) == {receipt["refs"]["execution"]["object"]}
        retained_code = []
        for definition in definitions.values():
            record = runtime.inspect(definition["ref"])["body"]["implementation"]["code"]
            observation = runtime.read({"kind": "capture", "capture": record["source"]})
            assert hashlib.sha256(observation["value"]["value"].encode()).hexdigest() == record["sha256"]
            assert observation["sources"][0]["revision"] == record["sha256"]
            assert record["artifact_sha256"] == runtime.describe()["artifact_sha256"]
            retained_code.append((record, observation))
        assert runtime.inspect(definitions["chunk"]["ref"])["body"]["implementation"]["code"] == {
            **captured, "entrypoint": "execute_chunk"}
        set_text(runtime, refs["text"], '["u","v","w","x","y"]')
        set_text(runtime, refs["size_text"], "3")
        before = snapshot(runtime)
        assert preview(runtime, refs["chunk"])["value"] == tagged([["u", "v", "w"], ["x", "y"]])
        assert preview(runtime, refs["encode"])["value"] == {"kind": "text", "value": '"x"'}
        assert snapshot(runtime) == before
        revised = command(runtime, "execution.submit", args, "revised-chunks")
        revised_saved = runtime.read(output(revised))
        assert revised_saved["value"] == tagged([["u", "v", "w"], ["x", "y"]])
        assert array_sources[0] not in revised_saved["sources"] and size_sources[0] not in revised_saved["sources"]
        assert runtime.read(output(receipt)) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        before, count = snapshot(runtime), len(calls)
        path = runtime.workspace.path
        runtime.close()
        with open_workspace(path) as reopened:
            assert snapshot(reopened) == before
            for _ in range(2):
                assert reopened.read(output(receipt)) == saved
                assert reopened.read(output(revised)) == revised_saved
                assert command(reopened, "execution.submit", args, "original-chunks") == receipt
                assert command(reopened, "execution.submit", args, "revised-chunks") == revised
            conflict = reopened.invoke({"id": "original-chunks", "op": "execution.submit",
                "args": {**args, "inputs": {"size": tagged(1)}}})
            assert conflict["error"]["code"] == "command_conflict"
            assert len(calls) == count and snapshot(reopened) == before
            assert reopened.inspect(receipt["refs"]["execution"])["body"] == original
            for record, observation in retained_code:
                assert reopened.read({"kind": "capture", "capture": record["source"]}) == observation
            assert execution_ids(reopened) == {receipt["refs"]["execution"]["object"], revised["refs"]["execution"]["object"]}
            assert source_sink.read_bytes() == b"source-preimage"
            assert value_sink.read_bytes() == b"value-preimage"
            assert all(path.read_bytes() == data for path, data in source_preimages.items())
            # Positive control: this exact connected sink really loads and writes.
            command(reopened, "execution.submit", submission(reopened, refs["sink"]), "deliberate-effect")
            assert source_sink.read_bytes() == b"source-preimageload"
            assert value_sink.read_bytes() == b'value-preimage"x"'


@pytest.mark.parametrize("document,size,error", [
    ('"private-payload"', "2", "invalid_command"), ('[]', "true", "invalid_command"),
    ('[]', "0", "invalid_command"), ('[]', "1025", "invalid_command"),
    (json.dumps([None] * 1025), "2", "size_limit"),
    (json.dumps(["x" * 65507]), "1024", "size_limit"),
], ids=["scalar-array", "boolean-size", "zero-size", "oversized-size", "member-limit", "output-limit"])
def test_admissible_failure_and_producer_correction_preserve_original_evidence(graph, tmp_path, document, size, error):
    runtime, root, captured = graph
    source_sink, value_sink = tmp_path / "loaded", tmp_path / "written"
    source_sink.write_bytes(b"original-source")
    value_sink.write_bytes(b"original-value")
    refs, _ = workflow(runtime, root, captured, source_sink, value_sink)
    set_text(runtime, refs["text"], document)
    set_text(runtime, refs["size_text"], size)
    before = snapshot(runtime)
    for _ in range(2):
        assert preview(runtime, refs["chunk"])["error"]["code"] == error
    assert snapshot(runtime) == before and execution_ids(runtime) == set()
    args = submission(runtime, refs["chunk"])
    failed = command(runtime, "execution.submit", args, "failed-chunks")
    evidence = runtime.inspect(failed["refs"]["execution"])["body"]
    assert evidence["status"] == "failed" and evidence["outputs"] is None
    assert evidence["error"] == {"code": error, "message": MESSAGE, "refs": [], "evidence": []}
    assert evidence["inputs"]["input"]["value"] == tagged(json.loads(document))
    assert evidence["inputs"]["size"]["value"] == tagged(json.loads(size))
    assert runtime.read(output(failed))["error"]["code"] == "execution_unsuccessful"
    set_text(runtime, refs["text"], '["a","b","c"]')
    set_text(runtime, refs["size_text"], "2")
    before = snapshot(runtime)
    assert preview(runtime, refs["chunk"])["value"] == tagged([["a", "b"], ["c"]])
    assert snapshot(runtime) == before
    corrected = command(runtime, "execution.submit", args, "corrected-chunks")
    assert runtime.read(output(corrected))["value"] == tagged([["a", "b"], ["c"]])
    assert runtime.inspect(corrected["refs"]["execution"])["body"]["status"] == "succeeded"
    path = runtime.workspace.path
    runtime.close()
    with open_workspace(path) as reopened, leaf_calls() as calls:
        before = snapshot(reopened)
        assert reopened.inspect(failed["refs"]["execution"])["body"] == evidence
        assert command(reopened, "execution.submit", args, "failed-chunks") == failed
        assert command(reopened, "execution.submit", args, "corrected-chunks") == corrected
        assert reopened.read(output(corrected))["value"] == tagged([["a", "b"], ["c"]])
        assert calls == [] and snapshot(reopened) == before
        assert execution_ids(reopened) == {failed["refs"]["execution"]["object"], corrected["refs"]["execution"]["object"]}
        assert source_sink.read_bytes() == b"original-source" and value_sink.read_bytes() == b"original-value"
