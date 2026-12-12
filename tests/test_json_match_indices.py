"""Literal search oracles and real installed-wheel retained workflows."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import sqlite3
import uuid

import pytest

from plaina import json_match_indices as match, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
MESSAGE = "Structural JSON match rejected the request"


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Require the exact candidate installed outside the source checkout."""
    for module in (match, node_library, importlib.import_module("plaina.text")):
        path = Path(module.__file__).resolve()
        assert not path.is_relative_to(ROOT / "src"), "Install an isolated candidate wheel"
        assert path.read_bytes() == (ROOT / "src" / "plaina" / path.name).read_bytes()
    with open_workspace(tmp_path_factory.mktemp("artifact-probe")) as runtime:
        assert runtime.describe()["artifact_sha256"] is not None


def tag(value):
    return {"kind": "json", "value": value}


def assert_error(error, code):
    assert error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def rejected(values, needle, code):
    with pytest.raises(ApiError) as failure:
        match.match_indices(values, needle)
    assert_error(failure.value.error, code)


def test_all_positions_use_strict_whole_value_equality():
    assert match.match_indices([], None) == []
    numbers = [False, 0, 0.0, -0.0, False, True, 1, 1.0]
    for needle, expected in ((False, [0, 4]), (0, [1]), (0.0, [2]), (-0.0, [3]),
                             (True, [5]), (1, [6]), (1.0, [7])):
        result = match.match_indices(numbers, needle)
        assert type(result) is list
        assert result == expected
        assert all(type(position) is int for position in result)
    assert match.match_indices([None, {}, [], "", None], None) == [0, 4]
    assert match.match_indices([[1, 2], [2, 1], [1, 2]], [1, 2]) == [0, 2]
    assert match.match_indices([{"a": 1}, {"a": 1, "b": 2}], {"a": 1}) == [0]
    assert match.match_indices(["é", "e\u0301", "É", "é"], "é") == [0, 3]


def test_objects_ignore_key_order_and_references_stay_literal_and_detached():
    values = [{"a": 1, "b": [2]}, {"b": [2], "a": 1}, {"a": 1, "b": [3]}]
    needle = {"b": [2], "a": 1}
    original = encode_json({"input": values, "needle": needle})
    positions = match.match_indices(values, needle)
    assert positions == [0, 1]
    positions.append(99)
    assert match.match_indices(values, needle) == [0, 1]
    assert encode_json({"input": values, "needle": needle}) == original
    reference = {"kind": "ref", "value": {"workspace": "missing", "object": "unread"}}
    assert match.match_indices([reference, {"value": reference["value"], "kind": "ref"}],
                               reference) == [0, 1]
    assert match.match_indices([{"a/b.": {"__proto__": [False, -0.0]}},
                                {"a/b.": {"__proto__": [0, -0.0]}}],
                               {"a/b.": {"__proto__": [False, -0.0]}}) == [0]


def test_complete_combined_request_rejects_invalid_members_even_after_a_match():
    invalid = [(object(), "invalid_command"), (b"private", "invalid_command"),
               ((1,), "invalid_command"), ({1: "private"}, "invalid_command"),
               (float("nan"), "invalid_command"), (float("inf"), "invalid_command"),
               (float("-inf"), "invalid_command"), ("private\ud800", "invalid_utf8"),
               ({"private\udfff": 0}, "invalid_utf8")]
    for value, code in invalid:
        rejected(["match", value], "match", code)
        rejected([], value, code)
    for value in (None, {}, (), "private"):
        rejected(value, None, "invalid_command")
    cycle = []
    cycle.append(cycle)
    rejected([None, cycle], None, "invalid_command")
    rejected([], cycle, "invalid_command")
    assert cycle[0] is cycle
    cyclic_object = {}
    cyclic_object["self"] = cyclic_object
    rejected([cyclic_object], None, "invalid_command")
    # A huge integer is a codec budget failure, not a non-finite JSON number.
    rejected([], 1 << 300000, "size_limit")
    rejected([], 10 ** 5000, "size_limit")


def test_subclasses_are_rejected_on_both_sides_and_in_keys():
    class List(list):
        pass

    class Dict(dict):
        pass

    class Int(int):
        pass

    class Float(float):
        pass

    class String(str):
        pass

    rejected(List([1]), 1, "invalid_command")
    for value in (List([1]), Dict(a=1), Int(1), Float(1.0), String("a"), {String("a"): 1}):
        rejected([1, value], 1, "invalid_command")
        rejected([], value, "invalid_command")


def test_inclusive_array_and_combined_byte_budgets():
    assert match.match_indices([None] * 1024, None) == list(range(1024))
    rejected([None] * 1025, None, "size_limit")
    # Independent stdlib wire oracle: wrapper overhead plus BOTH operands.
    needle = "n" * 101
    prefix = json.dumps({"input": [""], "needle": needle},
                        ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    remaining = 65536 - len(prefix)
    values = ["é" * (remaining // 2) + "x" * (remaining % 2)]
    wire = json.dumps({"input": values, "needle": needle},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(wire) == 65536
    assert match.match_indices(values, needle) == []
    rejected([values[0] + "x"], needle, "size_limit")
    rejected(values, needle + "x", "size_limit")


def test_inclusive_combined_value_and_depth_budgets():
    # Object + two keys + input list + 1023*(list + 15 zeros)
    # + (list + 10 zeros) + needle = 16384 occurrences, below the byte limit.
    values = [[0] * 15 for _ in range(1023)] + [[0] * 10]
    assert 1 + 2 + 1 + 1023 * 16 + 11 + 1 == 16384
    assert match.match_indices(values, None) == []
    rejected(values[:-1] + [[0] * 11], None, "size_limit")
    rejected(values, [None], "size_limit")
    # Combined request object and input array consume two container levels.
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert match.match_indices([nested], nested) == [0]
    rejected([[nested]], nested, "size_limit")
    rejected([], [[nested]], "size_limit")


def test_definition_preserves_code_and_exposes_only_generic_pure_ports():
    code = {"source": {"workspace": "w", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = match.match_definition(code)
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    assert body["ports"] == [
        *[{"id": name, "direction": "in", "type": schema, "cardinality": "one", "mode": "value"}
          for name in ("input", "needle")],
        {"id": "run", "direction": "in", "type": {"type": "null"},
         "cardinality": "one", "mode": "action"},
        {"id": "value", "direction": "out", "type": schema, "cardinality": "one", "mode": "value"},
    ]
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_match"}}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["value"]["type"] = "array"
    assert code == original
    assert match.match_definition(code)["ports"][0]["type"] == schema
    assert body["ports"][1]["type"] == schema


def test_execute_validates_complete_tags_before_extracting_payloads():
    inputs = {"input": {"value": tag([1, 1]), "sources": []},
              "needle": {"value": tag(1), "sources": []}}
    original = deepcopy(inputs)
    assert match.execute_match(None, inputs) == {"value": tag([0, 1])}
    assert inputs == original
    for name in ("input", "needle"):
        for invalid, code in (({"kind": "text", "value": "private"}, "invalid_command"),
                              ({"kind": "json"}, "invalid_command"),
                              ({"kind": "json", "value": 1, "extra": "private"}, "invalid_command"),
                              ({"kind": "json", "value": 1, "extra": "\ud800"}, "invalid_utf8")):
            bad = deepcopy(inputs)
            bad[name]["value"] = invalid
            with pytest.raises(ApiError) as failure:
                match.execute_match(None, bad)
            assert_error(failure.value.error, code)
    # Payload alone fits at 16 levels; the complete tag makes it 17.
    nested = 0
    for _ in range(16):
        nested = [nested]
    inputs["needle"]["value"] = tag(nested)
    with pytest.raises(ApiError) as failure:
        match.execute_match(None, inputs)
    assert_error(failure.value.error, "size_limit")


def command(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None, receipt
    return receipt


def publish(runtime, owner, module=None, *, name=None, content=None):
    data = Path(module.__file__).read_bytes() if module else content
    file = command(runtime, "file.create", {"owner": owner,
        "relative_path": Path(module.__file__).name if module else name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    observation = runtime.read({"kind": "capture", "capture": capture})
    assert observation["value"] == {"kind": "text", "value": data.decode("utf-8")}
    assert observation["sources"][0]["revision"] == runtime.inspect(capture)["revision"]
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def add(key, definition, state=None, settings=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def set_text(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM executions").fetchone()[0]


def submit_command(node, definition, identity):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "expected_definition": definition["revision"],
        "inputs": {}, "parent": None}}


def output(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})


def workflow(runtime, document, sink_path):
    assert isinstance(runtime.sources, FileStore)
    root = command(runtime, "composition.create", {"name": "Match positions"})["refs"]["composition"]
    records = {"match": publish(runtime, root, match),
               "library": publish(runtime, root, node_library),
               "text": publish(runtime, root, importlib.import_module("plaina.text"))}
    definitions = {"text": put(runtime, text_definition(records["text"])),
        "decode": put(runtime, node_library.node_definition(records["library"], "decode_json")),
        "match": put(runtime, match.match_definition(records["match"])),
        "encode": put(runtime, node_library.node_definition(records["library"], "encode_json"))}
    sink_code = publish(runtime, root, name="sink.py", content=b'''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''')
    sink = node_library.node_definition(sink_code, "encode_json")
    sink["ports"][0]["type"] = deepcopy(sink["ports"][-1]["type"])
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink["implementation"]["code"]["entrypoint"] = "execute"
    definitions["sink"] = put(runtime, sink)
    assert execution_count(runtime) == 0
    refs = edit(runtime, root, [add("text", definitions["text"], {"text": document}),
        add("needle_text", definitions["text"], {"text": '{"b":[2],"a":1}'}),
        *[add(key, definitions[key]) for key in ("decode", "match", "encode")],
        add("needle_decode", definitions["decode"]),
        add("sink", definitions["sink"], settings={"sink": str(sink_path)}),
        wire("text", "decode"), wire("decode", "match"),
        wire("needle_text", "needle_decode"), wire("needle_decode", "match", "needle"),
        wire("match", "encode"), wire("encode", "sink")])
    return root, refs, definitions, records


def sources(runtime, refs, definitions, key):
    return [{"kind": "state", "ref": refs[key],
             "revision": runtime.inspect(refs[key])["body"]["state_revision"]},
            {"kind": "definition", **definitions["text"]},
            {"kind": "definition", **definitions["decode"]}]


def test_installed_workflow_retains_exact_inputs_code_topology_and_replays(tmp_path, monkeypatch):
    workspace, sink_path = tmp_path / "workspace", tmp_path / "sink.json"
    sink_path.write_bytes(b"preimage\n")
    document = '[{"a":1,"b":[2]},{"b":[2],"a":1},{"a":1,"b":[3]}]'
    changed = '[{"a":1,"b":[3]},{"b":[2],"a":1}]'
    with open_workspace(workspace) as runtime:
        root, refs, definitions, records = workflow(runtime, document, sink_path)
        # Editing the same producer remains an ordinary draft/state change.
        set_text(runtime, refs["text"], document + " ")
        input_sources = sources(runtime, refs, definitions, "text")
        needle_sources = sources(runtime, refs, definitions, "needle_text")
        saved_sources = input_sources + [needle_sources[0], {"kind": "definition", **definitions["match"]}]
        preview = runtime.evaluate({"node": refs["encode"], "port": "value"})
        assert preview == {"value": {"kind": "text", "value": "[0,1]"},
            "sources": saved_sources + [{"kind": "definition", **definitions["encode"]}]}
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert execution_count(runtime) == 0
        assert sink_path.read_bytes() == b"preimage\n"
        original_command = submit_command(refs["match"], definitions["match"], "original-match")
        receipt = runtime.invoke(original_command)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        saved = output(runtime, receipt)
        assert saved == {"value": tag([0, 1]), "sources": saved_sources}
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["definition"] == definitions["match"]
        assert execution["inputs"] == {
            "input": {"value": tag(json.loads(document)), "sources": input_sources},
            "needle": {"value": tag({"b": [2], "a": 1}), "sources": needle_sources}}
        assert execution["outputs"] == {"value": saved}
        closure = runtime.inspect(execution["closure"])
        nodes = closure["body"]["nodes"]
        assert nodes[root["object"]]["definition"]["implementation"] == runtime.inspect(root)["body"]["graph"]
        # The immutable closure contains the root's pinned graph definition.
        root_definition = nodes[root["object"]]["instance"]["definition"]
        assert root_definition == runtime.inspect(root)["body"]["definition"]
        entrypoints = {"text": "plaina.text:text", "decode": "execute_decode_json",
                       "match": "execute_match", "encode": "execute_encode_json"}
        source_snapshots = {}
        for key in ("text", "decode", "match", "encode"):
            node = nodes[refs[key]["object"]]
            assert node["instance"]["definition"] == definitions[key]
            code = node["definition"]["implementation"]["code"]
            record = records[key if key in ("text", "match") else "library"]
            assert code == {**record, "entrypoint": entrypoints[key]}
            source_snapshots[key] = runtime.inspect(code["source"])
            source_text = runtime.read({"kind": "capture", "capture": code["source"]})["value"]["value"]
            assert hashlib.sha256(source_text.encode("utf-8")).hexdigest() == code["sha256"]
        assert execution_count(runtime) == 1
        set_text(runtime, refs["text"], changed)
        old_graph_revision = runtime.inspect(root)["body"]["graph_revision"]
        edit(runtime, root, [add("spare", definitions["text"], {"text": "Unconnected draft"})])
        assert runtime.inspect(root)["body"]["graph_revision"] != old_graph_revision
        assert runtime.inspect(root)["body"]["definition"] != root_definition
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": "[1]"}
        assert output(runtime, receipt) == saved
        assert execution_count(runtime) == 1
        assert sink_path.read_bytes() == b"preimage\n"

    with open_workspace(workspace) as runtime:
        reopened_closure = runtime.inspect(execution["closure"])
        assert reopened_closure["revision"] == closure["revision"]
        assert reopened_closure["body"] == closure["body"]
        for key, snapshot in source_snapshots.items():
            # Snapshot cursors describe current database progress, not source identity.
            current = runtime.inspect(snapshot["ref"])
            assert current["revision"] == snapshot["revision"]
            assert current["body"] == snapshot["body"]
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert output(runtime, receipt) == saved
        calls = []

        def forbidden(*args, **kwargs):
            calls.append("reevaluation")
            raise AssertionError("Replay must not read source or evaluate code")

        with monkeypatch.context() as replay:
            replay.setattr(runtime, "_leaf", forbidden)
            replay.setattr(runtime.sources, "read", forbidden)
            assert runtime.invoke(original_command) == receipt
            assert output(runtime, receipt) == saved
        assert calls == []
        assert execution_count(runtime) == 1
        assert sink_path.read_bytes() == b"preimage\n"
        fresh = runtime.invoke(submit_command(refs["match"], definitions["match"], "fresh-match"))
        assert fresh["error"] is None
        assert output(runtime, fresh)["value"] == tag([1])
        assert runtime.inspect(fresh["refs"]["execution"])["body"]["inputs"]["input"]["sources"][0] != input_sources[0]
        assert output(runtime, receipt) == saved
        assert execution_count(runtime) == 2
        # Prove the downstream consumer can act, only on its own explicit Play.
        effect = runtime.invoke(submit_command(refs["sink"], definitions["sink"], "write-sink"))
        assert effect["error"] is None
        assert runtime.inspect(effect["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink_path.read_bytes() == b"preimage\n[1]"
        assert execution_count(runtime) == 3


def test_admitted_non_list_failure_survives_correction_of_same_producer(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        _, refs, definitions, _ = workflow(runtime, '{"a":1,"b":[2]}', tmp_path / "sink")
        original = submit_command(refs["match"], definitions["match"], "invalid-array")
        receipt = runtime.invoke(original)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["dispatch"] == "not_dispatched"
        assert failed["outputs"] is None
        assert_error(failed["error"], "invalid_command")
        assert failed["inputs"]["input"] == {"value": tag({"a": 1, "b": [2]}),
            "sources": sources(runtime, refs, definitions, "text")}
        assert output(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs["text"], '[{"a":1,"b":[2]}]')
        corrected = submit_command(refs["match"], definitions["match"], "corrected-array")
        recovered = runtime.invoke(corrected)
        assert recovered["error"] is None
        assert output(runtime, recovered)["value"] == tag([0])
        assert execution_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert runtime.invoke(original) == receipt
        assert runtime.invoke(corrected) == recovered
        assert output(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert output(runtime, recovered)["value"] == tag([0])
        assert execution_count(runtime) == 2
