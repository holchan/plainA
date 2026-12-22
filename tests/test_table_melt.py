"""Literal melt oracles and exact installed-wheel workflows over real storage."""

from contextlib import closing
from copy import deepcopy
from decimal import Decimal
import hashlib
import importlib
import importlib.metadata
import json
import math
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import url2pathname
from uuid import uuid4

import pytest

from plaina import api, definitions, node_library as library, table_melt as melt
from plaina.runtime import open_workspace
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
MESSAGE = "JSON table melt rejected the request"
RECORDS = [{"name": "Ada", "q1": 2, "q2": 3}, {"name": "Lin", "q1": None, "q2": 4}]
REPORT = [
    {"id": {"name": "Ada"}, "column": "q2", "value": 3},
    {"id": {"name": "Ada"}, "column": "q1", "value": 2},
    {"id": {"name": "Lin"}, "column": "q2", "value": 4},
    {"id": {"name": "Lin"}, "column": "q1", "value": None},
]
PREIMAGE = b"independent scratch preimage"


def run_process(args, cwd):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, capture_output=True,
        text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def installed_identity():
    distribution = importlib.metadata.distribution("plaina")
    receipt = json.loads(distribution.read_text("direct_url.json"))
    wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert artifact == receipt["archive_info"]["hashes"]["sha256"]
    return distribution.locate_file("plaina").resolve(), artifact


def child_identity(directory, *flags):
    probe = run_process([sys.executable, "-B", *flags, "-W", "error", "-c", '''
import importlib.metadata, json
from pathlib import Path
from plaina import table_melt
from plaina.runtime import open_workspace
package = importlib.metadata.distribution("plaina").locate_file("plaina").resolve()
assert Path(table_melt.__file__).resolve() == package / "table_melt.py"
assert table_melt.melt_records([{"q1": 2}], [], ["q1"]) == [{"id": {}, "column": "q1", "value": 2}]
with open_workspace("probe") as runtime:
    print(json.dumps([str(package), runtime.describe()["artifact_sha256"]]))
'''], directory)
    package, artifact = json.loads(probe)
    return Path(package), artifact


@pytest.fixture(scope="module", autouse=True)
def installed_candidate():
    """Exercise the suite's installed wheel and probe a fresh build only in a child."""
    package, original_artifact = installed_identity()
    scratch_root = Path("C:/tmp") if sys.platform == "win32" else ROOT
    scratch_root.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="plaina-melt-", dir=scratch_root) as directory:
        scratch = Path(directory)
        source = scratch / "source"
        source.mkdir()
        for name in ("pyproject.toml", "README.md", "MANIFEST.in"):
            shutil.copy2(ROOT / name, source / name)
        shutil.copytree(ROOT / "src", source / "src",
                        ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"))
        wheels, target = scratch / "wheels", scratch / "target"
        run_process([sys.executable, "-I", "-m", "pip", "wheel", "--no-index", "--no-deps",
            "--no-build-isolation", "--wheel-dir", wheels, source], scratch)
        wheel, = wheels.glob("*.whl")
        run_process([sys.executable, "-I", "-m", "pip", "install", "--no-index", "--no-deps",
            "--no-compile", "--target", target, wheel], scratch)
        modules = [importlib.import_module("plaina." + name) for name in (
            "table_melt", "api", "serialization", "node_library", "definitions",
            "runtime", "sources", "workspace", "text")]
        for module in modules:
            installed = Path(module.__file__).resolve()
            assert not installed.is_relative_to(ROOT / "src")
            assert installed.read_bytes() == (ROOT / "src/plaina" / installed.name).read_bytes()
            assert installed == package / installed.name
            assert installed.read_bytes() == (target / "plaina" / installed.name).read_bytes()
        with open_workspace(scratch / "probe") as runtime:
            artifact = runtime.describe()["artifact_sha256"]
            assert artifact is not None
            assert artifact == original_artifact
        rebuilt_package, artifact = child_identity(target, "-E", "-s")
        assert rebuilt_package == (target / "plaina").resolve()
        assert artifact == hashlib.sha256(wheel.read_bytes()).hexdigest()
        yield package, original_artifact
    assert installed_identity() == (package, original_artifact)


def test_rebuild_preserves_installed_identity_for_parent_and_child(installed_candidate, tmp_path):
    assert installed_identity() == installed_candidate
    assert child_identity(tmp_path) == installed_candidate


def tagged(value):
    return {"kind": "json", "value": value}


def text(value):
    return {"kind": "text", "value": value}


def request_value(records, ids, values):
    return {"input": tagged(records), "id_columns": tagged(ids), "value_columns": tagged(values)}


def compact(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def refuse(records, ids, values, code):
    with pytest.raises(api.ApiError) as failure:
        melt.melt_records(records, ids, values)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_literal_report_and_empty_operands():
    before = deepcopy(RECORDS)
    assert melt.melt_records(RECORDS, ["name"], ["q2", "q1"]) == REPORT
    assert RECORDS == before
    assert melt.melt_records(RECORDS, [], ["q1"]) == [
        {"id": {}, "column": "q1", "value": 2}, {"id": {}, "column": "q1", "value": None}]
    assert melt.melt_records(RECORDS, ["name"], []) == []
    assert melt.melt_records([], ["missing"], ["absent"]) == []
    assert melt.melt_records([], [], []) == []
    assert melt.melt_records([{}, {}], [], []) == []


def test_literal_names_order_types_opaque_references_and_alias_detachment():
    shared = {"items": [None, False, 0, 1.0, -0.0, {"kind": "ref", "value": {
        "workspace": "absent", "object": "never-read"}}]}
    row = {"a.b": shared, "": shared, "__proto__": True, "é": "composed", "e\u0301": "decomposed"}
    result = melt.melt_records([row, row], ["e\u0301", "é", "a.b"], ["", "__proto__"])
    assert result[0] == {"id": {"e\u0301": "decomposed", "é": "composed", "a.b": shared},
                          "column": "", "value": shared}
    assert list(result[0]["id"]) == ["e\u0301", "é", "a.b"]
    assert [r["column"] for r in result] == ["", "__proto__", "", "__proto__"]
    numbers = result[0]["value"]["items"]
    assert [type(v) for v in numbers[:5]] == [type(None), bool, int, float, float]
    assert math.copysign(1, numbers[4]) == -1
    result[0]["id"]["a.b"]["items"].clear()
    assert result[0]["value"] == shared and result[1]["id"]["a.b"] == shared
    result[0]["value"]["items"].append("edit")
    assert result[2]["value"] == shared
    shared["items"].clear()
    assert result[3]["id"]["a.b"]["items"][:4] == [None, False, 0, 1.0]


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


def test_strict_operands_and_every_original_field():
    cases = [
        (None, [], []), ((), [], []), (ListSubclass(), [], []),
        ([], (), []), ([], [], ListSubclass()), ([DictSubclass()], [], []),
        ([{}, []], [], []), ([], [False], []), ([], [], [1]),
        ([], [StringSubclass("private")], []),
    ]
    for args in cases:
        refuse(*args, "invalid_command")
    for bad in (b"private", Decimal("1"), object(), float("nan"), float("inf"),
                float("-inf"), StringSubclass("private"), IntSubclass(1), FloatSubclass(1),
                DictSubclass(), ListSubclass(), {1: 2}, {StringSubclass("k"): 1}):
        # Earlier missing selection and an empty result must not hide later data.
        refuse([{}, {"unused": bad}], [], ["missing"], "invalid_command")
        refuse([{}, {"unused": bad}], [], [], "invalid_command")
    cycle = {"private": []}
    cycle["private"].append(cycle)
    refuse([cycle], [], [], "invalid_command")


def test_unicode_duplicates_overlap_and_missing_later_fields():
    for args in (([], ["\ud800"], []), ([], [], ["\udfff"]),
                 ([{}, {"unused": "\ud800"}], [], ["missing"]),
                 ([{"unused": {"\udfff": 0}}], [], [])):
        refuse(*args, "invalid_utf8")
    for args in (([], ["a", "a"], []), ([], [], ["a", "a"]), ([], ["a"], ["a"]),
                 ([{"a": None}, {}], [], ["a"]), ([{}], ["a"], []),
                 ([{"a": {"b": 1}}], [], ["a.b"])):
        refuse(*args, "invalid_selection")


def test_exact_inclusive_counts_and_one_over():
    rows = [{"v": 0} for _ in range(1024)]
    assert melt.melt_records(rows, [], ["v"]) == [{"id": {}, "column": "v", "value": 0}] * 1024
    refuse(rows + [{"v": 0}], [], [], "size_limit")
    columns = [str(i) for i in range(256)]
    record = dict.fromkeys(columns, None)
    assert melt.melt_records([record], [], columns) == [
        {"id": {}, "column": name, "value": None} for name in columns]
    assert melt.melt_records([record], columns, []) == []
    refuse([], columns + ["over"], [], "size_limit")
    refuse([], [], columns + ["over"], "size_limit")
    assert len(melt.melt_records([record] * 4, [], columns)) == 1024
    # 1025 output rows exactly: five records with 205 selected columns.
    refuse([record] * 5, [], columns[:205], "size_limit")


@pytest.mark.parametrize("unit", ["x", "\x00", "🚀"])
def test_exact_escaped_combined_request_byte_boundary(unit):
    base = [{"unused": ""}]
    overhead = len(compact(request_value(base, [], [])))
    cost = len(compact(unit)) - 2
    count, remainder = divmod(65536 - overhead, cost)
    value = unit * count + "x" * remainder
    rows = [{"unused": value}]
    assert len(compact(request_value(rows, [], []))) == 65536
    assert melt.melt_records(rows, [], []) == []
    refuse([{"unused": value + "x"}], [], [], "size_limit")


@pytest.mark.parametrize("unit", ["x", "\x00", "🚀"])
def test_exact_expanded_tagged_output_byte_boundary(unit):
    # Two repeats of the identifier amplify its escaped size beyond the request.
    base = [{"id": {"name": ""}, "column": "a", "value": 0},
            {"id": {"name": ""}, "column": "b", "value": ""}]
    overhead = len(compact(tagged(base)))
    cost = 2 * (len(compact(unit)) - 2)
    count, remainder = divmod(65536 - overhead, cost)
    identifier = unit * count
    rows = [{"name": identifier, "a": 0, "b": "x" * remainder}]
    expected = [{"id": {"name": identifier}, "column": "a", "value": 0},
                {"id": {"name": identifier}, "column": "b", "value": "x" * remainder}]
    assert len(compact(tagged(expected))) == 65536
    assert len(compact(request_value(rows, ["name"], ["a", "b"]))) < 65536
    assert melt.melt_records(rows, ["name"], ["a", "b"]) == expected
    rows[0]["b"] += "x"
    refuse(rows, ["name"], ["a", "b"], "size_limit")


def nested(value, count):
    for _ in range(count):
        value = [value]
    return value


def test_exact_depth_and_value_occurrence_budgets():
    # request -> tagged value -> records -> record -> twelve cell containers.
    assert melt.melt_records([{"unused": nested(0, 12)}], [], []) == []
    refuse([{"unused": nested(0, 13)}], [], [], "size_limit")
    # Tagged output -> rows -> record -> id -> twelve cell containers also fits.
    assert melt.melt_records([{"id": nested(0, 12), "v": 0}], ["id"], ["v"])[0]["value"] == 0
    refuse([{"id": nested(0, 13), "v": 0}], ["id"], ["v"], "size_limit")
    # Combined request has 22 values before members of the omitted cell list.
    assert melt.melt_records([{"unused": [0] * 16362}], [], []) == []
    refuse([{"unused": [0] * 16363}], [], [], "size_limit")
    # Complete result has 23 values before two repetitions of an id list.
    rows = [{"id": [0] * 8180, "a": None, "b": 0}]
    expected = [{"id": {"id": [0] * 8180}, "column": "a", "value": None},
                {"id": {"id": [0] * 8180}, "column": "b", "value": 0}]
    assert melt.melt_records(rows, ["id"], ["a", "b"]) == expected
    rows[0]["b"] = [0]  # 16384 values exactly, then 16385.
    assert melt.melt_records(rows, ["id"], ["a", "b"])[1]["value"] == [0]
    rows[0]["b"].append(0)
    refuse(rows, ["id"], ["a", "b"], "size_limit")
    assert api.MAX_BYTES == 1048576 and api.MAX_DEPTH == 64


def test_declaration_and_direct_observations():
    code = {"source": {"workspace": "example", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    before = deepcopy(code)
    body = melt.melt_definition(code)
    assert code == before
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_melt"}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    generic = library.node_definition(code, "encode_json")["ports"][0]["type"]
    assert body["ports"] == [
        {"id": name, "direction": "in", "type": generic, "cardinality": "one", "mode": "value"}
        for name in ("input", "id_columns", "value_columns")
    ] + [{"id": "run", "direction": "in", "type": {"type": "null"}, "cardinality": "one", "mode": "action"},
         {"id": "value", "direction": "out", "type": generic, "cardinality": "one", "mode": "value"}]
    clean = deepcopy(body)
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    assert melt.melt_definition(code) == clean
    inputs = {name: {"value": value, "sources": []}
              for name, value in request_value(RECORDS, ["name"], ["q2", "q1"]).items()}
    original = deepcopy(inputs)
    assert melt.execute_melt(None, inputs) == {"value": tagged(REPORT)}
    assert inputs == original
    for malformed in (None, {}, {"input": tagged([])}, {**inputs, "extra": {}},
                      {**inputs, "id_columns": {"value": text("private"), "sources": []}},
                      {**inputs, "value_columns": {"value": tagged([]), "sources": [None]}}):
        with pytest.raises(api.ApiError) as failure:
            melt.execute_melt(None, malformed)
        assert failure.value.error == {"code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}
    bad = deepcopy(inputs)
    bad["input"]["value"]["value"][1]["unused"] = IntSubclass(1)
    with pytest.raises(api.ApiError) as failure:
        melt.execute_melt(None, bad)
    assert failure.value.error["code"] == "invalid_command"
    # Metadata is not included in the leaf's 64 KiB operand budget.
    inputs["input"]["sources"] = [{"kind": "state", "ref": {"workspace": "x" * 65536, "object": "s"},
                                      "revision": "r"}]
    assert melt.execute_melt(None, inputs) == {"value": tagged(REPORT)}


def command(runtime, op, args):
    result = runtime.invoke({"id": uuid4().hex, "op": op, "args": args})
    assert result["disposition"] == "accepted" and result["error"] is None, result
    return result["refs"]


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def publish(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    path = Path(module.__file__).resolve()
    data = path.read_bytes()
    assert data == (ROOT / "src/plaina" / path.name).read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["file"]
    capture = command(runtime, "source.capture", {"file": file})["capture"]
    digest = hashlib.sha256(data).hexdigest()
    assert runtime.read({"kind": "capture", "capture": capture}) == {
        "value": text(data.decode("utf-8")), "sources": [{"kind": "capture", "ref": capture,
            "revision": digest, "sha256": digest, "encoding": "utf-8"}]}
    return {"source": capture, "sha256": digest,
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def wire(source, target):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, value):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": value}})


def saved(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})


def database_image(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return tuple(db.iterdump())


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM executions").fetchone()[0]


@pytest.fixture
def evaluations():
    calls = []
    monitoring = sys.monitoring
    tool = 5
    monitoring.use_tool_id(tool, "melt-retention-evidence")

    def observe(code, offset):
        if (code.co_filename.startswith("capture:")
                and code.co_name in ("execute_melt", "execute_decode_json", "text")):
            calls.append(code.co_name)
        else:
            return monitoring.DISABLE

    monitoring.register_callback(tool, monitoring.events.PY_START, observe)
    monitoring.set_events(tool, monitoring.events.PY_START)
    try:
        yield calls
    finally:
        monitoring.set_events(tool, 0)
        monitoring.register_callback(tool, monitoring.events.PY_START, None)
        monitoring.free_tool_id(tool)


def composition(runtime, sink):
    root = command(runtime, "composition.create", {"name": "Long report"})["composition"]
    codes = {"melt": publish(runtime, root, melt), "library": publish(runtime, root, library),
             "text": publish(runtime, root, importlib.import_module("plaina.text"))}
    declared = {
        "producer": put(runtime, definitions.text_definition(codes["text"])),
        "decode": put(runtime, library.node_definition(codes["library"], "decode_json")),
        "melt": put(runtime, melt.melt_definition(codes["melt"])),
        "select": put(runtime, library.node_definition(codes["library"], "select")),
        "encode": put(runtime, library.node_definition(codes["library"], "encode_json")),
    }
    sink_source = '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]["value"]}
'''
    file = command(runtime, "file.create", {"owner": root, "relative_path": "sink.py",
        "content": sink_source, "encoding": "utf-8", "immutable": True})["file"]
    capture = command(runtime, "source.capture", {"file": file})["capture"]
    sink_body = library.node_definition({"source": capture,
        "sha256": hashlib.sha256(sink_source.encode()).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"}, "encode_json")
    sink_body["implementation"]["code"]["entrypoint"] = "execute"
    sink_body["ports"][0]["type"] = sink_body["ports"][-1]["type"]
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    declared["sink"] = put(runtime, sink_body)
    assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
    refs = edit(runtime, root, [
        add("producer", declared["producer"], state={"text": "draft"}),
        add("decode", declared["decode"]),
        add("melt", declared["melt"], {"id_columns": tagged(["name"]), "value_columns": tagged(["q2", "q1"])}),
        add("select", declared["select"], {"path": tagged([0, "column"])}),
        add("encode", declared["encode"]), add("sink", declared["sink"], {"sink": str(sink)}),
    ])
    assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
    edit(runtime, root, [wire("producer", "decode"), wire("decode", "melt"), wire("melt", "select"),
                         wire("select", "encode"), wire("encode", "sink")])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
    set_text(runtime, refs["producer"], compact(RECORDS).decode())
    assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
    return refs, declared, codes


def sources(runtime, refs, declared):
    return [{"kind": "state", "ref": refs["producer"],
             "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]},
            {"kind": "definition", **declared["producer"]},
            {"kind": "definition", **declared["decode"]}]


def test_retained_composition_failure_correction_reopen_and_real_effect(tmp_path, evaluations):
    workspace, sink = tmp_path / "workspace", tmp_path / "sentinel.bin"
    sink.write_bytes(PREIMAGE)
    with open_workspace(workspace) as runtime:
        refs, declared, codes = composition(runtime, sink)
        assert evaluations == []
        before = database_image(runtime)
        for _ in range(3):
            assert runtime.evaluate({"node": refs["melt"], "port": "value"})["value"] == tagged(REPORT)
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == text('"q2"')
        assert {name: evaluations.count(name) for name in set(evaluations)} == {
            "execute_melt": 6, "execute_decode_json": 6, "text": 6}
        assert database_image(runtime) == before
        assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
        original_request = request(runtime, refs["melt"], "original-report")
        original = runtime.invoke(original_request)
        assert original["disposition"] == "accepted" and original["error"] is None
        evidence = runtime.inspect(original["refs"]["execution"])["body"]
        consumed = sources(runtime, refs, declared)
        assert evidence["status"] == "succeeded" and evidence["error"] is None
        assert evidence["definition"] == declared["melt"]
        assert evidence["inputs"] == {
            "input": {"value": tagged(RECORDS), "sources": consumed},
            "id_columns": {"value": tagged(["name"]), "sources": []},
            "value_columns": {"value": tagged(["q2", "q1"]), "sources": []},
        }
        retained = {"value": tagged(REPORT), "sources": consumed + [{"kind": "definition", **declared["melt"]}]}
        assert evidence["outputs"] == {"value": retained} and saved(runtime, original) == retained
        assert runtime.inspect(declared["melt"]["ref"])["body"]["implementation"]["code"] == {
            **codes["melt"], "entrypoint": "execute_melt"}
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            pinned = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?", (
                codes["melt"]["sha256"], codes["melt"]["artifact_sha256"])).fetchone()[0]
        assert pinned == Path(melt.__file__).read_bytes()
        assert occurrences(runtime) == 1 and sink.read_bytes() == PREIMAGE
        edited = saved(runtime, original)
        edited["value"]["value"][0]["id"].clear()
        assert saved(runtime, original) == retained
        missing = [{"name": "Ada", "q1": 2, "q2": 3}, {"name": "Lin", "q2": 4}]
        set_text(runtime, refs["producer"], compact(missing).decode())
        before = database_image(runtime)
        preview = runtime.evaluate({"node": refs["melt"], "port": "value"})
        assert preview["error"] == {"code": "invalid_selection", "message": MESSAGE, "refs": [], "evidence": []}
        assert database_image(runtime) == before
        failed_request = request(runtime, refs["melt"], "missing-later-q1")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        failed_evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failed_evidence["status"] == "failed" and failed_evidence["outputs"] is None
        assert failed_evidence["error"] == preview["error"]
        assert failed_evidence["inputs"]["input"] == {"value": tagged(missing), "sources": sources(runtime, refs, declared)}
        assert occurrences(runtime) == 2 and sink.read_bytes() == PREIMAGE
        corrected = [{"name": "Ada", "q1": 2, "q2": 3}, {"name": "Lin", "q1": 9, "q2": 4}]
        corrected_report = [
            {"id": {"name": "Ada"}, "column": "q2", "value": 3},
            {"id": {"name": "Ada"}, "column": "q1", "value": 2},
            {"id": {"name": "Lin"}, "column": "q2", "value": 4},
            {"id": {"name": "Lin"}, "column": "q1", "value": 9},
        ]
        set_text(runtime, refs["producer"], compact(corrected).decode())
        corrected_request = request(runtime, refs["melt"], "corrected-report")
        fresh = runtime.invoke(corrected_request)
        corrected_sources = sources(runtime, refs, declared)
        assert corrected_sources[0] != consumed[0] and corrected_sources[1:] == consumed[1:]
        fresh_evidence = runtime.inspect(fresh["refs"]["execution"])["body"]
        assert fresh_evidence["status"] == "succeeded"
        assert fresh_evidence["inputs"]["input"] == {"value": tagged(corrected), "sources": corrected_sources}
        fresh_output = {"value": tagged(corrected_report), "sources": corrected_sources + [
            {"kind": "definition", **declared["melt"]}]}
        assert saved(runtime, fresh) == fresh_output
        assert saved(runtime, original) == retained
        assert runtime.inspect(original["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failed_evidence
        assert occurrences(runtime) == 3 and sink.read_bytes() == PREIMAGE
        # Prove this connected consumer can really cross the effect boundary.
        sink_request = request(runtime, refs["sink"], "explicit-sink")
        sent = runtime.invoke(sink_request)
        assert runtime.inspect(sent["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink.read_bytes() == PREIMAGE + b'"q2"'
        sent_output = saved(runtime, sent)
    with open_workspace(workspace) as runtime:
        before, count = database_image(runtime), len(evaluations)
        assert saved(runtime, original) == retained
        assert saved(runtime, fresh) == fresh_output
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert runtime.inspect(original["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failed_evidence
        assert saved(runtime, sent) == sent_output
        for submitted, receipt in ((original_request, original), (failed_request, failed),
                                   (corrected_request, fresh), (sink_request, sent)):
            assert runtime.invoke(submitted) == receipt
        assert database_image(runtime) == before and len(evaluations) == count
        assert occurrences(runtime) == 4 and sink.read_bytes() == PREIMAGE + b'"q2"'


def test_admission_refusal_and_code_pin_refusal(tmp_path, evaluations):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Refusals"})["composition"]
        code = publish(runtime, root, melt)
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            bad = {**code, field: "0" * 64}
            result = runtime.invoke({"id": "bad-" + field, "op": "definition.put",
                                     "args": {"body": melt.melt_definition(bad)}})
            assert result["disposition"] == "rejected" and result["error"]["code"] == error
        leaf = put(runtime, melt.melt_definition(code))
        node = edit(runtime, root, [add("melt", leaf)])["melt"]
        for identity, inputs, error in (("missing", {}, "missing_port"),
                ("wrong-tag", {"input": text("private"), "id_columns": tagged([]), "value_columns": tagged([])}, "invalid_command")):
            submitted = request(runtime, node, identity, inputs)
            result = runtime.invoke(submitted)
            assert result["disposition"] == "rejected" and result["error"]["code"] == error
            assert result["refs"] == {} and occurrences(runtime) == 0 and evaluations == []
            before = database_image(runtime)
            assert runtime.invoke(submitted) == result and database_image(runtime) == before


def test_documented_examples(tmp_path, monkeypatch):
    document = ROOT / "docs/table-melt.md"
    monkeypatch.chdir(tmp_path)
    for block in document.read_text(encoding="utf-8").split("```python\n")[1:]:
        exec(compile(block.split("```", 1)[0], str(document), "exec"), {})
