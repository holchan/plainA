"""Literal choice oracles and real installed Runtime capture/recovery boundaries."""

from contextlib import closing
from copy import deepcopy
from decimal import Decimal
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import uuid

import pytest

from plaina import json_choice, math_nodes, node_library
from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
BUDGET = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MESSAGE = "JSON value choice rejected the request"
REVIEW = {"prompt": "Review", "options": {"temperature": -0.0}}
HOLD = {"prompt": "Hold", "options": {"temperature": 1}}
REVIEW_TEXT = '{"prompt":"Review","options":{"temperature":-0.0}}'
HOLD_TEXT = '{"prompt":"Hold","options":{"temperature":1}}'


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Require actual installed candidate bytes, independently of wheel RECORD."""
    modules = (json_choice, math_nodes, node_library, importlib.import_module("plaina.text"))
    for module in modules:
        path = Path(module.__file__).resolve()
        assert not path.is_relative_to(ROOT / "src"), "Run with an isolated installed wheel on PYTHONPATH"
        assert path.read_bytes() == (ROOT / "src" / "plaina" / path.name).read_bytes()
    with open_workspace(tmp_path_factory.mktemp("choice-provenance") / "workspace") as runtime:
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None
        wheel = os.environ.get("PLAINA_CHOICE_WHEEL")
        if wheel:
            assert artifact == hashlib.sha256(Path(wheel).read_bytes()).hexdigest()
        evidence = {"artifact_sha256": artifact, "modules": {
            module.__name__: {"path": module.__file__,
                "sha256": hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()}
            for module in modules}}
        (tmp_path_factory.getbasetemp() / "choice-provenance.json").write_text(
            json.dumps(evidence, indent=2), encoding="utf-8")


def tagged(value):
    return {"kind": "json", "value": value}


def command(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None
    return receipt


def publish_code(runtime, root, module=None, *, name=None, content=None):
    data = Path(module.__file__).read_bytes() if module else content
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": name or Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}, file, data


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": edits})["refs"]


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def set_state(runtime, node, value):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": value})


def submit_args(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": inputs or {}, "parent": None}


def output_request(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def database_image(runtime):
    """Every schema/table/cell through an independent SQLite connection."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return tuple(db.iterdump())


def execution_rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT * FROM executions").fetchall()


def table_preimage(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        names = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {name: db.execute('SELECT * FROM "' + name + '"').fetchall() for name in names}


def preserve_preimage(runtime, before):
    after = table_preimage(runtime)
    # Authored edits replace current cells; original evidence remains immutable.
    for name in ("revisions", "code", "source_bodies", "source_captures", "receipts"):
        assert all(row in after[name] for row in before[name]), name


def assert_source_bytes(runtime, records):
    for code, file, data in records.values():
        metadata = runtime.inspect(file)["body"]
        assert (runtime.workspace.path / ".plaina" / "files" / metadata["path"]).read_bytes() == data
        capture = runtime.read({"kind": "capture", "capture": code["source"]})
        assert capture["value"] == {"kind": "text", "value": data.decode("utf-8")}
        assert capture["sources"][0]["revision"] == runtime.inspect(code["source"])["revision"]
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            retained, = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                (code["sha256"], code["artifact_sha256"])).fetchone()
            assert retained == data


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Chosen requests"})["refs"]["composition"]
        captured, _, _ = publish_code(runtime, root, json_choice)
        yield runtime, root, captured


class IntSubclass(int):
    pass


class StringSubclass(str):
    pass


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


@pytest.mark.parametrize("condition,yes,no,expected", [
    (True, {"prompt": "Review", "temperature": 0}, None, {"prompt": "Review", "temperature": 0}),
    (False, {"prompt": "Review", "temperature": 0}, None, None),
    (False, None, False, False), (True, None, True, None),
    (True, True, False, True), (False, False, True, True),
    (True, 0, 1.0, 0), (False, 0, 1.0, 1.0),
    (True, -(2**200), 1, -1606938044258990275541962092341162602522202993782792835301376),
    (True, -0.0, 0.0, -0.0), (False, -0.0, 0.0, 0.0),
    (True, "", "other", ""),
    (False, "other", "line\r\n\0\U0001f680", "line\r\n\0\U0001f680"),
    (True, [], {}, []), (False, [], {}, {}),
    (True, [None, False, 0, 1.0, -0.0], None, [None, False, 0, 1.0, -0.0]),
    (False, None, {"kind": "ref", "value": {"object": "absent", "workspace": "unresolved"}},
     {"kind": "ref", "value": {"object": "absent", "workspace": "unresolved"}}),
])
def test_complete_literal_values_types_and_signs(condition, yes, no, expected):
    before = encode_json([yes, no])
    result = json_choice.choose_value(condition, yes, no)
    assert type(result) is type(expected)
    assert encode_json(result) == encode_json(expected)
    if type(result) is float:
        assert math.copysign(1, result) == math.copysign(1, expected)
    assert encode_json([yes, no]) == before


def test_duplicate_nested_members_and_caller_result_detachment():
    shared = {"items": [None, False, 0, 0.0, -0.0, {"n": 1}]}
    yes = {"first": shared, "second": shared}
    no = [shared, shared]
    before = encode_json([yes, no])
    result = json_choice.choose_value(True, yes, no)
    assert result == {"first": {"items": [None, False, 0, 0.0, -0.0, {"n": 1}]},
                      "second": {"items": [None, False, 0, 0.0, -0.0, {"n": 1}]}}
    scalars = result["second"]["items"]
    assert [type(value) for value in scalars] == [type(None), bool, int, float, float, dict]
    assert math.copysign(1, scalars[3]) == 1 and math.copysign(1, scalars[4]) == -1
    result["first"]["items"][-1]["n"] = 7
    assert result["second"]["items"][-1] == {"n": 1}
    assert encode_json([yes, no]) == before
    shared["items"].append("caller edit")
    assert result["second"]["items"] == [None, False, 0, 0.0, -0.0, {"n": 1}]


def assert_refusal(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


@pytest.mark.parametrize("condition", [0, 1, -1, 0.0, 1.0, "true", "false", "", None,
    [], {}, IntSubclass(1), StringSubclass("true")])
def test_condition_requires_builtin_bool(condition):
    assert_refusal(lambda: json_choice.choose_value(condition, "yes", "no"), "invalid_command")


@pytest.mark.parametrize("invalid,code", [
    (b"private-data", "invalid_command"), ((1, 2), "invalid_command"),
    (Decimal("3.5"), "invalid_command"), (IntSubclass(1), "invalid_command"),
    (StringSubclass("private-data"), "invalid_command"), (ListSubclass([]), "invalid_command"),
    (DictSubclass({}), "invalid_command"), ({1: "private-data"}, "invalid_command"),
    (float("nan"), "invalid_command"), (float("inf"), "invalid_command"),
    ("\ud800", "invalid_utf8"), ("\udfff", "invalid_utf8"),
    ("x" * 65536, "size_limit"), (10**5000, "size_limit"),
], ids=lambda value: type(value).__name__)
def test_invalid_later_unchosen_values_refuse_without_payload(invalid, code):
    assert_refusal(lambda: json_choice.choose_value(True, {"prompt": "Review"},
        [None, {"later": invalid}]), code)
    assert_refusal(lambda: json_choice.choose_value(False, [None, {"later": invalid}], False), code)


def test_cycles_and_aggregate_budgets_include_both_branches():
    cyclic = [None]
    cyclic.append(cyclic)
    assert_refusal(lambda: json_choice.choose_value(True, 1, cyclic), "invalid_command")
    for yes, no in (("a" * 33000, "b" * 33000), ([0] * 8192, [1] * 8192)):
        encode_json(yes, limits=BUDGET)
        encode_json(no, limits=BUDGET)
        assert_refusal(lambda: json_choice.choose_value(True, yes, no), "size_limit")


def test_inclusive_request_and_complete_tagged_output_limits():
    # Independent compact wire lengths include the whole request envelope.
    overhead = len(b'{"condition":true,"when_true":"","when_false":null}')
    payload = "x" * (65536 - overhead)
    assert len(encode_json({"condition": True, "when_true": payload, "when_false": None})) == 65536
    assert json_choice.choose_value(True, payload, None) == payload
    assert_refusal(lambda: json_choice.choose_value(True, payload + "x", None), "size_limit")
    nested = 0
    for _ in range(15):
        nested = [nested]
    assert json_choice.choose_value(True, nested, None) == nested
    assert_refusal(lambda: json_choice.choose_value(True, [nested], None), "size_limit")
    # Root + three keys + bool + false/null + selected list = 7 occurrences.
    many = [0] * (16384 - 7)
    assert json_choice.choose_value(False, None, many) == many
    assert_refusal(lambda: json_choice.choose_value(False, None, many + [0]), "size_limit")
    # The request envelope dominates these output budgets. Exercise the same
    # output serializer directly at otherwise unreachable tagged-output edges.
    output_payload = "y" * (65536 - len(b'{"kind":"json","value":""}'))
    assert json_choice._copy(tagged(output_payload)) == tagged(output_payload)
    assert_refusal(lambda: json_choice._copy(tagged(output_payload + "y")), "size_limit")
    exact_values = tagged([0] * (16384 - 5))
    assert json_choice._copy(exact_values) == exact_values
    assert_refusal(lambda: json_choice._copy(tagged([0] * (16384 - 4))), "size_limit")
    assert json_choice._copy(tagged(nested)) == tagged(nested)
    assert_refusal(lambda: json_choice._copy(tagged([nested])), "size_limit")
    validate_record("Observation", {"value": tagged(payload), "sources": []})


def test_declaration_compatibility_detachment_and_named_entrypoint():
    code = {"source": {"workspace": "absent", "object": "unread"},
            "sha256": "1" * 64, "artifact_sha256": "2" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = json_choice.choice_definition(code)
    boolean = math_nodes.math_definition(code, "greater_equal")["ports"][-1]["type"]
    generic = node_library.node_definition(code, "decode_json")["ports"][-1]["type"]
    assert body["ports"] == [
        {"id": name, "direction": "in", "type": schema, "cardinality": "one", "mode": "value"}
        for name, schema in (("condition", boolean), ("when_true", generic), ("when_false", generic))
    ] + [{"id": "run", "direction": "in", "type": {"type": "null"}, "cardinality": "one", "mode": "action"},
         {"id": "value", "direction": "out", "type": generic, "cardinality": "one", "mode": "value"}]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_choose"}}
    body["ports"][1]["type"]["properties"]["kind"]["const"] = "changed"
    assert body["ports"][2]["type"] == generic
    assert body["ports"][-1]["type"] == generic
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert code == original
    assert json_choice.choice_definition(code)["ports"][1]["type"] == generic


def test_retained_entrypoint_detaches_output_and_preserves_complete_observations():
    inputs = {
        "condition": {"value": tagged(True), "sources": []},
        "when_true": {"value": tagged({"nested": [False, 0, 1.0, -0.0]}), "sources": []},
        "when_false": {"value": tagged({"unused": [None]}), "sources": []}}
    before = encode_json(inputs)
    result = json_choice.execute_choose(None, inputs)
    assert encode_json(result) == b'{"value":{"kind":"json","value":{"nested":[false,0,1.0,-0.0]}}}'
    result["value"]["value"]["nested"].append(9)
    assert encode_json(inputs) == before
    inputs["when_true"]["value"]["value"]["nested"].append(8)
    assert result["value"]["value"]["nested"] == [False, 0, 1.0, -0.0, 9]


@pytest.mark.parametrize("condition,yes,no,expected", [
    (False, {"prompt": "Review"}, None, None),
    (False, None, False, False),
    (True, [None, False, 0, 0.0, -0.0, 1.0, "\r\n\0\U0001f680", {}, []], None,
     [None, False, 0, 0.0, -0.0, 1.0, "\r\n\0\U0001f680", {}, []]),
    (False, None, {"kind": "ref", "value": {"workspace": "absent", "object": "unread"}},
     {"kind": "ref", "value": {"object": "unread", "workspace": "absent"}}),
])
def test_retained_null_false_scalar_types_and_opaque_references(host, condition, yes, no, expected):
    runtime, root, captured = host
    before = database_image(runtime)
    body = json_choice.choice_definition(captured)
    assert database_image(runtime) == before and execution_rows(runtime) == []
    definition = put(runtime, body)
    node = edit(runtime, root, [add("choice", definition)])["choice"]
    inputs = {"condition": tagged(condition), "when_true": tagged(yes), "when_false": tagged(no)}
    receipt = command(runtime, "execution.submit", submit_args(runtime, node, inputs))
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded" and execution["error"] is None
    assert execution["inputs"] == {name: {"value": value, "sources": []} for name, value in inputs.items()}
    output = runtime.read(output_request(receipt))
    assert encode_json(output["value"]) == encode_json(tagged(expected))
    assert output["sources"] == [{"kind": "definition", **definition}]
    assert execution["outputs"] == {"value": output}
    assert len(execution_rows(runtime)) == 1


def build_workflow(runtime, root, sink_path):
    records = {name: publish_code(runtime, root, module) for name, module in (
        ("choice", json_choice), ("math", math_nodes), ("library", node_library),
        ("text", importlib.import_module("plaina.text")))}
    definitions = {
        "text": put(runtime, text_definition(records["text"][0])),
        "choice": put(runtime, json_choice.choice_definition(records["choice"][0])),
        "compare": put(runtime, math_nodes.math_definition(records["math"][0], "greater_equal")),
        **{name: put(runtime, node_library.node_definition(records["library"][0], operation))
           for name, operation in (("decode", "decode_json"), ("select", "select"), ("encode", "encode_json"))}}
    records["number"] = publish_code(runtime, root, name="number.py", content=b'''
def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observation["value"]["value"]["number"]},
                      "sources": observation["sources"]}}
''')
    numeric = math_nodes.math_definition(records["number"][0], "add")
    numeric["ports"] = numeric["ports"][:1] + numeric["ports"][-1:]
    numeric["state"] = {"schema": {"type": "object", "required": ["number"],
        "additionalProperties": False, "properties": {"number": {"type": "number"}}},
        "initial": {"number": 0}}
    numeric["implementation"]["code"]["entrypoint"] = "execute"
    definitions["number"] = put(runtime, numeric)
    records["sink"] = publish_code(runtime, root, name="sink.py", content=b'''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''')
    sink = node_library.node_definition(records["sink"][0], "encode_json")
    sink["ports"][0]["type"] = deepcopy(sink["ports"][-1]["type"])
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink["implementation"]["code"]["entrypoint"] = "execute"
    definitions["sink"] = put(runtime, sink)
    refs = edit(runtime, root, [
        add("number", definitions["number"], state={"number": 8}),
        add("compare", definitions["compare"], {"right": tagged(5)}),
        add("true_text", definitions["text"], state={"text": REVIEW_TEXT}),
        add("false_text", definitions["text"], state={"text": HOLD_TEXT}),
        add("true_decode", definitions["decode"]), add("false_decode", definitions["decode"]),
        add("choice", definitions["choice"]),
        add("select", definitions["select"], {"path": tagged(["prompt"])}),
        add("encode", definitions["encode"]), add("sink", definitions["sink"], {"sink": str(sink_path)}),
        wire("number", "compare", "left"), wire("compare", "choice", "condition"),
        wire("true_text", "true_decode"), wire("false_text", "false_decode"),
        wire("true_decode", "choice", "when_true"), wire("false_decode", "choice", "when_false"),
        wire("choice", "select"), wire("choice", "encode"), wire("encode", "sink")])
    return refs, definitions, records


def definition_source(definitions, name):
    return {"kind": "definition", **definitions[name]}


def state_source(runtime, node):
    return {"kind": "state", "ref": node,
            "revision": runtime.inspect(node)["body"]["state_revision"]}


def expected_inputs(runtime, refs, definitions, condition, yes, no):
    """Literal branch decisions, with independently inspected governing revisions."""
    return {
        "condition": {"value": tagged(condition), "sources": [state_source(runtime, refs["number"]),
            definition_source(definitions, "number"), definition_source(definitions, "compare")]},
        "when_true": {"value": tagged(yes), "sources": [state_source(runtime, refs["true_text"]),
            definition_source(definitions, "text"), definition_source(definitions, "decode")]},
        "when_false": {"value": tagged(no), "sources": [state_source(runtime, refs["false_text"]),
            definition_source(definitions, "text"), definition_source(definitions, "decode")]}}


def expected_output(inputs, definitions, value, *, retained=False):
    # Preview consumes declaration order. Persisted input maps use Runtime's
    # existing canonical key order: condition, when_false, when_true.
    first, second = ("when_false", "when_true") if retained else ("when_true", "when_false")
    sources = inputs["condition"]["sources"] + inputs[first]["sources"]
    sources += [inputs[second]["sources"][0], definition_source(definitions, "choice")]
    return {"value": tagged(value), "sources": sources}


def test_comparison_editable_branches_retention_reopen_and_inactive_sink(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.json"
    sink.write_bytes(b"scratch-preimage\n")
    saved_runs = []
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Compare and choose"})["refs"]["composition"]
        preimage = table_preimage(runtime)
        refs, definitions, records = build_workflow(runtime, root, sink)
        preserve_preimage(runtime, preimage)
        assert execution_rows(runtime) == []
        assert_source_bytes(runtime, records)
        args = submit_args(runtime, refs["choice"])
        scenarios = [
            (None, True, REVIEW, HOLD, REVIEW, "Review", '{"options":{"temperature":-0.0},"prompt":"Review"}'),
            (("number", {"number": 3}), False, REVIEW, HOLD, HOLD, "Hold", '{"options":{"temperature":1},"prompt":"Hold"}'),
            (("false_text", {"text": '{"prompt":"Later","options":{"temperature":0.5}}'}),
             False, REVIEW, {"prompt": "Later", "options": {"temperature": 0.5}},
             {"prompt": "Later", "options": {"temperature": 0.5}}, "Later",
             '{"options":{"temperature":0.5},"prompt":"Later"}'),
            (("true_text", {"text": '{"prompt":"Revised","options":{"temperature":0}}'}),
             False, {"prompt": "Revised", "options": {"temperature": 0}},
             {"prompt": "Later", "options": {"temperature": 0.5}},
             {"prompt": "Later", "options": {"temperature": 0.5}}, "Later",
             '{"options":{"temperature":0.5},"prompt":"Later"}'),
            (("number", {"number": 8}), True,
             {"prompt": "Revised", "options": {"temperature": 0}},
             {"prompt": "Later", "options": {"temperature": 0.5}},
             {"prompt": "Revised", "options": {"temperature": 0}}, "Revised",
             '{"options":{"temperature":0},"prompt":"Revised"}')]
        for index, (change, decision, yes, no, result, prompt, encoded) in enumerate(scenarios):
            if change:
                node, state = change
                old_revision = state_source(runtime, refs[node])
                previous = table_preimage(runtime)
                set_state(runtime, refs[node], state)
                assert state_source(runtime, refs[node]) != old_revision
                preserve_preimage(runtime, previous)
            inputs = expected_inputs(runtime, refs, definitions, decision, yes, no)
            expected = expected_output(inputs, definitions, result)
            before = database_image(runtime)
            for _ in range(2):
                assert runtime.evaluate({"node": refs["compare"], "port": "value"})["value"] == tagged(decision)
                assert runtime.evaluate({"node": refs["choice"], "port": "value"}) == expected
                assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged(prompt)
                assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {"kind": "text", "value": encoded}
            assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
            assert database_image(runtime) == before
            assert len(execution_rows(runtime)) == index
            assert sink.read_bytes() == b"scratch-preimage\n"
            identity = "choice-" + str(index)
            receipt = command(runtime, "execution.submit", args, identity)
            body = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert body["status"] == "succeeded" and body["error"] is None
            assert body["dispatch"] == "not_dispatched"
            assert body["target"] == {"node": refs["choice"], "port": "run"}
            assert body["definition"] == definitions["choice"]
            assert body["inputs"] == inputs
            retained = expected_output(inputs, definitions, result, retained=True)
            assert body["outputs"] == {"value": retained}
            assert runtime.read(output_request(receipt)) == retained
            if index == 0:
                assert math.copysign(1, body["outputs"]["value"]["value"]["value"]["options"]["temperature"]) == -1
            assert len(execution_rows(runtime)) == index + 1
            saved_runs.append((identity, receipt, body, retained))
        for name, definition in definitions.items():
            source_name = {"compare": "math", "decode": "library", "select": "library", "encode": "library"}.get(name, name)
            code = runtime.inspect(definition["ref"])["body"]["implementation"]["code"]
            entrypoint = {"choice": "execute_choose", "compare": "execute_greater_equal",
                "text": "plaina.text:text", "decode": "execute_decode_json", "select": "execute_select",
                "encode": "execute_encode_json", "number": "execute", "sink": "execute"}[name]
            assert code == {**records[source_name][0], "entrypoint": entrypoint}
        copy = runtime.read(output_request(saved_runs[0][1]))
        copy["value"]["value"]["options"]["temperature"] = 99
        assert runtime.read(output_request(saved_runs[0][1])) == saved_runs[0][3]
        assert_source_bytes(runtime, records)
        assert sink.read_bytes() == b"scratch-preimage\n"
    with open_workspace(workspace) as runtime:
        calls = []
        # Profile real calls without substituting Runtime, source reads or SQLite.
        def profile(frame, event, arg):
            if event == "call" and frame.f_code.co_name in {"_leaf", "load_leaf", "evaluate", "read"}:
                calls.append((frame.f_code.co_filename, frame.f_code.co_name))
        before = database_image(runtime)
        prior_profile = sys.getprofile()
        try:
            sys.setprofile(profile)
            for identity, receipt, body, expected in saved_runs:
                assert runtime.read(output_request(receipt)) == expected
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
                assert command(runtime, "execution.submit", args, identity) == receipt
            conflict = runtime.invoke({"id": "choice-0", "op": "execution.submit",
                "args": {**args, "inputs": {"condition": tagged(False)}}})
            assert conflict["error"]["code"] == "command_conflict"
        finally:
            sys.setprofile(prior_profile)
        assert not [call for call in calls if call[1] in {"_leaf", "load_leaf", "evaluate"}]
        assert not [call for call in calls if Path(call[0]).name == "sources.py"]
        assert database_image(runtime) == before
        assert len(execution_rows(runtime)) == 5
        assert sink.read_bytes() == b"scratch-preimage\n"
        assert_source_bytes(runtime, records)
        # Establish that the inactive connected sink is capable of a real effect.
        receipt = command(runtime, "execution.submit", submit_args(runtime, refs["sink"]), "deliberate-sink")
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink.read_bytes() == b'scratch-preimage\n{"options":{"temperature":0},"prompt":"Revised"}'
        assert len(execution_rows(runtime)) == 6


@pytest.mark.parametrize("inputs,error", [
    ({}, "missing_port"), ({"condition": tagged(True), "when_true": tagged(None)}, "missing_port"),
    ({"when_true": tagged(None), "when_false": tagged(False)}, "missing_port"),
    *[({"condition": tagged(value), "when_true": tagged(None), "when_false": tagged(False)}, "invalid_command")
      for value in (0, 1, "true", None)],
    ({"condition": {"kind": "text", "value": "true"}, "when_true": tagged(None), "when_false": tagged(False)}, "invalid_command"),
    ({"condition": tagged(True), "when_true": {"kind": "text", "value": "null"}, "when_false": tagged(False)}, "invalid_command"),
    ({"condition": tagged(True), "when_true": tagged(None), "when_false": {"value": False}}, "invalid_command"),
])
def test_real_pre_admission_refuses_missing_wrong_tags_and_nonboolean_condition(host, inputs, error):
    runtime, root, captured = host
    node = edit(runtime, root, [add("choice", put(runtime, json_choice.choice_definition(captured)))])["choice"]
    before = execution_rows(runtime)
    receipt = runtime.invoke({"id": "wrong-input", "op": "execution.submit",
        "args": submit_args(runtime, node, inputs)})
    assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
    assert receipt["error"]["code"] == error
    assert execution_rows(runtime) == before == []


@pytest.mark.parametrize("yes,no", [("a" * 33000, "b" * 33000), ([0] * 8192, [1] * 8192)],
                         ids=["aggregate-bytes", "aggregate-values"])
def test_admissible_leaf_budget_failure_is_accepted_failed_null_and_correctable(host, yes, no):
    runtime, root, captured = host
    node = edit(runtime, root, [add("choice", put(runtime, json_choice.choice_definition(captured)))])["choice"]
    inputs = {"condition": tagged(True), "when_true": tagged(yes), "when_false": tagged(no)}
    receipt = command(runtime, "execution.submit", submit_args(runtime, node, inputs), "aggregate-failure")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": "size_limit", "message": MESSAGE, "refs": [], "evidence": []}
    assert failed["inputs"] == {name: {"value": value, "sources": []} for name, value in inputs.items()}
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    corrected = {"condition": tagged(False), "when_true": tagged(None), "when_false": tagged(False)}
    recovered = command(runtime, "execution.submit", submit_args(runtime, node, corrected), "corrected-choice")
    assert runtime.read(output_request(recovered))["value"] == tagged(False)
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert reopened.read(output_request(recovered))["value"] == tagged(False)
        assert command(reopened, "execution.submit", submit_args(reopened, node, inputs), "aggregate-failure") == receipt
        assert len(execution_rows(reopened)) == 2


def test_dynamic_unchosen_failure_correction_and_duplicate_json_refusal(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink"
    sink.write_bytes(b"sink-preimage")
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Correct both branches"})["refs"]["composition"]
        refs, definitions, records = build_workflow(runtime, root, sink)
        # True condition still resolves the other Decode JSON, which rejects duplicates.
        set_state(runtime, refs["false_text"], {"text": '{"nested":{"x":1,"x":2}}'})
        before = database_image(runtime)
        assert runtime.evaluate({"node": refs["choice"], "port": "value"})["error"]["code"] == "duplicate_key"
        assert database_image(runtime) == before and execution_rows(runtime) == []
        refused = runtime.invoke({"id": "bad-unchosen-json", "op": "execution.submit",
            "args": submit_args(runtime, refs["choice"])})
        assert refused["disposition"] == "rejected" and execution_rows(runtime) == []
        # Valid individual JSON inputs, but their aggregate exceeds Choice's budget.
        set_state(runtime, refs["true_text"], {"text": json.dumps("a" * 33000)})
        set_state(runtime, refs["false_text"], {"text": json.dumps("b" * 33000)})
        before = database_image(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["choice"], "port": "value"})["error"] == {
                "code": "size_limit", "message": MESSAGE, "refs": [], "evidence": []}
        assert database_image(runtime) == before and execution_rows(runtime) == []
        args = submit_args(runtime, refs["choice"])
        receipt = command(runtime, "execution.submit", args, "dynamic-budget-failure")
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "size_limit"
        assert failed["inputs"] == expected_inputs(runtime, refs, definitions, True, "a" * 33000, "b" * 33000)
        set_state(runtime, refs["true_text"], {"text": REVIEW_TEXT})
        set_state(runtime, refs["false_text"], {"text": HOLD_TEXT})
        assert len(execution_rows(runtime)) == 1
        recovered = command(runtime, "execution.submit", args, "corrected-dynamic-choice")
        assert runtime.read(output_request(recovered))["value"] == tagged(REVIEW)
        assert_source_bytes(runtime, records)
        assert sink.read_bytes() == b"sink-preimage"
    with open_workspace(workspace) as runtime:
        before = database_image(runtime)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert command(runtime, "execution.submit", args, "dynamic-budget-failure") == receipt
        assert runtime.read(output_request(recovered))["value"] == tagged(REVIEW)
        assert database_image(runtime) == before and len(execution_rows(runtime)) == 2
        assert sink.read_bytes() == b"sink-preimage"


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_digest_and_artifact_refusals_remain_enforced(host, field, error):
    runtime, _, captured = host
    body = json_choice.choice_definition(captured)
    body["implementation"]["code"][field] = "b" * 64
    receipt = runtime.invoke({"id": "bad-choice-code", "op": "definition.put", "args": {"body": body}})
    assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
    assert execution_rows(runtime) == []
