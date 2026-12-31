"""Octet and identity bridges at strict codec and installed Runtime boundaries."""

from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import sqlite3
import subprocess

import pytest

from plaina.api import ApiError, INTERFACE_SHA256
from plaina.base32_nodes import base32_definition
from plaina.capture_nodes import capture_definition
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.saved_outputs import saved_output_definition
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore, capture_catalog_definition
import plaina.value_adapters as adapters
from test_base32_nodes import captured_code
from test_runtime import add, binding, command, edit, page, put, saved, submit
from test_value_adapters import database_image, definition_source, occurrences, request, value


OPERATIONS = ("json_to_octets", "octets_to_json", "json_to_ref", "ref_to_json",
              "json_to_capture", "capture_to_json")
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
IDENTITY = {"workspace": "foreign-workspace", "object": "absent/object.🧭"}
CODE = {"source": {"workspace": "w", "object": "code"}, "sha256": "a" * 64,
        "artifact_sha256": "b" * 64, "entrypoint": "unused"}


def observation(tagged, sources=None):
    return {"value": tagged, "sources": [] if sources is None else sources}


def execute(operation, inputs):
    return getattr(adapters, "execute_" + operation)(None, inputs)


def refusal(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    error = caught.value.error
    assert error["code"] == code
    assert error["refs"] == error["evidence"] == []
    assert "private-marker" not in json.dumps(error)


@pytest.mark.parametrize("operation", OPERATIONS)
def test_exact_payload_and_tag_detachment_in_both_entrypoints(operation):
    narrowing = operation.startswith("json_to_")
    family = operation.removeprefix("json_to_") if narrowing else operation.removesuffix("_to_json")
    kind = "json" if family == "octets" else family
    for payload in ([[], [0, 255, 16]] if family == "octets" else [IDENTITY]):
        original = value("json" if narrowing else kind, deepcopy(payload))
        expected = value(kind if narrowing else "json", deepcopy(payload))
        source = {"kind": "state", "ref": {"workspace": "w", "object": "source"}, "revision": "s7"}
        inputs = {"input": observation(original, [source])}
        snapshot = deepcopy(inputs)
        direct = adapters.adapt_value(original, operation)
        retained = execute(operation, inputs)
        assert direct == expected
        assert retained == {"value": expected}
        assert inputs == snapshot
        if family == "octets":
            original["value"].append(1)
        else:
            original["value"]["object"] = "caller edit"
        assert direct == expected and retained == {"value": expected}
        direct["value"].clear()
        assert retained == {"value": expected}


def test_definitions_match_existing_consumers_exactly_and_are_detached():
    generic = node_definition(CODE, "select")["ports"][0]["type"]
    shapes = {
        "octets": base32_definition(CODE, "encode")["ports"][0]["type"],
        "ref": saved_output_definition(CODE, "ref")["ports"][-1]["type"],
        "capture": capture_definition(CODE, "text")["ports"][0]["type"],
    }
    assert shapes["capture"] == saved_output_definition(CODE, "capture")["ports"][-1]["type"]
    original = deepcopy(CODE)
    for family, shape in shapes.items():
        for operation, incoming, outgoing in (("json_to_" + family, generic, shape),
                                               (family + "_to_json", shape, generic)):
            body = adapters.adapter_definition(CODE, operation)
            assert body["ports"][0]["type"] == incoming
            assert body["ports"][2]["type"] == outgoing
            assert body["implementation"]["code"] == {**CODE, "entrypoint": "execute_" + operation}
            assert body["execution"] == {"behavior": "pure", "effects": []}
            assert body["defaults"] == {}
            assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
            body["implementation"]["code"]["source"]["object"] = "edited"
            body["ports"][0]["type"]["properties"].clear()
            assert adapters.adapter_definition(CODE, operation)["ports"][0]["type"] == incoming
    assert CODE == original
    assert INTERFACE_SHA256 == "05fcb05a29bc1c9ad1a1743cef53910848acf09525dab9fcb69b3ea61502496e"
    for name in ("ref_to_capture", "json_to_bytes", "octets_to_text"):
        refusal(lambda: adapters.adapt_value(value("json", []), name), "invalid_declaration")
        refusal(lambda: adapters.adapter_definition(CODE, name), "invalid_declaration")


class Integer(int):
    pass


class Array(list):
    pass


class String(str):
    pass


class Record(dict):
    pass


def test_octets_reject_later_invalid_members_without_coercion():
    for operation in ("json_to_octets", "octets_to_json"):
        for payload in ([0, 255, True], [0, 16.0], [0, -1], [0, 256], [0, Integer(16)],
                        Array([0, 255, 16]), (0, 255, 16), "private-marker", [0, object()]):
            tagged = value("json", payload)
            refusal(lambda: adapters.adapt_value(tagged, operation), "invalid_command")
            refusal(lambda: execute(operation, {"input": observation(tagged)}), "invalid_command")
        for tag in ("text", "ref", "capture"):
            refusal(lambda: adapters.adapt_value(value(tag, IDENTITY), operation), "invalid_command")
        maximum = value("json", [0] * 16384)
        assert adapters.adapt_value(maximum, operation) == maximum
        assert execute(operation, {"input": observation(maximum)}) == {"value": maximum}
        excess = value("json", [0] * 16385)
        refusal(lambda: adapters.adapt_value(excess, operation), "size_limit")
        refusal(lambda: execute(operation, {"input": observation(excess)}), "size_limit")


def test_identities_require_the_exact_public_ref_without_existence_checks():
    for operation in OPERATIONS[2:]:
        incoming = "json" if operation.startswith("json_to_") else operation.removesuffix("_to_json")
        bad = [{}, {"workspace": "w"}, {"workspace": "w", "object": ""},
               {"workspace": "", "object": "private-marker"}, {"workspace": "w", "object": False},
               {"workspace": "w", "object": "o", "revision": "private-marker"},
               {"workspace": "w", "object": String("private-marker")},
               Record(workspace="w", object="o")]
        for payload in bad:
            tagged = value(incoming, payload)
            refusal(lambda: adapters.adapt_value(tagged, operation), "invalid_command")
            refusal(lambda: execute(operation, {"input": observation(tagged)}), "invalid_command")
        for field in ("workspace", "object"):
            tagged = value(incoming, {**IDENTITY, field: "private-marker\ud800"})
            refusal(lambda: adapters.adapt_value(tagged, operation), "invalid_utf8")
        wrong_tag = "capture" if incoming != "capture" else "ref"
        refusal(lambda: adapters.adapt_value(value(wrong_tag, IDENTITY), operation), "invalid_command")


def test_complete_input_and_all_sources_are_validated_before_output():
    valid = {"kind": "capture", "ref": IDENTITY, "revision": "r1", "sha256": "a" * 64,
             "encoding": "utf-8", "selection": {"start": 0, "end": 1}}
    for operation in OPERATIONS:
        incoming = "json" if operation.startswith("json_to_") or operation == "octets_to_json" else operation.removesuffix("_to_json")
        tagged = value(incoming, [0, 255, 16] if "octets" in operation else IDENTITY)
        assert execute(operation, {"input": observation(tagged, [valid])})["value"]["value"] == tagged["value"]
        bad_sources = [{**valid, "extra": "private-marker"}, {**valid, "revision": ""},
                       {**valid, "sha256": "private-marker"}, {**valid, "ref": {"workspace": "w"}},
                       {**valid, "selection": {"start": True, "end": 1}}, None]
        for source in bad_sources:
            refusal(lambda: execute(operation, {"input": observation(tagged, [valid, source])}), "invalid_command")
        refusal(lambda: execute(operation, {"input": observation(tagged, [valid, {**valid, "revision": "\udfff"}])}), "invalid_utf8")
        for inputs in ({}, {"input": {"value": tagged}}, {"input": observation(tagged), "extra": None},
                       {"input": {**observation(tagged), "extra": "private-marker"}},
                       {"input": observation(tagged, {})}):
            refusal(lambda: execute(operation, inputs), "invalid_command")
        cycle = []
        cycle.append(cycle)
        refusal(lambda: execute(operation, {"input": observation(tagged, cycle)}), "invalid_command")
        refusal(lambda: adapters.adapt_value({**tagged, "extra": "private-marker"}, operation), "invalid_command")
    cycle = []
    cycle.append(cycle)
    refusal(lambda: adapters.adapt_value(value("json", cycle), "json_to_octets"), "invalid_command")


@pytest.mark.parametrize("operation", OPERATIONS)
def test_retained_bridges_reject_semantically_malformed_later_sources(operation, tmp_path):
    external = tmp_path / "original.txt"
    external.write_text("private-marker", encoding="utf-8")
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        file = command(runtime, "file.reference", {"owner": root, "path": str(external)})["refs"]["file"]
        source = runtime.read({"kind": "file_current", "file": file})["sources"][0]
    incoming = "json" if operation.startswith("json_to_") or operation == "octets_to_json" else operation.removesuffix("_to_json")
    tagged = value(incoming, [0, 255, 16] if "octets" in operation else IDENTITY)
    outgoing = "json" if operation.endswith("_to_json") or "octets" in operation else operation.removeprefix("json_to_")
    expected = {"value": value(outgoing, tagged["value"])}
    valid = {**source, "selection": {"start": 0, "end": 0}}
    inputs = {"input": observation(tagged, [valid, source])}
    original = deepcopy(inputs)
    assert execute(operation, inputs) == expected
    assert inputs == original
    for malformed in (
        {**source, "sha256": source["sha256"] + "\n"},
        {**source, "selection": {"start": 0.0, "end": 1}},
        {**source, "selection": {"start": 0, "end": 1.0}},
        {**source, "selection": {"start": 2, "end": 1}},
    ):
        inputs = {"input": observation(tagged, [valid, malformed])}
        original = deepcopy(inputs)
        refusal(lambda: execute(operation, inputs), "invalid_command")
        assert inputs == original
    assert execute(operation, {"input": observation(tagged, [valid, source])}) == expected


def test_snapshot_helpers_close_connections_and_preserve_complete_evidence(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        expected = database_image(runtime)
        connections = []
        connect = sqlite3.connect
        def tracked_connect(*args, **kwargs):
            connection = connect(*args, **kwargs)
            connections.append(connection)
            return connection
        with monkeypatch.context() as tracking:
            tracking.setattr(sqlite3, "connect", tracked_connect)
            assert database_image(runtime) == expected
            assert occurrences(runtime) == 0
        assert len(connections) == 2
        for connection in connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                connection.execute("SELECT 1")
        assert database_image(runtime) == expected


def test_inclusive_complete_direct_and_retained_byte_limits():
    identity = {"workspace": "w", "object": "é" * 32740}
    source = value("json", identity)
    padding = 65536 - len(encode_json(value("capture", identity)))
    identity["object"] += "x" * padding
    assert len(encode_json(value("capture", identity))) == 65536
    assert adapters.adapt_value(source, "json_to_capture") == value("capture", identity)
    identity["object"] += "x"
    assert len(encode_json(source)) == 65534
    refusal(lambda: adapters.adapt_value(source, "json_to_capture"), "size_limit")
    origin = {"kind": "state", "ref": IDENTITY, "revision": "r"}
    inputs = {"input": observation(value("json", [0, 255, 16]), [origin])}
    origin["revision"] += "x" * (65536 - len(encode_json(inputs)))
    assert len(encode_json(inputs)) == 65536
    assert execute("json_to_octets", inputs) == {"value": value("json", [0, 255, 16])}
    origin["revision"] += "x"
    refusal(lambda: execute("json_to_octets", inputs), "size_limit")


def test_inclusive_depth_budget_precedes_family_or_source_validation():
    payload = None
    for _ in range(15):
        payload = [payload]
    direct = value("json", payload)
    direct_excess = value("json", [payload])
    nested = None
    for _ in range(14):
        nested = [nested]
    retained = {"input": observation(value("json", []), nested)}
    retained_excess = {"input": observation(value("json", []), [nested])}
    for original, excess, call in (
        (direct, direct_excess, lambda item: adapters.adapt_value(item, "json_to_octets")),
        (retained, retained_excess, lambda item: execute("json_to_octets", item)),
    ):
        encode_json(original, limits=LIMITS)
        with pytest.raises(SerializationError):
            encode_json(excess, limits=LIMITS)
        refusal(lambda: call(original), "invalid_command")
        refusal(lambda: call(excess), "size_limit")


def test_complete_value_counts_remain_bounded_when_bytes_already_exceed_budget():
    count_oracle = Limits(max_bytes=200000, max_depth=16, max_values=32768)
    for count, wrap, call in (
        (32763, lambda items: value("json", items), lambda item: adapters.adapt_value(item, "json_to_octets")),
        (32757, lambda items: {"input": observation(value("json", []), items)}, lambda item: execute("json_to_octets", item)),
    ):
        inclusive, excessive = wrap([0] * count), wrap([0] * (count + 1))
        encode_json(inclusive, limits=count_oracle)
        with pytest.raises(SerializationError) as caught:
            encode_json(excessive, limits=count_oracle)
        assert caught.value.code == "value_limit"
        with pytest.raises(SerializationError) as caught:
            encode_json(inclusive, limits=LIMITS)
        assert caught.value.code == "byte_limit"
        refusal(lambda: call(inclusive), "size_limit")
        refusal(lambda: call(excessive), "size_limit")


def test_complete_output_map_uses_public_limits_and_is_detached(monkeypatch):
    calls = []
    actual = adapters.encode_json
    def measured(item, *, limits):
        calls.append((deepcopy(item), limits))
        return actual(item, limits=limits)
    monkeypatch.setattr(adapters, "encode_json", measured)
    inputs = {"input": observation(value("json", IDENTITY))}
    result = execute("json_to_ref", inputs)
    assert calls[0] == (inputs, LIMITS)
    assert calls[-1] == ({"value": value("ref", IDENTITY)}, LIMITS)
    result["value"]["value"]["object"] = "result edit"
    assert inputs["input"]["value"]["value"] == IDENTITY


@pytest.fixture
def installed_sources():
    repository = Path(__file__).resolve().parents[1]
    result = {}
    for name in ("value_adapters", "text", "node_library", "base32_nodes", "capture_nodes", "sources", "saved_outputs"):
        module = importlib.import_module("plaina." + name)
        path = Path(module.__file__).resolve()
        data = path.read_bytes()
        assert not path.is_relative_to(repository / "src"), "Run with the installed wheel target on PYTHONPATH"
        if name != "value_adapters":
            blob = subprocess.check_output(["git", "show", "HEAD:src/plaina/" + path.name], cwd=repository)
            assert data.replace(b"\r\n", b"\n") == blob, name
        result[name] = module
    return result


def publish_definitions(runtime, root, sources):
    codes = {name: captured_code(runtime, root, module) for name, module in sources.items()}
    for name, code in codes.items():
        retained = runtime.read({"kind": "capture", "capture": code["source"]})
        assert retained["value"] == value("text", Path(sources[name].__file__).read_bytes().decode("utf-8"))
        assert retained["sources"][0]["revision"] == code["sha256"]
    bodies = {op: adapters.adapter_definition(codes["value_adapters"], op) for op in OPERATIONS}
    bodies.update({op: node_definition(codes["node_library"], op)
                   for op in ("decode_json", "encode_json", "select", "object")})
    bodies["text"] = text_definition(codes["text"])
    bodies.update({"base32_" + op: base32_definition(codes["base32_nodes"], op) for op in ("encode", "decode")})
    bodies["capture_text"] = capture_definition(codes["capture_nodes"], "text")
    bodies["catalog"] = capture_catalog_definition({**codes["sources"], "entrypoint": "execute_capture_catalog"})
    return {name: put(runtime, body) for name, body in bodies.items()}, codes


def pinned_execution(runtime, receipt, node, definition, code, consumed, expected):
    body = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert body["status"] == "succeeded" and body["error"] is None
    assert body["inputs"] == {"input": consumed}
    assert body["definition"] == definition
    sources = consumed["sources"].copy()
    if definition_source(definition) not in sources:
        sources.append(definition_source(definition))
    assert body["outputs"] == {"value": observation(expected, sources)}
    closure = runtime.inspect(body["closure"])["body"]["nodes"]
    own = closure[node["object"]]
    assert own["instance"]["definition"] == definition
    assert own["definition"]["implementation"]["code"] == code
    for source in consumed["sources"]:
        if source["kind"] == "definition":
            assert runtime.inspect(source["ref"])["revision"] == source["revision"]
            assert any(entry["definition"] == runtime.inspect(source["ref"])["body"] for entry in closure.values())
    assert saved(runtime, receipt) == body["outputs"]["value"]
    return deepcopy(body)


def test_installed_octet_graph_correction_capture_and_reopen(tmp_path, installed_sources):
    workspace = tmp_path / "workspace"
    history = []
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = page(runtime)
        definitions, codes = publish_definitions(runtime, root, installed_sources)
        refs = edit(runtime, root, [add("document", definitions["text"], initial={"text": "[0,255,16]"}),
            add("decode", definitions["decode_json"]), add("narrow", definitions["json_to_octets"]),
            add("encode", definitions["base32_encode"]), add("binary", definitions["base32_decode"]),
            add("widen", definitions["octets_to_json"]), add("json", definitions["encode_json"])])["refs"]
        edit(runtime, root, [binding(("document", "value"), ("decode", "input"))])
        before = runtime.inspect(root)["body"]
        rejected = runtime.invoke({"id": "direct-generic", "op": "graph.edit", "args": {
            "composition": root, "expected_revision": before["graph_revision"],
            "edits": [binding(("decode", "value"), ("encode", "input"))]}})
        assert rejected["disposition"] == "rejected" and rejected["error"]["code"] == "invalid_declaration"
        assert runtime.inspect(root)["body"] == before
        edit(runtime, root, [binding((source, "value"), (target, "input")) for source, target in (
            ("decode", "narrow"), ("narrow", "encode"), ("encode", "binary"), ("binary", "widen"), ("widen", "json"))])
        before = database_image(runtime)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == value("text", "AD7RA===")
        assert runtime.evaluate({"node": refs["json"], "port": "value"})["value"] == value("text", "[0,255,16]")
        assert database_image(runtime) == before
        assert occurrences(runtime) == 0
        base = [{"kind": "state", "ref": refs["document"], "revision": "s0"},
                definition_source(definitions["text"]), definition_source(definitions["decode_json"])]
        octets = value("json", [0, 255, 16])
        narrowed = base + [definition_source(definitions["json_to_octets"])]
        decoded = narrowed + [definition_source(definitions[name]) for name in ("base32_encode", "base32_decode")]
        widened = decoded + [definition_source(definitions["octets_to_json"])]
        for key, operation, module, entrypoint, sources, expected in (
            ("narrow", "json_to_octets", "value_adapters", "execute_json_to_octets", base, octets),
            ("encode", "base32_encode", "base32_nodes", "execute_encode", narrowed, value("text", "AD7RA===")),
            ("widen", "octets_to_json", "value_adapters", "execute_octets_to_json", decoded, octets),
            ("json", "encode_json", "node_library", "execute_encode_json", widened, value("text", "[0,255,16]")),
        ):
            req = request(runtime, refs[key], "original-" + key)
            receipt = runtime.invoke(req)
            body = pinned_execution(runtime, receipt, refs[key], definitions[operation],
                {**codes[module], "entrypoint": entrypoint}, observation(octets, sources), expected)
            history.append((req, receipt, body, deepcopy(saved(runtime, receipt))))
        command(runtime, "state.compare_set", {"instance": refs["document"], "expected_revision": "s0",
            "value": {"text": "[0,255,true]"}})
        bad_revision = runtime.inspect(refs["document"])["body"]["state_revision"]
        assert occurrences(runtime) == 4
        before = database_image(runtime)
        assert runtime.evaluate({"node": refs["narrow"], "port": "value"})["error"]["code"] == "invalid_command"
        assert database_image(runtime) == before
        failed_request = request(runtime, refs["narrow"], "invalid-octets")
        failed = runtime.invoke(failed_request)
        failed_body = deepcopy(runtime.inspect(failed["refs"]["execution"])["body"])
        assert (failed_body["status"], failed_body["outputs"], failed_body["error"]["code"]) == ("failed", None, "invalid_command")
        assert failed_body["inputs"] == {"input": observation(value("json", [0, 255, True]),
            [{"kind": "state", "ref": refs["document"], "revision": bad_revision}, *base[1:]])}
        command(runtime, "state.compare_set", {"instance": refs["document"], "expected_revision": bad_revision,
            "value": {"text": "[16,0,255]"}})
        corrected_revision = runtime.inspect(refs["document"])["body"]["state_revision"]
        corrected = submit(runtime, refs["narrow"], "corrected-octets")
        assert saved(runtime, corrected)["value"] == value("json", [16, 0, 255])
        assert runtime.inspect(corrected["refs"]["execution"])["body"]["inputs"]["input"]["sources"][0] == {
            "kind": "state", "ref": refs["document"], "revision": corrected_revision}
        assert occurrences(runtime) == 6
    with open_workspace(workspace) as runtime:
        before = database_image(runtime)
        for req, receipt, body, output in history:
            assert runtime.invoke(req) == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
            assert saved(runtime, receipt) == output
        assert runtime.invoke(failed_request) == failed
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failed_body
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, corrected)["value"] == value("json", [16, 0, 255])
        assert database_image(runtime) == before
        assert occurrences(runtime) == 6


def test_installed_discovered_capture_and_ref_request_remain_explicit(tmp_path, installed_sources):
    workspace = tmp_path / "workspace"
    external = tmp_path / "original.txt"
    original = "Original 🧭\r\n東京\n"
    external.write_bytes(original.encode("utf-8"))
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        definitions, codes = publish_definitions(runtime, root, installed_sources)
        file = command(runtime, "file.reference", {"owner": root, "path": str(external)})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        refs = edit(runtime, root, [add("catalog", definitions["catalog"], {"request": value("json", {"file": file})}),
            add("select", definitions["select"], {"path": value("json", ["entries", 0, "ref"])}),
            add("typed", definitions["json_to_capture"]), add("read", definitions["capture_text"]),
            add("capture_json", definitions["capture_to_json"]),
            add("ref", definitions["json_to_ref"], {"input": value("json", IDENTITY)}),
            add("ref_json", definitions["ref_to_json"]),
            add("request", definitions["object"], {"key": value("text", "target")}),
            add("selected_ref", definitions["select"], {"path": value("json", ["target"])}),
            add("roundtrip", definitions["json_to_ref"])])["refs"]
        edit(runtime, root, [binding((source, "value"), (target, port)) for source, target, port in (
            ("catalog", "select", "input"), ("select", "typed", "input"), ("typed", "read", "capture"),
            ("typed", "capture_json", "input"), ("ref", "ref_json", "input"),
            ("ref_json", "request", "input"), ("request", "selected_ref", "input"), ("selected_ref", "roundtrip", "input"))])
        external.write_bytes(b"Changed original")
        external.unlink()
        before = database_image(runtime)
        discovered = runtime.evaluate({"node": refs["select"], "port": "value"})
        assert discovered == observation(value("json", capture), [
            definition_source(definitions["catalog"]), definition_source(definitions["select"])])
        assert runtime.evaluate({"node": refs["typed"], "port": "value"})["value"] == value("capture", capture)
        assert runtime.evaluate({"node": refs["capture_json"], "port": "value"})["value"] == value("json", capture)
        assert runtime.evaluate({"node": refs["request"], "port": "value"})["value"] == value("json", {"target": IDENTITY})
        request_sources = [definition_source(definitions[name]) for name in
                           ("json_to_ref", "ref_to_json", "object", "select")]
        assert runtime.evaluate({"node": refs["roundtrip"], "port": "value"}) == observation(
            value("ref", IDENTITY), request_sources)
        assert database_image(runtime) == before and occurrences(runtime) == 0
        read = submit(runtime, refs["read"], "read-original")
        read_output = deepcopy(saved(runtime, read))
        digest = hashlib.sha256(original.encode("utf-8")).hexdigest()
        capture_source = {"kind": "capture", "ref": capture, "revision": digest,
                          "sha256": digest, "encoding": "utf-8"}
        typed = observation(value("capture", capture),
            discovered["sources"] + [definition_source(definitions["json_to_capture"])])
        assert read_output == observation(value("text", original), [
            capture_source, *typed["sources"], definition_source(definitions["capture_text"])])
        read_body = runtime.inspect(read["refs"]["execution"])["body"]
        assert read_body["inputs"] == {"capture": typed}
        closure = runtime.inspect(read_body["closure"])["body"]["nodes"]
        assert closure[refs["read"]["object"]]["definition"]["implementation"]["code"] == {
            **codes["capture_nodes"], "entrypoint": "execute_text"}
        passage = runtime.read({"kind": "capture", "capture": capture})
        assert passage["sources"][0] in read_output["sources"]
        captures_before = runtime.sources.query_captures()
        history = []
        cases = [("typed", "json_to_capture", discovered, value("capture", capture)),
                 ("capture_json", "capture_to_json", typed, value("json", capture)),
                 ("ref", "json_to_ref", observation(value("json", IDENTITY)), value("ref", IDENTITY)),
                 ("ref_json", "ref_to_json", observation(value("ref", IDENTITY),
                    [definition_source(definitions["json_to_ref"])]), value("json", IDENTITY)),
                 ("roundtrip", "json_to_ref", observation(value("json", IDENTITY), request_sources),
                    value("ref", IDENTITY))]
        for key, operation, consumed, expected in cases:
            receipt = submit(runtime, refs[key], "retain-" + key)
            body = pinned_execution(runtime, receipt, refs[key], definitions[operation],
                {**codes["value_adapters"], "entrypoint": "execute_" + operation}, consumed, expected)
            history.append((receipt, body, deepcopy(saved(runtime, receipt))))
        assert runtime.sources.query_captures() == captures_before
        assert occurrences(runtime) == 6
        bare = edit(runtime, root, [add("bare", definitions["json_to_capture"])])["refs"]["bare"]
        failed = submit(runtime, bare, "bad-identity", {"input": value("json", {"workspace": "w", "object": ""})})
        failed_body = deepcopy(runtime.inspect(failed["refs"]["execution"])["body"])
        assert (failed_body["status"], failed_body["outputs"], failed_body["error"]["code"]) == ("failed", None, "invalid_command")
        corrected = submit(runtime, bare, "correct-identity", {"input": value("json", IDENTITY)})
        assert saved(runtime, corrected)["value"] == value("capture", IDENTITY)
        assert runtime.sources.query_captures() == captures_before
    with open_workspace(workspace) as runtime:
        before = database_image(runtime)
        assert saved(runtime, read) == read_output
        assert runtime.inspect(read["refs"]["execution"])["body"] == read_body
        for receipt, body, output in history:
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
            assert saved(runtime, receipt) == output
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failed_body
        assert saved(runtime, corrected)["value"] == value("capture", IDENTITY)
        assert database_image(runtime) == before and occurrences(runtime) == 8
