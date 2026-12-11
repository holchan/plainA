"""Exact anchored Text predicates and their retained Runtime boundary."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import sqlite3

import pytest

from plaina import node_library, text_affixes
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.serialization import Limits, encode_json
from plaina.text_affixes import (
    affix_definition,
    ends_with,
    execute_ends,
    execute_starts,
    starts_with,
)
from test_runtime import EMPTY_STATE, add, binding, command, edit, page, port, put


@pytest.fixture(scope="module", autouse=True)
def installed_candidate(tmp_path_factory):
    """Require the exact candidate installed outside source and shared dependencies."""
    root = Path(__file__).resolve().parents[1]
    for module in (text_affixes, node_library, importlib.import_module("plaina.text")):
        location = Path(module.__file__).resolve()
        assert not location.is_relative_to(root / "src")
        assert location.read_bytes() == (root / "src/plaina" / location.name).read_bytes()
    with open_workspace(tmp_path_factory.mktemp("affix-artifact")) as runtime:
        assert runtime.describe()["artifact_sha256"] is not None


@pytest.mark.parametrize("value,affix,expected", [
    ("READY\r\nnext", "READY", True),
    ("ready READY", "READY", False),
    ("READY", "ready", False),
    ("", "", True),
    ("draft", "", True),
    ("draft", "draft", True),
    ("draft", "draft\r\n", False),
    ("a.b[0]", "a.b", True),
    ("a.b[0]", "a.*", False),
    ("a\x00b", "a\x00", True),
    ("a\x00b", "a\n", False),
    ("\U0001f600\U0001f9edx", "\U0001f600\U0001f9ed", True),
    ("\U0001f600\U0001f9edx", "\U0001f9ed", False),
    ("caf\u00e9", "caf\u00e9", True),
    ("cafe\u0301", "caf\u00e9", False),
    ("cafe\u0301", "cafe\u0301", True),
    ("punctuation?!", "?!", False),
])
def test_starts_literal_code_points(value, affix, expected):
    assert starts_with(value, affix) is expected


@pytest.mark.parametrize("value,affix,expected", [
    ("READY\r\nnext", "next", True),
    ("ready READY", "READY", True),
    ("READY", "ready", False),
    ("", "", True),
    ("draft", "", True),
    ("draft", "draft", True),
    ("draft", "\rdraft", False),
    ("a.b[0]", "[0]", True),
    ("a.b[0]", ".*", False),
    ("a\x00b", "\x00b", True),
    ("a\x00b", "\nb", False),
    ("x\U0001f600\U0001f9ed", "\U0001f600\U0001f9ed", True),
    ("x\U0001f600\U0001f9ed", "\U0001f600", False),
    ("caf\u00e9", "caf\u00e9", True),
    ("cafe\u0301", "\u00e9", False),
    ("cafe\u0301", "e\u0301", True),
    ("punctuation?!", "?!", True),
])
def test_ends_literal_code_points(value, affix, expected):
    assert ends_with(value, affix) is expected


class StringSubclass(str):
    pass


class Coercible:
    def __str__(self):
        raise AssertionError("affix operands must not be coerced")


def refused(operation, value, affix, code):
    with pytest.raises(ApiError) as caught:
        operation(value, affix)
    assert caught.value.error["code"] == code
    assert caught.value.error["refs"] == []
    assert "private-payload" not in json.dumps(caught.value.error)


@pytest.mark.parametrize("operation", [starts_with, ends_with])
@pytest.mark.parametrize("invalid", [None, True, 4, 1.25, float("nan"), float("inf"),
    b"private-payload", [], {}, StringSubclass("private-payload"), Coercible()])
def test_only_built_in_strings_are_accepted(operation, invalid):
    refused(operation, invalid, "x", "invalid_command")
    refused(operation, "", invalid, "invalid_command")
    assert operation("", "x") is False


@pytest.mark.parametrize("operation", [starts_with, ends_with])
@pytest.mark.parametrize("value,affix", [
    ("private\ud800", "x"), ("", "private\udfff"),
    ("\ud800", ""), ("\ud83d\ude00", "x"),
])
def test_invalid_unicode_is_payload_free(operation, value, affix):
    refused(operation, value, affix, "invalid_utf8")


@pytest.mark.parametrize("operation", [starts_with, ends_with])
def test_complete_request_and_result_limits(operation):
    exact = "x" + "a" * 65_527 if operation is starts_with else "a" * 65_527 + "x"
    assert len(encode_json([exact, "x"], limits=Limits(max_bytes=65_536))) == 65_536
    assert operation(exact, "x") is True
    assert operation("", "x" * 65_529) is False
    for value, affix in [
        ("a" * 65_528 + "x", "x"), ("", "x" * 65_530),
        ("\U0001f600" * 16_381 + "abcde", "x"),
        ("\x00" * 10_921 + "abc", "x"),
        ("a" * 32_765, "b" * 32_765),
    ]:
        refused(operation, value, affix, "size_limit")


def test_declaration_and_retained_entrypoints_are_detached():
    code = {"source": {"workspace": "unit", "object": "source"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    starts = affix_definition(code, "starts")
    ends = affix_definition(code, "ends")
    assert starts["execution"] == {"behavior": "pure", "effects": []}
    assert starts["defaults"] == {}
    assert starts["state"] == EMPTY_STATE
    assert starts["ports"][:3] == [port("run", "in", action=True),
        port("input", "in"), port("prefix", "in")]
    assert [port["id"] for port in starts["ports"]] == ["run", "input", "prefix", "value"]
    assert [port["id"] for port in ends["ports"]] == ["run", "input", "suffix", "value"]
    assert starts["ports"][-1]["type"]["properties"]["value"] == {"type": "boolean"}
    assert starts["implementation"]["code"]["entrypoint"] == "execute_starts"
    assert ends["implementation"]["code"]["entrypoint"] == "execute_ends"
    starts["ports"][1]["type"]["properties"].clear()
    starts["implementation"]["code"]["source"].clear()
    assert code == original
    inputs = {
        "input": {"value": {"kind": "text", "value": "draft READY"}, "sources": []},
        "prefix": {"value": {"kind": "text", "value": "draft"}, "sources": []},
    }
    before = deepcopy(inputs)
    assert execute_starts(None, inputs) == {"value": {"kind": "json", "value": True}}
    assert inputs == before
    inputs["suffix"] = inputs.pop("prefix")
    assert execute_ends(None, inputs) == {"value": {"kind": "json", "value": False}}


@pytest.mark.parametrize("operation", [None, True, [], {}, "contains", "starts_with", "ends_with",
                                      StringSubclass("starts")])
def test_definition_accepts_exactly_the_two_operations(operation):
    with pytest.raises(ApiError) as caught:
        affix_definition({}, operation)
    assert caught.value.error["code"] == "invalid_declaration"


def _publish(runtime, owner, module=None, *, content=None, name=None):
    assert isinstance(runtime.sources, FileStore)
    data = Path(module.__file__).read_bytes() if module else content
    file = command(runtime, "file.create", {"owner": owner, "relative_path": name or Path(module.__file__).name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    path = runtime.workspace.path / ".plaina/files" / runtime.inspect(file)["body"]["path"]
    assert path.read_bytes() == data
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact,
            "entrypoint": "unused"}


def _counts(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM executions").fetchone()[0]


def _request(runtime, node, command_id, inputs=None):
    return {"id": command_id, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


@pytest.mark.parametrize("operation,affix_port,affix", [
    ("starts", "prefix", "draft"), ("ends", "suffix", "\U0001f600")])
def test_real_workspace_text_to_affix_to_encode_and_reopen(
        tmp_path, monkeypatch, operation, affix_port, affix):
    workspace = tmp_path / "workspace"
    sink_path = tmp_path / "sink.txt"
    sink_path.write_bytes(b"preimage\n")
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        import plaina.text as text_module
        import plaina.text_affixes as affix_module
        text_code = _publish(runtime, owner, text_module)
        affix_code = _publish(runtime, owner, affix_module)
        library_code = _publish(runtime, owner, node_library)
        text_ref = put(runtime, text_definition(text_code))
        starts_ref = put(runtime, affix_definition(affix_code, operation))
        encoder_body = node_library.node_definition(library_code, "encode_json")
        encoder_body["ports"][0]["type"] = affix_definition(affix_code, "starts")["ports"][-1]["type"]
        encoder_ref = put(runtime, encoder_body)
        sink_code = _publish(runtime, owner, name="sink.py", content=b'''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''')
        sink_body = {"ports": [port("run", "in", action=True), port("input", "in"), port("value")],
            "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "implementation": {"kind": "python", "code": {**sink_code, "entrypoint": "execute"}}}
        sink_ref = put(runtime, sink_body)
        workflow = put(runtime, {"ports": [port("run", "in", action=True)],
            "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "implementation": {"kind": "composition", "children": [
                add("text", text_ref, initial={"text": "draft READY\r\n\x00\U0001f600"})["child"],
                add("starts", starts_ref, {affix_port: {"kind": "text", "value": affix}})["child"],
                add("encode", encoder_ref)["child"],
                add("sink", sink_ref, {"sink": str(sink_path)})["child"]],
            "bindings": [binding(("text", "value"), ("starts", "input"))["binding"],
                         binding(("starts", "value"), ("encode", "input"))["binding"],
                         binding(("encode", "value"), ("sink", "input"))["binding"]],
            "actions": [{"edge": "write", "source": {"child": "$entry", "port": "run"},
                "target": {"child": "sink", "port": "run"},
                "gate": {"source": {"child": "encode", "port": "value"}, "equals": "true"}}],
            "exposed": {}}})
        activations = []
        run = runtime._run

        def counted_run(*args, **kwargs):
            activations.append(args[0])
            return run(*args, **kwargs)

        monkeypatch.setattr(runtime, "_run", counted_run)
        placed = edit(runtime, owner, [add("workflow", workflow)])["refs"]["workflow"]
        refs = runtime.inspect(placed)["body"]["children"]
        assert _counts(runtime) == 0
        preview = runtime.evaluate({"node": refs["starts"], "port": "value"})
        assert preview["value"] == {"kind": "json", "value": True}
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": "true"}
        assert _counts(runtime) == 0
        assert activations == []
        assert sink_path.read_bytes() == b"preimage\n"
        request = _request(runtime, refs["starts"], "affix-run")
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["outputs"]["value"]["value"] == {"kind": "json", "value": True}
        assert _counts(runtime) == 1
        saved = runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})
        assert saved["value"] == {"kind": "json", "value": True}
        text_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        assert {"kind": "state", "ref": refs["text"], "revision": text_revision} in saved["sources"]
        assert {"kind": "definition", **starts_ref} in saved["sources"]
        assert execution["inputs"]["input"]["value"] == {
            "kind": "text", "value": "draft READY\r\n\x00\U0001f600"}
        gate_request = _request(runtime, placed, "gate-true")
        gate_receipt = runtime.invoke(gate_request)
        assert gate_receipt["error"] is None
        assert runtime.inspect(gate_receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink_path.read_bytes() == b"preimage\ntrue"
        text_node = refs["text"]
        command(runtime, "state.compare_set", {"instance": text_node,
            "expected_revision": runtime.inspect(text_node)["body"]["state_revision"],
            "value": {"text": "pending"}})
        assert runtime.evaluate({"node": refs["starts"], "port": "value"})["value"] == {
            "kind": "json", "value": False}
        assert saved["value"] == {"kind": "json", "value": True}
        later_request = _request(runtime, refs["starts"], "affix-run-false")
        later_receipt = runtime.invoke(later_request)
        assert later_receipt["error"] is None
        later_saved = runtime.read({"kind": "execution_output",
            "execution": later_receipt["refs"]["execution"], "port": "value"})
        assert later_saved["value"] == {"kind": "json", "value": False}
        assert {"kind": "state", "ref": refs["text"], "revision": text_revision} not in later_saved["sources"]
        false_request = _request(runtime, placed, "gate-false")
        false_receipt = runtime.invoke(false_request)
        assert false_receipt["error"] is None
        assert runtime.inspect(false_receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert _counts(runtime) == 5  # Two affixes, two compositions, one selected sink.
        assert len(activations) == 5
        assert sink_path.read_bytes() == b"preimage\ntrue"
    with open_workspace(workspace) as runtime:
        evaluations = []
        original_leaf = runtime._leaf

        def counted_leaf(*args, **kwargs):
            evaluations.append(args[0])
            return original_leaf(*args, **kwargs)

        monkeypatch.setattr(runtime, "_leaf", counted_leaf)
        assert runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}) == saved
        assert runtime.read({"kind": "execution_output", "execution": later_receipt["refs"]["execution"], "port": "value"}) == later_saved
        assert runtime.invoke(request) == receipt
        assert runtime.invoke(later_request) == later_receipt
        assert runtime.invoke(gate_request) == gate_receipt
        assert runtime.invoke(false_request) == false_receipt
        assert evaluations == []
        assert _counts(runtime) == 5
        assert sink_path.read_bytes() == b"preimage\ntrue"


@pytest.mark.parametrize("operation,port_name", [("starts", "prefix"), ("ends", "suffix")])
def test_affix_operation_rejects_wrong_inputs_before_execution(tmp_path, operation, port_name):
    with open_workspace(tmp_path / "workspace") as runtime:
        owner = page(runtime)
        import plaina.text_affixes as module
        ref = put(runtime, affix_definition(_publish(runtime, owner, module), operation))
        node = edit(runtime, owner, [add("affix", ref, {port_name: {"kind": "text", "value": "x"}})])["refs"]["affix"]
        result = runtime.invoke(_request(runtime, node, "bad", {"input": {"kind": "json", "value": "private-payload"}}))
        assert result["disposition"] == "rejected"
        assert result["error"]["code"] == "invalid_command"
        assert "private-payload" not in json.dumps(result["error"])
        assert _counts(runtime) == 0


@pytest.mark.parametrize("operation,affix_port", [("starts", "prefix"), ("ends", "suffix")])
def test_retained_literal_decisions_and_corrected_fresh_commands(tmp_path, operation, affix_port):
    # Independent literal prefix/suffix decisions, also exercised through SQLite.
    cases = [
        ("\r\na\x00\U0001f600e\u0301?!", "\r\n", True, False),
        ("\r\na\x00\U0001f600e\u0301?!", "?!", False, True),
        ("a\x00b", "a\x00", True, False),
        ("x\U0001f600", "\U0001f600", False, True),
        ("e\u0301", "\u00e9", False, False),
        ("e\u0301", "e\u0301", True, True),
        ("Ready", "ready", False, False),
        ("a.b[0]", ".*", False, False),
        ("", "", True, True), ("x", "", True, True),
    ]
    with open_workspace(tmp_path / "workspace") as runtime:
        owner = page(runtime)
        definition = put(runtime, affix_definition(_publish(runtime, owner, text_affixes), operation))
        node = edit(runtime, owner, [add("affix", definition)])["refs"]["affix"]
        for index, (value, affix, starts, ends) in enumerate(cases):
            inputs = {"input": {"kind": "text", "value": value},
                      affix_port: {"kind": "text", "value": affix}}
            receipt = runtime.invoke(_request(runtime, node, f"literal-{index}", inputs))
            assert receipt["error"] is None
            execution = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert execution["status"] == "succeeded"
            for key, tagged in inputs.items():
                observation = execution["inputs"][key]
                assert observation["value"] == tagged
                capture, = observation["sources"]
                assert capture["kind"] == "capture"
                assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == tagged
            assert execution["outputs"]["value"]["value"] == {
                "kind": "json", "value": starts if operation == "starts" else ends}
        for index, (bad, code) in enumerate([
            (None, "invalid_command"), (False, "invalid_command"), ([], "invalid_command"),
            ({}, "invalid_command"), ("private-payload\ud800", "invalid_utf8"),
            ("private-payload" + "x" * 65_536, "size_limit"),
        ]):
            for bad_port in ("input", affix_port):
                inputs = {"input": {"kind": "text", "value": "x"},
                          affix_port: {"kind": "text", "value": ""}}
                inputs[bad_port]["value"] = bad
                identity = f"bad-{index}-{bad_port}"
                before = _counts(runtime)
                request = _request(runtime, node, identity, inputs)
                failure = runtime.invoke(request)
                if code == "size_limit":
                    assert failure["error"] is None
                    assert failure["disposition"] == "accepted"
                    execution = runtime.inspect(failure["refs"]["execution"])["body"]
                    assert execution["status"] == "failed"
                    assert execution["outputs"] is None
                    error = execution["error"]
                    assert _counts(runtime) == before + 1
                else:
                    assert failure["disposition"] == "rejected"
                    assert failure["refs"] == {}
                    error = failure["error"]
                    assert _counts(runtime) == before
                assert error["code"] == code
                assert "private-payload" not in json.dumps(error)
                good = {"input": {"kind": "text", "value": "corrected"},
                        affix_port: {"kind": "text", "value": ""}}
                # The original ID cannot change an accepted occurrence.
                if code == "size_limit":
                    conflict = runtime.invoke(_request(runtime, node, identity, good))
                    assert conflict["error"]["code"] == "command_conflict"
                recovered = runtime.invoke(_request(runtime, node, f"corrected-{index}-{bad_port}", good))
                assert recovered["error"] is None
                execution = runtime.inspect(recovered["refs"]["execution"])["body"]
                assert execution["status"] == "succeeded"
                assert execution["outputs"]["value"]["value"] == {"kind": "json", "value": True}


@pytest.mark.parametrize("execute,affix_port", [(execute_starts, "prefix"), (execute_ends, "suffix")])
def test_retained_entrypoint_rejects_malformed_observations(execute, affix_port):
    valid = {"input": {"value": {"kind": "text", "value": "x"}, "sources": []},
             affix_port: {"value": {"kind": "text", "value": ""}, "sources": []}}
    for inputs in (None, [], {}, {**valid, "extra": {}},
                   {**valid, "input": {"value": {"kind": "json", "value": "x"}, "sources": []}},
                   {**valid, "input": {"value": {"kind": "text", "value": "x"}, "sources": {}}}):
        with pytest.raises(ApiError) as caught:
            execute(None, inputs)
        assert caught.value.error["code"] == "invalid_command"
    assert execute(None, valid) == {"value": {"kind": "json", "value": True}}
