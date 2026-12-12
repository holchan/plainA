"""Literal octet oracles and real installed-wheel/FileStore/SQLite evidence.

Build first: python -B tests/test_octet_bitwise.py <fresh-task-scratch>
Run pytest with that scratch directory's target on PYTHONPATH.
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

ROOT = Path(__file__).resolve().parents[1]


def install_candidate(scratch):
    """Build exact copied sources and install outside the shared dependency cache."""
    scratch = Path(scratch).resolve()
    scratch.mkdir(parents=True, exist_ok=False)
    project = scratch / "candidate"
    project.mkdir()
    for name in ("pyproject.toml", "README.md"):
        shutil.copy2(ROOT / name, project / name)
    shutil.copytree(ROOT / "src", project / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info"))
    temporary = scratch / "temporary"
    temporary.mkdir()
    environment = dict(os.environ, TMP=str(temporary), TEMP=str(temporary),
                       PIP_CACHE_DIR=str(scratch / "pip-cache"))
    wheels, target = scratch / "wheels", scratch / "target"
    subprocess.run([sys.executable, "-B", "-m", "pip", "wheel", "--no-index", "--no-deps",
                    "--no-build-isolation", "--wheel-dir", str(wheels), str(project)],
                   cwd=scratch, env=environment, check=True)
    wheel, = wheels.glob("*.whl")
    subprocess.run([sys.executable, "-B", "-m", "pip", "install", "--no-index", "--no-deps",
                    "--no-compile", "--target", str(target), str(wheel)],
                   cwd=scratch, env=environment, check=True)
    evidence = {"target": str(target), "wheel": str(wheel),
                "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "module_sha256": hashlib.sha256((target / "plaina/octet_bitwise.py").read_bytes()).hexdigest()}
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    install_candidate(sys.argv[1])
    raise SystemExit


import pytest

from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
from plaina.definitions import text_definition
import plaina.base64_nodes as base64_nodes
import plaina.hex_nodes as hex_nodes
import plaina.octet_bitwise as bitwise
import plaina.text as text_module
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore
from test_runtime import add, binding, command, edit, page, put, saved


def tagged(value):
    return {"kind": "json", "value": value}


def observed(value, sources=None):
    return {"value": tagged(value), "sources": [] if sources is None else sources}


def inputs(left, right):
    return {"left": observed(left), "right": observed(right)}


def compact(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def rejects(code, function, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code, "message": "Octet combination rejected",
                                  "refs": [], "evidence": []}


class IntSubclass(int):
    pass


class ListSubclass(list):
    pass


class StringSubclass(str):
    pass


def test_literal_operations_empty_inputs_and_alias_detachment():
    left, right = [0, 15, 170, 255], [255, 240, 85, 15]
    for operation, expected in [("and", [0, 0, 0, 15]), ("or", [255, 255, 255, 255]),
                                ("xor", [255, 255, 255, 240])]:
        assert bitwise.combine_octets(left, right, operation) == expected
        assert bitwise.combine_octets([], [], operation) == []
        request = inputs(left, right)
        original = deepcopy(request)
        execute = getattr(bitwise, "execute_" + operation)
        result = execute(None, request)
        assert result == {"value": tagged(expected)}
        result["value"]["value"].append(99)
        assert request == original
        assert execute(None, request) == {"value": tagged(expected)}
    shared = [15, 170]
    result = bitwise.combine_octets(shared, shared, "xor")
    shared[0] = 255
    assert result == [0, 0]
    assert left == [0, 15, 170, 255] and right == [255, 240, 85, 15]


def test_complete_operand_validation_before_length_or_operation_selection():
    cycle = []
    cycle.append(cycle)
    bad_values = [None, False, "private-payload", b"octets", (0,), ListSubclass([0]),
                  [True], [0, IntSubclass(1)], [0, -1], [0, 256], [0, 1.0],
                  [0, None], [0, {}], [0, []], [0, object()], [0, float("inf")],
                  [0, float("nan")], cycle,
                  {"workspace": "private-payload", "object": "unread-reference"}]
    for value in bad_values:
        for left, right in [(value, []), ([], value), ([0], value)]:
            rejects("invalid_command", bitwise.combine_octets, left, right, "xor")
    for left, right in [([], ["\ud800"]), ([0], [0, "\udfff"])]:
        rejects("invalid_utf8", bitwise.combine_octets, left, right, "xor")
    rejects("invalid_command", bitwise.combine_octets, [], [0, False], "unsupported")
    for operation in [None, False, [], {}, "XOR", "not", StringSubclass("xor")]:
        rejects("invalid_selection" if type(operation) in (type(None), bool, list, dict, str)
                else "invalid_command", bitwise.combine_octets, [], [], operation)
    for left, right in [([], [0]), ([0, 1], [0])]:
        rejects("invalid_selection", bitwise.combine_octets, left, right, "xor")


def test_inclusive_raw_count_and_combined_value_occurrence_limits():
    # The individual cap is not a promise that two maximum arrays plus envelopes fit.
    rejects("invalid_selection", bitwise.combine_octets, [0] * 16384, [], "xor")
    rejects("size_limit", bitwise.combine_octets, [0] * 16385, [], "xor")
    limits = Limits(max_bytes=65536, max_depth=16, max_values=32768)
    # Independent occurrence count: outer map/key/tag/operation overhead = 15.
    exact = {"left": tagged([0] * 16376), "right": tagged([0] * 16377), "operation": "xor"}
    assert 15 + 16376 + 16377 == 32768
    # The exact count is admitted by occurrence validation, then refused by bytes.
    assert len(compact(exact)) > 65536
    with pytest.raises(SerializationError) as caught:
        encode_json(exact, limits=limits)
    assert caught.value.code == "byte_limit"
    exact["left"]["value"].append(0)
    with pytest.raises(SerializationError) as caught:
        encode_json(exact, limits=limits)
    assert caught.value.code == "value_limit"
    assert bitwise.combine_octets([0] * 16000, [0] * 16000, "xor") == [0] * 16000
    assert bitwise.execute_xor(None, inputs([0] * 16000, [0] * 16000)) == {"value": tagged([0] * 16000)}
    rejects("size_limit", bitwise.combine_octets, [0] * 16377, [0] * 16377, "xor")
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_exact_combined_byte_boundaries_include_tags_and_escaped_provenance():
    # Independent compact JSON oracle, not the leaf's serializer or implementation.
    left, right = [255] * 10000, [0] * 10000
    request = {"left": tagged(left), "right": tagged(right), "operation": "xor"}
    # Expand zeros by one decimal digit each until exactly 65536 UTF-8 bytes.
    remaining = 65536 - len(compact(request))
    right[:remaining] = [10] * remaining
    assert len(right) == 10000 and len(compact(request)) == 65536
    expected = [245] * remaining + [255] * (10000 - remaining)
    assert bitwise.combine_octets(left, right, "xor") == expected
    right[remaining] = 10
    assert len(compact(request)) == 65537
    rejects("size_limit", bitwise.combine_octets, left, right, "xor")

    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    supplied = inputs([0], [255])
    supplied["right"]["sources"].append(source)
    # JSON quotes, backslashes and newlines occupy escaped bytes in the envelope.
    source["revision"] += '"\\\n' * 100
    source["revision"] += "r" * (65536 - len(compact(supplied)))
    assert len(compact(supplied)) == 65536
    assert bitwise.execute_xor(None, supplied) == {"value": tagged([255])}
    source["revision"] += "r"
    assert len(compact(supplied)) == 65537
    rejects("size_limit", bitwise.execute_xor, None, supplied)


def test_full_envelopes_later_sources_depth_and_payload_free_errors():
    for value in [None, {}, {"left": observed([])}, {**inputs([], []), "extra": None},
                  {"left": observed([]), "right": {"value": tagged([])}},
                  {"left": observed([]), "right": observed([], [{}])},
                  {"left": observed([]), "right": {"value": {"kind": "text", "value": ""}, "sources": []}}]:
        rejects("invalid_command", bitwise.execute_and, None, value)
    supplied = inputs([], [])
    supplied["right"]["sources"] = [{"kind": "state", "ref": {"workspace": "w", "object": "o"},
                                      "revision": "private-payload\ud800"}]
    rejects("invalid_utf8", bitwise.execute_xor, None, supplied)
    for depth, code in [(16, "invalid_command"), (17, "size_limit")]:
        nested = 0
        # Helper request wraps operands in three containers, counting the array.
        for _ in range(depth - 2):
            nested = [nested]
        rejects(code, bitwise.combine_octets, nested, [], "xor")


@pytest.fixture(scope="module", autouse=True)
def installed_candidate():
    distribution = importlib.metadata.distribution("plaina")
    direct = json.loads(distribution.read_text("direct_url.json"))
    location = urlsplit(direct["url"])
    assert location.scheme == "file"
    path = unquote(location.path)
    wheel = Path(path.lstrip("/") if os.name == "nt" else path)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert direct["archive_info"]["hashes"]["sha256"] == digest
    for module in (bitwise, hex_nodes, text_module):
        installed = Path(module.__file__).resolve()
        assert not installed.is_relative_to(ROOT / "src")
        assert installed.read_bytes() == (ROOT / "src/plaina" / installed.name).read_bytes()
    return digest


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for name, in tables}


def capture(runtime, root, path):
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    ref = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    data = path.read_bytes()
    observation = runtime.read({"kind": "capture", "capture": ref})
    assert observation["value"] == {"kind": "text", "value": data.decode("utf-8")}
    assert observation["sources"][-1]["sha256"] == hashlib.sha256(data).hexdigest()
    return {"source": ref, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def request(runtime, node, identity, overrides=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": overrides or {}, "parent": None}}


def change(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})


def state_source(runtime, node):
    return {"kind": "state", "ref": node,
            "revision": runtime.inspect(node)["body"]["state_revision"]}


def definition_source(definition):
    return {"kind": "definition", **definition}


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


@contextmanager
def evaluations():
    """Observe actual calls without replacing runtime, leaves or persistence."""
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name in {
                "execute_xor", "execute_encode", "execute_decode", "text", "execute_sentinel"}:
            calls.append(frame.f_code.co_name)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


@pytest.fixture
def host(tmp_path, installed_candidate):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        assert isinstance(runtime.sources, FileStore)
        root = page(runtime)
        codes = {key: capture(runtime, root, Path(module.__file__).resolve()) for key, module in
                 [("bitwise", bitwise), ("hex", hex_nodes), ("text", text_module)]}
        yield runtime, root, codes


def test_fixed_declarations_share_exact_public_octet_schemas_and_detach(host):
    runtime, _, codes = host
    code = deepcopy(codes["bitwise"])
    for operation in ("and", "or", "xor"):
        before = rows(runtime)
        body = bitwise.bitwise_definition(code, operation)
        assert rows(runtime) == before
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
            ("left", "in", "value", "one"), ("right", "in", "value", "one"),
            ("run", "in", "action", "one"), ("value", "out", "value", "one")]
        assert body["ports"][2]["type"] == {"type": "null"}
        schema = hex_nodes.hex_definition(code, "decode")["ports"][-1]["type"]
        assert schema == base64_nodes.base64_definition(code, "encode")["ports"][0]["type"]
        assert all(p["type"] == schema for p in body["ports"] if p["mode"] == "value")
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
        put(runtime, body)
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "mutated"
        body["implementation"]["code"]["source"]["object"] = "mutated"
        assert code == codes["bitwise"]
        assert bitwise.bitwise_definition(code, operation)["ports"][0]["type"] == schema
    for operation in (None, [], False, "XOR", "not", StringSubclass("xor")):
        with pytest.raises(ApiError) as caught:
            bitwise.bitwise_definition({}, operation)
        assert caught.value.error["code"] == "invalid_declaration"
    for code in (None, {}, [], {"source": "private-payload"}):
        with pytest.raises(ApiError):
            bitwise.bitwise_definition(code, "xor")


def test_source_and_artifact_refusal_and_admission_without_occurrence(host):
    runtime, root, codes = host
    body = bitwise.bitwise_definition(codes["bitwise"], "xor")
    definition = put(runtime, body)
    node = edit(runtime, root, [add("xor", definition)])["refs"]["xor"]
    for field, error in [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")]:
        damaged = deepcopy(body)
        damaged["implementation"]["code"][field] = "0" * 64
        refused = runtime.invoke({"id": field, "op": "definition.put", "args": {"body": damaged}})
        assert refused["error"]["code"] == error and refused["refs"] == {}
    for number, (overrides, error) in enumerate([
            ({}, "missing_port"), ({"left": tagged([0]), "right": {"kind": "text", "value": "00"}}, "invalid_command"),
            ({"left": tagged([0]), "right": tagged([0, True])}, "invalid_command"),
            ({"left": tagged([0]), "right": tagged([0, 256])}, "invalid_command")]):
        receipt = runtime.invoke(request(runtime, node, "refusal-" + str(number), overrides))
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert receipt["refs"] == {}
    assert rows(runtime)["executions"] == []


SENTINEL = '''from pathlib import Path
def execute_sentinel(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(b"EFFECT\\n")
    return {"value": inputs["input"]}
'''


def test_editable_hex_branches_retained_xor_failure_correction_and_real_reopen(host, tmp_path):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    sentinel = tmp_path / "effects"
    sentinel.write_bytes(b"sentinel\n")
    sink_source = tmp_path / "sentinel.py"
    sink_source.write_text(SENTINEL, encoding="utf-8", newline="\n")
    sink_code = capture(runtime, root, sink_source)
    sink_body = hex_nodes.hex_definition(codes["hex"], "encode")
    sink_body["ports"][0]["type"] = sink_body["ports"][-1]["type"]
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink_body["implementation"]["code"] = {**sink_code, "entrypoint": "execute_sentinel"}
    definitions = {"text": put(runtime, text_definition(codes["text"])),
                   "decode": put(runtime, hex_nodes.hex_definition(codes["hex"], "decode")),
                   "xor": put(runtime, bitwise.bitwise_definition(codes["bitwise"], "xor")),
                   "encode": put(runtime, hex_nodes.hex_definition(codes["hex"], "encode")),
                   "sink": put(runtime, sink_body)}
    assert rows(runtime)["executions"] == []
    nodes = edit(runtime, root, [
        add("left", definitions["text"], initial={"text": "000faaff"}),
        add("right", definitions["text"], initial={"text": "fff0550f"}),
        add("left_decode", definitions["decode"]), add("right_decode", definitions["decode"]),
        add("xor", definitions["xor"]), add("encode", definitions["encode"]),
        add("sink", definitions["sink"], {"path": str(sentinel)}),
        *[binding((a, "value"), (b, port)) for a, b, port in [
            ("left", "left_decode", "input"), ("right", "right_decode", "input"),
            ("left_decode", "xor", "left"), ("right_decode", "xor", "right"),
            ("xor", "encode", "input"), ("encode", "sink", "input")]]])["refs"]
    # Producer edits and previews create no occurrences or connected effects.
    change(runtime, nodes["left"], "000FAAFF")
    change(runtime, nodes["left"], "000faaff")
    before = rows(runtime)
    for _ in range(2):
        assert evaluate(runtime, nodes["xor"])["value"] == tagged([255, 255, 255, 240])
        assert evaluate(runtime, nodes["encode"])["value"] == {"kind": "text", "value": "fffffff0"}
    assert rows(runtime) == before and before["executions"] == []
    assert sentinel.read_bytes() == b"sentinel\n"
    states = {key: state_source(runtime, nodes[key]) for key in ("left", "right")}
    consumed = {key: observed(value, [states[key], definition_source(definitions["text"]),
                                     definition_source(definitions["decode"])])
                for key, value in [("left", [0, 15, 170, 255]), ("right", [255, 240, 85, 15])]}
    original_request = request(runtime, nodes["xor"], "retain-original")
    with evaluations() as calls:
        receipt = runtime.invoke(original_request)
    assert receipt["error"] is None and receipt["disposition"] == "accepted"
    assert calls == ["text", "execute_decode", "text", "execute_decode", "execute_xor"]
    body = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert body["status"] == "succeeded" and body["inputs"] == consumed
    retained = saved(runtime, receipt)
    assert retained == {"value": tagged([255, 255, 255, 240]), "sources": [
        states["left"], definition_source(definitions["text"]), definition_source(definitions["decode"]),
        states["right"], definition_source(definitions["xor"])]}
    closure = runtime.inspect(body["closure"])["body"]["nodes"]
    for key, code_key, entry in [("left", "text", "plaina.text:text"), ("right", "text", "plaina.text:text"),
                                  ("left_decode", "hex", "execute_decode"), ("right_decode", "hex", "execute_decode"),
                                  ("xor", "bitwise", "execute_xor")]:
        assert closure[nodes[key]["object"]]["definition"]["implementation"]["code"] == {
            **codes[code_key], "entrypoint": entry}
    assert len(rows(runtime)["executions"]) == 1
    # Readbacks are detached; corrupting a returned container cannot edit history.
    detached = saved(runtime, receipt)
    detached["value"]["value"][0] = 0
    detached["sources"][0]["revision"] = "mutated"
    assert saved(runtime, receipt) == retained

    change(runtime, nodes["right"], "ff")
    before = rows(runtime)
    assert evaluate(runtime, nodes["xor"])["error"]["code"] == "invalid_selection"
    assert rows(runtime) == before
    failed_request = request(runtime, nodes["xor"], "retain-mismatch")
    failed_receipt = runtime.invoke(failed_request)
    assert failed_receipt["disposition"] == "accepted" and failed_receipt["error"] is None
    failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"]["code"] == "invalid_selection"
    assert failed["inputs"]["right"] == observed([255], [state_source(runtime, nodes["right"]),
        definition_source(definitions["text"]), definition_source(definitions["decode"])])
    assert saved(runtime, failed_receipt)["error"]["code"] == "execution_unsuccessful"

    change(runtime, nodes["right"], "00000000")
    revised_state = state_source(runtime, nodes["right"])
    fresh_request = request(runtime, nodes["xor"], "retain-corrected")
    fresh_receipt = runtime.invoke(fresh_request)
    corrected = saved(runtime, fresh_receipt)
    assert corrected["value"] == tagged([0, 15, 170, 255])
    fresh_body = runtime.inspect(fresh_receipt["refs"]["execution"])["body"]
    assert fresh_body["inputs"]["right"] == observed([0, 0, 0, 0], [revised_state,
        definition_source(definitions["text"]), definition_source(definitions["decode"])])
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
    assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
    assert len(rows(runtime)["executions"]) == 3 and sentinel.read_bytes() == b"sentinel\n"
    runtime.close()

    with open_workspace(workspace) as reopened:
        before = rows(reopened)
        with evaluations() as calls:
            assert saved(reopened, receipt) == retained
            assert saved(reopened, fresh_receipt) == corrected
            assert saved(reopened, failed_receipt)["error"]["code"] == "execution_unsuccessful"
            assert reopened.inspect(receipt["refs"]["execution"])["body"] == body
            assert reopened.inspect(failed_receipt["refs"]["execution"])["body"] == failed
            for original, expected in [(original_request, receipt), (failed_request, failed_receipt),
                                       (fresh_request, fresh_receipt)]:
                assert reopened.invoke(original) == expected
        assert calls == [] and rows(reopened) == before
        assert sentinel.read_bytes() == b"sentinel\n"
        # Positive control: the connected sentinel really executes when explicitly run.
        effect = reopened.invoke(request(reopened, nodes["sink"], "explicit-sentinel"))
        assert effect["error"] is None
        assert reopened.inspect(effect["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sentinel.read_bytes() == b"sentinel\nEFFECT\n"
        assert reopened.invoke(request(reopened, nodes["sink"], "explicit-sentinel")) == effect
        assert sentinel.read_bytes() == b"sentinel\nEFFECT\n"


def test_documented_literal_example():
    guide = ROOT / "docs/octet-bitwise.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})


def test_original_captured_hex_survives_external_edit_and_saved_reads(host, tmp_path, monkeypatch):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    original = tmp_path / "protocol.txt"
    original.write_bytes(b"000faaff")
    source_code = capture(runtime, root, original)
    original_capture = runtime.read({"kind": "capture", "capture": source_code["source"]})
    producer_path = tmp_path / "capture_producer.py"
    producer_path.write_text('''def execute_capture(context, inputs):
    capture = context.runtime.inspect(context.instance)["body"]["settings"]["capture"]
    return {"value": context.runtime.read({"kind": "capture", "capture": capture})}
''', encoding="utf-8", newline="\n")
    code = capture(runtime, root, producer_path)
    body = hex_nodes.hex_definition(codes["hex"], "decode")
    body["ports"] = [{**body["ports"][0], "id": "value", "direction": "out"}]
    body["execution"] = {"behavior": "read", "effects": ["local_read"]}
    body["implementation"]["code"] = {**code, "entrypoint": "execute_capture"}
    producer = put(runtime, body)
    decoder = put(runtime, hex_nodes.hex_definition(codes["hex"], "decode"))
    xor = put(runtime, bitwise.bitwise_definition(codes["bitwise"], "xor"))
    nodes = edit(runtime, root, [add("source", producer, {"capture": source_code["source"]}),
        add("decode", decoder), add("xor", xor, {"right": tagged([255, 240, 85, 15])}),
        binding(("source", "value"), ("decode", "input")),
        binding(("decode", "value"), ("xor", "left"))])["refs"]
    req = request(runtime, nodes["xor"], "retained-capture")
    receipt = runtime.invoke(req)
    assert receipt["error"] is None
    retained = saved(runtime, receipt)
    assert retained == {"value": tagged([255, 255, 255, 240]), "sources":
        original_capture["sources"] + [definition_source(producer), definition_source(decoder),
                                       definition_source(xor)]}
    assert original_capture["sources"][0]["sha256"] == hashlib.sha256(b"000faaff").hexdigest()
    assert all(s.get("sha256") != hashlib.sha256(b"\xff\xff\xff\xf0").hexdigest()
               for s in retained["sources"])
    original.write_bytes(b"changed outside the workspace")
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert reopened.read({"kind": "capture", "capture": source_code["source"]}) == original_capture
        reads = []
        real_read = reopened.sources.read

        def read(request):
            reads.append(deepcopy(request))
            return real_read(request)

        monkeypatch.setattr(reopened.sources, "read", read)
        before = rows(reopened)
        with evaluations() as calls:
            assert saved(reopened, receipt) == retained
            assert reopened.invoke(req) == receipt
        assert reads == calls == [] and rows(reopened) == before
