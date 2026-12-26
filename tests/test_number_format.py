"""Literal report oracles and installed FileStore/Runtime durability boundaries."""

from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal, ROUND_UP, localcontext
import hashlib
import importlib
import inspect
import json
from pathlib import Path
import sys
from textwrap import dedent
from uuid import uuid4

import pytest

from plaina import math_nodes, node_library, numeric_mean, value_adapters
from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
import plaina.number_format as reports
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore

ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)


def tag(value, kind="json"):
    return {"kind": kind, "value": value}


def observations(value=2.5, mode="fixed", precision=2):
    return {name: {"value": tag(item), "sources": []}
            for name, item in (("input", value), ("mode", mode), ("precision", precision))}


def execute(inputs):
    return reports.execute_format(None, inputs)


def refuses(function, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        function(value)
    assert caught.value.error == {"code": code, "message": "Number format rejected: " + code,
                                  "refs": [], "evidence": []}


@pytest.mark.parametrize("value,mode,precision,expected", [
    (2.5, "fixed", 0, "2"), (3.5, "fixed", 0, "4"), (1.25, "fixed", 1, "1.2"),
    (-0.0, "fixed", 2, "-0.00"), (1250, "scientific", 2, "1.25e+03"),
    (10**30 + 1, "fixed", 0, "1000000000000000000000000000001"),
    (2.675, "fixed", 2, "2.67"), (1.25, "scientific", 1, "1.2e+00"),
    (0, "scientific", 2, "0.00e+00"), (-0.0, "scientific", 0, "-0e+00"),
    (9995, "scientific", 2, "1.00e+04"), (9850, "scientific", 1, "9.8e+03"),
    (-7, "fixed", 3, "-7.000"), (5e-324, "scientific", 2, "4.94e-324"),
    (1.0, "fixed", 18, "1.000000000000000000"),
    (1234567890123456789, "scientific", 18, "1.234567890123456789e+18"),
])
def test_literal_numeric_reports(value, mode, precision, expected):
    assert reports.format_number(value, mode, precision) == expected
    inputs = observations(value, mode, precision)
    original = deepcopy(inputs)
    assert execute(inputs) == {"value": tag(expected, "text")}
    assert inputs == original


def test_exact_integer_scientific_rounding_ignores_binary_conversion_and_decimal_context():
    integer = 1234567890123456789
    assert format(float(integer), ".18e") == "1.234567890123456768e+18"
    with localcontext() as context:
        context.prec = 1
        context.rounding = ROUND_UP
        assert reports.format_number(integer, "scientific", 18) == "1.234567890123456789e+18"
        assert reports.format_number(1250, "scientific", 1) == "1.2e+03"


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


class StringSubclass(str):
    pass


def test_strict_numbers_modes_and_precision_reject_without_coercion():
    for value in (True, False, None, "private-value", [], {}, IntSubclass(2),
                  FloatSubclass(2.5), Decimal("2.5"), float("inf"), float("nan")):
        refuses(lambda item: reports.format_number(item, "fixed", 2), value)
    for mode in ("FIXED", "f", ".2f", "n", "private-mode", None, [], StringSubclass("fixed")):
        refuses(lambda item: reports.format_number(2, item, 2), mode)
    for precision in (-1, 19, (1 << 4096) - 1, True, 2.0, "2", None, IntSubclass(2)):
        refuses(lambda item: reports.format_number(2, "fixed", item), precision)
        refuses(execute, observations(precision=precision))
    for number in (1 << 4096, -(1 << 4096), 1 << 100000):
        refuses(lambda item: reports.format_number(item, "fixed", 0), number, "size_limit")
        refuses(execute, observations(number), "size_limit")
        refuses(lambda item: reports.format_number(2, "fixed", item), number, "size_limit")
        refuses(execute, observations(precision=number), "size_limit")
    # 4096 bits admitted exactly; all 1234 digits are preserved in fixed mode.
    integer = (1 << 4096) - 1
    assert reports.format_number(integer, "fixed", 18) == str(integer) + "." + "0" * 18
    assert reports.format_number(integer, "scientific", 2) == "1.04e+1233"
    assert reports.format_number(1.7976931348623157e308, "fixed", 0).endswith("858368")


def test_complete_combined_request_and_unused_data_are_validated_first():
    cycle = []
    cycle.append(cycle)
    for value, code in (({"unused": "\ud800"}, "invalid_utf8"),
                        ({"unused": float("inf")}, "invalid_command"),
                        (cycle, "invalid_command"), ({"unused": object()}, "invalid_command")):
        refuses(lambda mode: reports.format_number("private-value", mode, 2), value, code)
    # Combined request, not independently budgeted operands.
    request = {"value": 1, "mode": "", "precision": 2}
    request["mode"] = "x" * (65536 - len(encode_json(request, limits=LIMITS)))
    assert len(encode_json(request, limits=LIMITS)) == 65536
    refuses(lambda mode: reports.format_number(1, mode, 2), request["mode"])
    refuses(lambda mode: reports.format_number(1, mode, 2), request["mode"] + "x", "size_limit")
    # Close to both budgets; the complete envelope also counts toward bytes.
    refuses(lambda mode: reports.format_number(1, mode, 2), [0] * 32740)
    refuses(lambda mode: reports.format_number(1, mode, 2), [0] * 32762, "size_limit")
    nested = 0
    for _ in range(15):
        nested = [nested]
    refuses(lambda mode: reports.format_number(1, mode, 2), nested)
    refuses(lambda mode: reports.format_number(1, mode, 2), [nested], "size_limit")


def test_every_observation_and_source_is_validated_and_detached():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    inputs = observations()
    inputs["precision"]["sources"] = [source]
    source["revision"] += "x" * (65536 - len(encode_json(inputs, limits=LIMITS)))
    assert len(encode_json(inputs, limits=LIMITS)) == 65536
    original = deepcopy(inputs)
    result = execute(inputs)
    assert result == {"value": tag("2.50", "text")} and inputs == original
    result["value"]["value"] = "changed"
    assert execute(inputs) == {"value": tag("2.50", "text")}
    source["revision"] += "x"
    refuses(execute, inputs, "size_limit")
    for name in ("input", "mode", "precision"):
        for invalid, code in (({}, "invalid_command"), ("\ud800", "invalid_utf8"),
                              (float("nan"), "invalid_command"), ([0] * 32768, "size_limit")):
            inputs = observations(mode="private-mode")
            inputs[name]["sources"] = [source, invalid]
            # Use a small valid first Source so the later invalid Source decides.
            inputs[name]["sources"][0] = {**source, "revision": "r"}
            refuses(execute, inputs, code)
        inputs = observations()
        inputs[name]["value"] = tag("private-text", "text")
        refuses(execute, inputs)
        inputs = observations()
        del inputs[name]["sources"]
        refuses(execute, inputs)
    inputs = observations()
    inputs["unexpected"] = "\ud800"
    refuses(execute, inputs, "invalid_utf8")
    inputs = observations()
    inputs["input"]["sources"].append(inputs)
    refuses(execute, inputs)
    refuses(execute, {})
    refuses(execute, {**observations(), "unexpected": None})


def test_definition_reuses_exact_schemas_is_detached_and_does_not_resolve_sources():
    code = {"source": {"workspace": "absent", "object": "absent"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = reports.format_definition(code)
    validate_record("Definition", body)
    ports = {port["id"]: port for port in body["ports"]}
    assert len(ports) == len(body["ports"]) == 5
    assert ports["input"]["type"] == math_nodes.math_definition(code, "add")["ports"][-1]["type"]
    generic = node_library.node_definition(code, "encode_json")["ports"][0]["type"]
    assert ports["mode"]["type"] == ports["precision"]["type"] == generic
    assert ports["value"]["type"] == text_definition(code)["ports"][0]["type"]
    assert all(port["cardinality"] == "one" and port["mode"] == "value"
               for name, port in ports.items() if name != "run")
    assert ports["run"] == {"id": "run", "direction": "in", "type": {"type": "null"},
                            "cardinality": "one", "mode": "action"}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_format"}
    untouched = deepcopy(body)
    ports["mode"]["type"]["properties"]["kind"]["const"] = "changed"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert reports.format_definition(code) == untouched and code == original
    for invalid in (None, {}, {**code, "sha256": "bad"}, {**code, "extra": None}):
        refuses(reports.format_definition, invalid)


def command(runtime, operation, args, identity=None):
    result = runtime.invoke({"id": identity or uuid4().hex, "op": operation, "args": args})
    assert result["error"] is None, result
    return result["refs"]


def publish(runtime, root, module, factory, name):
    assert isinstance(runtime.sources, FileStore)
    data = Path(module.__file__).read_bytes()
    assert data == (ROOT / "src/plaina" / Path(module.__file__).name).read_bytes()
    assert not Path(module.__file__).resolve().is_relative_to(ROOT / "src")
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact, "Use an isolated installed candidate wheel"
    file = command(runtime, "file.create", {"owner": root, "relative_path": name + "-" + Path(module.__file__).name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["file"]
    capture = command(runtime, "source.capture", {"file": file})["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = command(runtime, "definition.put", {"body": factory(code)})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def connect(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})


def graph(runtime, mode="fixed"):
    root = command(runtime, "composition.create", {"name": "Measurement report"})["composition"]
    definitions = {}
    text = importlib.import_module("plaina.text")
    for key, module, factory in [
        ("text", text, text_definition),
        ("decode", node_library, lambda code: node_library.node_definition(code, "decode_json")),
        ("mean", numeric_mean, numeric_mean.mean_definition),
        ("format", reports, reports.format_definition),
        ("bridge", value_adapters, lambda code: value_adapters.adapter_definition(code, "text_to_json")),
        ("object", node_library, lambda code: node_library.node_definition(code, "object")),
        ("map", value_adapters, lambda code: value_adapters.adapter_definition(code, "json_to_string_map")),
        ("template", text, lambda code: text_definition(code, "template")),
    ]:
        definitions[key] = publish(runtime, root, module, factory, key)
    settings = {"format": {"mode": tag(mode), "precision": tag(2)},
                "object": {"key": tag("mean", "text")},
                "template": {"pattern": tag("Mean: ${mean}", "text")}}
    additions = [{"kind": "add", "child": {"key": key, "definition": definition,
        "settings": settings.get(key, {}), **({"initial_state": {"text": "[2,3]"}}
                                               if key == "text" else {})}}
        for key, definition in definitions.items()]
    bindings = [connect("text", "decode"), connect("decode", "mean"), connect("mean", "format"),
                connect("format", "bridge"), connect("bridge", "object"), connect("object", "map"),
                connect("map", "template", "values")]
    nodes = edit(runtime, root, additions + bindings)
    return root, nodes, definitions, bindings


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def saved(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})


def rows(runtime):
    with runtime.workspace.read() as database:
        return database.execute("SELECT * FROM executions ORDER BY id").fetchall()


def persisted(runtime, ref):
    with runtime.workspace.read() as database:
        return database.execute("SELECT body FROM objects WHERE id=?", (ref["object"],)).fetchone()[0]


@contextmanager
def format_calls():
    calls = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "execute_format":
            calls.append(frame.f_code.co_filename)

    sys.setprofile(observe)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def test_retained_report_edits_replay_and_sqlite_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, nodes, definitions, bindings = graph(runtime)
        revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        upstream = [{"kind": "state", "ref": nodes["text"], "revision": revision}] + [
            {"kind": "definition", **definitions[key]} for key in ("text", "decode", "mean")]
        assert runtime.evaluate({"node": nodes["format"], "port": "value"}) == {
            "value": tag("2.50", "text"), "sources": upstream + [{"kind": "definition", **definitions["format"]}]}
        assert runtime.evaluate({"node": nodes["template"], "port": "value"})["value"] == tag("Mean: 2.50", "text")
        assert rows(runtime) == []
        original_request = request(runtime, nodes["template"], "report-original")
        with format_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert receipt["error"] is None and len(calls) == 1 and calls[0].startswith("capture:")
        original = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert original["status"] == "succeeded" and original["dispatch"] == "not_dispatched"
        assert original["definition"] == definitions["template"]
        assert original["inputs"]["values"]["value"] == tag({"mean": "2.50"})
        assert original["inputs"]["values"]["sources"] == upstream + [
            {"kind": "definition", **definitions[key]} for key in ("format", "bridge", "object", "map")]
        closure_bytes = persisted(runtime, original["closure"])
        closure = json.loads(closure_bytes)["nodes"]
        for key, definition in definitions.items():
            captured = closure[nodes[key]["object"]]
            assert captured["instance"]["definition"] == definition
            code = captured["definition"]["implementation"]["code"]
            assert code["artifact_sha256"] == runtime.describe()["artifact_sha256"]
            if key == "format":
                assert code["sha256"] == hashlib.sha256(Path(reports.__file__).read_bytes()).hexdigest()
                assert code["entrypoint"] == "execute_format"
                assert runtime.read({"kind": "capture", "capture": code["source"]})["value"] == tag(
                    Path(reports.__file__).read_bytes().decode("utf-8"), "text")
        assert closure[root["object"]]["definition"]["implementation"]["bindings"] == [b["binding"] for b in bindings]
        retained = saved(runtime, receipt)
        assert retained == original["outputs"]["value"] and retained["value"] == tag("Mean: 2.50", "text")
        assert len(rows(runtime)) == 1
        body_bytes = persisted(runtime, receipt["refs"]["execution"])
        command(runtime, "state.compare_set", {"instance": nodes["text"], "expected_revision": revision,
                                              "value": {"text": "[3,4]"}})
        edit(runtime, root, [{"kind": "settings", "child": "format",
                              "settings": {"mode": tag("fixed"), "precision": tag(3)}}])
        baseline = rows(runtime)
        assert runtime.evaluate({"node": nodes["template"], "port": "value"})["value"] == tag("Mean: 3.500", "text")
        with format_calls() as calls:
            assert runtime.invoke(original_request) == receipt
            assert saved(runtime, receipt) == retained
        assert calls == [] and rows(runtime) == baseline
        fresh_request = request(runtime, nodes["template"], "report-fresh")
        fresh = runtime.invoke(fresh_request)
        assert fresh["error"] is None and saved(runtime, fresh)["value"] == tag("Mean: 3.500", "text")
        fresh_body = runtime.inspect(fresh["refs"]["execution"])["body"]
        fresh_revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        assert fresh_revision != revision
        assert fresh_body["inputs"]["values"]["sources"][0] == {"kind": "state", "ref": nodes["text"], "revision": fresh_revision}
        assert fresh_body["inputs"]["values"]["sources"][1:] == original["inputs"]["values"]["sources"][1:]
        assert persisted(runtime, receipt["refs"]["execution"]) == body_bytes
        assert persisted(runtime, original["closure"]) == closure_bytes
        assert len(rows(runtime)) == 2
        baseline = rows(runtime)
    with open_workspace(workspace) as runtime:
        with format_calls() as calls:
            assert runtime.invoke(original_request) == receipt
            assert runtime.invoke(fresh_request) == fresh
            assert saved(runtime, receipt) == retained
            assert saved(runtime, fresh)["value"] == tag("Mean: 3.500", "text")
        assert calls == [] and rows(runtime) == baseline
        assert persisted(runtime, receipt["refs"]["execution"]) == body_bytes
        assert persisted(runtime, original["closure"]) == closure_bytes


def test_admitted_semantic_failure_and_fresh_command_correction(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, nodes, definitions, _ = graph(runtime, "private-mode")
        failed_request = request(runtime, nodes["format"], "bad-mode")
        receipt = runtime.invoke(failed_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": "invalid_command", "message": "Number format rejected: invalid_command",
                                   "refs": [], "evidence": []}
        assert failed["definition"] == definitions["format"]
        assert failed["inputs"]["input"]["value"] == tag(2.5)
        assert failed["inputs"]["mode"]["value"] == tag("private-mode")
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        edit(runtime, root, [{"kind": "settings", "child": "format",
                              "settings": {"mode": tag("fixed"), "precision": tag(2)}}])
        corrected_request = request(runtime, nodes["format"], "corrected-mode")
        corrected = runtime.invoke(corrected_request)
        assert corrected["error"] is None and saved(runtime, corrected)["value"] == tag("2.50", "text")
        assert runtime.evaluate({"node": nodes["template"], "port": "value"})["value"] == tag("Mean: 2.50", "text")
        assert len(rows(runtime)) == 2
        baseline = rows(runtime)
    with open_workspace(workspace) as runtime:
        with format_calls() as calls:
            assert runtime.invoke(failed_request) == receipt
            assert runtime.invoke(corrected_request) == corrected
        assert calls == [] and rows(runtime) == baseline
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert saved(runtime, corrected)["value"] == tag("2.50", "text")


def test_pre_admission_refusals_and_source_artifact_integrity(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root, nodes, definitions, _ = graph(runtime)
        unbound = edit(runtime, root, [{"kind": "add", "child": {
            "key": "unbound", "definition": definitions["format"], "settings": {}}}])["unbound"]
        baseline = rows(runtime)
        for node, inputs, code in ((unbound, {}, "missing_port"),
                (nodes["format"], {"input": tag("private-value", "text")}, "invalid_command"),
                (nodes["format"], {"mode": tag("x" * 1048576)}, "size_limit")):
            with format_calls() as calls:
                refused = runtime.invoke(request(runtime, node, uuid4().hex, inputs))
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == code and "private-value" not in str(refused)
            assert calls == [] and rows(runtime) == baseline
        body = runtime.inspect(definitions["format"]["ref"])["body"]
        for field, code in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            invalid = deepcopy(body)
            invalid["implementation"]["code"][field] = "0" * 64
            refused = runtime.invoke({"id": uuid4().hex, "op": "definition.put", "args": {"body": invalid}})
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == code
            assert rows(runtime) == baseline
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
                                               "retained_bytes": 1048576, "deadline_ms": 30000}


def _installed_example():
    from hashlib import sha256
    from importlib import import_module
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from uuid import uuid4

    from plaina import node_library, numeric_mean, number_format, value_adapters
    from plaina.definitions import text_definition
    from plaina.runtime import open_workspace


    def accepted(runtime, op, args):
        result = runtime.invoke({"id": uuid4().hex, "op": op, "args": args})
        assert result["error"] is None, result
        return result["refs"]


    def publish(runtime, root, module, factory, name):
        data = Path(module.__file__).read_bytes()
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact, "Use an installed wheel"
        file = accepted(runtime, "file.create", {"owner": root,
            "relative_path": name + "-" + Path(module.__file__).name, "content": data.decode("utf-8"),
            "encoding": "utf-8", "immutable": True})["file"]
        capture = accepted(runtime, "source.capture", {"file": file})["capture"]
        code = {"source": capture, "sha256": sha256(data).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}
        ref = accepted(runtime, "definition.put", {"body": factory(code)})["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


    with TemporaryDirectory() as directory:
        with open_workspace(directory) as runtime:
            root = accepted(runtime, "composition.create", {"name": "Measurement report"})["composition"]
            text = import_module("plaina.text")
            definitions = {}
            for key, module, factory in [
                ("text", text, text_definition),
                ("decode", node_library, lambda code: node_library.node_definition(code, "decode_json")),
                ("mean", numeric_mean, numeric_mean.mean_definition),
                ("format", number_format, number_format.format_definition),
                ("bridge", value_adapters, lambda code: value_adapters.adapter_definition(code, "text_to_json")),
                ("object", node_library, lambda code: node_library.node_definition(code, "object")),
                ("map", value_adapters, lambda code: value_adapters.adapter_definition(code, "json_to_string_map")),
                ("template", text, lambda code: text_definition(code, "template")),
            ]:
                definitions[key] = publish(runtime, root, module, factory, key)
            settings = {
                "format": {"mode": {"kind": "json", "value": "fixed"},
                           "precision": {"kind": "json", "value": 2}},
                "object": {"key": {"kind": "text", "value": "mean"}},
                "template": {"pattern": {"kind": "text", "value": "Mean: ${mean}"}},
            }
            edits = []
            for key, definition in definitions.items():
                child = {"key": key, "definition": definition, "settings": settings.get(key, {})}
                if key == "text":
                    child["initial_state"] = {"text": "[2,3]"}
                edits.append({"kind": "add", "child": child})
            for source, target, port in [("text", "decode", "input"), ("decode", "mean", "input"),
                    ("mean", "format", "input"), ("format", "bridge", "input"),
                    ("bridge", "object", "input"), ("object", "map", "input"),
                    ("map", "template", "values")]:
                edits.append({"kind": "connect", "binding": {
                    "source": {"child": source, "port": "value"},
                    "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
            nodes = accepted(runtime, "graph.edit", {"composition": root,
                "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
            assert runtime.evaluate({"node": nodes["template"], "port": "value"})["value"] == {
                "kind": "text", "value": "Mean: 2.50"}
            request = {"id": "retain-report", "op": "execution.submit", "args": {
                "target": {"node": nodes["template"], "port": "run"}, "inputs": {}, "parent": None,
                "expected_definition": definitions["template"]["revision"]}}
            receipt = runtime.invoke(request)
            assert receipt["error"] is None
            output = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
            original = runtime.read(output)
            assert original["value"] == {"kind": "text", "value": "Mean: 2.50"}
            accepted(runtime, "state.compare_set", {"instance": nodes["text"],
                "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
                "value": {"text": "[3,4]"}})
            fresh = runtime.invoke({**request, "id": "retain-corrected-report"})
            assert fresh["error"] is None
        with open_workspace(directory) as runtime:
            assert runtime.invoke(request) == receipt
            assert runtime.read(output) == original
            assert runtime.read({**output, "execution": fresh["refs"]["execution"]})["value"] == {
                "kind": "text", "value": "Mean: 3.50"}


def test_documented_installed_example():
    guide = ROOT / "docs/number-format.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    assert example == dedent(inspect.getsource(_installed_example).split("\n", 1)[1])
    _installed_example()
