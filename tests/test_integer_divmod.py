"""Literal integer oracles and installed FileStore/SQLite composition evidence.

Prepare the isolated candidate before pytest with this file's command-line mode:
python -B tests/test_integer_divmod.py --install-candidate <task-scratch-directory>
Then put its printed target on PYTHONPATH for the configured pytest command.
"""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from urllib.parse import unquote, urlsplit


def install_candidate(scratch):
    """Build copied candidate sources, leaving checkout/shared dependencies alone."""
    candidate = Path(__file__).resolve().parents[1]
    scratch = Path(scratch).resolve()
    scratch.mkdir(parents=True, exist_ok=False)
    build = scratch / "build"
    build.mkdir()
    for name in ("pyproject.toml", "README.md"):
        shutil.copyfile(candidate / name, build / name)
    shutil.copytree(candidate / "src", build / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    wheels, target = scratch / "wheels", scratch / "target"
    temporary = scratch / "temp"
    temporary.mkdir()
    environment = {**os.environ, "TMP": str(temporary), "TEMP": str(temporary),
                   "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    subprocess.run([sys.executable, "-B", "-m", "pip", "wheel", "--no-deps",
                    "--no-build-isolation", "--no-cache-dir", "--wheel-dir", str(wheels), str(build)],
                   env=environment, check=True)
    wheel, = wheels.glob("*.whl")
    subprocess.run([sys.executable, "-B", "-m", "pip", "install", "--no-deps",
                    "--no-compile", "--no-cache-dir", "--target", str(target), str(wheel)],
                   env=environment, check=True)
    print(json.dumps({"target": str(target), "wheel": str(wheel),
                      "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}))


if __name__ == "__main__":
    assert len(sys.argv) == 3 and sys.argv[1] == "--install-candidate"
    install_candidate(sys.argv[2])
    raise SystemExit(0)


import pytest

from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
import plaina.integer_divmod as integer
import plaina.node_library as library
import plaina.text as text_module
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore
from test_runtime import add, binding, command, edit, page, port, put, saved


def tagged(value):
    return {"kind": "json", "value": value}


def observed(value):
    return {"value": tagged(value), "sources": []}


def compact(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def rejects(code, function, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code,
        "message": "Integer decomposition rejected: " + code, "refs": [], "evidence": []}
    validate_record("Error", caught.value.error)


@pytest.mark.parametrize("dividend,divisor,expected", [
    (17, 5, {"quotient": 3, "remainder": 2}),
    (-17, 5, {"quotient": -4, "remainder": 3}),
    (17, -5, {"quotient": -4, "remainder": -3}),
    (-17, -5, {"quotient": 3, "remainder": -2}),
    (9007199254740993, 2, {"quotient": 4503599627370496, "remainder": 1}),
    (0, 5, {"quotient": 0, "remainder": 0}),
    (20, 5, {"quotient": 4, "remainder": 0}),
    (-20, 5, {"quotient": -4, "remainder": 0}),
    (20, -5, {"quotient": -4, "remainder": 0}),
    (-20, -5, {"quotient": 4, "remainder": 0}),
    (-17, 1, {"quotient": -17, "remainder": 0}),
    (17, -1, {"quotient": -17, "remainder": 0}),
    (10**400 + 1, 10**400, {"quotient": 1, "remainder": 1}),
])
def test_literal_floor_results_without_float_range_loss(dividend, divisor, expected):
    for result in (integer.divide_integers(dividend, divisor),
                   integer.execute_divmod(None, {"dividend": observed(dividend),
                                                "divisor": observed(divisor)})["value"]["value"]):
        assert result == expected
        assert set(result) == {"quotient", "remainder"}
        assert all(type(value) is int for value in result.values())
        assert dividend == result["quotient"] * divisor + result["remainder"]
        assert abs(result["remainder"]) < abs(divisor)
        assert result["remainder"] == 0 or (result["remainder"] > 0) == (divisor > 0)


class IntegerSubclass(int):
    pass


class FloatSubclass(float):
    pass


def test_no_coercion_bad_second_operand_and_payload_free_zero_refusal():
    for invalid in (True, False, IntegerSubclass(5), FloatSubclass(5), 5.0,
                    "private-operand", None, [], {}, float("inf"), float("nan")):
        rejects("invalid_command", integer.divide_integers, invalid, 5)
        rejects("invalid_command", integer.divide_integers, 17, invalid)
    rejects("invalid_selection", integer.divide_integers, 17, 0)
    rejects("invalid_selection", integer.execute_divmod, None,
            {"dividend": observed(17), "divisor": observed(0)})


def test_combined_inclusive_codec_limits_and_python_conversion_guard():
    limits = Limits(max_bytes=65536, max_depth=16, max_values=16384)
    # Exact malformed payloads reach integer validation; one-over values fail
    # the combined codec first. These measurements use independent JSON bytes.
    overhead = len(compact({"dividend": "", "divisor": 1}))
    exact = "x" * (65536 - overhead)
    assert len(compact({"dividend": exact, "divisor": 1})) == 65536
    rejects("invalid_command", integer.divide_integers, exact, 1)
    rejects("size_limit", integer.divide_integers, exact + "x", 1)
    nested = 1
    for _ in range(15):
        nested = [nested]
    assert encode_json({"dividend": nested, "divisor": 1}, limits=limits)
    rejects("invalid_command", integer.divide_integers, nested, 1)
    rejects("size_limit", integer.divide_integers, [nested], 1)
    values = [0] * 16379  # object + two keys + array + divisor + members
    assert encode_json({"dividend": values, "divisor": 1}, limits=limits)
    rejects("invalid_command", integer.divide_integers, values, 1)
    rejects("size_limit", integer.divide_integers, values + [0], 1)
    guard = sys.get_int_max_str_digits()
    assert guard > 0
    rejects("size_limit", integer.divide_integers, 10**guard, 1)
    assert sys.get_int_max_str_digits() == guard


@contextmanager
def large_decimal_test_budget():
    # Only this explicit test configuration admits decimal wires long enough to
    # hit 64 KiB. Production never changes or disables the interpreter guard.
    guard = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(70000)
    try:
        yield
    finally:
        sys.set_int_max_str_digits(guard)


def test_exact_integer_combined_and_complete_tagged_output_byte_budgets():
    with large_decimal_test_budget():
        input_overhead = len(b'{"dividend":0,"divisor":1}') - 1
        n = 65536 - input_overhead
        huge = 10**(n - 1)
        # Both large operands jointly fit exactly, even though the resulting
        # small quotient/remainder is independently known.
        a = 10**32754
        combined_overhead = len(b'{"dividend":0,"divisor":0}') - 2
        b = 10**(65536 - combined_overhead - 32755 - 1)
        assert len(compact({"dividend": a, "divisor": b})) == 65536
        assert b > a
        assert integer.divide_integers(a, b) == {"quotient": 0, "remainder": a}
        rejects("size_limit", integer.divide_integers, a, b * 10)
        assert len(compact({"dividend": huge, "divisor": 1})) == 65536
        # The complete tagged output is larger, so this admitted input fails.
        rejects("size_limit", integer.divide_integers, huge, 1)
        rejects("size_limit", integer.divide_integers, huge * 10, 1)
        output_overhead = len(b'{"kind":"json","value":{"quotient":0,"remainder":0}}') - 1
        digits = 65536 - output_overhead
        exact = 10**(digits - 1)
        expected = {"quotient": exact, "remainder": 0}  # division by unit
        assert len(compact(tagged(expected))) == 65536
        assert integer.divide_integers(exact, 1) == expected
        rejects("size_limit", integer.divide_integers, exact * 10, 1)


def test_entrypoint_validates_and_detaches_complete_observations():
    inputs = {"dividend": observed(17), "divisor": observed(5)}
    before = deepcopy(inputs)
    result = integer.execute_divmod(None, inputs)
    result["value"]["value"]["quotient"] = -99
    assert inputs == before
    assert integer.execute_divmod(None, inputs) == {"value": tagged({"quotient": 3, "remainder": 2})}
    for malformed in ({}, {"dividend": observed(17)},
                      {**inputs, "extra": observed(1)},
                      {**inputs, "divisor": {"value": {"kind": "text", "value": "secret"}, "sources": []}}):
        rejects("invalid_command", integer.execute_divmod, None, malformed)
    for bad in ({"value": tagged(5)}, {"value": tagged(5), "sources": [None]},
                {"value": tagged(5), "sources": [], "extra": 1}):
        with pytest.raises(ApiError) as caught:
            integer.execute_divmod(None, {**inputs, "divisor": bad})
        assert caught.value.error["code"] == "invalid_command"
    with pytest.raises(ApiError) as caught:
        integer.execute_divmod(None, {**inputs, "divisor": {
            "value": tagged(5), "sources": [None] * 100001}})
    assert caught.value.error["code"] == "size_limit"


@pytest.fixture(scope="module", autouse=True)
def installed_candidate():
    candidate = Path(__file__).resolve().parents[1]
    distribution = importlib.metadata.distribution("plaina")
    receipt = json.loads(distribution.read_text("direct_url.json"))
    location = urlsplit(receipt["url"])
    assert location.scheme == "file"
    wheel_path = unquote(location.path)
    wheel = Path(wheel_path.lstrip("/") if os.name == "nt" else wheel_path)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == digest
    for module in (integer, library, text_module):
        installed = Path(module.__file__).resolve()
        source = candidate / "src" / "plaina" / installed.name
        assert installed != source
        assert installed.read_bytes() == source.read_bytes()
    return digest


def rows(runtime, occurrences=False):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        if occurrences:
            return {"objects": db.execute("SELECT * FROM objects WHERE kind='execution' ORDER BY id").fetchall(),
                    "executions": db.execute("SELECT * FROM executions ORDER BY id").fetchall(),
                    "revisions": db.execute("SELECT * FROM revisions WHERE kind='execution' ORDER BY object_id,revision").fetchall()}
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def publish(runtime, root, name, source):
    file = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": source.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": source.decode("utf-8")}
    return {"source": capture, "sha256": hashlib.sha256(source).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": inputs or {}, "parent": None}}


def set_state(runtime, node, value):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": value})


def state_source(runtime, node):
    return {"kind": "state", "ref": node,
            "revision": runtime.inspect(node)["body"]["state_revision"]}


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


@contextmanager
def evaluations():
    calls = []
    previous = sys.getprofile()
    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name in {
                "divide_integers", "execute_decode_json", "execute_select", "execute_encode_json", "text", "execute_producer"}:
            calls.append(frame.f_code.co_name)
    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


PRODUCER = b'''def execute_producer(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": state["value"]["value"]["payload"]},
                      "sources": state["sources"]}}
'''

SINK = b'''from pathlib import Path
def execute_sink(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
'''


def build_graph(runtime, root, sinks, negative=False):
    modules = {"integer": integer, "library": library, "text": text_module}
    code = {name: publish(runtime, root, name + ".py", Path(module.__file__).read_bytes())
            for name, module in modules.items()}
    code["producer"] = publish(runtime, root, "producer.py", PRODUCER)
    code["sink"] = publish(runtime, root, "sink.py", SINK)
    bodies = {"text": text_definition(code["text"]),
              "divmod": integer.divmod_definition(code["integer"]),
              **{op: library.node_definition(code["library"], op)
                 for op in ("decode_json", "select", "encode_json")}}
    producer = deepcopy(bodies["divmod"])
    producer["ports"] = [port("value", schema=bodies["select"]["ports"][-1]["type"])]
    producer["state"] = {"schema": {"type": "object", "required": ["payload"],
        "additionalProperties": False, "properties": {"payload": {}}}, "initial": {"payload": None}}
    producer["implementation"]["code"] = {**code["producer"], "entrypoint": "execute_producer"}
    bodies["producer"] = producer
    path = deepcopy(producer)
    path["ports"][0]["type"] = bodies["select"]["ports"][1]["type"]
    bodies["path"] = path
    sink = deepcopy(bodies["encode_json"])
    sink["ports"][0]["type"] = sink["ports"][-1]["type"]
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink["implementation"]["code"] = {**code["sink"], "entrypoint": "execute_sink"}
    bodies["sink"] = sink
    definitions = {name: put(runtime, body) for name, body in bodies.items()}
    edits = [
        add("source", definitions["producer"] if negative else definitions["text"],
            initial={"payload": {"count": -17, "batch": 5}} if negative else
                    {"text": '{"count":9007199254740993,"batch":2}'}),
        add("decode", definitions["decode_json"]),
        add("dividend", definitions["select"], {"path": tagged(["count"])}),
        add("divisor", definitions["select"], {"path": tagged(["batch"])}),
        add("divmod", definitions["divmod"]),
        add("path", definitions["path"], initial={"payload": ["quotient"]}),
        add("select", definitions["select"]), add("encode", definitions["encode_json"]),
        add("source_sink", definitions["sink"], {"sink": str(sinks[0])}),
        add("value_sink", definitions["sink"], {"sink": str(sinks[1])}),
        binding(("source", "value"), ("dividend", "input")) if negative else
            binding(("decode", "value"), ("dividend", "input")),
        binding(("source", "value"), ("divisor", "input")) if negative else
            binding(("decode", "value"), ("divisor", "input")),
        binding(("dividend", "value"), ("divmod", "dividend")),
        binding(("divisor", "value"), ("divmod", "divisor")),
        binding(("divmod", "value"), ("select", "input")),
        binding(("path", "value"), ("select", "path")),
        binding(("select", "value"), ("encode", "input")),
        binding(("encode", "value"), ("value_sink", "input")),
    ]
    if not negative:
        edits += [binding(("source", "value"), ("decode", "input")),
                  binding(("source", "value"), ("source_sink", "input"))]
    else:
        edits += [add("source_encode", definitions["encode_json"]),
                  binding(("source", "value"), ("source_encode", "input")),
                  binding(("source_encode", "value"), ("source_sink", "input"))]
    return edit(runtime, root, edits)["refs"], definitions, code


def assert_source_storage(runtime, code, artifact):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        for item in code.values():
            capture = runtime.read({"kind": "capture", "capture": item["source"]})
            data = capture["value"]["value"].encode("utf-8")
            assert hashlib.sha256(data).hexdigest() == item["sha256"]
            assert capture["sources"] == [{"kind": "capture", "ref": item["source"],
                "revision": item["sha256"], "sha256": item["sha256"], "encoding": "utf-8"}]
            assert db.execute("SELECT * FROM code WHERE sha256=? AND artifact=?",
                (item["sha256"], artifact)).fetchone() == (item["sha256"], artifact, data)


@pytest.mark.parametrize("negative,expected,wire", [
    (False, {"quotient": 4503599627370496, "remainder": 1}, "4503599627370496"),
    (True, {"quotient": -4, "remainder": 3}, "-4"),
])
def test_retained_composition_edits_correction_replay_and_reopen(
        tmp_path, installed_candidate, negative, expected, wire):
    workspace = tmp_path / "workspace"
    sinks = [tmp_path / "source-sink", tmp_path / "value-sink"]
    for sink in sinks:
        sink.write_bytes(b"unchanged\x00\r\n")
    retained = []
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        empty = rows(runtime, occurrences=True)
        root = page(runtime)
        with evaluations() as calls:
            nodes, definitions, code = build_graph(runtime, root, sinks, negative)
        assert calls == []
        assert rows(runtime, occurrences=True) == empty
        assert_source_storage(runtime, code, installed_candidate)
        before = rows(runtime)
        for _ in range(2):
            assert evaluate(runtime, nodes["divmod"])["value"] == tagged(expected)
            selected = evaluate(runtime, nodes["select"])["value"]["value"]
            assert type(selected) is int and selected == expected["quotient"]
            assert evaluate(runtime, nodes["encode"])["value"] == {"kind": "text", "value": wire}
        assert rows(runtime) == before
        source = state_source(runtime, nodes["source"])
        sources = [source, {"kind": "definition", **definitions["producer" if negative else "text"]}]
        if not negative:
            sources.append({"kind": "definition", **definitions["decode_json"]})
        sources.append({"kind": "definition", **definitions["select"]})
        consumed = {"dividend": {"value": tagged(-17 if negative else 9007199254740993), "sources": sources},
                    "divisor": {"value": tagged(5 if negative else 2), "sources": sources}}
        original = request(runtime, nodes["divmod"], "original")
        with evaluations() as calls:
            receipt = runtime.invoke(original)
        assert "divide_integers" in calls
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        body = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert body["status"] == "succeeded" and body["dispatch"] == "not_dispatched"
        assert body["inputs"] == consumed
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            persisted, = db.execute("SELECT body FROM objects WHERE id=?",
                                    (receipt["refs"]["execution"]["object"],)).fetchone()
            assert json.loads(persisted) == body
        assert body["definition"] == definitions["divmod"]
        output = {"value": tagged(expected), "sources": [*sources, {"kind": "definition", **definitions["divmod"]}]}
        assert saved(runtime, receipt) == output
        closure = runtime.inspect(body["closure"])["body"]
        assert closure["nodes"][nodes["divmod"]["object"]]["definition"]["implementation"]["code"] == {
            **code["integer"], "entrypoint": "execute_divmod"}
        assert len(rows(runtime, True)["executions"]) == 1
        retained.append((original, receipt, body, output))
        # Nested caller/results cannot mutate already accepted evidence.
        original["args"]["inputs"]["divisor"] = tagged(999)
        detached_body = runtime.inspect(receipt["refs"]["execution"])["body"]
        detached_body["inputs"]["dividend"]["sources"][0]["revision"] = "changed"
        detached_output = saved(runtime, receipt)
        detached_output["value"]["value"]["quotient"] = 0
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
        assert saved(runtime, receipt) == output
        original["args"]["inputs"].clear()
        # Edit both an ordinary producer and the path feeding unchanged Select.
        set_state(runtime, nodes["source"], {"payload": {"count": 17, "batch": -5}} if negative else
                  {"text": '{"count":17,"batch":-5}'})
        fresh_source = state_source(runtime, nodes["source"])
        assert fresh_source != source
        set_state(runtime, nodes["path"], {"payload": ["remainder"]})
        preimage = rows(runtime)
        assert evaluate(runtime, nodes["divmod"])["value"] == tagged({"quotient": -4, "remainder": -3})
        assert evaluate(runtime, nodes["encode"])["value"] == {"kind": "text", "value": "-3"}
        assert rows(runtime) == preimage
        fresh_request = request(runtime, nodes["divmod"], "fresh")
        fresh = runtime.invoke(fresh_request)
        fresh_body = runtime.inspect(fresh["refs"]["execution"])["body"]
        fresh_output = saved(runtime, fresh)
        assert fresh_output["value"] == tagged({"quotient": -4, "remainder": -3})
        assert fresh_source in fresh_body["inputs"]["dividend"]["sources"]
        assert source not in fresh_body["inputs"]["dividend"]["sources"]
        retained.append((fresh_request, fresh, fresh_body, fresh_output))
        # Deliberately retaining Select proves the revised path's consumed state
        # without activating either its Encode consumer or either scratch sink.
        selected_request = request(runtime, nodes["select"], "selected-remainder")
        selected = runtime.invoke(selected_request)
        selected_body = runtime.inspect(selected["refs"]["execution"])["body"]
        selected_output = saved(runtime, selected)
        assert selected_body["status"] == "succeeded"
        assert selected_output["value"] == tagged(-3)
        assert type(selected_output["value"]["value"]) is int
        assert selected_body["inputs"]["path"] == {"value": tagged(["remainder"]),
            "sources": [state_source(runtime, nodes["path"]), {"kind": "definition", **definitions["path"]}]}
        assert selected_body["inputs"]["input"]["value"] == tagged({"quotient": -4, "remainder": -3})
        retained.append((selected_request, selected, selected_body, selected_output))
        assert len(rows(runtime, True)["executions"]) == 3
        # Zero is valid tagged JSON: the genuine leaf fails after admission.
        set_state(runtime, nodes["source"], {"payload": {"count": 17, "batch": 0}} if negative else
                  {"text": '{"count":17,"batch":0}'})
        before = rows(runtime)
        for _ in range(2):
            assert evaluate(runtime, nodes["divmod"]) == {"error": {
                "code": "invalid_selection", "message": "Integer decomposition rejected: invalid_selection",
                "refs": [], "evidence": []}}
        assert rows(runtime) == before
        failed_request = request(runtime, nodes["divmod"], "zero-divisor")
        failed = runtime.invoke(failed_request)
        failed_body = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failed["disposition"] == "accepted" and failed["error"] is None
        assert failed_body["status"] == "failed" and failed_body["outputs"] is None
        assert failed_body["error"]["code"] == "invalid_selection"
        assert failed_body["inputs"]["divisor"]["value"] == tagged(0)
        set_state(runtime, nodes["source"], {"payload": {"count": -17, "batch": -5}} if negative else
                  {"text": '{"count":-17,"batch":-5}'})
        corrected_request = request(runtime, nodes["divmod"], "corrected")
        corrected = runtime.invoke(corrected_request)
        corrected_body = runtime.inspect(corrected["refs"]["execution"])["body"]
        corrected_output = saved(runtime, corrected)
        assert corrected_output["value"] == tagged({"quotient": 3, "remainder": -2})
        retained.append((corrected_request, corrected, corrected_body, corrected_output))
        assert len(rows(runtime, True)["executions"]) == 5
        preimage = rows(runtime)
        with evaluations() as calls:
            for req, rec, record, value in retained:
                assert runtime.invoke(req) == rec
                assert runtime.inspect(rec["refs"]["execution"])["body"] == record
                assert saved(runtime, rec) == value
        assert calls == [] and rows(runtime) == preimage
        assert all(sink.read_bytes() == b"unchanged\x00\r\n" for sink in sinks)
    with open_workspace(workspace) as reopened:
        assert rows(reopened) == preimage
        with evaluations() as calls:
            for req, rec, record, value in retained:
                assert reopened.invoke(req) == rec
                assert saved(reopened, rec) == value
                assert reopened.inspect(rec["refs"]["execution"])["body"] == record
            assert reopened.invoke(failed_request) == failed
            assert reopened.inspect(failed["refs"]["execution"])["body"] == failed_body
        assert calls == [] and rows(reopened) == preimage
        assert_source_storage(reopened, code, installed_candidate)
        conflict = deepcopy(retained[0][0])
        conflict["args"]["inputs"] = {"dividend": tagged(1), "divisor": tagged(1)}
        assert reopened.invoke(conflict)["error"]["code"] == "command_conflict"
        assert len(rows(reopened, True)["executions"]) == 5
        assert all(sink.read_bytes() == b"unchanged\x00\r\n" for sink in sinks)


def test_declaration_detachment_compatibility_and_real_source_refusals(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        code = publish(runtime, root, "integer.py", Path(integer.__file__).read_bytes())
        original = deepcopy(code)
        before = rows(runtime)
        with evaluations() as calls:
            body = integer.divmod_definition(code)
        assert calls == [] and rows(runtime) == before
        json_type = library.node_definition(code, "decode_json")["ports"][-1]["type"]
        assert body["ports"] == [port("run", "in", action=True),
            port("dividend", "in", schema=json_type), port("divisor", "in", schema=json_type),
            port("value", schema=json_type)]
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"]["code"] == {**original, "entrypoint": "execute_divmod"}
        body["ports"][1]["type"]["properties"]["value"]["type"] = "integer"
        body["implementation"]["code"]["source"]["object"] = "changed"
        assert code == original
        assert body["ports"][2]["type"] == json_type
        for field in ("sha256", "artifact_sha256"):
            bad = integer.divmod_definition(code)
            bad["implementation"]["code"][field] = "0" * 64
            preimage = rows(runtime, True)
            receipt = runtime.invoke({"id": "bad-" + field, "op": "definition.put", "args": {"body": bad}})
            assert receipt["disposition"] == "rejected"
            assert receipt["error"]["code"] == ("integrity_error" if field == "sha256" else "invalid_version")
            assert rows(runtime, True) == preimage


def test_admission_vs_actual_leaf_failures_corrected_and_reopened(tmp_path):
    records = []
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        code = publish(runtime, root, "integer.py", Path(integer.__file__).read_bytes())
        declared = put(runtime, integer.divmod_definition(code))
        node = edit(runtime, root, [add("divmod", declared)])["refs"]["divmod"]
        before = rows(runtime, True)
        for index, (inputs, expected_code) in enumerate([
            ({}, "missing_port"), ({"dividend": tagged(17)}, "missing_port"),
            ({"dividend": tagged(17), "divisor": {"kind": "text", "value": "5"}}, "invalid_command"),
            ({"dividend": {"kind": "json"}, "divisor": tagged(5)}, "invalid_command"),
        ]):
            refused = runtime.invoke(request(runtime, node, "refused-" + str(index), inputs))
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == expected_code
            assert "execution" not in refused["refs"]
            assert rows(runtime, True) == before
        for index, bad in enumerate((True, 5.0, "private-operand", [], None, 0)):
            req = request(runtime, node, "malformed-" + str(index), {"dividend": tagged(17), "divisor": tagged(bad)})
            receipt = runtime.invoke(req)
            assert receipt["disposition"] == "accepted" and receipt["error"] is None
            record = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert record["status"] == "failed" and record["outputs"] is None
            assert record["error"]["code"] == ("invalid_selection" if bad == 0 and type(bad) is int else "invalid_command")
            assert "private-operand" not in str(record["error"])
            records.append((req, receipt, record))
        # Valid Runtime-sized inputs that exceed the smaller leaf budgets.
        with large_decimal_test_budget():
            for index, inputs in enumerate((
                    {"dividend": tagged(10**33000), "divisor": tagged(10**33000)},
                    {"dividend": tagged(10**65500), "divisor": tagged(1)})):
                req = request(runtime, node, "budget-" + str(index), inputs)
                receipt = runtime.invoke(req)
                assert receipt["disposition"] == "accepted" and receipt["error"] is None
                record = runtime.inspect(receipt["refs"]["execution"])["body"]
                assert record["status"] == "failed" and record["outputs"] is None
                assert record["error"]["code"] == "size_limit"
                records.append((req, receipt, record))
            corrected_request = request(runtime, node, "correction", {"dividend": tagged(17), "divisor": tagged(5)})
            corrected = runtime.invoke(corrected_request)
            assert saved(runtime, corrected)["value"] == tagged({"quotient": 3, "remainder": 2})
            before = rows(runtime)
    # Reopen under the same explicitly configured host number-conversion budget.
    with large_decimal_test_budget(), open_workspace(tmp_path) as reopened:
        with evaluations() as calls:
            for req, receipt, record in records:
                assert reopened.invoke(req) == receipt
                assert reopened.inspect(receipt["refs"]["execution"])["body"] == record
                assert saved(reopened, receipt)["error"]["code"] == "execution_unsuccessful"
            assert reopened.invoke(corrected_request) == corrected
            assert saved(reopened, corrected)["value"] == tagged({"quotient": 3, "remainder": 2})
        assert calls == [] and rows(reopened) == before
