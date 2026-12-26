"""Literal binary oracles and real installed-source retained compositions."""

from copy import deepcopy
import importlib
from inspect import getsource
from pathlib import Path
import subprocess
import sys
from textwrap import dedent

ROOT = Path(__file__).resolve().parents[1]


if __name__ == "__main__":
    subprocess.run([sys.executable, "-B", str(ROOT / "tests/test_hex_nodes.py"), sys.argv[1]],
                   check=True)
    target = Path(sys.argv[1]) / "target"
    assert (target / "plaina/octet_segments.py").read_bytes() == (
        ROOT / "src/plaina/octet_segments.py").read_bytes()
    raise SystemExit


import pytest

from plaina.api import ApiError
import plaina.octet_segments as segments
import plaina.hex_nodes as hex_nodes
import plaina.node_library as library
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore
from test_hex_nodes import (
    add, captured_code, change_state, command, connect, count_evaluations,
    definition_source, edit, evaluate, occurrence_rows, output_request, put, rows,
    state_producer, submission, tagged,
)


@pytest.fixture(autouse=True)
def installed_candidate():
    for name in ("octet_segments", "hex_nodes", "node_library", "runtime", "serialization"):
        path = Path(importlib.import_module("plaina." + name).__file__).resolve()
        assert not path.is_relative_to(ROOT / "src"), "Use an isolated installed wheel"
        assert path.read_bytes() == (ROOT / "src/plaina" / path.name).read_bytes()


def rejects(function, *args, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code, "message": "Octet segment request rejected",
                                  "refs": [], "evidence": []}


def observation(value, sources=None):
    return {"value": tagged("json", value), "sources": [] if sources is None else sources}


def extract_request(octets=None, start=2, count=3):
    return {"input": observation([170, 187, 0, 255, 16, 204] if octets is None else octets),
            "start": observation(start), "count": observation(count)}


def concat_request(parts):
    return {"parts": observation([tagged("json", part) for part in parts])}


def test_literal_ranges_segments_and_detachment():
    frame = [170, 187, 0, 255, 16, 204]
    result = segments.extract_octets(frame, 2, 3)
    assert result == [0, 255, 16] and hex_nodes.encode_hex(result) == "00ff10"
    result[0] = 99
    assert frame == [170, 187, 0, 255, 16, 204]
    assert segments.extract_octets([], 0, 0) == []
    assert segments.extract_octets(frame, 6, 0) == []
    assert segments.extract_octets([170] + [7] * 4096 + [187], 1, 4096) == [7] * 4096
    parts = [[170, 187], [], [0, 255, 16]]
    assert segments.concat_octets(parts) == [170, 187, 0, 255, 16]
    assert hex_nodes.encode_hex(segments.concat_octets(parts)) == "aabb00ff10"
    assert segments.concat_octets([]) == []
    assert segments.concat_octets([[0, 255], [], [0, 255]]) == [0, 255, 0, 255]
    request = concat_request(parts)
    original = deepcopy(request)
    result = segments.execute_concat(None, request)
    result["value"]["value"].clear()
    assert request == original
    request["parts"]["value"]["value"][0]["value"].clear()
    assert segments.execute_concat(None, original) == {"value": tagged("json", [170, 187, 0, 255, 16])}
    supplied = extract_request()
    result = segments.execute_extract(None, supplied)
    supplied["input"]["value"]["value"].clear()
    assert result == {"value": tagged("json", [0, 255, 16])}


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


def test_original_types_later_members_and_impossible_ranges():
    for bad in (None, (), b"abc", ListSubclass([]), [True], [0, IntSubclass(1)],
                [0, -1], [0, 256], [0, 1.0], [0, "private-payload"], [0, {}]):
        rejects(segments.extract_octets, bad, 0, 0)
        rejects(segments.concat_octets, [[], bad])
        if bad is not None:
            rejects(segments.execute_extract, None, extract_request(bad, 0, 0))
        rejects(segments.execute_concat, None, concat_request([[], bad]))
    for bad in (True, -1, 1.0, IntSubclass(0), "private-payload", None):
        rejects(segments.extract_octets, [], bad, 0)
        rejects(segments.extract_octets, [], 0, bad)
    for start, count in ((7, 0), (5, 2), (6, 1), (2**256 - 1, 0), (0, 2**256 - 1)):
        rejects(segments.extract_octets, [0] * 6, start, count, code="invalid_selection")
    rejects(segments.extract_octets, [], 2**256, 0, code="size_limit")
    rejects(segments.extract_octets, [], 0, 2**256, code="size_limit")
    for bad in ((), ListSubclass([]), [ListSubclass([])], [[], [False]]):
        rejects(segments.concat_octets, bad)
    # A malformed member after the allowed total must still be inspected.
    rejects(segments.concat_octets, [[0] * 16384, [1], ["private-payload"]])
    rejects(segments.extract_octets, [0] * 16384 + [False], 0, 0)


def test_count_parts_and_complete_request_byte_boundaries():
    assert segments.extract_octets([0] * 16384, 0, 16384) == [0] * 16384
    assert segments.concat_octets([[0] * 8192, [], [0] * 8192]) == [0] * 16384
    assert segments.concat_octets([[]] * 256) == []
    for function, args in ((segments.extract_octets, ([0] * 16385, 0, 0)),
                           (segments.concat_octets, ([[0] * 16384, [1]],)),
                           (segments.concat_octets, ([[]] * 257,))):
        rejects(function, *args, code="size_limit")
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    request = extract_request()
    request["count"]["sources"] = [source]
    source["revision"] += "r" * (65536 - len(encode_json(request)))
    assert len(encode_json(request)) == 65536
    assert segments.execute_extract(None, request) == {"value": tagged("json", [0, 255, 16])}
    source["revision"] += "r"
    rejects(segments.execute_extract, None, request, code="size_limit")
    # Use a separate valid Source to reach the same boundary for many-cardinality input.
    request = concat_request([[0], []])
    request["parts"]["sources"] = [deepcopy(source)]
    request["parts"]["sources"][0]["revision"] = "r"
    record = request["parts"]["sources"][0]
    record["revision"] += "r" * (65536 - len(encode_json(request)))
    assert len(encode_json(request)) == 65536
    assert segments.execute_concat(None, request) == {"value": tagged("json", [0])}
    record["revision"] += "r"
    rejects(segments.execute_concat, None, request, code="size_limit")


def test_output_map_and_combined_helper_budgets():
    # The entire frame counts, even though the requested output is empty.
    exact = [255] * 16375 + [10, 0]
    assert len(encode_json({"input": exact, "start": 0, "count": 0})) == 65536
    assert segments.extract_octets(exact, 0, 0) == []
    excessive_input = [255] * 16375 + [100, 0]
    assert len(encode_json({"input": excessive_input, "start": 0, "count": 0})) == 65537
    rejects(segments.extract_octets, excessive_input, 0, 0, code="size_limit")
    # Fixed literal boundary, independently measured with the public codec.
    assert len(encode_json({"parts": [[255] * 16380 + [10]]})) == 65536
    # Its complete output is larger and must also fit.
    rejects(segments.concat_octets, [[255] * 16380 + [10]], code="size_limit")
    rejects(segments.concat_octets, [[255] * 16380 + [100]], code="size_limit")
    # Full output map has more overhead than the helper request.
    fitting = [255] * 16374 + [10, 0]
    excessive = [255] * 16374 + [100, 0]
    assert len(encode_json({"value": tagged("json", fitting)})) == 65536
    assert len(encode_json({"value": tagged("json", excessive)})) == 65537
    # Even an empty extraction must reject an oversized complete request.
    rejects(segments.extract_octets, [255] * 16384, 0, 0, code="size_limit")
    # concat's request fits, but its full output map does not.
    assert len(encode_json({"parts": [excessive]})) < 65536
    rejects(segments.concat_octets, [excessive], code="size_limit")
    assert segments.concat_octets([fitting]) == fitting


def test_codec_errors_in_unselected_members_and_malformed_envelopes():
    frame = [0, "private-payload\ud800"]
    rejects(segments.extract_octets, frame, 0, 0, code="invalid_utf8")
    rejects(segments.concat_octets, [[], frame], code="invalid_utf8")
    rejects(segments.execute_extract, None, extract_request(frame, 0, 0), code="invalid_utf8")
    rejects(segments.execute_concat, None, concat_request([[], frame]), code="invalid_utf8")
    request = extract_request()
    request["count"]["value"]["extra"] = "x" * 65536
    rejects(segments.execute_extract, None, request, code="size_limit")


def test_envelopes_unicode_depth_values_and_public_limits(monkeypatch):
    for request in (None, {}, {"input": {}}, {**extract_request(), "extra": observation(0)}):
        rejects(segments.execute_extract, None, request)
    for damage in ("tag", "sources", "extra", "unicode"):
        request = extract_request()
        if damage == "tag":
            request["count"]["value"]["kind"] = "text"
        elif damage == "sources":
            request["count"]["sources"] = [{}]
        elif damage == "extra":
            request["start"]["value"]["extra"] = "private-payload"
        else:
            request["count"]["sources"] = [{"private-payload": "\ud800"}]
        rejects(segments.execute_extract, None, request,
                code="invalid_utf8" if damage == "unicode" else "invalid_command")
    for request in ({"parts": observation([tagged("text", "private-payload")])},
                    {"parts": observation([{"kind": "json", "value": [], "extra": 0}])},
                    {"parts": observation(ListSubclass([]))}):
        rejects(segments.execute_concat, None, request)
    limits = Limits(max_bytes=65536, max_depth=16, max_values=32768)
    # Malformed Sources are still resource bounded before record validation.
    nested = 0
    for _ in range(13):
        nested = [nested]
    request = concat_request([])
    request["parts"]["sources"] = [nested]
    assert encode_json(request, limits=limits)
    rejects(segments.execute_concat, None, request)
    request["parts"]["sources"] = [[nested]]
    with pytest.raises(SerializationError) as error:
        encode_json(request, limits=limits)
    assert error.value.code == "depth_limit"
    rejects(segments.execute_concat, None, request, code="size_limit")
    request = concat_request([])
    request["parts"]["sources"] = [0] * 32757
    # Isolate the value-count oracle from bytes; the real leaf retains its 64KiB
    # budget. At exactly 32768 values this is malformed, and one more is excess.
    assert encode_json(request, limits=Limits(100000, 16, 32768))
    request["parts"]["sources"].append(0)
    with pytest.raises(SerializationError) as error:
        encode_json(request, limits=Limits(100000, 16, 32768))
    assert error.value.code == "value_limit"
    rejects(segments.execute_concat, None, request, code="size_limit")
    observed = []
    original = segments.encode_json

    def encode(value, *, limits):
        observed.append(limits)
        return original(value, limits=limits)

    monkeypatch.setattr(segments, "encode_json", encode)
    assert segments.execute_extract(None, extract_request()) == {"value": tagged("json", [0, 255, 16])}
    assert observed and all(value == limits for value in observed)


def test_declarations_use_exact_existing_types_and_detach_without_io(monkeypatch):
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    for operation in ("extract", "concat"):
        with monkeypatch.context() as guard:
            guard.setattr(Path, "read_bytes", lambda *a: pytest.fail("Factory read source"))
            body = segments.segments_definition(code, operation)
        ports = body["ports"]
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
        assert ports[0]["type"] == ports[-1]["type"] == hex_nodes.hex_definition(code, "decode")["ports"][-1]["type"]
        assert ports[-2] == {"id": "run", "direction": "in", "mode": "action",
                             "cardinality": "one", "type": {"type": "null"}}
        if operation == "extract":
            assert [p["id"] for p in ports] == ["input", "start", "count", "run", "value"]
            assert ports[1]["type"] == ports[2]["type"] == library.node_definition(code, "decode_json")["ports"][-1]["type"]
            assert all(p["cardinality"] == "one" for p in ports)
        else:
            assert [p["id"] for p in ports] == ["parts", "run", "value"]
            assert ports[0]["cardinality"] == "many"
        body["implementation"]["code"]["source"].clear()
        ports[0]["type"].clear()
        assert code == original
        assert segments.segments_definition(code, operation)["ports"][0]["type"]
    for bad in (None, [], "EXTRACT", "encode", True):
        with pytest.raises(ApiError) as error:
            segments.segments_definition(code, bad)
        assert error.value.error["code"] == "invalid_declaration"


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Binary fields"})["refs"]["composition"]
        codes = {name: captured_code(runtime, root, importlib.import_module("plaina." + name))
                 for name in ("octet_segments", "hex_nodes", "text", "node_library")}
        yield runtime, root, codes


def wire(source, target, port="input", order=0):
    result = connect(source, target, port)
    result["binding"]["order"] = order
    return result


def make_graph(host, operation, reverse=False, start=2):
    runtime, root, codes = host
    definitions = {
        "text": put(runtime, text_definition(codes["text"])),
        "decode": put(runtime, hex_nodes.hex_definition(codes["hex_nodes"], "decode")),
        "target": put(runtime, segments.segments_definition(codes["octet_segments"], operation)),
        "encode": put(runtime, hex_nodes.hex_definition(codes["hex_nodes"], "encode"))}
    if operation == "extract":
        generic = library.node_definition(codes["node_library"], "decode_json")["ports"][-1]["type"]
        definitions["selector"] = state_producer(runtime, root, codes["hex_nodes"], generic, tagged("json", start))
        edits = [add("source", definitions["text"], state={"text": "aabb00ff10cc"}),
                 add("decode", definitions["decode"]), add("selector", definitions["selector"]),
                 add("target", definitions["target"], {"count": tagged("json", 3)}),
                 wire("source", "decode"), wire("decode", "target"), wire("selector", "target", "start")]
    else:
        pairs = [("late", "00ff10", 20), ("early", "aabb", 5)]
        if reverse:
            pairs.reverse()
        edits = [add("target", definitions["target"])]
        for key, text, order in pairs:
            edits += [add(key, definitions["text"], state={"text": text}),
                      add(key + "_decode", definitions["decode"]),
                      wire(key, key + "_decode"), wire(key + "_decode", "target", "parts", order)]
    edits += [add("encode", definitions["encode"]), wire("target", "encode")]
    refs = edit(runtime, root, edits)
    return refs, definitions


@pytest.mark.parametrize("operation,reverse", [("extract", False), ("concat", False), ("concat", True)])
def test_wired_current_values_retained_sources_replay_and_reopen(host, monkeypatch, operation, reverse):
    runtime, root, _ = host
    refs, definitions = make_graph(host, operation, reverse)
    workspace = runtime.workspace.path
    expected = [0, 255, 16] if operation == "extract" else [170, 187, 0, 255, 16]
    assert occurrence_rows(runtime) == []
    before = rows(runtime)
    preview = evaluate(runtime, refs["target"])
    assert preview["value"] == tagged("json", expected)
    assert evaluate(runtime, refs["encode"])["value"] == tagged("text", "00ff10" if operation == "extract" else "aabb00ff10")
    assert rows(runtime) == before
    counts = count_evaluations(monkeypatch, runtime)
    args = submission(runtime, refs["target"])
    receipt = command(runtime, "execution.submit", args, "retain-binary")
    assert receipt["disposition"] == "accepted" and len(occurrence_rows(runtime)) == 1
    assert counts[-1][1] == "execute_" + operation
    assert all(name != "execute_encode" for _, name in counts)
    evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert evidence["status"] == "succeeded" and evidence["definition"] == definitions["target"]
    output = runtime.read(output_request(receipt))
    assert output == preview
    if operation == "extract":
        assert evidence["inputs"]["input"]["value"] == tagged("json", [170, 187, 0, 255, 16, 204])
        assert evidence["inputs"]["input"]["sources"] == [
            {"kind": "state", "ref": refs["source"], "revision": "s0"},
            definition_source(definitions["text"]), definition_source(definitions["decode"])]
        keys = [("source", "text"), ("selector", "selector")]
        assert evidence["inputs"]["start"]["value"] == tagged("json", 2)
    else:
        assert evidence["inputs"]["parts"]["value"] == tagged("json", [
            tagged("json", [170, 187]), tagged("json", [0, 255, 16])])
        assert evidence["inputs"]["parts"]["sources"] == [
            {"kind": "state", "ref": refs["early"], "revision": "s0"},
            definition_source(definitions["text"]), definition_source(definitions["decode"]),
            {"kind": "state", "ref": refs["late"], "revision": "s0"}]
        keys = [("early", "text"), ("late", "text")]
    for key, definition in keys:
        assert {"kind": "state", "ref": refs[key], "revision": "s0"} in preview["sources"]
        assert definition_source(definitions[definition]) in preview["sources"]
    assert definition_source(definitions["decode"]) in preview["sources"]
    assert definition_source(definitions["target"]) in preview["sources"]
    if operation == "extract":
        change_state(runtime, refs["source"], {"text": "000102030405"})
        assert evaluate(runtime, refs["target"])["value"] == tagged("json", [2, 3, 4])
    else:
        change_state(runtime, refs["early"], {"text": "cc"})
        assert evaluate(runtime, refs["target"])["value"] == tagged("json", [204, 0, 255, 16])
    counts.clear()
    before = rows(runtime)
    assert command(runtime, "execution.submit", args, "retain-binary") == receipt
    assert runtime.read(output_request(receipt)) == output
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
    assert counts == [] and rows(runtime) == before
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.read(output_request(receipt)) == output
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert command(reopened, "execution.submit", args, "retain-binary") == receipt
        assert counts == [] and rows(reopened) == before


def test_admitted_range_failure_correct_selector_and_reopen(host, monkeypatch):
    runtime, _, _ = host
    refs, definitions = make_graph(host, "extract", start=5)
    workspace = runtime.workspace.path
    before = rows(runtime)
    assert evaluate(runtime, refs["target"])["error"]["code"] == "invalid_selection"
    assert rows(runtime) == before and occurrence_rows(runtime) == []
    args = submission(runtime, refs["target"])
    failed = command(runtime, "execution.submit", args, "failed-range")
    assert failed["disposition"] == "accepted"
    evidence = runtime.inspect(failed["refs"]["execution"])["body"]
    assert evidence["status"] == "failed" and evidence["outputs"] is None
    assert evidence["error"]["code"] == "invalid_selection"
    assert evidence["inputs"]["start"] == observation(5, [
        {"kind": "state", "ref": refs["selector"], "revision": "s0"},
        definition_source(definitions["selector"])])
    assert runtime.read(output_request(failed))["error"]["code"] == "execution_unsuccessful"
    change_state(runtime, refs["selector"], {"data": tagged("json", 2)})
    counts = count_evaluations(monkeypatch, runtime)
    before = rows(runtime)
    assert command(runtime, "execution.submit", args, "failed-range") == failed
    assert counts == [] and rows(runtime) == before
    success = command(runtime, "execution.submit", args, "corrected-range")
    output = runtime.read(output_request(success))
    assert output["value"] == tagged("json", [0, 255, 16])
    current = runtime.inspect(refs["selector"])["body"]["state_revision"]
    assert {"kind": "state", "ref": refs["selector"], "revision": current} in output["sources"]
    assert len(occurrence_rows(runtime)) == 2
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.inspect(failed["refs"]["execution"])["body"] == evidence
        assert reopened.read(output_request(failed))["error"]["code"] == "execution_unsuccessful"
        assert reopened.read(output_request(success)) == output
        assert command(reopened, "execution.submit", args, "failed-range") == failed
        assert counts == [] and rows(reopened) == before


def test_wrong_tags_missing_inputs_and_empty_many_before_admission(host):
    runtime, root, codes = host
    declaration = put(runtime, segments.segments_definition(codes["octet_segments"], "extract"))
    concat = put(runtime, segments.segments_definition(codes["octet_segments"], "concat"))
    refs = edit(runtime, root, [add("extract", declaration), add("concat", concat)])
    for index, (inputs, code) in enumerate((({}, "missing_port"),
            ({"input": tagged("text", "private-payload")}, "invalid_command"),
            ({"input": tagged("json", [0, True])}, "invalid_command"))):
        receipt = runtime.invoke({"id": "refusal-" + str(index),
                                  "op": "execution.submit", "args": submission(runtime, refs["extract"], inputs)})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == code
        assert "private-payload" not in str(receipt)
        assert occurrence_rows(runtime) == []
    assert evaluate(runtime, refs["concat"])["value"] == tagged("json", [])


def documented_helpers():
    from plaina.octet_segments import extract_octets, concat_octets
    from plaina.hex_nodes import encode_hex

    assert extract_octets([170, 187, 0, 255, 16, 204], 2, 3) == [0, 255, 16]
    assert encode_hex(extract_octets([170, 187, 0, 255, 16, 204], 2, 3)) == "00ff10"
    assert extract_octets([170] + [7] * 4096 + [187], 1, 4096) == [7] * 4096
    assert extract_octets([], 0, 0) == []
    assert concat_octets([[170, 187], [], [0, 255, 16]]) == [170, 187, 0, 255, 16]
    assert encode_hex(concat_octets([[170, 187], [], [0, 255, 16]])) == "aabb00ff10"
    assert concat_octets([]) == []


def documented_workspace():
    from copy import deepcopy
    import hashlib
    import importlib
    from pathlib import Path
    from tempfile import TemporaryDirectory
    import uuid

    from plaina.definitions import text_definition
    from plaina.hex_nodes import hex_definition
    from plaina.node_library import node_definition
    from plaina.octet_segments import segments_definition
    from plaina.runtime import open_workspace


    def call(runtime, op, args, identity=None):
        receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
        assert receipt["error"] is None, receipt
        return receipt


    def retain(runtime, root, module):
        path = Path(importlib.import_module("plaina." + module).__file__).resolve()
        file = call(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        capture = call(runtime, "source.capture", {"file": file})["refs"]["capture"]
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None, "Use an installed wheel"
        return {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}


    def publish(runtime, body):
        ref = call(runtime, "definition.put", {"body": body})["refs"]["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


    def add(key, definition, settings=None, state=None):
        child = {"key": key, "definition": definition, "settings": settings or {}}
        if state is not None:
            child["initial_state"] = state
        return {"kind": "add", "child": child}


    def wire(source, target, port="input", order=0):
        return {"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": port}, "order": order, "read": "current"}}


    def preview(runtime, node):
        return runtime.evaluate({"node": node, "port": "value"})


    def output(runtime, receipt):
        return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                             "port": "value"})


    def run_args(runtime, node):
        return {"target": {"node": node, "port": "run"}, "inputs": {}, "parent": None,
                "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}


    with TemporaryDirectory() as scratch:
        workspace = Path(scratch) / "workspace"
        with open_workspace(workspace) as runtime:
            root = call(runtime, "composition.create", {"name": "Binary fields"})["refs"]["composition"]
            codes = {name: retain(runtime, root, name)
                     for name in ("text", "node_library", "hex_nodes", "octet_segments")}
            definitions = {
                "text": publish(runtime, text_definition(codes["text"])),
                "json": publish(runtime, node_definition(codes["node_library"], "decode_json")),
                "decode": publish(runtime, hex_definition(codes["hex_nodes"], "decode")),
                "encode": publish(runtime, hex_definition(codes["hex_nodes"], "encode")),
                "extract": publish(runtime, segments_definition(codes["octet_segments"], "extract")),
                "concat": publish(runtime, segments_definition(codes["octet_segments"], "concat"))}
            edits = [
                add("frame", definitions["text"], state={"text": "aabb00ff10cc"}),
                add("frame_decode", definitions["decode"]),
                add("selector", definitions["text"], state={"text": "5"}),
                add("selector_json", definitions["json"]),
                add("extract", definitions["extract"], {"count": {"kind": "json", "value": 3}}),
                add("field_hex", definitions["encode"]),
                add("late", definitions["text"], state={"text": "00ff10"}),
                add("late_decode", definitions["decode"]),
                add("early", definitions["text"], state={"text": "aabb"}),
                add("early_decode", definitions["decode"]),
                add("concat", definitions["concat"]), add("joined_hex", definitions["encode"]),
                wire("frame", "frame_decode"), wire("frame_decode", "extract"),
                wire("selector", "selector_json"), wire("selector_json", "extract", "start"),
                wire("extract", "field_hex"), wire("late", "late_decode"),
                wire("early", "early_decode"), wire("late_decode", "concat", "parts", 20),
                wire("early_decode", "concat", "parts", 5), wire("concat", "joined_hex")]
            refs = call(runtime, "graph.edit", {"composition": root,
                "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
            assert preview(runtime, refs["joined_hex"])["value"] == {"kind": "text", "value": "aabb00ff10"}
            assert preview(runtime, refs["extract"])["error"]["code"] == "invalid_selection"
            args = run_args(runtime, refs["extract"])
            failed = call(runtime, "execution.submit", args, "failed-field")
            failed_body = runtime.inspect(failed["refs"]["execution"])["body"]
            assert failed_body["status"] == "failed" and failed_body["outputs"] is None
            assert output(runtime, failed)["error"]["code"] == "execution_unsuccessful"
            call(runtime, "state.compare_set", {"instance": refs["selector"],
                "expected_revision": runtime.inspect(refs["selector"])["body"]["state_revision"],
                "value": {"text": "2"}})
            assert call(runtime, "execution.submit", args, "failed-field") == failed
            assert preview(runtime, refs["field_hex"])["value"] == {"kind": "text", "value": "00ff10"}
            success = call(runtime, "execution.submit", args, "corrected-field")
            saved = deepcopy(output(runtime, success))
            assert saved["value"] == {"kind": "json", "value": [0, 255, 16]}
            joined = call(runtime, "execution.submit", run_args(runtime, refs["concat"]), "joined-segments")
            assert output(runtime, joined)["value"] == {"kind": "json", "value": [170, 187, 0, 255, 16]}
        with open_workspace(workspace) as runtime:
            assert output(runtime, success) == saved
            assert runtime.inspect(failed["refs"]["execution"])["body"] == failed_body
            assert call(runtime, "execution.submit", args, "failed-field") == failed


def test_documented_public_composition(tmp_path, monkeypatch):
    guide = ROOT / "docs/octet-segments.md"
    blocks = guide.read_text(encoding="utf-8").split("```python\n")[1:]
    monkeypatch.chdir(tmp_path)
    assert len(blocks) == 2
    for block, example in zip(blocks, (documented_helpers, documented_workspace), strict=True):
        source, fence, _ = block.partition("```")
        assert fence == "```"
        assert source == dedent(getsource(example).split("\n", 1)[1])
    documented_helpers()
    documented_workspace()
