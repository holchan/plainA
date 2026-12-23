"""Numeric address oracles and retained compositions from an installed wheel.

Run as a script with a fresh scratch directory to install the exact candidate.
"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def install_candidate(scratch):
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
    subprocess.run([sys.executable, "-B", "-m", "pip", "wheel", "--no-index", "--no-deps",
                    "--no-build-isolation", "--wheel-dir", str(scratch / "wheels"), str(project)],
                   cwd=scratch, env=environment, check=True)
    wheel, = (scratch / "wheels").glob("*.whl")
    target = scratch / "target"
    subprocess.run([sys.executable, "-B", "-m", "pip", "install", "--no-index", "--no-deps",
                    "--target", str(target), str(wheel)], cwd=scratch, env=environment, check=True)
    modules = {}
    for name in ("ip_nodes.py", "hex_nodes.py"):
        installed = target / "plaina" / name
        assert installed.read_bytes() == (ROOT / "src/plaina" / name).read_bytes()
        modules[name] = hashlib.sha256(installed.read_bytes()).hexdigest()
    evidence = {"wheel": str(wheel), "target": str(target),
                "artifact_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "modules": modules}
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    install_candidate(sys.argv[1])
    raise SystemExit


from copy import deepcopy
import importlib
import inspect
import socket
from textwrap import dedent
import urllib.parse

import pytest

import plaina
from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
from plaina.byte_crc32 import crc32_definition
from plaina.byte_digest import digest_definition
from plaina.definitions import text_definition
import plaina.hex_nodes as hex_nodes
import plaina.ip_nodes as ip
from plaina.runtime import open_workspace
from plaina.serialization import Limits
from plaina.sources import FileStore
from test_hex_nodes import (
    add, captured_code, change_state, command, connect, definition_source, edit,
    evaluate, leaf_input, occurrence_rows, output_request, put, rows, sink,
    source_rows, submission, tagged,
)

V6 = [32, 1, 13, 184, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1]
AUTHORED = "2001:0DB8:0:0:0:0:0:1"


def rejects(function, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        function(value)
    assert caught.value.error == {"code": code, "message": "IP address conversion rejected",
                                  "refs": [], "evidence": []}


def test_literal_network_order_and_canonical_vectors():
    for text, octets, canonical in [
        ("192.0.2.1", [192, 0, 2, 1], "192.0.2.1"),
        ("::1", [0] * 15 + [1], "::1"),
        (AUTHORED, V6, "2001:db8::1"),
        ("::", [0] * 16, "::"),
        ("255.255.255.255", [255] * 4, "255.255.255.255"),
        ("::ffff:192.0.2.1", [0] * 10 + [255, 255, 192, 0, 2, 1], "::ffff:192.0.2.1"),
        ("FFFF:FFFF:FFFF:FFFF:FFFF:FFFF:FFFF:FFFF", [255] * 16,
         "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff"),
    ]:
        result = ip.address_octets(text)
        assert result == octets and type(result) is list
        assert all(type(item) is int for item in result)
        report = ip.format_address(octets)
        assert report == canonical and type(report) is str
        result[0] = 17
        assert ip.address_octets(text) == octets


def test_strict_grammar_types_and_complete_later_octets(monkeypatch):
    class Text(str):
        pass

    class Integer(int):
        pass

    class Octets(list):
        pass

    for value in [None, True, 1, b"::1", Text("::1"), [], {}, "", "private-payload",
                  "localhost", "deadbeef", "2130706433", "0x7f000001", "127.1",
                  "192.168.001.1", "fe80::1%eth0", "fe80::1%1", "[::1]", "[::1]:80",
                  "192.0.2.1:80", "::1/128", "1.2.3.4/24", "http://192.0.2.1",
                  " ::1", "::1 ", "::1\n", "::\t1", "::1\0", "::g", ":::1",
                  "256.0.0.1", "\uff11.2.3.4"]:
        rejects(ip.address_octets, value)
    rejects(ip.address_octets, "private-payload\ud800", "invalid_utf8")
    for value in [None, True, b"1234", (1, 2, 3, 4), Octets([0] * 4), [], [0] * 3,
                  [0] * 5, [0] * 15, [0] * 17, [0, 0, 0, True], [0, 0, 0, Integer(1)],
                  [0, 0, 0, -1], [0, 0, 0, 256], [0, 0, 0, 1.0],
                  [0, 0, 0, "private-payload"], [0, 0, 0, None]]:
        rejects(ip.format_address, value)

    def forbidden(*args, **kwargs):
        pytest.fail("Invalid input must not reach byte conversion")

    monkeypatch.setattr(ip, "bytes", forbidden, raising=False)
    rejects(ip.format_address, [0] * 15 + [True])
    rejects(ip.format_address, [0] * 15 + [256])


def test_non_address_syntax_is_refused_before_numeric_parsing(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Only numeric address candidates may reach ip_address")

    monkeypatch.setattr(ip, "ip_address", forbidden)
    for value in ["cafe.de", "a.b.c.d", "fe80::1%eth0", "[::1]", "::1 ", "1.2.3.4/24",
                  "192.0.2.1:80", "::ffff:192.0.2.1:80"]:
        rejects(ip.address_octets, value)


def test_import_factory_and_conversion_do_not_consult_network_environment_or_files(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Numeric address conversion must use only supplied data")

    with monkeypatch.context() as guard:
        for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "socket"):
            guard.setattr(socket, name, forbidden)
        guard.setattr(os, "getenv", forbidden)
        guard.setattr(urllib.parse, "urlsplit", forbidden)
        guard.setattr(urllib.parse, "urlparse", forbidden)
        guard.setattr(Path, "read_bytes", forbidden)
        guard.setattr("builtins.open", forbidden)
        guard.delattr(plaina, "ip_nodes")
        guard.delitem(sys.modules, "plaina.ip_nodes")
        import plaina.ip_nodes as fresh

        assert fresh is not ip and fresh.__file__ == ip.__file__
        fresh.ip_definition(code_record(), "parse")
        fresh.ip_definition(code_record(), "format")
        assert fresh.address_octets(AUTHORED) == V6
        assert fresh.format_address(V6) == "2001:db8::1"
        rejects(fresh.address_octets, "localhost")


def test_complete_observation_validation_detachment_and_resource_limits():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    request = leaf_input("text", AUTHORED, [source])
    before = deepcopy(request)
    result = ip.execute_parse(None, request)
    assert request == before and result == {"value": tagged("json", V6)}
    result["value"]["value"][0] = 0
    assert ip.execute_parse(None, request) == {"value": tagged("json", V6)}
    assert ip.execute_format(None, leaf_input("json", V6)) == {"value": tagged("text", "2001:db8::1")}
    for malformed in [None, {}, {"input": {}}, {**request, "extra": 0},
                      {"input": {"value": tagged("text", "::1")}},
                      leaf_input("json", V6), leaf_input("text", "::1", [{}]),
                      leaf_input("text", "::1", [source, {**source, "extra": 1}]),
                      leaf_input("text", "::1", [{**source, "sha256": "private-payload"}]),
                      leaf_input("text", "::1", [{**source, "ref": {"workspace": "w"}}]),
                      leaf_input("text", "::1", [{**source, "selection": {}}])]:
        rejects(lambda value: ip.execute_parse(None, value), malformed)
    rejects(lambda value: ip.execute_format(None, value), leaf_input("json", [0, 0, 0, True]))
    rejects(lambda value: ip.execute_parse(None, value),
            leaf_input("text", "::1", [{**source, "revision": "private-payload\udfff"}]), "invalid_utf8")
    compact = lambda value: json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    source["revision"] += "r" * (65536 - len(compact(request)))
    assert len(compact(request)) == 65536
    assert ip.execute_parse(None, request) == {"value": tagged("json", V6)}
    source["revision"] += "r"
    rejects(lambda value: ip.execute_parse(None, value), request, "size_limit")
    rejects(ip.address_octets, "a" * 65535, "size_limit")
    rejects(ip.format_address, [0] * 16384, "size_limit")
    rejects(lambda value: ip.execute_parse(None, value), [0] * 16383)
    rejects(lambda value: ip.execute_parse(None, value), [0] * 16384, "size_limit")
    deep = 0
    for _ in range(16):
        deep = [deep]
    rejects(lambda value: ip.execute_parse(None, value), deep)
    rejects(lambda value: ip.execute_parse(None, value), [deep], "size_limit")
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_public_codec_detaches_full_input_and_output_maps(monkeypatch):
    calls = []
    encode, decode = ip.encode_json, ip.decode_json

    def observed_encode(value, *, limits):
        calls.append((deepcopy(value), limits))
        return encode(value, limits=limits)

    def observed_decode(value, *, limits):
        assert limits == Limits(65536, 16, 16384)
        return decode(value, limits=limits)

    monkeypatch.setattr(ip, "encode_json", observed_encode)
    monkeypatch.setattr(ip, "decode_json", observed_decode)
    request = leaf_input("text", "::1")
    expected = {"value": tagged("json", [0] * 15 + [1])}
    assert ip.execute_parse(None, request) == expected
    assert calls[0][0] == request and calls[-1][0] == expected
    assert all(limits == Limits(65536, 16, 16384) for _, limits in calls)


def code_record():
    return {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}


def test_declarations_use_exact_existing_schemas_and_detach():
    code = code_record()
    text = text_definition(code)["ports"][0]["type"]
    octets = crc32_definition(code)["ports"][0]["type"]
    assert octets == digest_definition(code)["ports"][0]["type"]
    assert octets == hex_nodes.hex_definition(code, "encode")["ports"][0]["type"]
    for operation, incoming, outgoing in [("parse", text, octets), ("format", octets, text)]:
        body = ip.ip_definition(code, operation)
        assert body["ports"] == [
            {"id": "input", "direction": "in", "mode": "value", "cardinality": "one", "type": incoming},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one", "type": outgoing}]
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
        body["implementation"]["code"]["source"]["object"] = "mutated"
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "mutated"
        assert code == code_record()
        assert ip.ip_definition(code, operation)["ports"][0]["type"] == incoming
    for operation in [None, [], True, "PARSE", "address_octets"]:
        with pytest.raises(ApiError) as caught:
            ip.ip_definition(code, operation)
        assert caught.value.error["code"] == "invalid_declaration"
    for bad in [None, [], {}, {"source": "private-payload"}]:
        with pytest.raises(ApiError) as caught:
            ip.ip_definition(bad, "parse")
        assert caught.value.error["code"] == "invalid_declaration"
        assert "private-payload" not in str(caught.value.error)


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Addresses"})["refs"]["composition"]
        codes = {key: captured_code(runtime, root, module) for key, module in [
            ("ip", ip), ("hex", hex_nodes), ("text", importlib.import_module("plaina.text"))]}
        for key, code in codes.items():
            observation = runtime.read({"kind": "capture", "capture": code["source"]})
            module = {"ip": ip, "hex": hex_nodes, "text": importlib.import_module("plaina.text")}[key]
            assert observation["value"]["value"].encode("utf-8") == Path(module.__file__).read_bytes()
            assert observation["sources"][-1]["sha256"] == code["sha256"]
        yield runtime, root, codes


@pytest.mark.parametrize("operation", ["parse", "format"])
def test_editable_composition_retains_sources_code_and_outputs_across_reopen(host, tmp_path, monkeypatch, operation):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    sentinel = tmp_path / "effect"
    sentinel.write_bytes(b"untouched")
    definitions = {
        "text": put(runtime, text_definition(codes["text"])),
        "parse": put(runtime, ip.ip_definition(codes["ip"], "parse")),
        "format": put(runtime, ip.ip_definition(codes["ip"], "format")),
        "hex": put(runtime, hex_nodes.hex_definition(codes["hex"], "encode")),
        "sink": sink(runtime, root, codes["hex"], sentinel)}
    refs = edit(runtime, root, [add(key, definition,
        {"path": str(sentinel)} if key == "sink" else None,
        {"text": AUTHORED} if key == "text" else None) for key, definition in definitions.items()]
        + [connect(a, b) for a, b in [("text", "parse"), ("parse", "format"),
                                      ("parse", "hex"), ("format", "sink")]])
    assert occurrence_rows(runtime) == []
    state = {"kind": "state", "ref": refs["text"],
             "revision": runtime.inspect(refs["text"])["body"]["state_revision"]}
    before = rows(runtime)
    assert evaluate(runtime, refs["hex"])["value"] == tagged("text", "20010db8000000000000000000000001")
    assert evaluate(runtime, refs["format"])["value"] == tagged("text", "2001:db8::1")
    assert rows(runtime) == before and sentinel.read_bytes() == b"untouched"
    args = submission(runtime, refs[operation])
    receipt = command(runtime, "execution.submit", args, "retain-original")
    snapshot = runtime.inspect(receipt["refs"]["execution"])
    evidence = snapshot["body"]
    result = runtime.read(output_request(receipt))
    assert evidence["status"] == "succeeded" and evidence["definition"] == definitions[operation]
    consumed = evidence["inputs"]["input"]
    expected_input = tagged("text", AUTHORED) if operation == "parse" else tagged("json", V6)
    assert consumed["value"] == expected_input
    sources = [state, definition_source(definitions["text"])]
    if operation == "parse":
        capture = runtime.read({"kind": "capture", "capture": consumed["sources"][-1]["ref"]})
        assert capture["value"] == tagged("text", AUTHORED)
        assert capture["sources"][-1]["sha256"] == hashlib.sha256(AUTHORED.encode()).hexdigest()
        sources += capture["sources"]
    else:
        sources += [definition_source(definitions["parse"])]
    assert consumed["sources"] == sources
    assert result == {"value": tagged("json", V6) if operation == "parse" else tagged("text", "2001:db8::1"),
                      "sources": sources + [definition_source(definitions[operation])]}
    assert all(s.get("sha256") != hashlib.sha256(bytes(V6)).hexdigest() for s in result["sources"])
    closure = runtime.inspect(evidence["closure"])["body"]["nodes"]
    for key in (["text", "parse"] if operation == "parse" else ["text", "parse", "format"]):
        assert closure[refs[key]["object"]]["definition"]["implementation"]["code"] == {
            **codes["text" if key == "text" else "ip"],
            "entrypoint": "plaina.text:text" if key == "text" else "execute_" + key}
    assert len(occurrence_rows(runtime)) == 1
    change_state(runtime, refs["text"], {"text": "::1"})
    before = rows(runtime)
    expected = tagged("json", [0] * 15 + [1]) if operation == "parse" else tagged("text", "::1")
    assert evaluate(runtime, refs[operation])["value"] == expected
    assert rows(runtime) == before
    revised = command(runtime, "execution.submit", args, "retain-revised")
    revised_result = runtime.read(output_request(revised))
    assert revised_result["value"] == expected
    retained = runtime.inspect(receipt["refs"]["execution"])
    assert retained["body"] == snapshot["body"] and retained["revision"] == snapshot["revision"]
    assert len(occurrence_rows(runtime)) == 2 and sentinel.read_bytes() == b"untouched"
    runtime.close()
    with open_workspace(workspace) as reopened:
        def forbidden(*args, **kwargs):
            pytest.fail("Retained reads and exact replay cannot reevaluate or reread sources")

        monkeypatch.setattr(reopened, "_leaf", forbidden)
        monkeypatch.setattr(reopened.sources, "read", forbidden)
        before = rows(reopened)
        assert reopened.read(output_request(receipt)) == result
        assert reopened.read(output_request(revised)) == revised_result
        retained = reopened.inspect(receipt["refs"]["execution"])
        assert retained["body"] == snapshot["body"] and retained["revision"] == snapshot["revision"]
        assert command(reopened, "execution.submit", args, "retain-original") == receipt
        assert rows(reopened) == before
        conflict = reopened.invoke({"id": "retain-original", "op": "execution.submit",
                                   "args": {**args, "inputs": {"input": tagged("text", "::1")}}})
        assert conflict["error"]["code"] == "command_conflict"
    assert sentinel.read_bytes() == b"untouched"


def test_semantic_failure_retains_null_output_and_correction_uses_fresh_id(host, monkeypatch):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    text = put(runtime, text_definition(codes["text"]))
    parse = put(runtime, ip.ip_definition(codes["ip"], "parse"))
    refs = edit(runtime, root, [add("text", text, state={"text": "localhost"}),
                               add("parse", parse), connect("text", "parse")])
    before = rows(runtime)
    assert evaluate(runtime, refs["parse"])["error"]["code"] == "invalid_command"
    assert rows(runtime) == before
    args = submission(runtime, refs["parse"])
    receipt = command(runtime, "execution.submit", args, "invalid-address")
    failure = runtime.inspect(receipt["refs"]["execution"])
    assert failure["body"]["status"] == "failed" and failure["body"]["outputs"] is None
    assert failure["body"]["error"]["code"] == "invalid_command"
    assert failure["body"]["inputs"]["input"]["value"] == tagged("text", "localhost")
    change_state(runtime, refs["text"], {"text": "192.0.2.1"})
    before = rows(runtime)
    assert evaluate(runtime, refs["parse"])["value"] == tagged("json", [192, 0, 2, 1])
    assert rows(runtime) == before
    corrected = command(runtime, "execution.submit", args, "corrected-address")
    result = runtime.read(output_request(corrected))
    assert result["value"] == tagged("json", [192, 0, 2, 1])
    runtime.close()
    with open_workspace(workspace) as reopened:
        def forbidden(*args, **kwargs):
            pytest.fail("Failed command replay cannot retry a leaf")

        monkeypatch.setattr(reopened, "_leaf", forbidden)
        before = rows(reopened)
        retained = reopened.inspect(receipt["refs"]["execution"])
        assert retained["body"] == failure["body"] and retained["revision"] == failure["revision"]
        assert reopened.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert reopened.read(output_request(corrected)) == result
        assert command(reopened, "execution.submit", args, "invalid-address") == receipt
        assert rows(reopened) == before and len(occurrence_rows(reopened)) == 2


def test_wrong_source_and_artifact_pins_remain_refused(host):
    runtime, _, codes = host
    put(runtime, ip.ip_definition(codes["ip"], "parse"))
    for field, value, error in [("sha256", "0" * 64, "integrity_error"),
                                ("artifact_sha256", "0" * 64, "invalid_version"),
                                ("source", {**codes["ip"]["source"], "object": "absent"}, "capture_missing")]:
        body = ip.ip_definition(codes["ip"], "parse")
        body["implementation"]["code"][field] = value
        before = source_rows(runtime)
        receipt = runtime.invoke({"id": "bad-" + field, "op": "definition.put", "args": {"body": body}})
        assert receipt["error"]["code"] == error and receipt["refs"] == {}
        assert source_rows(runtime) == before and occurrence_rows(runtime) == []


def documented_helper_example():
    from plaina.ip_nodes import address_octets, format_address
    from plaina.hex_nodes import encode_hex

    assert address_octets("192.0.2.1") == [192, 0, 2, 1]
    assert format_address([192, 0, 2, 1]) == "192.0.2.1"
    assert address_octets("::1") == [0] * 15 + [1]
    octets = address_octets("2001:0DB8:0:0:0:0:0:1")
    assert octets == [32, 1, 13, 184, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1]
    assert encode_hex(octets) == "20010db8000000000000000000000001"
    assert format_address(octets) == "2001:db8::1"


def test_documented_helper_example():
    guide = ROOT / "docs/ip-nodes.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    body = inspect.getsource(documented_helper_example).split("\n", 1)[1]
    assert example == dedent(body)
    documented_helper_example()
