"""Literal boolean oracles and installed-source, durable Runtime workflows."""

import base64
from collections import Counter
from contextlib import closing
from copy import deepcopy
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from urllib.parse import unquote, urlparse

import pytest

from plaina import logic_nodes, math_nodes, node_library
from plaina.api import ApiError, INTERFACE_SHA256, require_capabilities, validate_record
from plaina.logic_nodes import all_values, any_values, negate, logic_definition
from plaina.math_nodes import math_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_runtime import add, binding, command, edit, page, port, put, saved, submit


def tagged(value):
    return {"kind": "json", "value": value}


def observation(value, sources=None):
    return {"value": tagged(value), "sources": sources or []}


def error_record(code, message):
    return {"code": code, "message": message, "refs": [], "evidence": []}


# Literal answers: neither a helper nor a second reduction computes the oracle.
REDUCTIONS = [
    ([], True, False), ([False], False, False), ([True], True, True),
    ([False, False], False, False), ([False, True], False, True),
    ([True, False], False, True), ([True, True], True, True),
    ([True, False, True, False], False, True),
    ([True] * 1024, True, True), ([False] * 1024, False, False),
    ([True] * 1023 + [False], False, True),
    ([False] * 1023 + [True], False, True),
]


@pytest.mark.parametrize("values,and_answer,or_answer", REDUCTIONS)
def test_literal_reductions_and_unchanged_operands(values, and_answer, or_answer):
    before = values.copy()
    assert all_values(values) is and_answer
    assert any_values(values) is or_answer
    assert values == before
    for operation, expected in (("all", and_answer), ("any", or_answer)):
        inputs = {"values": observation([tagged(value) for value in values])}
        original = deepcopy(inputs)
        result = getattr(logic_nodes, "execute_" + operation)(None, inputs)
        assert result == {"value": tagged(expected)}
        assert type(result["value"]["value"]) is bool
        result["value"]["value"] = None
        assert inputs == original
        assert getattr(logic_nodes, "execute_" + operation)(None, inputs) == {"value": tagged(expected)}


@pytest.mark.parametrize("value,expected", [(False, True), (True, False)])
def test_literal_not(value, expected):
    assert negate(value) is expected
    inputs = {"input": observation(value)}
    before = deepcopy(inputs)
    result = logic_nodes.execute_not(None, inputs)
    assert result == {"value": tagged(expected)}
    result["value"]["value"] = "changed"
    assert inputs == before


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


class StrSubclass(str):
    pass


class DictSubclass(dict):
    pass


INVALID = [None, 0, 1, -1, 0.0, 1.0, "private-operand", "", [], {}, (),
           {True}, IntSubclass(1), StrSubclass("true"), ListSubclass([True]),
           iter([True]), float("nan"), float("inf")]


@pytest.mark.parametrize("invalid", INVALID)
def test_no_truthiness_or_subclasses_even_after_decisive_member(invalid):
    for function in (all_values, any_values):
        for decisive in (False, True):
            values = [decisive, invalid]
            with pytest.raises(ApiError) as failure:
                function(values)
            assert failure.value.error == error_record(
                "invalid_command", "Operand must be a built-in boolean")
            assert values[0] is decisive and values[1] is invalid
    with pytest.raises(ApiError) as failure:
        negate(invalid)
    assert failure.value.error == error_record(
        "invalid_command", "Operand must be a built-in boolean")


@pytest.mark.parametrize("invalid", [value for value in INVALID if type(value) is not list]
                         + [(True,), DictSubclass(), True, False])
def test_only_builtin_list_containers(invalid):
    for function in (all_values, any_values):
        with pytest.raises(ApiError) as failure:
            function(invalid)
        assert failure.value.error == error_record(
            "invalid_command", "Operands must be a built-in list")


@pytest.mark.parametrize("operation", ["all", "any"])
def test_one_over_count_bound_has_no_partial_decision(operation):
    values = [True] * 1025
    for operand, function in ((values, all_values if operation == "all" else any_values),
            ({"values": observation([tagged(True)] * 1025)},
             lambda inputs: getattr(logic_nodes, "execute_" + operation)(None, inputs))):
        before = deepcopy(operand)
        with pytest.raises(ApiError) as failure:
            function(operand)
        assert failure.value.error == error_record("size_limit", "Boolean operand count exceeds 1024")
        assert operand == before


@pytest.mark.parametrize("operation", ["all", "any", "not"])
@pytest.mark.parametrize("damage", ["map", "missing", "extra_port", "raw", "no_sources",
    "extra_observation", "sources", "bad_source", "tag", "extra_tag", "bare",
    "wrong_payload", "late_invalid", "late_null", "subclass", "nested_subclass", "surrogate", "depth", "bytes"])
def test_complete_leaf_envelopes_and_strict_codec(operation, damage):
    many = operation != "not"
    name = "values" if many else "input"
    item = observation([tagged(True)] if many else True)
    inputs = {name: item}
    if damage == "map": inputs = []
    elif damage == "missing": inputs = {}
    elif damage == "extra_port": inputs["private-operand"] = item
    elif damage == "raw": inputs[name] = tagged(True)
    elif damage == "no_sources": del item["sources"]
    elif damage == "extra_observation": item["extra"] = "private-operand"
    elif damage == "sources": item["sources"] = {}
    elif damage == "bad_source": item["sources"] = [{"kind": "state", "ref": {}, "revision": "s0"}]
    elif damage == "tag": item["value"]["kind"] = "text"
    elif damage == "extra_tag": item["value"]["extra"] = "private-operand"
    elif damage == "bare": item["value"] = True
    elif damage == "wrong_payload": item["value"]["value"] = True if many else [True]
    elif damage == "late_invalid": item["value"]["value"] = [tagged(False), tagged(0)] if many else 1
    elif damage == "late_null": item["value"]["value"] = [tagged(True), tagged(None)] if many else None
    elif damage == "subclass": inputs = DictSubclass(inputs)
    elif damage == "nested_subclass": item["value"]["value"] = ListSubclass([tagged(True)]) if many else IntSubclass(1)
    elif damage == "surrogate": item["sources"] = ["\ud800"]
    elif damage == "depth":
        value = True
        for _ in range(70): value = [value]
        item["value"]["value"] = value
    elif damage == "bytes": item["value"]["value"] = "x" * 1048576
    with pytest.raises(ApiError) as failure:
        getattr(logic_nodes, "execute_" + operation)(None, inputs)
    assert failure.value.error["code"] == (
        "invalid_utf8" if damage == "surrogate" else
        "size_limit" if damage in ("depth", "bytes") else "invalid_command")
    assert failure.value.error["refs"] == failure.value.error["evidence"] == []
    assert "private-operand" not in str(failure.value.error)


@pytest.mark.parametrize("operation", ["all", "any", "not"])
def test_declarations_detach_code_schemas_and_results(operation):
    code = {"source": {"workspace": "example", "object": "capture"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    before = deepcopy(code)
    body = logic_definition(code, operation)
    boolean = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
               "properties": {"kind": {"const": "json"}, "value": {"type": "boolean"}}}
    assert body["ports"] == [port("run", "in", action=True),
        port("input" if operation == "not" else "values", "in", boolean, many=operation != "not"),
        port("value", schema=boolean)]
    assert body["ports"][-1]["type"] == math_definition(code, "greater_equal")["ports"][-1]["type"]
    assert body["defaults"] == {}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_" + operation}}
    assert code == before
    pristine = deepcopy(body)
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][1]["type"]["properties"]["value"]["type"] = "number"
    assert code == before
    assert body["ports"][-1]["type"] == boolean
    assert logic_definition(code, operation) == pristine
    code["source"]["object"] = "caller-edit"
    assert pristine["implementation"]["code"]["source"]["object"] == "capture"


@pytest.mark.parametrize("operation", [None, 0, True, [], {}, "and", "or", "ALL", "sum", StrSubclass("all")])
def test_unknown_operations_are_payload_free(operation):
    with pytest.raises(ApiError) as failure:
        logic_definition({}, operation)
    assert failure.value.error == error_record("invalid_declaration", "Unsupported boolean operation")


def sql_image(runtime):
    """Independent, complete schema/table preimage, including receipt/event rows."""
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return tuple(database.iterdump())


def rows(runtime, table):
    assert table in ("executions", "slots", "receipts", "commands", "objects", "events")
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute('SELECT * FROM "' + table + '" ORDER BY 1').fetchall()


def capture_code(runtime, root, name, source):
    file = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": source.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    digest = hashlib.sha256(source).hexdigest()
    assert runtime.read({"kind": "capture", "capture": capture}) == {
        "value": {"kind": "text", "value": source.decode("utf-8")}, "sources": [{
            "kind": "capture", "ref": capture, "revision": digest,
            "sha256": digest, "encoding": "utf-8"}]}
    return {"source": capture, "sha256": digest,
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def installed_provenance(runtime):
    distribution = importlib.metadata.distribution("plaina")
    receipt = json.loads(distribution.read_text("direct_url.json"))
    digest = receipt["archive_info"]["hashes"]["sha256"]
    wheel_path = unquote(urlparse(receipt["url"]).path).lstrip("/")
    # Windows file URLs carry /C:/; POSIX paths retain their leading slash.
    if len(wheel_path) < 2 or wheel_path[1] != ":":
        wheel_path = "/" + wheel_path
    assert hashlib.sha256(Path(wheel_path).read_bytes()).hexdigest() == digest
    assert runtime.describe()["artifact_sha256"] == digest
    for module in (logic_nodes, math_nodes):
        data = Path(module.__file__).read_bytes()
        checkout = Path(__file__).resolve().parents[1] / "src" / "plaina" / Path(module.__file__).name
        assert Path(module.__file__).resolve() != checkout.resolve()
        assert data == checkout.read_bytes()
        record = next(entry for entry in distribution.files if str(entry) == "plaina/" + checkout.name)
        assert record.hash.mode == "sha256"
        assert record.hash.value == base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")


@pytest.fixture
def host(tmp_path):
    """Keep the WAL open between commands, closing every handle before reopen."""
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        installed_provenance(runtime)
        with closing(sqlite3.connect(runtime.workspace.database, autocommit=True)) as observer:
            with closing(observer.execute("PRAGMA journal_mode")) as cursor:
                assert cursor.fetchone() == ("wal",)
            assert not observer.in_transaction
            root = page(runtime)
            codes = {name: capture_code(runtime, root, name + "_nodes.py", Path(module.__file__).read_bytes())
                     for name, module in (("logic", logic_nodes), ("math", math_nodes))}
            yield runtime, root, codes, observer.close


def declare(code, ports, state=None, behavior="pure", effects=None):
    return {"ports": ports, "defaults": {},
        "state": state or {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": behavior, "effects": effects or []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute"}}}


PRODUCER = b'''def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": state["value"]["value"]["amount"]},
                      "sources": state["sources"]}}
'''
SINK = b'''from pathlib import Path
def execute(context, inputs):
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    with Path(settings["path"]).open("ab") as stream:
        stream.write(b"allowed\\n")
    return {}
'''


def decision_graph(host, sink_path):
    runtime, root, codes, _ = host
    definitions = {operation: put(runtime, logic_definition(codes["logic"], operation))
                   for operation in ("all", "any", "not")}
    definitions.update({operation: put(runtime, math_definition(codes["math"], operation))
                        for operation in ("greater_equal", "less_equal")})
    number = math_definition(codes["math"], "add")["ports"][-1]["type"]
    boolean = logic_definition(codes["logic"], "not")["ports"][-1]["type"]
    producer_code = capture_code(runtime, root, "amount.py", PRODUCER)
    definitions["amount"] = put(runtime, declare(producer_code, [port("value", schema=number)], state={
        "schema": {"type": "object", "required": ["amount"], "additionalProperties": False,
                   "properties": {"amount": {"type": "number"}}}, "initial": {"amount": 8}}))
    sink_code = capture_code(runtime, root, "sink.py", SINK)
    definitions["sink"] = put(runtime, declare(sink_code,
        [port("run", "in", action=True), port("input", "in", boolean)],
        behavior="explicit", effects=["local_commit"]))
    # Placement, connection insertion and consumption orders deliberately differ.
    refs = edit(runtime, root, [add("any", definitions["any"]), add("not", definitions["not"]),
        add("less_equal", definitions["less_equal"], {"right": tagged(10)}),
        add("amount", definitions["amount"]), add("all", definitions["all"]),
        add("greater_equal", definitions["greater_equal"], {"right": tagged(5)}),
        add("sink", definitions["sink"], {"path": str(sink_path)})])["refs"]
    assert rows(runtime, "executions") == rows(runtime, "slots") == []
    edit(runtime, root, [
        binding(("less_equal", "value"), ("all", "values"), 30),
        binding(("greater_equal", "value"), ("all", "values"), 10),
        binding(("greater_equal", "value"), ("all", "values"), 20),
        binding(("all", "value"), ("any", "values"), 30),
        binding(("less_equal", "value"), ("any", "values"), 20),
        binding(("greater_equal", "value"), ("any", "values"), 10),
        binding(("all", "value"), ("not", "input")),
        binding(("all", "value"), ("sink", "input")),
        binding(("amount", "value"), ("less_equal", "left")),
        binding(("amount", "value"), ("greater_equal", "left")),
    ])
    assert rows(runtime, "executions") == rows(runtime, "slots") == []
    return refs, definitions, {**codes, "amount": producer_code, "sink": sink_code}


def current(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def expected_decisions(refs, definitions, revision, all_value, not_value):
    base = [{"kind": "state", "ref": refs["amount"], "revision": revision},
            {"kind": "definition", **definitions["amount"]},
            {"kind": "definition", **definitions["greater_equal"]},
            {"kind": "definition", **definitions["less_equal"]}]
    all_sources = [*base, {"kind": "definition", **definitions["all"]}]
    return {"all": observation(all_value, all_sources),
            "any": observation(True, [*all_sources, {"kind": "definition", **definitions["any"]}]),
            "not": observation(not_value, [*all_sources, {"kind": "definition", **definitions["not"]}])}


def delegation_counter(runtime, monkeypatch, counts):
    original = runtime._leaf

    def load(code):
        function = original(code)  # Real retained bytes, digest verification and module loading.

        def evaluate(context, inputs):
            direct = context.execution is not None and runtime.inspect(
                context.execution)["body"]["target"]["node"] == context.instance
            counts[(code["sha256"], code["entrypoint"], direct)] += 1
            return function(context, inputs)

        return evaluate

    monkeypatch.setattr(runtime, "_leaf", load)


def test_installed_decisions_capture_exact_order_revisions_and_reopen(host, tmp_path, monkeypatch):
    runtime, root, _, close_observer = host
    sink_path = tmp_path / "sentinel.bin"
    sink_path.write_bytes(b"untouched\x00")
    refs, definitions, codes = decision_graph(host, sink_path)
    counts = Counter()
    delegation_counter(runtime, monkeypatch, counts)
    expected = expected_decisions(refs, definitions, "s0", True, False)
    preimage = sql_image(runtime)
    for _ in range(3):
        for operation in ("all", "any", "not"):
            assert current(runtime, refs[operation]) == expected[operation]
        assert current(runtime, refs["sink"])["error"]["code"] == "activation_required"
        assert sql_image(runtime) == preimage
        assert sink_path.read_bytes() == b"untouched\x00"
    receipts, originals, bodies, closures = {}, {}, {}, {}
    inputs = {
        "all": {"values": observation([tagged(True), tagged(True), tagged(True)], expected["all"]["sources"][:-1])},
        "any": {"values": observation([tagged(True), tagged(True), tagged(True)], expected["all"]["sources"])},
        "not": {"input": expected["all"]},
    }
    for index, operation in enumerate(("all", "any", "not"), 1):
        before = rows(runtime, "executions")
        receipts[operation] = submit(runtime, refs[operation], "original-" + operation)
        body = runtime.inspect(receipts[operation]["refs"]["execution"])["body"]
        assert body["status"] == "succeeded" and body["dispatch"] == "not_dispatched"
        assert body["definition"] == definitions[operation]
        assert body["target"] == {"node": refs[operation], "port": "run"}
        assert body["parent"] is None and body["inputs"] == inputs[operation]
        assert saved(runtime, receipts[operation]) == expected[operation]
        assert len(rows(runtime, "executions")) == index
        assert set(before).issubset(rows(runtime, "executions"))
        assert rows(runtime, "slots") == []
        originals[operation] = deepcopy(expected[operation])
        bodies[operation] = deepcopy(body)
        closures[operation] = runtime.inspect(body["closure"])["body"]
        captured = closures[operation]["nodes"][refs[operation]["object"]]
        assert captured["instance"]["definition"] == definitions[operation]
        assert captured["definition"]["implementation"]["code"] == {
            **codes["logic"], "entrypoint": "execute_" + operation}
        assert sink_path.read_bytes() == b"untouched\x00"
    # Detach both inspection results and saved outputs from canonical records.
    detached = saved(runtime, receipts["all"])
    detached["value"]["value"] = False
    detached["sources"].clear()
    assert saved(runtime, receipts["all"]) == originals["all"]
    command(runtime, "state.compare_set", {"instance": refs["amount"],
        "expected_revision": "s0", "value": {"amount": 12}})
    revision = runtime.inspect(refs["amount"])["body"]["state_revision"]
    assert revision != "s0"
    fresh_expected = expected_decisions(refs, definitions, revision, False, True)
    # After the change, ordered All is [true,true,false]; Any is [true,false,false].
    for operation in ("all", "any", "not"):
        assert current(runtime, refs[operation]) == fresh_expected[operation]
    before = sql_image(runtime)
    evaluations = counts.copy()
    for operation in ("all", "any", "not"):
        assert saved(runtime, receipts[operation]) == originals[operation]
        assert submit(runtime, refs[operation], "original-" + operation) == receipts[operation]
        assert runtime.inspect(receipts[operation]["refs"]["execution"])["body"] == bodies[operation]
    assert sql_image(runtime) == before and counts == evaluations
    workspace = runtime.workspace.path
    wal = Path(f"{runtime.workspace.database}-wal")
    assert wal.is_file()
    close_observer()
    runtime.close()
    assert not wal.exists()
    with open_workspace(workspace) as reopened:
        delegation_counter(reopened, monkeypatch, counts)
        before = sql_image(reopened)
        evaluations = counts.copy()
        for operation in ("all", "any", "not"):
            assert saved(reopened, receipts[operation]) == originals[operation]
            assert submit(reopened, refs[operation], "original-" + operation) == receipts[operation]
            assert reopened.inspect(receipts[operation]["refs"]["execution"])["body"] == bodies[operation]
            assert reopened.inspect(bodies[operation]["closure"])["body"] == closures[operation]
        for name, definition in definitions.items():
            actual = reopened.inspect(definition["ref"])["body"]["implementation"]["code"]
            expected_code = codes["logic" if name in ("all", "any", "not") else
                                  "math" if name in ("greater_equal", "less_equal") else name]
            assert actual == {**expected_code, "entrypoint": "execute_" + name if name in (
                "all", "any", "not", "greater_equal", "less_equal") else "execute"}
            assert reopened.read({"kind": "capture", "capture": actual["source"]})["sources"][0]["sha256"] == actual["sha256"]
            with closing(sqlite3.connect(reopened.workspace.database)) as database:
                stored = database.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                    (actual["sha256"], actual["artifact_sha256"])).fetchone()[0]
            assert stored == reopened.read({"kind": "capture", "capture": actual["source"]})["value"]["value"].encode("utf-8")
        conflict = reopened.invoke({"id": "original-all", "op": "execution.submit", "args": {
            **submission(reopened, refs["all"]), "inputs": {"values": tagged(False)}}})
        assert conflict["error"]["code"] == "command_conflict"
        assert sql_image(reopened) == before and counts == evaluations
        for operation in ("all", "any", "not"):
            receipt = submit(reopened, refs[operation], "revised-" + operation)
            assert saved(reopened, receipt) == fresh_expected[operation]
            body = reopened.inspect(receipt["refs"]["execution"])["body"]
            assert body["inputs"] == ({"input": fresh_expected["all"]} if operation == "not" else {
                "values": observation([tagged(True), tagged(True), tagged(False)] if operation == "all" else
                    [tagged(True), tagged(False), tagged(False)],
                    fresh_expected["all"]["sources"][:-1] if operation == "all" else fresh_expected["all"]["sources"])})
        assert len(rows(reopened, "executions")) == 6 and rows(reopened, "slots") == []
        assert counts[(codes["logic"]["sha256"], "execute_all", True)] == 2
        assert counts[(codes["logic"]["sha256"], "execute_any", True)] == 2
        assert counts[(codes["logic"]["sha256"], "execute_not", True)] == 2
        assert sink_path.read_bytes() == b"untouched\x00"


def submission(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": inputs or {}, "parent": None}


@pytest.mark.parametrize("operation,settings,expected", [
    ("all", {}, True), ("any", {}, False), ("not", {"input": tagged(False)}, True),
])
def test_empty_and_single_runtime_decisions(host, operation, settings, expected):
    runtime, root, codes, _ = host
    definition = put(runtime, logic_definition(codes["logic"], operation))
    node = edit(runtime, root, [add(operation, definition, settings)])["refs"][operation]
    before = sql_image(runtime)
    assert current(runtime, node) == observation(expected, [{"kind": "definition", **definition}])
    assert sql_image(runtime) == before
    receipt = submit(runtime, node, "capture-empty-or-single")
    assert saved(runtime, receipt)["value"] == tagged(expected)
    assert runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"] == (
        {"input": observation(False)} if operation == "not" else {"values": observation([])})


@pytest.mark.parametrize("operation,expected", [("all", True), ("any", False)])
def test_runtime_many_submission_is_not_a_larger_graph_or_an_alternate_abi(host, operation, expected):
    runtime, root, codes, _ = host
    definition = put(runtime, logic_definition(codes["logic"], operation))
    node = edit(runtime, root, [add(operation, definition)])["refs"][operation]
    args = submission(runtime, node, {"values": tagged([tagged(True)])})
    before = sql_image(runtime)
    refused = runtime.invoke({"id": "submitted-many", "op": "execution.submit", "args": args})
    assert refused["error"]["code"] == "unsupported_operation" and refused["refs"] == {}
    assert without_receipt_inserts(sql_image(runtime)) == without_receipt_inserts(before)
    assert rows(runtime, "executions") == rows(runtime, "slots") == []
    corrected = submit(runtime, node, "use-bindings-instead")
    assert saved(runtime, corrected)["value"] == tagged(expected)
    assert runtime.invoke({"id": "submitted-many", "op": "execution.submit", "args": args}) == refused


def without_receipt_inserts(image):
    return tuple(line for line in image if not line.startswith(
        ('INSERT INTO "commands"', 'INSERT INTO "receipts"')))


@pytest.mark.parametrize("settings,inputs,preview_code,submit_code", [
    ({}, {}, "missing_port", "missing_port"),
    ({"input": tagged(1)}, {"input": tagged(1)}, "invalid_result", "invalid_command"),
    ({"input": tagged(None)}, {"input": tagged(None)}, "invalid_result", "invalid_command"),
    ({"input": {"kind": "text", "value": "private-operand"}},
     {"input": {"kind": "text", "value": "private-operand"}}, "invalid_result", "invalid_command"),
    ({"input": True}, {"input": True}, "invalid_command", "invalid_command"),
    ({"input": {**tagged(True), "extra": "private-operand"}},
     {"input": {**tagged(True), "extra": "private-operand"}}, "invalid_command", "invalid_command"),
])
def test_runtime_not_refusals_leave_preview_preimages_and_recover(host, settings, inputs,
        preview_code, submit_code):
    runtime, root, codes, _ = host
    definition = put(runtime, logic_definition(codes["logic"], "not"))
    node = edit(runtime, root, [add("not", definition, settings)])["refs"]["not"]
    before = sql_image(runtime)
    command_count, receipt_count = len(rows(runtime, "commands")), len(rows(runtime, "receipts"))
    assert current(runtime, node)["error"]["code"] == preview_code
    assert sql_image(runtime) == before
    args = submission(runtime, node, inputs)
    receipt = runtime.invoke({"id": "bad-input", "op": "execution.submit", "args": args})
    assert receipt["error"]["code"] == submit_code and receipt["refs"] == {}
    assert "private-operand" not in str(receipt)
    assert without_receipt_inserts(sql_image(runtime)) == without_receipt_inserts(before)
    # Shape-invalid commands fail before reservation; well-shaped schema/missing
    # input refusals retain a command and rejected receipt. Neither is an execution.
    registered = (type(inputs.get("input")) is dict and set(inputs["input"]) == {"kind", "value"}) or not inputs
    assert len(rows(runtime, "commands")) == command_count + int(registered)
    assert len(rows(runtime, "receipts")) == receipt_count + int(registered)
    assert rows(runtime, "executions") == rows(runtime, "slots") == []
    edit(runtime, root, [{"kind": "settings", "child": "not", "settings": {"input": tagged(False)}}])
    fixed = submit(runtime, node, "corrected-input")
    assert saved(runtime, fixed)["value"] == tagged(True)
    replay = runtime.invoke({"id": "bad-input", "op": "execution.submit", "args": args})
    assert replay["error"] == receipt["error"]
    if registered:
        assert replay == receipt
        conflict = runtime.invoke({"id": "bad-input", "op": "execution.submit",
            "args": submission(runtime, node)})
        # If the original request had no inputs its replay is the same command.
        assert conflict == receipt if not inputs else conflict["error"]["code"] == "command_conflict"


@pytest.mark.parametrize("operation,first,invalid,corrected,expected", [
    ("all", False, 0, True, False), ("any", True, None, False, True),
    ("not", None, 1, False, True), ("not", None, None, True, False),
])
def test_false_boolean_producer_is_refused_before_acceptance_and_corrected_publicly(host,
        tmp_path, monkeypatch, operation, first, invalid, corrected, expected):
    runtime, root, codes, close_observer = host
    boolean = logic_definition(codes["logic"], "not")["ports"][-1]["type"]
    producer_code = capture_code(runtime, root, "boolean-producer.py", PRODUCER)
    producer = put(runtime, declare(producer_code, [port("value", schema=boolean)], state={
        "schema": {"type": "object", "required": ["amount"], "additionalProperties": False,
                   "properties": {"amount": {}}}, "initial": {"amount": corrected}}))
    logic = put(runtime, logic_definition(codes["logic"], operation))
    sink_code = capture_code(runtime, root, "boolean-sink.py", SINK)
    sink = put(runtime, declare(sink_code, [port("run", "in", action=True), port("input", "in", boolean)],
        behavior="explicit", effects=["local_commit"]))
    sink_path = tmp_path / "refusal-sink"
    sink_path.write_bytes(b"sentinel")
    refs = edit(runtime, root, [add("bad", producer), add("logic", logic),
        add("sink", sink, {"path": str(sink_path)}),
        binding(("bad", "value"), ("logic", "input" if operation == "not" else "values"), 20),
        binding(("logic", "value"), ("sink", "input"))])["refs"]
    if operation != "not":
        edit(runtime, root, [add("first", producer, initial={"amount": first}),
            binding(("first", "value"), ("logic", "values"), 10)])
    original = submit(runtime, refs["logic"], "original-valid")
    original_output = saved(runtime, original)
    original_body = runtime.inspect(original["refs"]["execution"])["body"]
    assert original_output["value"] == tagged(expected)
    command(runtime, "state.compare_set", {"instance": refs["bad"], "expected_revision": "s0",
        "value": {"amount": invalid}})
    before = sql_image(runtime)
    for _ in range(2):
        assert current(runtime, refs["logic"])["error"]["code"] == "invalid_result"
        assert sql_image(runtime) == before
    args = submission(runtime, refs["logic"])
    failed = runtime.invoke({"id": "invalid-producer", "op": "execution.submit", "args": args})
    assert failed["error"]["code"] == "invalid_result" and failed["refs"] == {}
    assert without_receipt_inserts(sql_image(runtime)) == without_receipt_inserts(before)
    assert len(rows(runtime, "executions")) == 1 and rows(runtime, "slots") == []
    rejected_preimage = rows(runtime, "receipts")
    state_revision = runtime.inspect(refs["bad"])["body"]["state_revision"]
    command(runtime, "state.compare_set", {"instance": refs["bad"], "expected_revision": state_revision,
        "value": {"amount": corrected}})
    counts = Counter()
    delegation_counter(runtime, monkeypatch, counts)
    evaluations = counts.copy()
    assert runtime.invoke({"id": "invalid-producer", "op": "execution.submit", "args": args}) == failed
    assert submit(runtime, refs["logic"], "original-valid") == original
    assert saved(runtime, original) == original_output
    assert counts == evaluations
    assert runtime.inspect(original["refs"]["execution"])["body"] == original_body
    recovered = submit(runtime, refs["logic"], "corrected-producer")
    assert saved(runtime, recovered)["value"] == tagged(expected)
    assert saved(runtime, recovered)["sources"] != original_output["sources"]
    assert set(rejected_preimage).issubset(rows(runtime, "receipts"))
    assert len(rows(runtime, "executions")) == 2 and rows(runtime, "slots") == []
    assert sink_path.read_bytes() == b"sentinel"
    workspace = runtime.workspace.path
    close_observer()
    runtime.close()
    with open_workspace(workspace) as reopened:
        delegation_counter(reopened, monkeypatch, counts)
        before = sql_image(reopened)
        evaluations = counts.copy()
        assert reopened.invoke({"id": "invalid-producer", "op": "execution.submit", "args": args}) == failed
        assert submit(reopened, refs["logic"], "original-valid") == original
        assert saved(reopened, original) == original_output
        assert saved(reopened, recovered)["value"] == tagged(expected)
        assert sql_image(reopened) == before and counts == evaluations
        assert sink_path.read_bytes() == b"sentinel"


@pytest.mark.parametrize("field,expected_code", [("sha256", "integrity_error"),
                                                 ("artifact_sha256", "invalid_version")])
def test_digest_and_installed_artifact_mismatch_refuse_publication_without_partial_definition(host,
        field, expected_code):
    runtime, _, codes, _ = host
    body = logic_definition(codes["logic"], "all")
    body["implementation"]["code"][field] = "f" * 64
    before = sql_image(runtime)
    args = {"body": body}
    refused = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": args})
    assert refused["error"]["code"] == expected_code and refused["refs"] == {}
    assert without_receipt_inserts(sql_image(runtime)) == without_receipt_inserts(before)
    corrected = put(runtime, logic_definition(codes["logic"], "all"))
    assert runtime.inspect(corrected["ref"])["body"]["implementation"]["code"] == {
        **codes["logic"], "entrypoint": "execute_all"}
    assert runtime.invoke({"id": "bad-code", "op": "definition.put", "args": args}) == refused
    conflict = runtime.invoke({"id": "bad-code", "op": "definition.put",
        "args": {"body": logic_definition(codes["logic"], "all")}})
    assert conflict["error"]["code"] == "command_conflict"
    assert rows(runtime, "executions") == rows(runtime, "slots") == []


def test_runtime_edge_limit_stays_distinct_from_helper_operand_limit(host):
    runtime, root, codes, _ = host
    leaf = put(runtime, logic_definition(codes["logic"], "all"))
    body = logic_definition(codes["logic"], "all")
    body["ports"] = [body["ports"][0], body["ports"][-1]]
    body["implementation"] = {"kind": "composition", "children": [
        {"key": key, "definition": leaf, "settings": {}} for key in ("source", "all")],
        "bindings": [binding(("source", "value"), ("all", "values"), order)["binding"]
                     for order in range(513)], "actions": [], "exposed": {
            "value": [{"source": {"child": "all", "port": "value"}, "read": "current", "gate": None}]}}
    refusal = runtime.invoke({"id": "too-many-edges", "op": "definition.put", "args": {"body": body}})
    assert refusal["error"]["code"] == "size_limit"
    body["implementation"]["bindings"].pop()
    definition = put(runtime, body)
    assert len(runtime.inspect(definition["ref"])["body"]["implementation"]["bindings"]) == 512
    assert rows(runtime, "executions") == rows(runtime, "slots") == []


def gate_composition(definitions, encoder=None, equals=True):
    """No exposed child result: a false route can finish with zero children."""
    keys = ["amount", "greater_equal", "less_equal", "all", "not", "sink"]
    children = [{"key": key, "definition": definitions[key], "settings": (
        {"right": tagged(5)} if key == "greater_equal" else
        {"right": tagged(10)} if key == "less_equal" else {})} for key in keys]
    bindings = [binding(("amount", "value"), (key, "left"))["binding"]
                for key in ("greater_equal", "less_equal")]
    bindings += [binding(("less_equal", "value"), ("all", "values"), 20)["binding"],
                 binding(("greater_equal", "value"), ("all", "values"), 10)["binding"],
                 binding(("all", "value"), ("not", "input"))["binding"],
                 binding(("all", "value"), ("sink", "input"))["binding"]]
    gate_source = "all"
    if encoder is not None:
        children.append({"key": "encode", "definition": encoder, "settings": {}})
        bindings.append(binding(("all", "value"), ("encode", "input"))["binding"])
        gate_source = "encode"
    return {"ports": [port("run", "in", action=True)], "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "composition", "children": children, "bindings": bindings,
            "actions": [{"edge": "allow", "source": {"child": "$entry", "port": "run"},
                "target": {"child": "sink", "port": "run"},
                "gate": {"source": {"child": gate_source, "port": "value"}, "equals": equals}}],
            "exposed": {}}}


@pytest.mark.parametrize("record", ["Gate", "ActionRoute", "Definition", "Command"])
@pytest.mark.parametrize("equals", [True, False, "true", "false", "", None, 0, 1, 0.0, 1.0,
                                  [], {}, [True], IntSubclass(1), StrSubclass("true")])
def test_equality_gate_schema_boundary_preserves_only_booleans_and_strings(record, equals):
    gate = {"source": {"child": "all", "port": "value"}, "equals": equals}
    route = {"edge": "allow", "source": {"child": "$entry", "port": "run"},
             "target": {"child": "sink", "port": "run"}, "gate": gate}
    body = {"ports": [port("run", "in", action=True)], "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "composition", "children": [], "bindings": [],
                           "actions": [route], "exposed": {}}}
    # Test the public schema boundaries separately from Runtime graph validation.
    value = {"Gate": gate, "ActionRoute": route, "Definition": body,
             "Command": {"id": "gate-publication", "op": "definition.put", "args": {"body": body}}}[record]
    before = deepcopy(value)
    if type(equals) in (bool, str):
        assert validate_record(record, value) == before
        assert type(gate["equals"]) is type(equals)
    else:
        with pytest.raises(ApiError) as failure:
            validate_record(record, value)
        assert failure.value.error == error_record("invalid_command", (
            "Only finite JSON values with string keys are supported" if type(equals) in (
                IntSubclass, StrSubclass) else "Invalid " + record + " record"))
    assert value == before


def test_typed_gate_capability_pin_preserves_existing_consumers(host):
    runtime, _, _, _ = host
    previous = "7c1edc98da1fc136bb5cba3ecbe0ab5bdb90d8a375cd3cbafbd79aaf20408d51"
    capabilities = runtime.describe()
    assert capabilities["interface_sha256"] == INTERFACE_SHA256
    assert capabilities["interface_sha256"] != previous
    assert require_capabilities(runtime, previous, ["definition.put"]) == capabilities
    string_only_host = SimpleNamespace(describe=lambda: {
        "interface_sha256": previous, "operations": ["definition.put"]})
    with pytest.raises(ApiError) as failure:
        require_capabilities(string_only_host, capabilities["interface_sha256"], ["definition.put"])
    assert failure.value.error == error_record("invalid_version", "Required interface pin does not match")


@pytest.mark.parametrize("typed_gate", [True, False], ids=["boolean-equals", "encoded-string-equals"])
def test_current_all_to_existing_equality_gate_effects(host, tmp_path, monkeypatch, typed_gate):
    runtime, root, _, close_observer = host
    sink_path = tmp_path / "gated-append"
    sink_path.write_bytes(b"")
    _, definitions, _ = decision_graph(host, sink_path)
    encoder = None
    if not typed_gate:
        encoder_code = capture_code(runtime, root, "node_library.py", Path(node_library.__file__).read_bytes())
        encoder_body = node_library.node_definition(encoder_code, "encode_json")
        # Ordinary narrower input declaration; installed encoder code is unedited.
        encoder_body["ports"][0]["type"] = logic_definition(encoder_code, "not")["ports"][-1]["type"]
        encoder = put(runtime, encoder_body)
    body = gate_composition(definitions, encoder, True if typed_gate else "true")
    publication = runtime.invoke({"id": "gate-definition", "op": "definition.put", "args": {"body": body}})
    assert publication["error"] is None, publication
    definition_ref = publication["refs"]["definition"]
    parent_definition = {"ref": definition_ref, "revision": runtime.inspect(definition_ref)["revision"]}
    parent = edit(runtime, root, [add("guarded", parent_definition)])["refs"]["guarded"]
    children = runtime.inspect(parent)["body"]["children"]
    # Put the real append target into the nested sink through public graph edits.
    edit(runtime, parent, [{"kind": "settings", "child": "sink", "settings": {"path": str(sink_path)}}])
    counts = Counter()
    delegation_counter(runtime, monkeypatch, counts)
    expected = expected_decisions(children, definitions, "s0", True, False)
    before = sql_image(runtime)
    assert sink_path.read_bytes() == b""
    for _ in range(2):
        assert current(runtime, children["all"]) == expected["all"]
        assert current(runtime, children["not"]) == expected["not"]
        assert sql_image(runtime) == before
        assert sink_path.read_bytes() == b""
    assert rows(runtime, "executions") == rows(runtime, "slots") == []
    original = submit(runtime, children["all"], "retain-allowed-decision")
    historical = saved(runtime, original)
    historical_body = runtime.inspect(original["refs"]["execution"])["body"]
    assert historical == expected["all"]
    assert historical_body["inputs"] == {"values": observation(
        [tagged(True), tagged(True)], expected["all"]["sources"][:-1])}
    assert len(rows(runtime, "executions")) == 1 and rows(runtime, "slots") == []
    assert sink_path.read_bytes() == b""
    allowed = submit(runtime, parent, "deliberate-allow")
    allowed_body = runtime.inspect(allowed["refs"]["execution"])["body"]
    assert allowed_body["status"] == "succeeded" and allowed_body["outputs"] == {}
    assert allowed_body["definition"] == runtime.inspect(parent)["body"]["definition"]
    assert len(rows(runtime, "executions")) == 3
    slots = rows(runtime, "slots")
    assert len(slots) == 1
    assert slots[0][:3] == (allowed["refs"]["execution"]["object"], "allow", 0)
    sink_execution = runtime.inspect(runtime.workspace.ref(slots[0][3]))["body"]
    assert sink_execution["target"] == {"node": children["sink"], "port": "run"}
    assert sink_execution["status"] == "succeeded" and sink_execution["dispatch"] == "observed"
    sink_sources = [*expected["all"]["sources"]]
    if encoder is not None:
        sink_sources.append({"kind": "definition", **encoder})
    assert sink_execution["inputs"] == {"input": observation(True, sink_sources)}
    assert sink_execution["parent"] == {
        "execution": allowed["refs"]["execution"], "edge": "allow", "iteration": 0}
    assert sink_path.read_bytes() == b"allowed\n"
    command(runtime, "state.compare_set", {"instance": children["amount"],
        "expected_revision": "s0", "value": {"amount": 12}})
    revision = runtime.inspect(children["amount"])["body"]["state_revision"]
    assert revision != "s0"
    revised = expected_decisions(children, definitions, revision, False, True)
    before = sql_image(runtime)
    assert current(runtime, children["all"]) == revised["all"]
    assert current(runtime, children["not"]) == revised["not"]
    assert saved(runtime, original) == historical
    assert sql_image(runtime) == before
    assert sink_path.read_bytes() == b"allowed\n"
    denied = submit(runtime, parent, "deliberate-deny")
    denied_body = runtime.inspect(denied["refs"]["execution"])["body"]
    assert denied_body["status"] == "succeeded" and denied_body["outputs"] == {}
    assert len(rows(runtime, "executions")) == 4 and rows(runtime, "slots") == slots
    assert sink_path.read_bytes() == b"allowed\n"
    workspace = runtime.workspace.path
    close_observer()
    runtime.close()
    with open_workspace(workspace) as reopened:
        delegation_counter(reopened, monkeypatch, counts)
        before = sql_image(reopened)
        evaluations = counts.copy()
        assert submit(reopened, children["all"], "retain-allowed-decision") == original
        assert submit(reopened, parent, "deliberate-allow") == allowed
        assert submit(reopened, parent, "deliberate-deny") == denied
        assert saved(reopened, original) == historical
        assert reopened.inspect(original["refs"]["execution"])["body"] == historical_body
        assert reopened.inspect(allowed["refs"]["execution"])["body"] == allowed_body
        assert reopened.inspect(denied["refs"]["execution"])["body"] == denied_body
        assert reopened.inspect(reopened.workspace.ref(slots[0][3]))["body"] == sink_execution
        assert sql_image(reopened) == before and counts == evaluations
        assert sink_path.read_bytes() == b"allowed\n"


def test_documented_installed_workflow_runs_in_a_fresh_process(tmp_path):
    guide = Path(__file__).resolve().parents[1] / "docs" / "logic-nodes.md"
    source = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    script = tmp_path / "decisions.py"
    script.write_text(source, encoding="utf-8")
    result = subprocess.run([sys.executable, "-B", str(script), str(tmp_path / "guide-workspace")],
        cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "True True False\nFalse True True\nTrue False\n"
