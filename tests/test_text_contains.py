"""Literal oracles and installed FileStore/Runtime decisions with real effects."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from plaina import node_library, text, text_contains
from plaina.api import (ApiError, INTERFACE_SHA256, decode, encode,
                        require_capabilities, validate_record)
from plaina.definitions import text_definition
from plaina.math_nodes import math_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.text_contains import contains_definition, contains_text, execute_contains
from test_runtime import EMPTY_STATE, TEXT, add, binding, command, edit, page, port, put, saved


# Answers are literal decisions, independently authored without a search oracle.
@pytest.mark.parametrize("value,needle,expected", [
    ("draft READY\r\nnext", "READY", True),
    ("READY draft", "READY", True),
    ("READ draft", "READY", False),
    ("a READY draft", "READY", True),
    ("a READ draft", "READY", False),
    ("draft READY", "READY", True),
    ("draft READ", "READY", False),
    ("draft pending", "READY", False),
    ("ready", "READY", False),
    ("READY", "READY", True),
    ("READY", " READY", False),
    (" READY ", " READY ", True),
    ("a  b", "a b", False),
    ("a\tb", "\t", True),
    ("a.b", ".", True),
    ("abc", ".*", False),
    ("a.*b", ".*", True),
    ("a[b]c", "[b]", True),
    ("abc", "[b]", False),
    ("one one one", "one one", True),
    ("aaaaa", "aaa", True),
    ("ababa", "bab", True),
    ("ababa", "babab", False),
    ("", "x", False),
    ("x", "xx", False),
    ("a\x00b", "\x00", True),
    ("ab", "\x00", False),
    ("draft READY\r\nnext", "Y\r\nn", True),
    ("draft READY\r\nnext", "Y\nn", False),
    ("draft READY\r\nnext", r"Y\r\nn", False),
    ("x\U0001f9ed\U0001f680y", "\U0001f9ed\U0001f680", True),
    ("x\U0001f9ed\U0001f680y", "\U0001f680\U0001f9ed", False),
    ("caf\u00e9", "\u00e9", True),
    ("caf\u00e9", "e\u0301", False),
    ("cafe\u0301", "e\u0301", True),
    ("cafe\u0301", "\u00e9", False),
    ('{"kind":"capture","value":"missing-file"}', "capture", True),
    ("file://missing/READY", "READY", True),
])
def test_literal_decisions(value, needle, expected):
    result = contains_text(value, needle)
    assert type(result) is bool
    assert result is expected


class StringSubclass(str):
    def __str__(self):
        raise AssertionError("Must not coerce subclasses")


class Coercible:
    def __str__(self):
        raise AssertionError("Must not coerce objects")


ERRORS = {
    "invalid_command": "Contains requires built-in text operands",
    "invalid_utf8": "Contains requires strict Unicode text",
    "size_limit": "Contains request exceeds serialization limits",
}


def assert_refused(value, needle, code, message=None):
    with pytest.raises(ApiError) as failure:
        contains_text(value, needle)
    assert failure.value.error == {"code": code, "message": message or ERRORS[code],
                                   "refs": [], "evidence": []}
    assert str(failure.value) == failure.value.error["message"]


@pytest.mark.parametrize("invalid", [
    None, True, False, 3, 1.5, float("nan"), float("inf"), float("-inf"),
    b"private-operand", bytearray(b"private-operand"), memoryview(b"private-operand"),
    [], {}, ("private-operand",), StringSubclass("private-operand"), Coercible(),
])
@pytest.mark.parametrize("operand", ["value", "needle"])
def test_nontext_operands_refuse_without_payloads_or_coercion(invalid, operand):
    # An empty first operand cannot hide a malformed later operand.
    value, needle = (invalid, "x") if operand == "value" else ("", invalid)
    assert_refused(value, needle, "invalid_command")


@pytest.mark.parametrize("value,needle", [("", ""), ("private-operand", "")])
def test_empty_needle_is_invalid_even_for_empty_value(value, needle):
    assert_refused(value, needle, "invalid_command", "Contains requires a nonempty needle")


@pytest.mark.parametrize("invalid", ["private-operand\ud800", "private-operand\udfff",
                                    "private-operand\ud83d\ude80"])
@pytest.mark.parametrize("operand", ["value", "needle"])
def test_invalid_unicode_in_either_operand_is_visible(invalid, operand):
    assert_refused(invalid if operand == "value" else "",
                   invalid if operand == "needle" else "x", "invalid_utf8")


@pytest.mark.parametrize("value,needle,expected", [
    ("x" * 65511, "x", True),
    ("", "x" * 65512, False),
    ("\U0001f9ed" * 16377, "\U0001f9ed", True),
    ("\x00" * 10917 + "xxxx", "\x00", True),
    ("ab" * 16378, "ab" * 16378, True),
], ids=["value", "needle", "astral", "escaped-nul", "both-operands"])
def test_exact_combined_utf8_and_escaped_json_byte_boundaries(value, needle, expected):
    # Use the independent standard-library encoder to measure the request, not
    # the predicate's codecs. NUL costs six JSON bytes; astral text costs four.
    wire = json.dumps({"value": value, "needle": needle},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(wire) == 65536
    assert contains_text(value, needle) is expected
    for too_large_value, too_large_needle in ((value + "x", needle), (value, needle + "x")):
        over = json.dumps({"value": too_large_value, "needle": too_large_needle},
                          ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        assert len(over) == 65537
        assert_refused(too_large_value, too_large_needle, "size_limit")


@pytest.mark.parametrize("operand", ["value", "needle"])
@pytest.mark.parametrize("value", ["x" * 65536, "x" * 65537,
                                   "\U0001f9ed" * 16384, "\U0001f9ed" * 16384 + "x"],
                         ids=["ascii-limit", "ascii-over", "astral-limit", "astral-over"])
def test_individual_raw_utf8_limit_and_one_over_remain_subject_to_combined_budget(operand, value):
    # Even exactly 65536 raw bytes cannot fit beside JSON framing and a needle.
    assert_refused(value if operand == "value" else "",
                   value if operand == "needle" else "x", "size_limit")


def test_complete_request_depth_and_value_budgets_including_later_operand():
    nested = "private-operand"
    for _ in range(15):
        nested = [nested]
    assert_refused("", nested, "invalid_command")
    assert_refused("", [nested], "size_limit")
    # Root, two field names, two values, plus each list member count as values.
    assert_refused("", [0] * 16379, "invalid_command")
    assert_refused("", [0] * 16380, "size_limit")
    cycle = []
    cycle.append(cycle)
    assert_refused("", cycle, "invalid_command")


def test_correction_is_a_new_independent_decision():
    earlier = contains_text("draft READY", "READY")
    assert_refused("", "", "invalid_command", "Contains requires a nonempty needle")
    assert_refused("\ud800", "READY", "invalid_utf8")
    assert contains_text("draft pending", "READY") is False
    assert contains_text("draft READY", "READY") is True
    assert earlier is True


def test_definition_and_direct_observations_are_detached():
    code = {"source": {"workspace": "unread", "object": "unread"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unselected"}
    original = deepcopy(code)
    first, second = contains_definition(code), contains_definition(code)
    assert code == original
    assert first == {
        "ports": [port("run", "in", action=True), port("input", "in"), port("needle", "in"),
                  port("value", schema={"type": "object", "required": ["kind", "value"],
                      "additionalProperties": False, "properties": {
                          "kind": {"const": "json"}, "value": {"type": "boolean"}}})],
        "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**original, "entrypoint": "execute_contains"}},
    }
    assert first["ports"][-1] == math_definition(code, "equal")["ports"][-1]
    first["ports"][1]["type"]["properties"]["value"]["type"] = "number"
    assert first["ports"][2]["type"] == TEXT
    first["implementation"]["code"]["source"].clear()
    first["state"]["initial"]["unrelated"] = True
    code["source"]["object"] = "changed"
    assert second == contains_definition(original)
    assert second["implementation"]["code"]["source"] == original["source"]
    inputs = {"input": {"value": {"kind": "text", "value": "draft READY"}, "sources": []},
              "needle": {"value": {"kind": "text", "value": "READY"}, "sources": []}}
    before = deepcopy(inputs)
    output = execute_contains(None, inputs)
    assert output == {"value": {"kind": "json", "value": True}}
    output["value"]["value"] = False
    assert execute_contains(None, inputs) == {"value": {"kind": "json", "value": True}}
    assert inputs == before


def sql_rows(runtime, query, parameters=()):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute(query, parameters).fetchall()


def database_preimage(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def assert_occurrences(runtime, count, slots=0):
    assert sql_rows(runtime, "SELECT count(*) FROM executions") == [(count,)]
    assert sql_rows(runtime, "SELECT count(*) FROM objects WHERE kind='execution'") == [(count,)]
    assert sql_rows(runtime, "SELECT count(*) FROM slots") == [(slots,)]


@contextmanager
def predicate_calls():
    """Observe real captured evaluations; never replace a codec, loader or leaf."""
    counts = [0]
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if (event == "call" and frame.f_code.co_name == "contains_text"
                and frame.f_code.co_filename.startswith("capture:")):
            counts[0] += 1

    sys.setprofile(profile)
    try:
        yield counts
    finally:
        sys.setprofile(previous)


def publish_source(runtime, root, name, data):
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Install the candidate wheel into an isolated target"
    assert isinstance(runtime.sources, FileStore)
    file = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "execute"}


def publish_leaves(runtime):
    root = page(runtime)
    codes = {}
    for key, module in (("contains", text_contains), ("text", text), ("encode", node_library)):
        installed = Path(module.__file__).resolve()
        candidate = Path(__file__).resolve().parents[1] / "src/plaina" / installed.name
        assert installed != candidate.resolve()
        assert installed.read_bytes() == candidate.read_bytes()
        codes[key] = publish_source(runtime, root, installed.name, installed.read_bytes())
        assert_occurrences(runtime, 0)
    before = database_preimage(runtime)
    bodies = {"text": text_definition(codes["text"]),
              "contains": contains_definition(codes["contains"]),
              "encode": node_definition(codes["encode"], "encode_json")}
    # Runtime conservatively requires equal schemas. Narrow the authored encoder
    # input to the supplied boolean, while retaining the existing encoder code.
    bodies["encode"]["ports"][0]["type"]["properties"]["value"] = {"type": "boolean"}
    assert database_preimage(runtime) == before
    declarations = {key: put(runtime, body) for key, body in bodies.items()}
    for key, declaration in declarations.items():
        assert runtime.inspect(declaration["ref"])["body"] == bodies[key]
        declaration_rows = sql_rows(runtime,
            "SELECT revision,body FROM objects WHERE id=? AND kind='definition'",
            (declaration["ref"]["object"],))
        assert len(declaration_rows) == 1
        assert declaration_rows[0][0] == declaration["revision"]
        assert json.loads(declaration_rows[0][1]) == bodies[key]
        code = bodies[key]["implementation"]["code"]
        assert sql_rows(runtime, "SELECT source FROM code WHERE sha256=? AND artifact=?",
                        (code["sha256"], code["artifact_sha256"])) == [(
                            Path({"text": text, "contains": text_contains,
                                  "encode": node_library}[key].__file__).read_bytes(),)]
    assert_occurrences(runtime, 0)
    return root, declarations, codes


def sink_definition(runtime, root, *, value_input):
    source = b'''from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(b"allowed\\n")
    return {}
'''
    code = publish_source(runtime, root, "sink.py", source)
    return put(runtime, {"ports": [port("run", "in", action=True)] + (
        [port("input", "in")] if value_input else []), "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "python", "code": code}})


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": value}})
    return runtime.inspect(node)["body"]["state_revision"]


def state_source(node, revision):
    return {"kind": "state", "ref": node, "revision": revision}


def definition_source(declaration):
    return {"kind": "definition", **declaration}


def consumed_text(runtime, observation, value, sources):
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    capture = observation["sources"][-1]["ref"]
    expected = {"value": {"kind": "text", "value": value}, "sources": [*sources, {
        "kind": "capture", "ref": capture, "revision": digest, "sha256": digest, "encoding": "utf-8"}]}
    assert observation == expected
    assert sql_rows(runtime, "SELECT b.body FROM source_captures c JOIN source_bodies b "
                    "ON c.digest=b.digest WHERE c.id=?", (capture["object"],)) == [(value.encode("utf-8"),)]
    assert runtime.read({"kind": "capture", "capture": capture}) == {
        "value": expected["value"], "sources": [expected["sources"][-1]]}
    return expected


def assert_sql_execution(runtime, receipt, expected):
    rows = sql_rows(runtime, "SELECT body FROM objects WHERE id=? AND kind='execution'",
                    (receipt["refs"]["execution"]["object"],))
    assert len(rows) == 1
    assert json.loads(rows[0][0]) == expected


def test_preview_retention_consumed_revisions_mutation_reopen_and_replay(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"sentinel\n")
    with predicate_calls() as calls:
        with open_workspace(workspace) as runtime:
            root, declarations, _ = publish_leaves(runtime)
            sink_leaf = sink_definition(runtime, root, value_input=True)
            refs = edit(runtime, root, [
                add("text", declarations["text"], initial={"text": "draft"}),
                add("needle", declarations["text"], initial={"text": "READY"}),
                add("contains", declarations["contains"]), add("encode", declarations["encode"]),
                add("sink", sink_leaf, {"sink": str(sink)})])["refs"]
            assert_occurrences(runtime, 0)
            edit(runtime, root, [binding(("needle", "value"), ("contains", "needle")),
                binding(("text", "value"), ("contains", "input")),
                binding(("contains", "value"), ("encode", "input")),
                binding(("encode", "value"), ("sink", "input"))])
            assert_occurrences(runtime, 0)
            revision = set_text(runtime, refs["text"], "draft READY")
            assert revision != "s0"
            assert_occurrences(runtime, 0)
            assert calls == [0] and sink.read_bytes() == b"sentinel\n"
            sources = [state_source(refs["text"], revision), definition_source(declarations["text"]),
                       state_source(refs["needle"], "s0"), definition_source(declarations["contains"])]
            before = database_preimage(runtime)
            for _ in range(3):
                preview = runtime.evaluate({"node": refs["contains"], "port": "value"})
                assert preview == {"value": {"kind": "json", "value": True}, "sources": sources}
                assert runtime.evaluate({"node": refs["encode"], "port": "value"}) == {
                    "value": {"kind": "text", "value": "true"},
                    "sources": [*sources, definition_source(declarations["encode"])]}
            assert calls == [6]
            assert database_preimage(runtime) == before
            assert sink.read_bytes() == b"sentinel\n"
            assert runtime.inspect(refs["text"])["body"]["state"] == {"text": "draft READY"}
            assert sql_rows(runtime, "SELECT revision,body FROM cells WHERE object_id=? AND kind='state'",
                            (refs["text"]["object"],)) == [(revision, b'{"text":"draft READY"}')]
            original_request = request(runtime, refs["contains"], "retain-true")
            receipt = runtime.invoke(original_request)
            assert receipt["error"] is None and receipt["disposition"] == "accepted"
            assert calls == [7]
            original = saved(runtime, receipt)
            evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert evidence["status"] == "succeeded" and evidence["parent"] is None
            assert evidence["definition"] == declarations["contains"]
            assert list(evidence["inputs"]) == ["input", "needle"]
            input_observation = consumed_text(runtime, evidence["inputs"]["input"], "draft READY",
                [state_source(refs["text"], revision), definition_source(declarations["text"])])
            needle_observation = consumed_text(runtime, evidence["inputs"]["needle"], "READY",
                [state_source(refs["needle"], "s0"), definition_source(declarations["text"])])
            expected_sources = [*input_observation["sources"], needle_observation["sources"][0],
                                needle_observation["sources"][-1], definition_source(declarations["contains"])]
            assert original == {"value": {"kind": "json", "value": True}, "sources": expected_sources}
            assert_sql_execution(runtime, receipt, evidence)
            assert_occurrences(runtime, 1)
            assert sink.read_bytes() == b"sentinel\n"
            # Returned evidence and previews cannot overwrite stored decisions.
            preview["sources"].clear()
            preview["value"]["value"] = False
            mutated = saved(runtime, receipt)
            mutated["sources"][0]["revision"] = "changed"
            mutated["value"]["value"] = False
            assert saved(runtime, receipt) == original
            later_revision = set_text(runtime, refs["text"], "draft pending")
            assert later_revision != revision
            before = database_preimage(runtime)
            assert runtime.evaluate({"node": refs["contains"], "port": "value"}) == {
                "value": {"kind": "json", "value": False}, "sources": [
                    state_source(refs["text"], later_revision), *sources[1:]]}
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
                "kind": "text", "value": "false"}
            assert database_preimage(runtime) == before
            later_request = request(runtime, refs["contains"], "retain-false")
            later = runtime.invoke(later_request)
            assert later["error"] is None
            later_output = saved(runtime, later)
            later_evidence = runtime.inspect(later["refs"]["execution"])["body"]
            assert list(later_evidence["inputs"]) == ["input", "needle"]
            later_input = consumed_text(runtime, later_evidence["inputs"]["input"], "draft pending",
                [state_source(refs["text"], later_revision), definition_source(declarations["text"])])
            later_needle = consumed_text(runtime, later_evidence["inputs"]["needle"], "READY",
                [state_source(refs["needle"], "s0"), definition_source(declarations["text"])])
            assert later_output == {"value": {"kind": "json", "value": False}, "sources": [
                *later_input["sources"], later_needle["sources"][0], later_needle["sources"][-1],
                definition_source(declarations["contains"])]}
            assert_sql_execution(runtime, later, later_evidence)
            assert saved(runtime, receipt) == original
            assert_sql_execution(runtime, receipt, evidence)
            assert_occurrences(runtime, 2)
            assert sink.read_bytes() == b"sentinel\n"
            before, evaluated = database_preimage(runtime), calls[0]
        with open_workspace(workspace) as runtime:
            assert database_preimage(runtime) == before
            for saved_request, saved_receipt, output, body in (
                    (original_request, receipt, original, evidence),
                    (later_request, later, later_output, later_evidence)):
                assert saved(runtime, saved_receipt) == output
                assert runtime.inspect(saved_receipt["refs"]["execution"])["body"] == body
                assert_sql_execution(runtime, saved_receipt, body)
                assert runtime.invoke(saved_request) == saved_receipt
            conflict = deepcopy(original_request)
            conflict["args"]["inputs"]["needle"] = {"kind": "text", "value": "pending"}
            assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
            assert calls == [evaluated]
            assert database_preimage(runtime) == before
            assert_occurrences(runtime, 2)
            assert sink.read_bytes() == b"sentinel\n"


@pytest.mark.parametrize("inputs,code", [
    ({}, "missing_port"),
    ({"input": {"kind": "text", "value": ""}}, "missing_port"),
    ({"input": {"kind": "text", "value": ""}, "needle": {"kind": "json", "value": "READY"}},
     "invalid_command"),
    ({"input": {"kind": "json", "value": "draft READY"},
      "needle": {"kind": "text", "value": "READY"}}, "invalid_command"),
])
def test_runtime_pre_admission_refusal_and_fresh_corrected_submission(tmp_path, inputs, code):
    with open_workspace(tmp_path / "workspace") as runtime, predicate_calls() as calls:
        root, declarations, _ = publish_leaves(runtime)
        node = edit(runtime, root, [add("contains", declarations["contains"])])["refs"]["contains"]
        rejected_request = request(runtime, node, "refused", inputs)
        rejected = runtime.invoke(rejected_request)
        assert rejected["disposition"] == "rejected" and rejected["error"]["code"] == code
        assert rejected["refs"] == {} and calls == [0]
        assert_occurrences(runtime, 0)
        corrected = request(runtime, node, "corrected", {
            "input": {"kind": "text", "value": "draft READY"},
            "needle": {"kind": "text", "value": "READY"}})
        accepted = runtime.invoke(corrected)
        assert accepted["error"] is None
        assert saved(runtime, accepted)["value"] == {"kind": "json", "value": True}
        assert calls == [1]
        before = database_preimage(runtime)
        assert runtime.invoke(rejected_request) == rejected
        assert runtime.invoke(corrected) == accepted
        assert database_preimage(runtime) == before and calls == [1]
        assert_occurrences(runtime, 1)


def test_well_typed_empty_needle_preview_refusal_accepted_failure_and_public_correction(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime, predicate_calls() as calls:
        root, declarations, _ = publish_leaves(runtime)
        refs = edit(runtime, root, [add("text", declarations["text"], initial={"text": ""}),
            add("needle", declarations["text"], initial={"text": ""}),
            add("contains", declarations["contains"]),
            binding(("text", "value"), ("contains", "input")),
            binding(("needle", "value"), ("contains", "needle"))])["refs"]
        before = database_preimage(runtime)
        refusal = runtime.evaluate({"node": refs["contains"], "port": "value"})
        assert refusal == {"error": {"code": "invalid_command", "refs": [], "evidence": [],
                                     "message": "Contains requires a nonempty needle"}}
        assert database_preimage(runtime) == before
        assert_occurrences(runtime, 0)
        failed_request = request(runtime, refs["contains"], "empty-needle")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"] == refusal["error"]
        consumed_text(runtime, evidence["inputs"]["input"], "",
            [state_source(refs["text"], "s0"), definition_source(declarations["text"])])
        consumed_text(runtime, evidence["inputs"]["needle"], "",
            [state_source(refs["needle"], "s0"), definition_source(declarations["text"])])
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert calls == [2]
        revision = set_text(runtime, refs["text"], "draft READY")
        needle_revision = set_text(runtime, refs["needle"], "READY")
        corrected_request = request(runtime, refs["contains"], "corrected-needle-and-text")
        corrected = runtime.invoke(corrected_request)
        result = saved(runtime, corrected)
        assert result["value"] == {"kind": "json", "value": True}
        assert state_source(refs["text"], revision) in result["sources"]
        assert state_source(refs["needle"], needle_revision) in result["sources"]
        assert_sql_execution(runtime, failed, evidence)
        assert_occurrences(runtime, 2)
        assert calls == [3]
    with open_workspace(workspace) as runtime, predicate_calls() as calls:
        before = database_preimage(runtime)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, corrected) == result
        assert runtime.invoke(failed_request) == failed
        assert runtime.invoke(corrected_request) == corrected
        assert calls == [0] and database_preimage(runtime) == before


def test_runtime_request_budget_is_separate_from_observation_admission_and_recovers(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime, predicate_calls() as calls:
        root, declarations, _ = publish_leaves(runtime)
        refs = edit(runtime, root, [
            add("text", declarations["text"], initial={"text": "x" * 65512}),
            add("contains", declarations["contains"], {"needle": {"kind": "text", "value": "x"}}),
            binding(("text", "value"), ("contains", "input"))])["refs"]
        before = database_preimage(runtime)
        assert runtime.evaluate({"node": refs["contains"], "port": "value"}) == {"error": {
            "code": "size_limit", "message": ERRORS["size_limit"], "refs": [], "evidence": []}}
        assert database_preimage(runtime) == before
        failed = runtime.invoke(request(runtime, refs["contains"], "aggregate-over"))
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"] == {"code": "size_limit", "message": ERRORS["size_limit"],
                                     "refs": [], "evidence": []}
        consumed_text(runtime, evidence["inputs"]["input"], "x" * 65512,
            [state_source(refs["text"], "s0"), definition_source(declarations["text"])])
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        revision = set_text(runtime, refs["text"], "x" * 65511)
        success = runtime.invoke(request(runtime, refs["contains"], "aggregate-exact"))
        assert success["error"] is None
        result = saved(runtime, success)
        assert result["value"] == {"kind": "json", "value": True}
        assert state_source(refs["text"], revision) in result["sources"]
        assert_sql_execution(runtime, failed, evidence)
        assert calls == [3]
        assert_occurrences(runtime, 2)


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"),
                                        ("artifact_sha256", "invalid_version")])
def test_real_publication_refuses_digest_and_artifact_mismatch(tmp_path, field, code):
    with open_workspace(tmp_path / "workspace") as runtime, predicate_calls() as calls:
        root, _, codes = publish_leaves(runtime)
        invalid = deepcopy(codes["contains"])
        invalid[field] = "0" * 64
        refused = runtime.invoke({"id": "invalid-code", "op": "definition.put",
                                  "args": {"body": contains_definition(invalid)}})
        assert refused["disposition"] == "rejected" and refused["error"]["code"] == code
        assert refused["refs"] == {} and calls == [0]
        assert_occurrences(runtime, 0)


def test_documented_capture_read_edit_and_reopen_example(tmp_path, monkeypatch):
    document = Path(__file__).resolve().parents[1] / "docs/text-contains.md"
    example = document.read_text(encoding="utf-8").split("<!-- literal-decision-example -->")[1]
    example = example.split("```python\n", 1)[1].split("```", 1)[0]
    monkeypatch.chdir(tmp_path)
    exec(compile(example, str(document), "exec"), {})


@pytest.mark.parametrize("equals", [True, False, "true", "false", "READY", ""])
def test_equality_gate_boolean_and_string_operands_round_trip(equals):
    gate = {"source": {"child": "contains", "port": "value"}, "equals": equals}
    assert validate_record("Gate", gate) == gate
    restored = decode(encode(gate), "Gate")
    assert restored == gate and type(restored["equals"]) is type(equals)


@pytest.mark.parametrize("equals", [None, 0, 1, 1.0, [], {}, float("nan"), float("inf")])
def test_equality_gate_refuses_other_operands(equals):
    with pytest.raises(ApiError) as failure:
        validate_record("Gate", {
            "source": {"child": "contains", "port": "value"}, "equals": equals})
    assert failure.value.error["code"] == "invalid_command"


@pytest.mark.parametrize("payload,equals,selected", [
    (1, True, False), (0, False, False),
    (1.0, True, False), (0.0, False, False), (-0.0, False, False),
    (True, True, True), (False, False, True),
    (True, False, False), (False, True, False),
    ("true", True, False), ("false", False, False),
    ("true", "true", True), ("false", "false", True),
    ("READY", "READY", True), ("ready", "READY", False), ("", "", True),
], ids=["integer-one", "integer-zero", "float-one", "float-zero", "negative-zero",
        "boolean-true", "boolean-false", "true-versus-false", "false-versus-true",
        "text-versus-true", "text-versus-false", "text-true", "text-false",
        "text-match", "text-case", "empty-text"])
def test_public_gate_equality_controls_selection_and_actual_effects(tmp_path, payload, equals, selected):
    workspace, sink = tmp_path / "workspace", tmp_path / "gate.bin"
    sink.write_bytes(b"sentinel\n")
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        kind = "text" if type(payload) is str else "json"
        payload_type = "string" if type(payload) is str else (
            "boolean" if type(payload) is bool else "number")
        schema = {"type": "object", "required": ["kind", "value"],
                  "additionalProperties": False, "properties": {
                      "kind": {"const": kind}, "value": {"type": payload_type}}}
        source = ('def execute(context, inputs):\n'
                  f'    return {{"value": {{"kind": {kind!r}, "value": {payload!r}}}}}\n')
        code = publish_source(runtime, root, "gate-value.py", source.encode("utf-8"))
        producer = put(runtime, {"ports": [port("value", schema=schema)], "defaults": {},
            "state": EMPTY_STATE, "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "python", "code": code}})
        output = sink_definition(runtime, root, value_input=False)
        gate = {"source": {"child": "source", "port": "value"}, "equals": equals}
        selection = put(runtime, {"ports": [port("value", schema=schema)], "defaults": {},
            "state": EMPTY_STATE, "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "composition",
                "children": [add("source", producer)["child"]], "bindings": [], "actions": [],
                "exposed": {"value": [{"source": {"child": "source", "port": "value"},
                                       "read": "current", "gate": gate}]}}})
        parent = put(runtime, {"ports": [port("run", "in", action=True)], "defaults": {},
            "state": EMPTY_STATE,
            "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "implementation": {"kind": "composition", "children": [
                add("source", producer)["child"], add("sink", output, {"sink": str(sink)})["child"]],
                "bindings": [], "exposed": {}, "actions": [{"edge": "allow",
                    "source": {"child": "$entry", "port": "run"},
                    "target": {"child": "sink", "port": "run"}, "gate": gate}]}})
        nodes = edit(runtime, root, [add("selection", selection), add("parent", parent)])["refs"]
        before = database_preimage(runtime)
        observed = runtime.evaluate({"node": nodes["selection"], "port": "value"})
        if selected:
            assert observed["value"] == {"kind": kind, "value": payload}
            assert type(observed["value"]["value"]) is type(payload)
        else:
            assert observed["error"]["code"] == "invalid_result"
        assert database_preimage(runtime) == before
        assert_occurrences(runtime, 0)
        assert sink.read_bytes() == b"sentinel\n"
        submitted = request(runtime, nodes["parent"], "deliberate-gated-run")
        receipt = runtime.invoke(submitted)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        body = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert body["status"] == "succeeded" and body["outputs"] == {}
        assert_sql_execution(runtime, receipt, body)
        assert_occurrences(runtime, 2 if selected else 1, 1 if selected else 0)
        slots = sql_rows(runtime, "SELECT parent,edge,iteration,child FROM slots")
        if selected:
            assert slots[0][:3] == (receipt["refs"]["execution"]["object"], "allow", 0)
            child_ref = {**receipt["refs"]["execution"], "object": slots[0][3]}
            child = runtime.inspect(child_ref)["body"]
            assert child["status"] == "succeeded" and child["outputs"] == {}
            assert child["target"] == {
                "node": runtime.inspect(nodes["parent"])["body"]["children"]["sink"], "port": "run"}
            assert_sql_execution(runtime, {"refs": {"execution": child_ref}}, child)
        expected_bytes = b"sentinel\nallowed\n" if selected else b"sentinel\n"
        assert sink.read_bytes() == expected_bytes
        before = database_preimage(runtime)
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
        assert runtime.invoke(submitted) == receipt
        assert sql_rows(runtime, "SELECT parent,edge,iteration,child FROM slots") == slots
        assert database_preimage(runtime) == before
        assert_occurrences(runtime, 2 if selected else 1, 1 if selected else 0)
        assert sink.read_bytes() == expected_bytes


def test_boolean_gate_interface_preserves_prior_consumers_and_rejects_old_hosts(tmp_path):
    previous = "7c1edc98da1fc136bb5cba3ecbe0ab5bdb90d8a375cd3cbafbd79aaf20408d51"
    with open_workspace(tmp_path / "workspace") as runtime:
        described = runtime.describe()
        assert described["interface_sha256"] == INTERFACE_SHA256
        assert INTERFACE_SHA256 != previous
        assert require_capabilities(runtime, previous, ["definition.put"]) == described
        assert require_capabilities(runtime, INTERFACE_SHA256, ["definition.put"]) == described
        before = database_preimage(runtime)
        old_host = SimpleNamespace(describe=lambda: {**described, "interface_sha256": previous})
        with pytest.raises(ApiError) as failure:
            require_capabilities(old_host, INTERFACE_SHA256, ["definition.put"])
        assert failure.value.error["code"] == "invalid_version"
        assert database_preimage(runtime) == before
        assert_occurrences(runtime, 0)


@pytest.mark.parametrize("gate_child,equals", [("contains", True), ("encode", "true")])
def test_current_equality_gate_requires_a_separate_parent_run(tmp_path, gate_child, equals):
    # Both contracts are explicit: the string gate also exercises today's encoder
    # composition. It does not stand in for the required boolean gate scenario.
    workspace, sink = tmp_path / "workspace", tmp_path / "gated.bin"
    with predicate_calls() as calls:
        with open_workspace(workspace) as runtime:
            root, declarations, _ = publish_leaves(runtime)
            output = sink_definition(runtime, root, value_input=False)
            children = [add("text", declarations["text"], initial={"text": "draft READY"})["child"],
                        add("needle", declarations["text"], initial={"text": "READY"})["child"],
                        add("contains", declarations["contains"])["child"],
                        add("sink", output, {"sink": str(sink)})["child"]]
            bindings = [binding(("text", "value"), ("contains", "input"))["binding"],
                        binding(("needle", "value"), ("contains", "needle"))["binding"]]
            if gate_child == "encode":
                children.append(add("encode", declarations["encode"])["child"])
                bindings.append(binding(("contains", "value"), ("encode", "input"))["binding"])
            parent = put(runtime, {"ports": [port("run", "in", action=True)],
                "defaults": {}, "state": EMPTY_STATE,
                "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                "implementation": {"kind": "composition", "children": children,
                    "bindings": bindings, "exposed": {}, "actions": [{"edge": "allow",
                        "source": {"child": "$entry", "port": "run"},
                        "target": {"child": "sink", "port": "run"}, "gate": {
                            "source": {"child": gate_child, "port": "value"}, "equals": equals}}]}})
            node = edit(runtime, root, [add("guarded", parent)])["refs"]["guarded"]
            refs = runtime.inspect(node)["body"]["children"]
            assert_occurrences(runtime, 0)
            before = database_preimage(runtime)
            assert runtime.evaluate({"node": refs["contains"], "port": "value"})["value"] == {
                "kind": "json", "value": True}
            assert database_preimage(runtime) == before and not sink.exists()
            retained_request = request(runtime, refs["contains"], "retain-before-effect")
            retained = runtime.invoke(retained_request)
            assert retained["error"] is None
            historical = saved(runtime, retained)
            historical_body = runtime.inspect(retained["refs"]["execution"])["body"]
            assert historical["value"] == {"kind": "json", "value": True}
            consumed_text(runtime, historical_body["inputs"]["input"], "draft READY",
                [state_source(refs["text"], "s0"), definition_source(declarations["text"])])
            consumed_text(runtime, historical_body["inputs"]["needle"], "READY",
                [state_source(refs["needle"], "s0"), definition_source(declarations["text"])])
            assert_occurrences(runtime, 1)
            assert not sink.exists()
            deliberate = request(runtime, node, "deliberate-parent")
            allowed = runtime.invoke(deliberate)
            assert allowed["error"] is None
            assert runtime.inspect(allowed["refs"]["execution"])["body"]["status"] == "succeeded"
            assert_occurrences(runtime, 3, 1)
            slots = sql_rows(runtime, "SELECT parent,edge,iteration,child FROM slots")
            assert len(slots) == 1
            assert slots[0][:3] == (allowed["refs"]["execution"]["object"], "allow", 0)
            child_ref = {**refs["sink"], "object": slots[0][3]}
            child = runtime.inspect(child_ref)["body"]
            assert child["target"] == {"node": refs["sink"], "port": "run"}
            assert child["parent"] == {"execution": allowed["refs"]["execution"], "edge": "allow", "iteration": 0}
            assert child["status"] == "succeeded" and child["inputs"] == {} and child["outputs"] == {}
            assert sink.read_bytes() == b"allowed\n"
            later_revision = set_text(runtime, refs["text"], "draft pending")
            before = database_preimage(runtime)
            decision = runtime.evaluate({"node": refs["contains"], "port": "value"})
            assert decision["value"] == {"kind": "json", "value": False}
            assert state_source(refs["text"], later_revision) in decision["sources"]
            assert saved(runtime, retained) == historical
            assert database_preimage(runtime) == before
            later_request = request(runtime, refs["contains"], "retain-after-edit")
            later = runtime.invoke(later_request)
            assert later["error"] is None
            later_output = saved(runtime, later)
            later_body = runtime.inspect(later["refs"]["execution"])["body"]
            assert later_output["value"] == {"kind": "json", "value": False}
            consumed_text(runtime, later_body["inputs"]["input"], "draft pending",
                [state_source(refs["text"], later_revision), definition_source(declarations["text"])])
            consumed_text(runtime, later_body["inputs"]["needle"], "READY",
                [state_source(refs["needle"], "s0"), definition_source(declarations["text"])])
            assert_sql_execution(runtime, later, later_body)
            denied_request = request(runtime, node, "new-deliberate-parent")
            denied = runtime.invoke(denied_request)
            denied_body = runtime.inspect(denied["refs"]["execution"])["body"]
            assert denied["error"] is None and denied_body["status"] == "succeeded"
            assert denied_body["outputs"] == {}
            assert_occurrences(runtime, 5, 1)
            assert sql_rows(runtime, "SELECT parent,edge,iteration,child FROM slots") == slots
            assert sink.read_bytes() == b"allowed\n"
            assert_sql_execution(runtime, retained, historical_body)
            before, evaluated = database_preimage(runtime), calls[0]
        with open_workspace(workspace) as runtime:
            assert saved(runtime, retained) == historical
            assert saved(runtime, later) == later_output
            assert_sql_execution(runtime, retained, historical_body)
            assert_sql_execution(runtime, later, later_body)
            for original_request, receipt in ((retained_request, retained), (later_request, later),
                                               (deliberate, allowed), (denied_request, denied)):
                assert runtime.invoke(original_request) == receipt
            conflict = deepcopy(deliberate)
            conflict["args"]["target"]["node"] = refs["sink"]
            assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
            assert calls == [evaluated] and database_preimage(runtime) == before
            assert_occurrences(runtime, 5, 1)
            assert sink.read_bytes() == b"allowed\n"
