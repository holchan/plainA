"""Literal run oracles and installed FileStore/SQLite retention boundaries.

Build the exact candidate with this file's command-line mode before pytest:
python -B tests/test_json_runs.py --install-candidate <new-task-scratch-directory>
Use its target as PYTHONPATH for the configured pytest command.
"""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from urllib.parse import urlsplit
from urllib.request import url2pathname
import uuid
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]


def install_candidate(scratch):
    """Build copied sources and install only into a task-owned isolated target."""
    scratch = Path(scratch).resolve()
    scratch.mkdir(parents=True, exist_ok=False)
    source = scratch / "source"
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "MANIFEST.in"):
        shutil.copyfile(ROOT / name, source / name)
    shutil.copytree(ROOT / "src", source / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    temporary = scratch / "temp"
    temporary.mkdir()
    environment = {**os.environ, "TMP": str(temporary), "TEMP": str(temporary),
                   "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    wheels, target = scratch / "wheels", scratch / "target"
    for args in (
        ["wheel", "--no-build-isolation", "--wheel-dir", str(wheels), str(source)],
        ["install", "--no-compile", "--target", str(target)],
    ):
        if args[0] == "install":
            wheel, = wheels.glob("*.whl")
            args.append(str(wheel))
        result = subprocess.run([sys.executable, "-I", "-B", "-m", "pip", *args,
            "--no-index", "--no-deps", "--no-cache-dir"], cwd=scratch, env=environment,
            capture_output=True, text=True, encoding="utf-8", timeout=120,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        print(result.stdout)
        if result.stderr:
            print(result.stderr, file=sys.stderr)
        result.check_returncode()
    evidence = {"target": str(target), "wheel": str(wheel),
                "artifact_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}
    (scratch / "candidate.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps(evidence))


if __name__ == "__main__":
    assert len(sys.argv) == 3 and sys.argv[1] == "--install-candidate"
    install_candidate(sys.argv[2])
    raise SystemExit(0)


import pytest

from plaina import json_runs as runs, node_library as library, text as text_module
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore

LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MESSAGE = "JSON runs request rejected"
ORIGINAL = [{"value": "a", "start": 0, "count": 2},
            {"value": "b", "start": 2, "count": 1},
            {"value": "a", "start": 3, "count": 1}]
REVISED = [{"value": "a", "start": 0, "count": 2},
           {"value": "b", "start": 2, "count": 2}]


@pytest.fixture(scope="session", autouse=True)
def installed_candidate():
    metadata = importlib.metadata.distribution("plaina")
    receipt = json.loads(metadata.read_text("direct_url.json"))
    wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == digest
    with ZipFile(wheel) as archive:
        for module in (runs, library, text_module):
            installed = Path(module.__file__).resolve()
            relative = "plaina/" + installed.name
            assert installed == Path(metadata.locate_file(relative)).resolve()
            assert not installed.is_relative_to(ROOT / "src"), "Use the isolated installed wheel"
            assert installed.read_bytes() == archive.read(relative) == (ROOT / "src" / relative).read_bytes()
    return digest


def tagged(value):
    return {"kind": "json", "value": value}


def request(value):
    return {"input": tagged(value)}


def rejected(value, code):
    with pytest.raises(ApiError) as caught:
        runs.runs_of_values(value)
    assert caught.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_literal_maximal_runs_and_empty_input():
    assert runs.runs_of_values(["a", "a", "b", "a"]) == ORIGINAL
    assert runs.runs_of_values([]) == []
    assert runs.runs_of_values([None, None, False, False, None]) == [
        {"value": None, "start": 0, "count": 2},
        {"value": False, "start": 2, "count": 2},
        {"value": None, "start": 4, "count": 1}]


def test_complete_structural_values_first_key_order_and_detached_aliases():
    first = {"z": [1, {"a": False, "b": None}], "a": "caf\u00e9\U0001f680"}
    equal = {"a": "caf\u00e9\U0001f680", "z": [1, {"b": None, "a": False}]}
    ref = {"kind": "ref", "value": {"workspace": "absent", "object": "never-read"}}
    source = [first, equal, [1, 2], [2, 1], first, ref, ref]
    result = runs.runs_of_values(source)
    assert result == [{"value": first, "start": 0, "count": 2},
                      {"value": [1, 2], "start": 2, "count": 1},
                      {"value": [2, 1], "start": 3, "count": 1},
                      {"value": first, "start": 4, "count": 1},
                      {"value": ref, "start": 5, "count": 2}]
    assert list(result[0]["value"]) == ["z", "a"]
    assert list(result[0]["value"]["z"][1]) == ["a", "b"]
    result[0]["value"]["z"][1]["a"] = "changed output"
    assert result[3]["value"] == first and first == equal
    first["z"].append("changed input")
    assert result[3]["value"]["z"] == [1, {"a": False, "b": None}]
    again = runs.runs_of_values([ref, "gap", ref])
    again[0]["value"]["value"]["object"] = "changed"
    assert again[2]["value"] == ref


def test_builtin_scalar_types_and_nested_signed_zeros_remain_distinct():
    values = [False, 0, 0.0, -0.0, True, 1, 1.0, "1", None,
              {"n": 0.0}, {"n": -0.0}, [False], [0], [0.0], [-0.0]]
    result = runs.runs_of_values(values)
    assert [row["start"] for row in result] == list(range(15))
    assert [row["count"] for row in result] == [1] * 15
    assert [type(row["value"]) for row in result[:9]] == [bool, int, float, float, bool, int, float, str, type(None)]
    assert math.copysign(1, result[2]["value"]) == 1
    assert math.copysign(1, result[3]["value"]) == -1
    assert math.copysign(1, result[9]["value"]["n"]) == 1
    assert math.copysign(1, result[10]["value"]["n"]) == -1
    assert math.copysign(1, result[13]["value"][0]) == 1
    assert math.copysign(1, result[14]["value"][0]) == -1
    assert runs.runs_of_values([-0.0, -0.0])[0]["count"] == 2


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


class StrSubclass(str):
    pass


class DictSubclass(dict):
    pass


@pytest.mark.parametrize("value", [None, {}, (), "private-payload", ListSubclass([])])
def test_only_builtin_lists_are_accepted(value):
    rejected(value, "invalid_command")


@pytest.mark.parametrize("later,code", [
    (object(), "invalid_command"), ((1,), "invalid_command"),
    ({1: "private-payload"}, "invalid_command"), (ListSubclass([]), "invalid_command"),
    (IntSubclass(1), "invalid_command"), (StrSubclass("x"), "invalid_command"),
    (DictSubclass(x=1), "invalid_command"), ({StrSubclass("x"): 1}, "invalid_command"),
    (float("nan"), "invalid_command"), (float("inf"), "invalid_command"),
    (float("-inf"), "invalid_command"), ({"private-payload": "\ud800"}, "invalid_utf8"),
    ({"\udfff": 0}, "invalid_utf8"), (10 ** 5000, "size_limit"),
], ids=["object", "tuple", "key", "list-subclass", "int-subclass", "str-subclass",
        "dict-subclass", "key-subclass", "nan", "inf", "negative-inf", "surrogate-value",
        "surrogate-key", "integer-conversion"])
def test_malformed_later_member_after_long_duplicate_run_rejects_whole_input(later, code):
    source = [{"same": [None, False]}] * 1023 + [later]
    with leaf_calls() as calls:
        rejected(source, code)
    assert "_same" not in calls
    assert source[-1] is later and len(source) == 1024


def test_cycles_and_inclusive_input_and_wrapper_count_limits():
    cycle = []
    cycle.append(cycle)
    rejected([0] * 1023 + [cycle], "invalid_command")
    assert cycle[0] is cycle
    assert runs.runs_of_values([None] * 1024) == [{"value": None, "start": 0, "count": 1024}]
    result = runs.runs_of_values(list(range(1024)))
    assert len(result) == 1024
    assert result[0] == {"value": 0, "start": 0, "count": 1}
    assert result[-1] == {"value": 1023, "start": 1023, "count": 1}
    rejected([None] * 1025, "size_limit")


def test_inclusive_escaped_tagged_request_and_result_byte_limits():
    def byte_count(envelope):
        return len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    escaped = '"\\\n\u00e9'
    payload = escaped * 8184 + "xxxxxx"
    expected = [{"value": payload, "start": 0, "count": 1}]
    assert byte_count(tagged(expected)) == 65536
    assert len(encode_json(tagged(expected), limits=LIMITS)) == 65536
    assert runs.runs_of_values([payload]) == expected
    assert byte_count(tagged([{"value": payload + "x", "start": 0, "count": 1}])) == 65537
    encode_json(request([payload + "x"]), limits=LIMITS)
    rejected([payload + "x"], "size_limit")
    request_payload = "x" * 65498
    assert len(encode_json(request([request_payload]), limits=LIMITS)) == 65536
    rejected([request_payload], "size_limit")
    with pytest.raises(SerializationError, match="byte_limit"):
        encode_json(request([request_payload + "x"]), limits=LIMITS)
    rejected([request_payload + "x"], "size_limit")
    assert runs.runs_of_values(["x" * 100] * 635) == [{"value": "x" * 100, "start": 0, "count": 635}]
    rejected(["x" * 100] * 636, "size_limit")
    prefix = escaped * 24 + "xxxx"
    exact_request = [prefix] + ["x" * 100] * 634
    assert byte_count(request(exact_request)) == 65536
    assert len(encode_json(request(exact_request), limits=LIMITS)) == 65536
    assert runs.runs_of_values(exact_request) == [
        {"value": prefix, "start": 0, "count": 1},
        {"value": "x" * 100, "start": 1, "count": 634}]
    exact_request[0] += "x"
    assert byte_count(request(exact_request)) == 65537
    rejected(exact_request, "size_limit")


def test_inclusive_request_and_wrapper_depth_and_value_occurrence_limits():
    nested = 0
    for _ in range(13):
        nested = [nested]
    expected = [{"value": nested, "start": 0, "count": 1}]
    encode_json(request([nested]), limits=LIMITS)
    encode_json(tagged(expected), limits=LIMITS)
    assert runs.runs_of_values([nested]) == expected
    with pytest.raises(SerializationError, match="depth_limit"):
        encode_json(request([[nested]]), limits=LIMITS)
    with pytest.raises(SerializationError, match="depth_limit"):
        encode_json(tagged([{"value": [nested], "start": 0, "count": 1}]), limits=LIMITS)
    rejected([[nested]], "size_limit")
    rows = [[index] + [0] * 8 for index in range(1024)]
    rows[0] = [0] * 4
    result = runs.runs_of_values(rows)
    assert len(result) == 1024 and result[-1] == {"value": [1023] + [0] * 8, "start": 1023, "count": 1}
    encode_json(tagged(result), limits=LIMITS)
    rows[0].append(0)
    encode_json(request(rows), limits=LIMITS)
    with pytest.raises(SerializationError, match="value_limit"):
        encode_json(tagged([{"value": row, "start": index, "count": 1}
                            for index, row in enumerate(rows)]), limits=LIMITS)
    rejected(rows, "size_limit")
    duplicates = [[0] * 15 for _ in range(1024)]
    duplicates[0] = [0] * 8
    assert len(runs.runs_of_values(duplicates)) == 2
    duplicates[0].append(0)
    with pytest.raises(SerializationError, match="value_limit"):
        encode_json(request(duplicates), limits=LIMITS)
    rejected(duplicates, "size_limit")


@pytest.mark.parametrize("mixed", [False, True], ids=["arrays", "mixed-objects"])
def test_complete_request_and_result_share_the_same_inclusive_depth(mixed):
    member = "leaf"
    for depth in range(13):
        member = {"nested": member} if mixed and depth % 2 else [member]
    expected = [{"value": member, "start": 0, "count": 2}]
    encode_json(request([member, member]), limits=LIMITS)
    encode_json(tagged(expected), limits=LIMITS)
    assert runs.runs_of_values([member, member]) == expected
    assert runs.execute_runs(None, {"input": {"value": tagged([member, member])}}) == {
        "value": tagged(expected)}
    for envelope in (request([[member]]), tagged([{"value": [member], "start": 0, "count": 1}])):
        with pytest.raises(SerializationError, match="depth_limit"):
            encode_json(envelope, limits=LIMITS)
    rejected([[member]], "size_limit")


@pytest.mark.parametrize("inputs", [None, {}, {"input": None},
    {"input": {"value": {"kind": "text", "value": "private-payload"}}},
    {"input": {"value": {"kind": "json", "value": [], "extra": 0}}},
    {"input": {"value": {"kind": StrSubclass("json"), "value": []}}},
    {StrSubclass("input"): {"value": tagged([])}},
    {"input": {StrSubclass("value"): tagged([])}},
    {"input": {"value": {StrSubclass("kind"): "json", "value": []}}},
    {"input": {"value": tagged([])}, "unused": {"value": tagged(object())}},
])
def test_leaf_abi_refuses_malformed_or_extra_operands(inputs):
    with pytest.raises(ApiError) as caught:
        runs.execute_runs(None, inputs)
    assert caught.value.error == {"code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}


def command(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["disposition"] == "accepted" and receipt["error"] is None, receipt
    return receipt


def publish(runtime, root, module=None, data=None, name=None):
    data = Path(module.__file__).read_bytes() if module else data
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": name or Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert isinstance(runtime.sources, FileStore)
    observation = runtime.read({"kind": "capture", "capture": capture})
    digest = hashlib.sha256(data).hexdigest()
    assert observation["value"] == {"kind": "text", "value": data.decode("utf-8")}
    assert observation["sources"][0]["revision"] == digest
    assert runtime.inspect(capture)["revision"] == digest
    return {"source": capture, "sha256": digest,
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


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


def wire(source, target):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}}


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
        ids = database.execute("SELECT id FROM objects WHERE kind='execution' ORDER BY id").fetchall()
        assert ids == database.execute("SELECT id FROM executions ORDER BY id").fetchall()
        assert database.execute("SELECT * FROM slots").fetchall() == []
        return {row[0] for row in ids}


def set_text(runtime, node, document):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": document}})


@contextmanager
def leaf_calls():
    """Observe real loading/evaluation; replace no persistence or execution code."""
    calls, previous = [], sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name in (
                "_leaf", "evaluate", "load_leaf", "runs_of_values", "_same", "execute_text", "execute_decode_json"):
            calls.append(frame.f_code.co_name)

    sys.setprofile(observe)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


@pytest.fixture
def graph(tmp_path, installed_candidate):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        root = command(runtime, "composition.create", {"name": "Adjacent observations"})["refs"]["composition"]
        yield runtime, root, publish(runtime, root, runs)


def test_detached_ordinary_declaration_and_inert_construction(graph):
    runtime, _, captured = graph
    before, original = snapshot(runtime), deepcopy(captured)
    with leaf_calls() as calls:
        body = runs.runs_definition(captured)
        assert calls == []
    generic = library.node_definition(captured, "select")["ports"][0]["type"]
    assert body == {
        "ports": [{"id": key, "direction": direction, "type": schema, "cardinality": "one", "mode": mode}
                  for key, direction, schema, mode in (
                      ("input", "in", generic, "value"), ("run", "in", {"type": "null"}, "action"),
                      ("value", "out", generic, "value"))],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**original, "entrypoint": "execute_runs"}}}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert body["ports"][-1]["type"] == generic
    assert captured == original and runs.runs_definition(captured)["ports"][0]["type"] == generic
    assert snapshot(runtime) == before and execution_ids(runtime) == set()


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_source_digest_and_artifact_refusal(graph, field, error):
    runtime, _, captured = graph
    body = runs.runs_definition(captured)
    body["implementation"]["code"][field] = "0" * 64
    receipt = runtime.invoke({"id": "invalid-code", "op": "definition.put", "args": {"body": body}})
    assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
    assert execution_ids(runtime) == set()


@pytest.mark.parametrize("inputs,error", [({}, "missing_port"),
    ({"input": {"kind": "text", "value": "private-payload"}}, "invalid_command"),
    ({"input": {"value": []}}, "invalid_command")])
def test_admission_refusal_creates_no_occurrence(graph, inputs, error):
    runtime, root, captured = graph
    node = edit(runtime, root, [add("runs", put(runtime, runs.runs_definition(captured)))])["runs"]
    args = submission(runtime, node, inputs)
    receipt = runtime.invoke({"id": "refused", "op": "execution.submit", "args": args})
    assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
    assert receipt["error"]["code"] == error and "private-payload" not in str(receipt)
    assert execution_ids(runtime) == set()


def workflow(runtime, root, captured, loaded, written):
    library_code = publish(runtime, root, library)
    definitions = {op: put(runtime, library.node_definition(library_code, op))
                   for op in ("decode_json", "select", "encode_json")}
    definitions["text"] = put(runtime, text_definition(publish(runtime, root, text_module)))
    definitions["runs"] = put(runtime, runs.runs_definition(captured))
    source = ("from pathlib import Path\n"
        f"with Path({str(loaded)!r}).open('ab') as stream: stream.write(b'load')\n"
        "def execute(context, inputs):\n"
        f"    with Path({str(written)!r}).open('ab') as stream:\n"
        "        stream.write(inputs['input']['value']['value'].encode('utf-8'))\n"
        "    return {'value': inputs['input']}\n").encode()
    sink = library.node_definition(publish(runtime, root, data=source, name="sink.py"), "encode_json")
    sink["implementation"]["code"]["entrypoint"] = "execute"
    sink["ports"][0]["type"] = deepcopy(sink["ports"][-1]["type"])
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    definitions["sink"] = put(runtime, sink)
    refs = edit(runtime, root, [
        add("text", definitions["text"], state={"text": "[]"}),
        add("decode", definitions["decode_json"]), add("runs", definitions["runs"]),
        add("select", definitions["select"], {"path": tagged([2, "start"])}),
        add("encode", definitions["encode_json"]), add("sink", definitions["sink"])])
    edit(runtime, root, [wire("text", "decode"), wire("decode", "runs"),
        wire("runs", "select"), wire("select", "encode"), wire("encode", "sink")])
    return refs, definitions


def test_public_composition_retains_exact_runs_failed_correction_and_reopen(graph, tmp_path):
    runtime, root, captured = graph
    loaded, written = tmp_path / "loaded", tmp_path / "written"
    loaded.write_bytes(b"original-source")
    written.write_bytes(b"original-effect")
    source_preimages = {Path(module.__file__): Path(module.__file__).read_bytes()
                        for module in (runs, library, text_module)}
    with leaf_calls() as calls:
        refs, definitions = workflow(runtime, root, captured, loaded, written)
        set_text(runtime, refs["text"], '["a","a","b","a"]')
        assert calls == [] and execution_ids(runtime) == set()
        before = snapshot(runtime)
        for _ in range(2):
            assert preview(runtime, refs["runs"])["value"] == tagged(ORIGINAL)
            assert preview(runtime, refs["select"])["value"] == tagged(3)
            assert preview(runtime, refs["encode"])["value"] == {"kind": "text", "value": "3"}
            assert preview(runtime, refs["sink"])["error"]["code"] == "activation_required"
        assert calls and snapshot(runtime) == before and execution_ids(runtime) == set()
        args = submission(runtime, refs["runs"])
        original = command(runtime, "execution.submit", args, "original-runs")
        saved = runtime.read(output(original))
        evidence = runtime.inspect(original["refs"]["execution"])["body"]
        def_source = lambda name: {"kind": "definition", **definitions[name]}
        consumed = [{"kind": "state", "ref": refs["text"],
                     "revision": runtime.inspect(refs["text"])["body"]["state_revision"]},
                    def_source("text"), def_source("decode_json")]
        assert evidence["inputs"] == {"input": {"value": tagged(["a", "a", "b", "a"]), "sources": consumed}}
        assert evidence["definition"] == definitions["runs"] and evidence["status"] == "succeeded"
        assert saved == {"value": tagged(ORIGINAL), "sources": consumed + [def_source("runs")]}
        assert evidence["outputs"] == {"value": saved}
        assert execution_ids(runtime) == {original["refs"]["execution"]["object"]}
        retained_code = []
        for definition in definitions.values():
            record = runtime.inspect(definition["ref"])["body"]["implementation"]["code"]
            observation = runtime.read({"kind": "capture", "capture": record["source"]})
            assert hashlib.sha256(observation["value"]["value"].encode()).hexdigest() == record["sha256"]
            assert observation["sources"][0]["revision"] == record["sha256"]
            assert record["artifact_sha256"] == runtime.describe()["artifact_sha256"]
            retained_code.append((record, observation))
        assert runtime.inspect(definitions["runs"]["ref"])["body"]["implementation"]["code"] == {
            **captured, "entrypoint": "execute_runs"}

        set_text(runtime, refs["text"], '["a","a","b","b"]')
        before = snapshot(runtime)
        assert preview(runtime, refs["runs"])["value"] == tagged(REVISED)
        assert preview(runtime, refs["select"])["error"]["code"] == "invalid_index"
        assert snapshot(runtime) == before
        revised = command(runtime, "execution.submit", args, "revised-runs")
        revised_saved = runtime.read(output(revised))
        assert revised_saved["value"] == tagged(REVISED)
        assert revised_saved["sources"] == [
            {"kind": "state", "ref": refs["text"],
             "revision": runtime.inspect(refs["text"])["body"]["state_revision"]},
            def_source("text"), def_source("decode_json"), def_source("runs")]
        assert consumed[0] not in revised_saved["sources"]
        assert runtime.read(output(original)) == saved
        assert runtime.inspect(original["refs"]["execution"])["body"] == evidence

        set_text(runtime, refs["text"], "[")
        refused = runtime.invoke({"id": "malformed-json", "op": "execution.submit", "args": args})
        assert refused["disposition"] == "rejected" and refused["refs"] == {}
        assert refused["error"]["code"] == "invalid_json"
        assert len(execution_ids(runtime)) == 2
        set_text(runtime, refs["text"], '"private-payload"')
        before = snapshot(runtime)
        assert preview(runtime, refs["runs"])["error"]["code"] == "invalid_command"
        assert snapshot(runtime) == before
        failed = command(runtime, "execution.submit", args, "failed-runs")
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["inputs"]["input"]["value"] == tagged("private-payload")
        assert failure["error"] == {"code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}
        assert runtime.read(output(failed))["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs["text"], '["a","a","b","a"]')
        corrected = command(runtime, "execution.submit", args, "corrected-runs")
        assert runtime.read(output(corrected))["value"] == tagged(ORIGINAL)
        before, count = snapshot(runtime), len(calls)
        path = runtime.workspace.path
        runtime.close()
        with open_workspace(path) as reopened:
            assert snapshot(reopened) == before
            for _ in range(2):
                assert reopened.read(output(original)) == saved
                assert reopened.read(output(revised)) == revised_saved
                assert reopened.read(output(corrected))["value"] == tagged(ORIGINAL)
                assert reopened.read(output(failed))["error"]["code"] == "execution_unsuccessful"
                for identity, receipt in (("original-runs", original), ("revised-runs", revised),
                                           ("failed-runs", failed), ("corrected-runs", corrected)):
                    assert command(reopened, "execution.submit", args, identity) == receipt
            assert len(calls) == count and snapshot(reopened) == before
            assert reopened.inspect(original["refs"]["execution"])["body"] == evidence
            assert reopened.inspect(failed["refs"]["execution"])["body"] == failure
            for record, observation in retained_code:
                assert reopened.read({"kind": "capture", "capture": record["source"]}) == observation
            assert execution_ids(reopened) == {receipt["refs"]["execution"]["object"]
                                               for receipt in (original, revised, failed, corrected)}
            assert loaded.read_bytes() == b"original-source" and written.read_bytes() == b"original-effect"
            assert all(path.read_bytes() == data for path, data in source_preimages.items())
            sink_args = submission(reopened, refs["sink"])
            effect = command(reopened, "execution.submit", sink_args, "deliberate-effect")
            assert loaded.read_bytes() == b"original-sourceload"
            assert written.read_bytes() == b"original-effect3"
        count = len(calls)
        with open_workspace(path) as reopened:
            assert command(reopened, "execution.submit", sink_args, "deliberate-effect") == effect
            assert reopened.read(output(effect))["value"] == {"kind": "text", "value": "3"}
            assert len(calls) == count
            assert loaded.read_bytes() == b"original-sourceload" and written.read_bytes() == b"original-effect3"


def test_retained_output_expansion_failure_then_fresh_corrected_input(graph):
    runtime, root, captured = graph
    node = edit(runtime, root, [add("runs", put(runtime, runs.runs_definition(captured)))])["runs"]
    payload = "x" * 65479
    args = submission(runtime, node, request([payload]))
    receipt = command(runtime, "execution.submit", args, "output-overflow")
    failure = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failure["status"] == "failed" and failure["outputs"] is None
    assert failure["inputs"]["input"]["value"] == tagged([payload])
    assert failure["error"] == {"code": "size_limit", "message": MESSAGE, "refs": [], "evidence": []}
    corrected_args = submission(runtime, node, request(["ok", "ok"]))
    corrected = command(runtime, "execution.submit", corrected_args, "smaller-input")
    expected = tagged([{"value": "ok", "start": 0, "count": 2}])
    assert runtime.read(output(corrected))["value"] == expected
    path = runtime.workspace.path
    runtime.close()
    with open_workspace(path) as reopened, leaf_calls() as calls:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failure
        assert command(reopened, "execution.submit", args, "output-overflow") == receipt
        assert command(reopened, "execution.submit", corrected_args, "smaller-input") == corrected
        assert reopened.read(output(corrected))["value"] == expected
        assert calls == []


def test_documented_public_composition_and_failure_recovery(tmp_path):
    guide = (ROOT / "docs/json-runs.md").read_text(encoding="utf-8")
    example = guide.split("```python\n", 1)[1].split("```", 1)[0]
    environment = {**os.environ, "PYTHONPATH": str(Path(runs.__file__).resolve().parents[1])}
    result = subprocess.run([sys.executable, "-B", "-W", "error", "-c", example], cwd=tmp_path,
        env=environment, capture_output=True, text=True, encoding="utf-8", timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr == ""
    assert result.stdout.strip() == "Retained runs, corrected failure and replay verified"
