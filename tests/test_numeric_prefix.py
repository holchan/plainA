"""Ordered numeric prefix oracles and retained behavior through installed Runtime."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import json
import math
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

import pytest

from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
from plaina import math_nodes, node_library
import plaina.numeric_prefix as prefix
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
ROOT = Path(__file__).resolve().parents[1]


def tagged(value):
    return {"kind": "json", "value": value}


def observation(values):
    return {"input": {"value": tagged(values), "sources": []}}


def refuses(function, value, code):
    with pytest.raises(ApiError) as caught:
        function(value)
    assert caught.value.error == {"code": code,
        "message": "Numeric prefix rejected: " + code, "refs": [], "evidence": []}


def test_literal_prefixes_preserve_order_precision_and_python_rounding():
    fixtures = [
        ([3, -1, 2], [3, 2, 4]),
        ([], []),
        ([0.5, 0.25, -0.5], [0.5, 0.75, 0.25]),
        ([2**100, 1], [2**100, 2**100 + 1]),
        ([1e16, 1, -1e16], [1e16, 1e16, 0.0]),
    ]
    for values, expected in fixtures:
        original = values.copy()
        result = prefix.prefix_totals(values)
        assert result == expected
        assert [type(item) for item in result] == [type(item) for item in expected]
        assert values == original
    signed = prefix.prefix_totals([-0.0])
    assert type(signed[0]) is float and math.copysign(1.0, signed[0]) == 1.0


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


class DictSubclass(dict):
    pass


def test_full_array_validation_rejects_bad_later_values_and_host_objects():
    for values in (None, (), "[1]", ListSubclass([1])):
        refuses(prefix.prefix_totals, values, "invalid_command")
    for later in (True, False, None, "2", [], {}, DictSubclass(a=1),
                  IntSubclass(1), FloatSubclass(2.0), float("nan"),
                  float("inf"), float("-inf")):
        refuses(prefix.prefix_totals, [1, later], "invalid_command")
    cycle = [1]
    cycle.append(cycle)
    refuses(prefix.prefix_totals, cycle, "invalid_command")
    refuses(prefix.prefix_totals, [1, {"later": "\ud800"}], "invalid_utf8")
    refuses(prefix.prefix_totals, [1, {1: "later"}], "invalid_command")


def test_member_and_public_codec_limits_are_inclusive_and_output_is_bounded():
    assert prefix.prefix_totals([0] * 1024) == [0] * 1024
    refuses(prefix.prefix_totals, [0] * 1025, "size_limit")
    deep = 0
    for _ in range(16):
        deep = [deep]
    refuses(prefix.prefix_totals, [deep], "size_limit")
    refuses(prefix.prefix_totals, ["x" * 65536], "size_limit")
    refuses(prefix.prefix_totals, [10**5000], "size_limit")
    # The complete input is just within budget, but repeated integer growth
    # expands every retained total past the public codec's output byte limit.
    expanding = [10**61] * 1024
    assert len(encode_json({"kind": "json", "value": expanding}, limits=LIMITS)) <= 65536
    refuses(prefix.prefix_totals, expanding, "size_limit")


def test_nonfinite_intermediate_overflow_never_returns_partial_prefixes():
    for values in ([1e308, 1e308], [1e308, 1e308, -1e308]):
        refuses(prefix.prefix_totals, values, "invalid_result")


def test_complete_observation_is_validated_before_transform_and_output_is_tagged():
    execute = lambda value: prefix.execute_prefix(None, value)
    assert execute(observation([3, -1, 2])) == {
        "value": tagged([3, 2, 4])}
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    inputs = observation([1])
    inputs["input"]["sources"] = [source]
    source["revision"] += "x" * (65536 - len(encode_json(inputs, limits=LIMITS)))
    assert len(encode_json(inputs, limits=LIMITS)) == 65536
    assert execute(inputs) == {"value": tagged([1])}
    source["revision"] += "x"
    refuses(execute, inputs, "size_limit")
    for later, code in (("\ud800", "invalid_utf8"), (float("inf"), "invalid_command"),
                        ([0] * 16384, "size_limit")):
        inputs = observation([1])
        inputs["input"]["sources"] = [later]
        refuses(execute, inputs, code)
    for malformed in ({}, {"other": observation([1])["input"]},
            {**observation([1]), "unused": None},
            {"input": {"value": tagged([1])}},
            {"input": {"value": {"kind": "text", "value": "secret"}, "sources": []}},
            {"input": {"value": {**tagged([1]), "unused": 1}, "sources": []}},
            {"input": {"value": tagged([1, True]), "sources": []}}):
        refuses(execute, malformed, "invalid_command")


def test_definition_uses_generic_json_ports_and_detaches_code_and_declaration():
    code = {"source": {"workspace": "absent", "object": "absent"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = prefix.prefix_definition(code)
    validate_record("Definition", body)
    ports = {port["id"]: port for port in body["ports"]}
    assert set(ports) == {"input", "run", "value"}
    assert ports["input"] == node_library.node_definition(code, "select")["ports"][0]
    assert ports["value"] == node_library.node_definition(code, "select")["ports"][-1]
    assert ports["run"] == {"id": "run", "direction": "in", "type": {"type": "null"},
        "cardinality": "one", "mode": "action"}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_prefix"}
    untouched = deepcopy(body)
    ports["input"]["type"]["properties"]["kind"]["const"] = "changed"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert prefix.prefix_definition(code) == untouched and code == original


def command(runtime, operation, args, identity=None):
    return runtime.invoke({"id": identity or uuid4().hex, "op": operation, "args": args})


def accepted(runtime, operation, args, identity=None):
    result = command(runtime, operation, args, identity)
    assert result["error"] is None, result
    return result["refs"]


def publish(runtime, root, module, factory, data=None):
    assert isinstance(runtime.sources, FileStore)
    data = Path(module.__file__).read_bytes() if data is None else data
    if module is prefix:
        assert data == (ROOT / "src/plaina/numeric_prefix.py").read_bytes()
        assert not Path(module.__file__).resolve().is_relative_to(ROOT / "src")
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact, "Use the isolated installed candidate wheel"
    file = accepted(runtime, "file.create", {"owner": root, "relative_path": uuid4().hex + ".py",
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["file"]
    capture = accepted(runtime, "source.capture", {"file": file})["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = accepted(runtime, "definition.put", {"body": factory(code)})["definition"]
    declared = runtime.inspect(ref)["body"]["implementation"]["code"]
    assert declared["sha256"] == hashlib.sha256(data).hexdigest()
    assert declared["artifact_sha256"] == runtime.describe()["artifact_sha256"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def connect(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def edit(runtime, root, edits):
    return accepted(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "parent": None, "inputs": inputs or {},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def saved(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": "value"})


def execution_rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT id,body FROM objects WHERE kind='execution' ORDER BY id").fetchall()


def graph(runtime, root, literal="[3,-1,2]", with_sink=True, sink_path=None):
    definitions = {
        "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
        "decode": publish(runtime, root, node_library,
                          lambda code: node_library.node_definition(code, "decode_json")),
        "prefix": publish(runtime, root, prefix, prefix.prefix_definition),
        "select": publish(runtime, root, node_library,
                          lambda code: node_library.node_definition(code, "select")),
        "encode": publish(runtime, root, node_library,
                          lambda code: node_library.node_definition(code, "encode_json")),
    }
    adds = [add("text", definitions["text"], state={"text": literal}),
            add("decode", definitions["decode"]), add("prefix", definitions["prefix"]),
            add("select", definitions["select"], {"path": tagged([1])}),
            add("encode", definitions["encode"])]
    edges = [connect("text", "decode"), connect("decode", "prefix"),
             connect("prefix", "select"), connect("select", "encode")]
    if with_sink:
        sink_code = ("from pathlib import Path\n"
            "def execute(context, inputs):\n"
            f"    Path({str(sink_path)!r}).write_text(inputs['input']['value']['value'], encoding='utf-8')\n"
            "    return {'value': inputs['input']}\n").encode()
        def sink_definition(code):
            body = node_library.node_definition(code, "encode_json")
            body["implementation"]["code"]["entrypoint"] = "execute"
            body["ports"][0]["type"] = body["ports"][-1]["type"]
            body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
            return body
        definitions["sink"] = publish(runtime, root, node_library, sink_definition, data=sink_code)
        adds.append(add("sink", definitions["sink"]))
        edges.append(connect("encode", "sink"))
    nodes = edit(runtime, root, [*adds, *edges])
    return nodes, definitions


class PrefixCalls:
    def __enter__(self):
        self.calls = []
        self.previous = sys.getprofile()

        def observe(frame, event, arg):
            if event == "call" and frame.f_code.co_name == "prefix_totals":
                self.calls.append(frame.f_code.co_filename)
        sys.setprofile(observe)
        return self.calls

    def __exit__(self, *exc):
        sys.setprofile(self.previous)


def test_installed_retained_graph_replays_edits_and_reopens_without_effects(tmp_path):
    workspace = tmp_path / "workspace"
    effect_file = tmp_path / "sink-output.txt"
    with open_workspace(workspace) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Cumulative offsets"})["composition"]
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
            "retained_bytes": 1048576, "deadline_ms": 30000}
        nodes, definitions = graph(runtime, root, sink_path=effect_file)
        assert execution_rows(runtime) == [] and not effect_file.exists()
        for node, expected in ((nodes["prefix"], tagged([3, 2, 4])),
                               (nodes["select"], tagged(2)),
                               (nodes["encode"], {"kind": "text", "value": "2"})):
            assert runtime.evaluate({"node": node, "port": "value"})["value"] == expected
        assert runtime.evaluate({"node": nodes["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert execution_rows(runtime) == [] and not effect_file.exists()
        text_revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        upstream = [{"kind": "state", "ref": nodes["text"], "revision": text_revision},
                    {"kind": "definition", **definitions["text"]},
                    {"kind": "definition", **definitions["decode"]}]
        original_request = request(runtime, nodes["prefix"], "original")
        with PrefixCalls() as calls:
            receipt = runtime.invoke(original_request)
        assert receipt["error"] is None and len(calls) == 1 and calls[0].startswith("capture:")
        original = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert original["status"] == "succeeded" and original["dispatch"] == "not_dispatched"
        assert original["definition"] == definitions["prefix"]
        assert original["inputs"] == {"input": {"value": tagged([3, -1, 2]), "sources": upstream}}
        retained = saved(runtime, receipt)
        assert retained == original["outputs"]["value"] == {
            "value": tagged([3, 2, 4]), "sources": upstream + [{"kind": "definition", **definitions["prefix"]}]}
        assert not effect_file.exists()
        state = runtime.inspect(nodes["text"])["body"]["state_revision"]
        accepted(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": state, "value": {"text": "[1,3,2]"}})
        fresh_request = request(runtime, nodes["prefix"], "fresh")
        fresh = runtime.invoke(fresh_request)
        assert fresh["error"] is None and saved(runtime, fresh)["value"] == tagged([1, 4, 6])
        assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": "4"}
        conflict = deepcopy(original_request)
        conflict["args"]["inputs"] = {"input": tagged([8])}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert runtime.read({"kind": "capture", "capture":
            runtime.inspect(definitions["prefix"]["ref"])["body"]["implementation"]["code"]["source"]})["value"]["value"].encode() == Path(prefix.__file__).read_bytes()
        path = runtime.workspace.path
        count = len(execution_rows(runtime))
    with open_workspace(path) as runtime:
        with PrefixCalls() as calls:
            assert runtime.invoke(original_request) == receipt
            assert runtime.invoke(fresh_request) == fresh
            assert saved(runtime, receipt) == retained
        assert calls == [] and len(execution_rows(runtime)) == count
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        assert saved(runtime, fresh)["value"] == tagged([1, 4, 6])
        assert not effect_file.exists()


def test_bad_request_is_refused_before_admission_and_semantic_failure_recovers(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Recover offsets"})["composition"]
        nodes, definitions = graph(runtime, root, literal='[1,"bad"]', with_sink=False)
        unbound = edit(runtime, root, [add("unbound", definitions["prefix"])])["unbound"]
        baseline = execution_rows(runtime)
        for target, identity, inputs, code in ((unbound, "missing", {}, "missing_port"),
                (nodes["prefix"], "wrong-tag", {"input": {"kind": "text", "value": "private-payload"}}, "invalid_command")):
            result = runtime.invoke(request(runtime, target, identity, inputs))
            assert result["disposition"] == "rejected" and result["refs"] == {}
            assert result["error"]["code"] == code and "private-payload" not in str(result)
            assert execution_rows(runtime) == baseline
        bad_request = request(runtime, nodes["prefix"], "bad-array")
        failed_receipt = runtime.invoke(bad_request)
        assert failed_receipt["disposition"] == "accepted" and failed_receipt["error"] is None
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_command"
        assert "bad" not in str(failed["error"])
        state = runtime.inspect(nodes["text"])["body"]["state_revision"]
        accepted(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": state, "value": {"text": "[1e308,1e308,-1e308]"}})
        overflow_receipt = runtime.invoke(request(runtime, nodes["prefix"], "overflow"))
        overflow = runtime.inspect(overflow_receipt["refs"]["execution"])["body"]
        assert overflow["status"] == "failed" and overflow["outputs"] is None
        assert overflow["error"]["code"] == "invalid_result"
        state = runtime.inspect(nodes["text"])["body"]["state_revision"]
        accepted(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": state, "value": {"text": "[2,3,4]"}})
        corrected = runtime.invoke(request(runtime, nodes["prefix"], "corrected"))
        assert saved(runtime, corrected)["value"] == tagged([2, 5, 9])
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert runtime.inspect(overflow_receipt["refs"]["execution"])["body"] == overflow
        assert runtime.invoke(bad_request) == failed_receipt
        path = runtime.workspace.path
    with open_workspace(path) as runtime:
        with PrefixCalls() as calls:
            assert runtime.invoke(bad_request) == failed_receipt
            assert runtime.invoke(request(runtime, nodes["prefix"], "overflow")) == overflow_receipt
            assert saved(runtime, corrected)["value"] == tagged([2, 5, 9])
        assert calls == []
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert runtime.inspect(overflow_receipt["refs"]["execution"])["body"] == overflow


def test_candidate_source_and_installed_artifact_mismatches_are_refused(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = accepted(runtime, "composition.create", {"name": "Source integrity"})["composition"]
        _, definitions = graph(runtime, root, with_sink=False)
        original = runtime.inspect(definitions["prefix"]["ref"])["body"]
        before = execution_rows(runtime)
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            invalid = deepcopy(original)
            invalid["implementation"]["code"][field] = "0" * 64
            refused = runtime.invoke({"id": field, "op": "definition.put", "args": {"body": invalid}})
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
            assert execution_rows(runtime) == before


def test_unknown_operation_from_shared_factory_remains_invalid_declaration():
    code = {"source": {"workspace": "absent", "object": "absent"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    with pytest.raises(ApiError) as caught:
        node_library.node_definition(code, "unknown-prefix-operation")
    assert caught.value.error["code"] == "invalid_declaration"
