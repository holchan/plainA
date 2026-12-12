"""Literal integer oracles and installed FileStore/SQLite composition evidence.

Prepare the isolated candidate before pytest with this file's command-line mode:
python -B tests/test_integer_common.py --install-candidate <task-scratch-directory>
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
import plaina.integer_common as common
import plaina.math_nodes as math_nodes
import plaina.node_library as library
import plaina.text as text_module
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore
from test_runtime import add, binding, command, edit, page, port, put, saved


MAXIMUM = 0xffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def tagged(value):
    return {"kind": "json", "value": value}


def observed(values):
    return {"values": {"value": tagged(values), "sources": []}}


def compact(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def rejects(code, function, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code,
        "message": "Integer common calculation rejected: " + code, "refs": [], "evidence": []}
    validate_record("Error", caught.value.error)


@pytest.mark.parametrize("values,gcd,lcm", [
    ([84, -30, 18], 6, 1260), ([], 0, 1), ([-7], 7, 7),
    ([0, 6], 6, 0), ([0, 0], 0, 0), ([-12, -18, -12], 6, 36),
    ([9007199254740993, 3], 3, 9007199254740993),
    ([MAXIMUM, -MAXIMUM], MAXIMUM, MAXIMUM),
])
def test_literal_integer_results_and_retained_entrypoints(values, gcd, lcm):
    before = values.copy()
    for function, execute, expected in ((common.gcd_values, common.execute_gcd, gcd),
                                        (common.lcm_values, common.execute_lcm, lcm)):
        result = function(values)
        assert type(result) is int and result == expected and result >= 0
        assert execute(None, observed(values)) == {"value": tagged(expected)}
    assert values == before


def test_exact_coprime_inclusive_and_one_bit_over_intermediate_bounds():
    # Consecutive odd neighbors around 2**128 are coprime. Their product is
    # exactly the largest 256-bit magnitude, independently written above.
    a = 0xffffffffffffffffffffffffffffffff
    b = 0x100000000000000000000000000000001
    assert common.gcd_values([a, b]) == 1
    assert common.lcm_values([a, b]) == MAXIMUM
    assert common.lcm_values([MAXIMUM, MAXIMUM]) == MAXIMUM  # divide first
    # Consecutive integers: product is exactly 2**256 + 2**128 (257 bits).
    over = [0x100000000000000000000000000000000, b]
    assert common.gcd_values(over) == 1
    rejects("size_limit", common.lcm_values, over)
    rejects("size_limit", common.lcm_values, over + [0])
    assert common.lcm_values([0] + over) == 0
    for calculate in (common.gcd_values, common.lcm_values):
        assert calculate([1] * 1024) == 1
        rejects("size_limit", calculate, [1] * 1025)
        rejects("size_limit", calculate, [0, 1 << 256])
        rejects("size_limit", calculate, [0, -(1 << 256)])


class IntSubclass(int):
    pass


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


class StringSubclass(str):
    pass


def test_all_later_operands_are_validated_after_zero_or_unit():
    cycle = []
    cycle.append(cycle)
    for calculate in (common.gcd_values, common.lcm_values):
        for bad in (True, False, 6.0, IntSubclass(6), StringSubclass("6"),
                    None, "private-payload", {}, [6], (6,), b"6", object(),
                    float("nan"), float("inf"), -float("inf"), cycle,
                    {"kind": "reference", "ref": {"workspace": "absent", "object": "absent"}}):
            rejects("invalid_command", calculate, [0, 1, bad])
        for bad in (None, (1,), ListSubclass([1]), DictSubclass(a=1)):
            rejects("invalid_command", calculate, bad)
        rejects("invalid_utf8", calculate, [0, {"later": "\ud800"}])
        rejects("invalid_utf8", calculate, [0, {"\udfff": 1}])
    assert cycle[0] is cycle


def test_complete_tagged_request_inclusive_escaped_byte_depth_value_limits():
    # Escaped quotes require two bytes each. Bare arrays fit even when their
    # tagged request is one byte over, so measuring only payloads is insufficient.
    envelope = lambda value: {"values": tagged(value)}
    overhead = len(compact(envelope([0, ""])))
    remaining = 65536 - overhead
    exact = '"' * (remaining // 2) + 'x' * (remaining % 2)
    assert len(compact(envelope([0, exact]))) == 65536
    assert len(compact(envelope([0, exact + "x"]))) == 65537
    nested = 0
    for _ in range(13):
        nested = [nested]
    # root + tagged value + collection + 13 nested containers = depth 16
    assert encode_json(envelope([0, nested]), limits=LIMITS)
    # Count: root/key + tagged object/two keys/two values + collection = 7,
    # then zero, nested array, and 16375 child zeros = 16384 occurrences.
    exact_values = [0, [0] * 16375]
    assert encode_json(envelope(exact_values), limits=LIMITS)
    for calculate in (common.gcd_values, common.lcm_values):
        rejects("invalid_command", calculate, [0, exact])
        rejects("size_limit", calculate, [0, exact + "x"])
        rejects("invalid_command", calculate, [0, nested])
        rejects("size_limit", calculate, [0, [nested]])
        rejects("invalid_command", calculate, exact_values)
        rejects("size_limit", calculate, [0, [0] * 16376])
        # A valid <=256-bit integer collection can exceed the byte budget.
        rejects("size_limit", calculate, [MAXIMUM] * 1024)
    guard = sys.get_int_max_str_digits()
    rejects("size_limit", common.lcm_values, [0, 10**5000])
    assert sys.get_int_max_str_digits() == guard


def test_valid_integer_collection_at_complete_tagged_byte_boundary():
    # 988 63-digit integers and 36 62-digit integers, plus 1023 commas and
    # the 37-byte empty tagged request, occupy exactly 65536 bytes.
    values = [10**61] * 36 + [10**62] * 988
    assert len(compact({"values": tagged(values)})) == 65536
    assert common.gcd_values(values) == 10**61
    assert common.lcm_values(values) == 10**62
    assert common.execute_gcd(None, observed(values)) == {"value": tagged(10**61)}
    assert common.execute_lcm(None, observed(values)) == {"value": tagged(10**62)}
    values[0] = 10**62
    assert len(compact({"values": tagged(values)})) == 65537
    for calculate in (common.gcd_values, common.lcm_values):
        rejects("size_limit", calculate, values)


def test_observation_budgets_complete_validation_and_independent_containers():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"},
              "revision": "r" * 70000}
    inputs = observed([84, -30, 18])
    inputs["values"]["sources"] = [source]
    before = deepcopy(inputs)
    first = common.execute_gcd(None, inputs)
    assert first == {"value": tagged(6)}
    first["value"]["value"] = 999
    assert common.execute_gcd(None, inputs) == {"value": tagged(6)}
    assert inputs == before  # provenance retains ordinary budgets >64 KiB
    for execute in (common.execute_gcd, common.execute_lcm):
        for bad in ({}, DictSubclass(observed([1])), {"other": observed([1])},
                    {"values": {"value": tagged([1])}},
                    {"values": {"value": tagged([1]), "sources": [None]}},
                    {"values": {"value": {"kind": "text", "value": "1"}, "sources": []}},
                    {**observed([1]), "unused": float("nan")}):
            rejects("invalid_command", execute, None, bad)
        for unused, code in (({"private": "\ud800"}, "invalid_utf8"),
                             (IntSubclass(1), "invalid_command"),
                             ([0] * 100001, "size_limit")):
            request = observed([0])
            request["unused"] = unused
            rejects(code, execute, None, request)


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
    for module in (common, library, math_nodes, text_module):
        installed = Path(module.__file__).resolve()
        source = candidate / "src" / "plaina" / installed.name
        assert not installed.is_relative_to(candidate / "src")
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


def set_text(runtime, node, text):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


@contextmanager
def evaluations():
    calls = []
    previous = sys.getprofile()
    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name in {
                "gcd_values", "lcm_values", "execute_decode_json", "execute_equal", "text", "execute_sink"}:
            calls.append(frame.f_code.co_name)
    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


SINK = b'''from pathlib import Path
def execute_sink(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(b"effect\\n")
    return {"value": inputs["input"]}
'''


def build_graph(runtime, root, sink_path):
    modules = {"common": common, "library": library, "math": math_nodes, "text": text_module}
    code = {name: publish(runtime, root, name + ".py", Path(module.__file__).read_bytes())
            for name, module in modules.items()}
    code["sink"] = publish(runtime, root, "sink.py", SINK)
    bodies = {"text": text_definition(code["text"]),
              "decode": library.node_definition(code["library"], "decode_json"),
              "equal": math_nodes.math_definition(code["math"], "equal"),
              **{op: common.common_definition(code["common"], op) for op in ("gcd", "lcm")}}
    sink = deepcopy(bodies["equal"])
    sink["ports"] = [port("input", "in", schema=bodies["equal"]["ports"][-1]["type"]),
                     port("run", "in", action=True), deepcopy(bodies["equal"]["ports"][-1])]
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink["implementation"]["code"] = {**code["sink"], "entrypoint": "execute_sink"}
    bodies["sink"] = sink
    definitions = {name: put(runtime, body) for name, body in bodies.items()}
    edits = [add("text", definitions["text"], initial={"text": "[84,-30,18]"}),
             add("decode", definitions["decode"]),
             binding(("text", "value"), ("decode", "input"))]
    for op, expected in (("gcd", 6), ("lcm", 1260)):
        edits += [add(op, definitions[op]), add(op + "_equal", definitions["equal"], {"right": tagged(expected)}),
                  binding(("decode", "value"), (op, "values")),
                  binding((op, "value"), (op + "_equal", "left"))]
    edits += [add("sink", definitions["sink"], {"sink": str(sink_path)}),
              binding(("lcm_equal", "value"), ("sink", "input"))]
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


def test_installed_composition_retention_correction_replay_and_real_reopen(tmp_path, installed_candidate):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "effect"
    sink.write_bytes(b"unchanged\x00\r\n")
    retained = []
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        empty = rows(runtime, True)
        root = page(runtime)
        with evaluations() as calls:
            nodes, definitions, code = build_graph(runtime, root, sink)
        assert calls == [] and rows(runtime, True) == empty
        assert_source_storage(runtime, code, installed_candidate)
        preimage = rows(runtime)
        for _ in range(2):
            assert evaluate(runtime, nodes["gcd"])["value"] == tagged(6)
            assert evaluate(runtime, nodes["lcm"])["value"] == tagged(1260)
            assert evaluate(runtime, nodes["gcd_equal"])["value"] == tagged(True)
            assert evaluate(runtime, nodes["lcm_equal"])["value"] == tagged(True)
        assert rows(runtime) == preimage and rows(runtime, True) == empty
        sources = [{"kind": "state", "ref": nodes["text"],
                    "revision": runtime.inspect(nodes["text"])["body"]["state_revision"]},
                   {"kind": "definition", **definitions["text"]},
                   {"kind": "definition", **definitions["decode"]}]
        original = request(runtime, nodes["gcd"], "original-gcd")
        receipt = runtime.invoke(original)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        body = runtime.inspect(receipt["refs"]["execution"])["body"]
        output = {"value": tagged(6), "sources": sources + [{"kind": "definition", **definitions["gcd"]}]}
        assert body["status"] == "succeeded" and body["dispatch"] == "not_dispatched"
        assert body["inputs"] == {"values": {"value": tagged([84, -30, 18]), "sources": sources}}
        assert body["definition"] == definitions["gcd"] and body["outputs"] == {"value": output}
        assert saved(runtime, receipt) == output
        closure = runtime.inspect(body["closure"])["body"]
        assert closure["nodes"][nodes["gcd"]["object"]]["definition"]["implementation"]["code"] == {
            **code["common"], "entrypoint": "execute_gcd"}
        assert len(rows(runtime, True)["executions"]) == 1
        retained.append((original, receipt, body, output))
        # Each deliberate invocation retains its own leaf, never its producers
        # or connected consumers. Literal results are independent of leaf code.
        for name, expected in (("text", {"kind": "text", "value": "[84,-30,18]"}),
                               ("decode", tagged([84, -30, 18])), ("lcm", tagged(1260)),
                               ("gcd_equal", tagged(True)), ("lcm_equal", tagged(True))):
            req = request(runtime, nodes[name], "retain-" + name)
            rec = runtime.invoke(req)
            record = runtime.inspect(rec["refs"]["execution"])["body"]
            value = saved(runtime, rec)
            assert record["status"] == "succeeded" and value["value"] == expected
            retained.append((req, rec, record, value))
        assert len(rows(runtime, True)["executions"]) == 6
        # Mutating returned containers does not rewrite accepted evidence.
        saved(runtime, receipt)["sources"][0]["revision"] = "changed"
        runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"]["values"]["value"]["value"].append(9)
        assert saved(runtime, receipt) == output
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
        set_text(runtime, nodes["text"], "[0,6,true]")
        preimage = rows(runtime)
        for _ in range(2):
            assert evaluate(runtime, nodes["lcm"])["error"]["code"] == "invalid_command"
        assert rows(runtime) == preimage
        failed_request = request(runtime, nodes["lcm"], "invalid-later")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_command"
        assert failure["inputs"]["values"]["value"] == tagged([0, 6, True])
        set_text(runtime, nodes["text"], "[84,-30,18]")
        assert len(rows(runtime, True)["executions"]) == 7
        corrected_request = request(runtime, nodes["lcm"], "corrected-later")
        corrected = runtime.invoke(corrected_request)
        corrected_body = runtime.inspect(corrected["refs"]["execution"])["body"]
        corrected_output = saved(runtime, corrected)
        assert corrected_body["status"] == "succeeded" and corrected_output["value"] == tagged(1260)
        assert corrected_body["inputs"]["values"]["sources"][0] != sources[0]
        retained.append((corrected_request, corrected, corrected_body, corrected_output))
        assert len(rows(runtime, True)["executions"]) == 8
        assert sink.read_bytes() == b"unchanged\x00\r\n"
        # Positive control: this is a real connected effect, not an inert fake.
        sink_request = request(runtime, nodes["sink"], "deliberate-sink")
        sink_receipt = runtime.invoke(sink_request)
        sink_body = runtime.inspect(sink_receipt["refs"]["execution"])["body"]
        sink_output = saved(runtime, sink_receipt)
        assert sink_body["status"] == "succeeded" and sink_body["dispatch"] == "observed"
        assert sink.read_bytes() == b"unchanged\x00\r\neffect\n"
        retained.append((sink_request, sink_receipt, sink_body, sink_output))
        preimage = rows(runtime)
    with open_workspace(workspace) as reopened:
        assert rows(reopened) == preimage
        with evaluations() as calls:
            for req, rec, record, value in retained:
                assert reopened.invoke(req) == rec
                assert reopened.inspect(rec["refs"]["execution"])["body"] == record
                assert saved(reopened, rec) == value
            assert reopened.invoke(failed_request) == failed
            assert reopened.inspect(failed["refs"]["execution"])["body"] == failure
            assert saved(reopened, failed)["error"]["code"] == "execution_unsuccessful"
        assert calls == [] and rows(reopened) == preimage
        assert_source_storage(reopened, code, installed_candidate)
        assert len(rows(reopened, True)["executions"]) == 9
        assert sink.read_bytes() == b"unchanged\x00\r\neffect\n"
        conflict = deepcopy(original)
        conflict["args"]["inputs"] = {"values": tagged([1])}
        assert reopened.invoke(conflict)["error"]["code"] == "command_conflict"


def test_declaration_schemas_detachment_and_source_artifact_refusals(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        code = publish(runtime, root, "common.py", Path(common.__file__).read_bytes())
        original = deepcopy(code)
        before = rows(runtime)
        for op in ("gcd", "lcm"):
            with evaluations() as calls:
                body = common.common_definition(code, op)
            assert calls == [] and rows(runtime) == before
            validate_record("Definition", body)
            generic = library.node_definition(code, "decode_json")["ports"][-1]["type"]
            numeric = math_nodes.math_definition(code, "equal")["ports"][1]["type"]
            assert body["ports"] == [port("run", "in", action=True),
                port("values", "in", schema=generic), port("value", schema=numeric)]
            assert body["execution"] == {"behavior": "pure", "effects": []}
            assert body["defaults"] == {}
            assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
            assert body["implementation"]["code"] == {**original, "entrypoint": "execute_" + op}
            body["ports"][1]["type"]["properties"]["value"]["type"] = "array"
            body["implementation"]["code"]["source"]["object"] = "changed"
            assert code == original
            assert common.common_definition(code, op)["ports"][1]["type"] == generic
        for invalid in (None, True, "GCD", "sum", StringSubclass("gcd")):
            rejects("invalid_selection", common.common_definition, code, invalid)
        for field in ("sha256", "artifact_sha256"):
            bad = common.common_definition(code, "gcd")
            bad["implementation"]["code"][field] = "0" * 64
            preimage = rows(runtime, True)
            receipt = runtime.invoke({"id": "bad-" + field, "op": "definition.put", "args": {"body": bad}})
            assert receipt["disposition"] == "rejected"
            assert receipt["error"]["code"] == ("integrity_error" if field == "sha256" else "invalid_version")
            assert rows(runtime, True) == preimage


def test_admission_refusal_has_no_occurrence_semantic_failure_is_retained(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        code = publish(runtime, root, "common.py", Path(common.__file__).read_bytes())
        definition = put(runtime, common.common_definition(code, "lcm"))
        node = edit(runtime, root, [add("lcm", definition)])["refs"]["lcm"]
        before = rows(runtime, True)
        for index, (inputs, expected) in enumerate([
                ({}, "missing_port"), ({"values": {"kind": "text", "value": "[1]"}}, "invalid_command"),
                ({"values": {"kind": "json"}}, "invalid_command")]):
            refused = runtime.invoke(request(runtime, node, "refused-" + str(index), inputs))
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == expected
            assert "execution" not in refused["refs"] and rows(runtime, True) == before
        records = []
        for index, (values, expected) in enumerate([
                ([0, 6, True], "invalid_command"), ([0, 6, 6.0], "invalid_command"),
                ([0, "private-payload"], "invalid_command"), ([0, 1 << 256], "size_limit"),
                ([1] * 1025, "size_limit"), ([MAXIMUM] * 1024, "size_limit")]):
            req = request(runtime, node, "semantic-" + str(index), {"values": tagged(values)})
            receipt = runtime.invoke(req)
            assert receipt["disposition"] == "accepted" and receipt["error"] is None
            record = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert record["status"] == "failed" and record["outputs"] is None
            assert record["error"]["code"] == expected
            assert record["inputs"] == observed(values)
            assert "private-payload" not in str(record["error"])
            records.append((req, receipt, record))
        preimage = rows(runtime)
    with open_workspace(tmp_path) as reopened:
        with evaluations() as calls:
            for req, receipt, record in records:
                assert reopened.invoke(req) == receipt
                assert reopened.inspect(receipt["refs"]["execution"])["body"] == record
                assert saved(reopened, receipt)["error"]["code"] == "execution_unsuccessful"
        assert calls == [] and rows(reopened) == preimage
