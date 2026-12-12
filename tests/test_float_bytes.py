"""Literal IEEE oracles and real installed-source retained compositions."""

from copy import deepcopy
from decimal import Decimal
import hashlib
import importlib
import json
import math
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]

if __name__ == "__main__":
    # Reuse the existing isolated wheel builder without importing checkout code.
    subprocess.run([sys.executable, "-B", str(ROOT / "tests/test_hex_nodes.py"), sys.argv[1]],
                   check=True)
    installed = Path(sys.argv[1]) / "target/plaina/float_bytes.py"
    assert installed.read_bytes() == (ROOT / "src/plaina/float_bytes.py").read_bytes()
    provenance = Path(sys.argv[1]) / "provenance.json"
    evidence = json.loads(provenance.read_text(encoding="utf-8"))
    evidence["float_module_sha256"] = hashlib.sha256(installed.read_bytes()).hexdigest()
    provenance.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    raise SystemExit


import pytest

from plaina import float_bytes as codec, hex_nodes, math_nodes
from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits
from plaina.sources import FileStore
from test_hex_nodes import (
    add, authored, captured_code, change_state, command, compact, connect,
    count_evaluations, definition_source, edit, evaluate, occurrence_rows,
    output_request, put, rows, source_rows, state_producer, submission, tagged,
)


def rejected(call, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.error == {
        "code": code, "message": "Float conversion rejected", "refs": [], "evidence": []}


def request(value=1.5, width=32, byte_order="big", sources=None):
    return {key: {"value": tagged("json", item), "sources": deepcopy(sources or [])}
            for key, item in (("input", value), ("width", width), ("byte_order", byte_order))}


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


class ListSubclass(list):
    pass


class StringSubclass(str):
    pass


def test_literal_vectors_rounding_negative_zero_and_detachment():
    vectors = [(32, "big", 1.5, [63, 192, 0, 0]),
               (32, "little", 1.5, [0, 0, 192, 63]),
               (64, "big", -2.5, [192, 4, 0, 0, 0, 0, 0, 0]),
               (64, "little", -2.5, [0, 0, 0, 0, 0, 0, 4, 192])]
    for width, order, number, octets in vectors:
        original = octets.copy()
        assert codec.encode_float(number, width=width, byte_order=order) == octets
        decoded = codec.decode_float(octets, width=width, byte_order=order)
        assert type(decoded) is float and decoded == number
        assert octets == original
    for width, order, octets in [(32, "big", [128, 0, 0, 0]),
                                  (32, "little", [0, 0, 0, 128]),
                                  (64, "big", [128, 0, 0, 0, 0, 0, 0, 0])]:
        assert codec.encode_float(-0.0, width=width, byte_order=order) == octets
        assert math.copysign(1, codec.decode_float(octets, width=width, byte_order=order)) == -1
    assert codec.encode_float(1.0000000596046448, width=32, byte_order="big") == [63, 128, 0, 0]
    supplied = request()
    before = deepcopy(supplied)
    result = codec.execute_encode(None, supplied)
    assert supplied == before
    result["value"]["value"][0] = 0
    assert codec.execute_encode(None, supplied) == {"value": tagged("json", [63, 192, 0, 0])}


def test_normal_subnormal_extremes_and_underflow_rounding():
    for width, value, octets in [
        (32, float.fromhex("0x1.fffffep127"), [127, 127, 255, 255]),
        (32, 2.0**-126, [0, 128, 0, 0]),
        (32, 2.0**-149, [0, 0, 0, 1]),
        (32, float.fromhex("0x1.fffffcp-127"), [0, 127, 255, 255]),
        (64, sys.float_info.max, [127, 239, 255, 255, 255, 255, 255, 255]),
        (64, 2.0**-1022, [0, 16, 0, 0, 0, 0, 0, 0]),
        (64, 2.0**-1074, [0, 0, 0, 0, 0, 0, 0, 1]),
    ]:
        assert codec.encode_float(value, width=width, byte_order="big") == octets
        assert codec.decode_float(octets, width=width, byte_order="big") == value
    for value, octets in [(2.0**-150, [0, 0, 0, 0]),
                           (-2.0**-150, [128, 0, 0, 0]),
                           (3 * 2.0**-150, [0, 0, 0, 2])]:
        assert codec.encode_float(value, width=32, byte_order="big") == octets


def test_strict_selectors_operands_and_nonfinite_results():
    for width in [True, 32.0, IntSubclass(32), "32", 16, 128, None, []]:
        rejected(lambda: codec.encode_float(1.5, width=width, byte_order="big"), "invalid_selection")
        rejected(lambda: codec.decode_float([0] * 4, width=width, byte_order="big"), "invalid_selection")
    for order in [True, None, [], "BIG", "native", StringSubclass("big")]:
        rejected(lambda: codec.encode_float(1.5, width=32, byte_order=order), "invalid_selection")
    for value in [True, 1, None, "private-payload", Decimal("1.5"), FloatSubclass(1.5),
                  float("nan"), float("inf"), -float("inf"), [], {}]:
        rejected(lambda: codec.encode_float(value, width=32, byte_order="big"))
    for octets in [None, False, bytes(4), bytearray(4), (0, 0, 0, 0), ListSubclass([0] * 4),
                   [], [0] * 3, [0] * 5, [0] * 8, [0, 0, 0, True], [0, 0, 0, IntSubclass(1)],
                   [0, 0, 0, 1.0], [0, 0, 0, -1], [0, 0, 0, 256], [0, 0, 0, "private-payload"]]:
        rejected(lambda: codec.decode_float(octets, width=32, byte_order="big"))
    rejected(lambda: codec.encode_float(1e39, width=32, byte_order="big"), "invalid_result")
    for width, octets in [(32, [127, 128, 0, 0]), (32, [255, 128, 0, 0]),
                          (32, [127, 192, 0, 1]), (32, [127, 128, 0, 1]),
                          (64, [127, 240, 0, 0, 0, 0, 0, 0]),
                          (64, [127, 248, 0, 0, 0, 0, 0, 1])]:
        rejected(lambda: codec.decode_float(octets, width=width, byte_order="big"), "invalid_result")


def test_full_original_envelopes_and_opaque_references_are_validated_before_conversion(monkeypatch):
    calls = []
    real_pack = codec.struct.pack

    def pack(*args):
        calls.append(args)
        return real_pack(*args)

    monkeypatch.setattr(codec.struct, "pack", pack)
    source = {"kind": "state", "ref": {"workspace": "absent", "object": "not-resolved"}, "revision": "r"}
    bad_requests = [None, {}, {**request(), "extra": {"private-payload": False}}]
    for field, value in [("sources", [source, {}]), ("extra", float("nan")),
                         ("value", {"kind": "json", "value": 1.5, "extra": "private-payload"})]:
        bad = request()
        bad["input"][field] = value
        bad_requests.append(bad)
    for bad in bad_requests:
        rejected(lambda: codec.execute_encode(None, bad))
    # An invalid original entrypoint must not disappear when the factory overwrites it.
    code = {"source": source["ref"], "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": FloatSubclass(1)}
    rejected(lambda: codec.float_definition(code, "encode"), "invalid_declaration")
    assert calls == []
    supplied = request(sources=[source])
    assert codec.execute_encode(None, supplied) == {"value": tagged("json", [63, 192, 0, 0])}
    assert calls == [(">f", 1.5)]
    assert supplied == request(sources=[source])


def test_detached_conversion_and_complete_serialization_boundaries(monkeypatch):
    supplied = request([63, 192, 0, 0])
    boundaries = []
    real_encode = codec.encode_json
    real_unpack = codec.struct.unpack

    def encode(value, *, limits):
        boundaries.append((deepcopy(value), limits))
        return real_encode(value, limits=limits)

    def unpack(format, octets):
        supplied["input"]["value"]["value"][0] = 0
        return real_unpack(format, octets)

    monkeypatch.setattr(codec, "encode_json", encode)
    monkeypatch.setattr(codec.struct, "unpack", unpack)
    original = deepcopy(supplied)
    assert codec.execute_decode(None, supplied) == {"value": tagged("json", 1.5)}
    assert boundaries == [(value, Limits(65536, 16, 16384)) for value in [
        original, tagged("json", 1.5), {"value": tagged("json", 1.5)}]]
    boundaries.clear()
    assert codec.encode_float(1.5, width=32, byte_order="big") == [63, 192, 0, 0]
    assert boundaries == [(value, Limits(65536, 16, 16384)) for value in [
        {"input": tagged("json", 1.5), "width": tagged("json", 32), "byte_order": tagged("json", "big")},
        tagged("json", [63, 192, 0, 0])]]


def count_values(value):
    if type(value) is dict:
        return 1 + sum(1 + count_values(item) for item in value.values())
    if type(value) is list:
        return 1 + sum(count_values(item) for item in value)
    return 1


def test_complete_request_byte_value_and_depth_boundaries():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    supplied = request()
    supplied["input"]["sources"] = [deepcopy(source)]
    supplied["input"]["sources"][0]["revision"] += "r" * (65536 - len(compact(supplied)))
    assert len(compact(supplied)) == 65536
    assert codec.execute_encode(None, supplied)["value"] == tagged("json", [63, 192, 0, 0])
    supplied["input"]["sources"][0]["revision"] += "r"
    rejected(lambda: codec.execute_encode(None, supplied), "size_limit")
    # A complete request at the value-count limit reaches Source validation.
    # One extra value must fail the resource boundary first, before conversion.
    supplied = request()
    supplied["input"]["sources"] = [0] * (16384 - count_values(supplied))
    assert count_values(supplied) == 16384 and len(compact(supplied)) < 65536
    rejected(lambda: codec.execute_encode(None, supplied), "invalid_command")
    supplied["input"]["sources"].append(0)
    rejected(lambda: codec.execute_encode(None, supplied), "size_limit")
    # Even discarded source metadata is bounded at 16 and 17 container levels.
    for levels, error in [(16, "invalid_command"), (17, "size_limit")]:
        supplied = request()
        nested = None
        for _ in range(levels - 3):
            nested = [nested]
        supplied["input"]["sources"] = [nested]
        rejected(lambda: codec.execute_encode(None, supplied), error)
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_factory_reuses_exact_public_schemas_and_detaches_without_io(monkeypatch):
    code = {"source": {"workspace": "w", "object": "not-read"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "old"}
    with monkeypatch.context() as guard:
        guard.setattr(Path, "read_bytes", lambda *args: pytest.fail("Factory read source"))
        encode = codec.float_definition(code, "encode")
        decode = codec.float_definition(code, "decode")
    number = math_nodes.math_definition(code, "add")["ports"][-1]["type"]
    octets = hex_nodes.hex_definition(code, "encode")["ports"][0]["type"]
    for body, incoming, outgoing in [(encode, number, octets), (decode, octets, number)]:
        assert body["ports"][0]["type"] == incoming
        assert body["ports"][-1]["type"] == outgoing
        assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert [(p["id"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
            ("input", "value", "one"), ("width", "value", "one"),
            ("byte_order", "value", "one"), ("run", "action", "one"), ("value", "value", "one")]
        assert body["ports"][3]["type"] == {"type": "null"}
        for port in body["ports"][1:3]:
            assert port["type"]["properties"]["value"] == {}
    encode["ports"][1]["type"]["properties"]["value"]["type"] = "number"
    assert encode["ports"][2]["type"]["properties"]["value"] == {}
    encode["implementation"]["code"]["source"]["object"] = "changed"
    assert code["source"]["object"] == "not-read"
    for operation in [None, True, [], "ENCODE", StringSubclass("decode")]:
        rejected(lambda: codec.float_definition(code, operation), "invalid_declaration")


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Measurement"})["refs"]["composition"]
        codes = {name: captured_code(runtime, root, module) for name, module in {
            "float": codec, "hex": hex_nodes, "math": math_nodes,
            "text": importlib.import_module("plaina.text")}.items()}
        yield runtime, root, codes


def settings(value=None):
    result = {"width": tagged("json", 32), "byte_order": tagged("json", "big")}
    if value is not None:
        result["input"] = tagged("json", value)
    return result


@pytest.mark.parametrize("direction", ["encode", "decode"])
def test_editable_composition_retains_consumed_revisions_and_reopens_without_replay(
        host, tmp_path, monkeypatch, direction):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    sentinel = tmp_path / "downstream"
    sentinel.write_bytes(b"untouched")
    body = codec.float_definition(codes["float"], direction)
    definitions = {"target": put(runtime, body)}
    if direction == "decode":
        definitions.update(text=put(runtime, text_definition(codes["text"])),
                           hex=put(runtime, hex_nodes.hex_definition(codes["hex"], "decode")),
                           consumer=put(runtime, math_nodes.math_definition(codes["math"], "greater_than")))
        edits = [add("text", definitions["text"], state={"text": "3fc00000"}),
                 add("hex", definitions["hex"]), add("target", definitions["target"], settings()),
                 add("consumer", definitions["consumer"], {"right": tagged("json", 1.0)}),
                 connect("text", "hex"), connect("hex", "target"), connect("target", "consumer", "left")]
        source_node, original, corrected, expected, revised = "text", "3fc00000", "40200000", 1.5, 2.5
    else:
        producer = state_producer(runtime, root, codes["hex"], body["ports"][0]["type"], tagged("json", 1.5))
        definitions.update(producer=producer, consumer=put(runtime, hex_nodes.hex_definition(codes["hex"], "encode")))
        edits = [add("producer", producer), add("target", definitions["target"], settings()),
                 add("consumer", definitions["consumer"]), connect("producer", "target"), connect("target", "consumer")]
        source_node, original, corrected = "producer", 1.5, 2.5
        expected, revised = [63, 192, 0, 0], [64, 32, 0, 0]
    sink_body = deepcopy(body)
    sink_body["ports"] = [deepcopy(p) for p in body["ports"] if p["id"] in ("run", "value")]
    sink_body["ports"].insert(0, {"id": "input", "direction": "in", "mode": "value", "cardinality": "one",
                                   "type": body["ports"][-1]["type"]})
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink = authored(runtime, root, '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    Path(path).write_bytes(b"unexpected")
    return {"value": inputs["input"]}
''', sink_body)
    assert occurrence_rows(runtime) == []
    refs = edit(runtime, root, edits + [add("sink", sink, {"path": str(sentinel)}), connect("target", "sink")])
    state = {"kind": "state", "ref": refs[source_node],
             "revision": runtime.inspect(refs[source_node])["body"]["state_revision"]}
    upstream = ["text", "hex"] if direction == "decode" else ["producer"]
    input_sources = [state] + [definition_source(definitions[key]) for key in upstream]
    before = rows(runtime)
    assert evaluate(runtime, refs["target"]) == {"value": tagged("json", expected),
        "sources": input_sources + [definition_source(definitions["target"])]}
    assert evaluate(runtime, refs["consumer"])["value"] == tagged(
        "json" if direction == "decode" else "text", True if direction == "decode" else "3fc00000")
    assert rows(runtime) == before and occurrence_rows(runtime) == []
    for key, code in codes.items():
        captured = runtime.read({"kind": "capture", "capture": code["source"]})
        assert hashlib.sha256(captured["value"]["value"].encode()).hexdigest() == code["sha256"]
    counts = count_evaluations(monkeypatch, runtime)
    args = submission(runtime, refs["target"])
    receipt = command(runtime, "execution.submit", args, "original")
    assert len(counts) == len(upstream) + 1
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded" and len(occurrence_rows(runtime)) == 1
    assert execution["inputs"] == {
        "input": {"value": tagged("json", [63, 192, 0, 0] if direction == "decode" else original), "sources": input_sources},
        "width": {"value": tagged("json", 32), "sources": []},
        "byte_order": {"value": tagged("json", "big"), "sources": []}}
    closure = runtime.inspect(execution["closure"])["body"]["nodes"]
    # Closure captures immutable instances/definitions; the consumed state
    # revision is retained in the execution input observation above.
    assert refs[source_node]["object"] in closure
    for key in upstream + ["target"]:
        pinned = closure[refs[key]["object"]]
        assert pinned["instance"]["definition"] == definitions[key]
        assert pinned["definition"]["implementation"]["code"] == runtime.inspect(definitions[key]["ref"])["body"]["implementation"]["code"]
    saved = runtime.read(output_request(receipt))
    assert saved["value"] == tagged("json", expected)
    change_state(runtime, refs[source_node], {"text": corrected} if direction == "decode" else {"data": tagged("json", corrected)})
    assert len(occurrence_rows(runtime)) == 1
    before = rows(runtime)
    assert evaluate(runtime, refs["target"])["value"] == tagged("json", revised)
    assert rows(runtime) == before
    counts.clear()
    assert command(runtime, "execution.submit", args, "original") == receipt
    assert counts == [] and runtime.read(output_request(receipt)) == saved
    fresh = command(runtime, "execution.submit", args, "correction")
    assert runtime.read(output_request(fresh))["value"] == tagged("json", revised)
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert command(reopened, "execution.submit", args, "original") == receipt
        assert reopened.read(output_request(receipt)) == saved
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        assert counts == [] and rows(reopened) == before
        assert len(occurrence_rows(reopened)) == 2
    assert sentinel.read_bytes() == b"untouched"


def test_missing_wrong_tags_and_source_artifact_refusal_before_admission(host):
    runtime, root, codes = host
    definition = put(runtime, codec.float_definition(codes["float"], "decode"))
    refs = edit(runtime, root, [add("missing", definition), add("wrong", definition, settings())])
    for index, (node, inputs, error) in enumerate([("missing", {}, "missing_port"),
                                ("wrong", {"input": tagged("text", "private-payload")}, "invalid_command"),
                                ("wrong", {"input": tagged("json", [0, 0, 0, True])}, "invalid_command")]):
        before = source_rows(runtime)
        receipt = runtime.invoke({"id": "refused-" + str(index), "op": "execution.submit",
                                  "args": submission(runtime, refs[node], inputs)})
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == error and "private-payload" not in str(receipt)
        assert occurrence_rows(runtime) == [] and source_rows(runtime) == before
    for field, error in [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version"), ("source", "capture_missing")]:
        body = codec.float_definition(codes["float"], "decode")
        body["implementation"]["code"][field] = {"workspace": root["workspace"], "object": "absent"} if field == "source" else "0" * 64
        result = runtime.invoke({"id": field, "op": "definition.put", "args": {"body": body}})
        assert result["error"]["code"] == error and result["refs"] == {}
    assert occurrence_rows(runtime) == []


def test_retained_request_budget_failure_preserves_original_metadata_after_correction(host, monkeypatch):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    body = codec.float_definition(codes["float"], "encode")
    producer_body = deepcopy(body)
    producer_body["ports"] = [{"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
                               "type": body["ports"][0]["type"]}]
    producer_body["state"] = {"schema": {"type": "object", "required": ["revision"],
        "additionalProperties": False, "properties": {"revision": {"type": "string"}}},
        "initial": {"revision": "r" * 65536}}
    producer = authored(runtime, root, '''def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": 1.5}, "sources": state["sources"] + [
        {"kind": "file", "ref": {"workspace": "opaque", "object": "not-read"},
         "revision": state["value"]["value"]["revision"]}]}}
''', producer_body)
    refs = edit(runtime, root, [add("producer", producer), add("target", put(runtime, body), settings()),
                              connect("producer", "target")])
    before = rows(runtime)
    assert evaluate(runtime, refs["target"])["error"]["code"] == "size_limit"
    assert rows(runtime) == before
    args = submission(runtime, refs["target"])
    receipt = command(runtime, "execution.submit", args, "oversize")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": "size_limit", "message": "Float conversion rejected", "refs": [], "evidence": []}
    assert failed["inputs"]["input"]["sources"][1]["revision"] == "r" * 65536
    change_state(runtime, refs["producer"], {"revision": "r"})
    fresh = command(runtime, "execution.submit", args, "within-budget")
    assert runtime.read(output_request(fresh))["value"] == tagged("json", [63, 192, 0, 0])
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert command(reopened, "execution.submit", args, "oversize") == receipt
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert counts == [] and rows(reopened) == before


@pytest.mark.parametrize("direction,bad,width,order,error", [
    ("decode", [127, 128, 0, 0], 32, "big", "invalid_result"),
    ("encode", 1e39, 32, "big", "invalid_result"),
    ("encode", 1.5, 16, "big", "invalid_selection"),
    ("encode", 1.5, 32, "native", "invalid_selection"),
    ("decode", [0, 0, 0], 32, "big", "invalid_command"),
])
def test_admitted_failures_retain_null_outputs_correction_and_original_replay(
        host, monkeypatch, direction, bad, width, order, error):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    body = codec.float_definition(codes["float"], direction)
    producer = state_producer(runtime, root, codes["hex"], body["ports"][0]["type"], tagged("json", bad))
    refs = edit(runtime, root, [add("producer", producer), add("target", put(runtime, body), {
        "width": tagged("json", width), "byte_order": tagged("json", order)}), connect("producer", "target")])
    before = rows(runtime)
    assert evaluate(runtime, refs["target"])["error"]["code"] == error
    assert rows(runtime) == before
    args = submission(runtime, refs["target"])
    receipt = command(runtime, "execution.submit", args, "failed")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": error, "message": "Float conversion rejected", "refs": [], "evidence": []}
    assert failed["inputs"]["input"]["value"] == tagged("json", bad)
    assert failed["inputs"]["width"]["value"] == tagged("json", width)
    assert failed["inputs"]["byte_order"]["value"] == tagged("json", order)
    corrected = 1.5 if direction == "encode" else [63, 192, 0, 0]
    change_state(runtime, refs["producer"], {"data": tagged("json", corrected)})
    corrected_args = submission(runtime, refs["target"], {"width": tagged("json", 32), "byte_order": tagged("json", "big")})
    fresh = command(runtime, "execution.submit", corrected_args, "corrected")
    expected = tagged("json", [63, 192, 0, 0] if direction == "encode" else 1.5)
    assert runtime.read(output_request(fresh))["value"] == expected
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert command(reopened, "execution.submit", args, "failed") == receipt
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert reopened.read(output_request(fresh))["value"] == expected
        assert counts == [] and rows(reopened) == before and len(occurrence_rows(reopened)) == 2


def test_documented_literal_example():
    guide = ROOT / "docs/float-bytes.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})
