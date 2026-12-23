"""Literal authority oracles and installed Runtime/FileStore recovery checks."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import urlsplit
from urllib.request import url2pathname
from zipfile import ZipFile

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.node_library as library
import plaina.text as text_module
import plaina.url_authority as authority
import plaina.url_parts as parts
import plaina.value_adapters as adapters
from plaina.runtime import open_workspace
from plaina.sources import FileStore

from test_node_library import (
    add, command, connect, edit, evaluate, execution_count, json_value,
    output_request, put, submission, text_value,
)


AUTHORITY = "User:Pass@[2001:DB8::1]:00443"
URL = "HTTPS://" + AUTHORITY + "/a%2Fb?q=1#F"
FIELDS = {"userinfo": "User:Pass", "has_userinfo": True, "host": "2001:DB8::1",
          "bracketed": True, "port": "00443", "has_port": True}
MESSAGE = "Literal authority inspection rejected the request"


@pytest.fixture(scope="module", autouse=True)
def installed_candidate():
    """Reject source-only imports and require exact candidate package bytes."""
    root = Path(__file__).resolve().parents[1]
    installed_root = Path(authority.__file__).resolve().parent
    assert not installed_root.is_relative_to(root / "src"), (
        f"Imported {installed_root} from the checkout. Set PYTHONPATH to the installed wheel target."
    )
    metadata = importlib.metadata.distribution("plaina")
    assert installed_root == Path(metadata.locate_file("plaina")).resolve()
    for module in (authority, parts, text_module, library, adapters):
        filename = module.__name__.split(".")[-1] + ".py"
        assert Path(module.__file__).resolve() == installed_root / filename
    receipt = json.loads(metadata.read_text("direct_url.json"))
    location = urlsplit(receipt["url"])
    assert location.scheme == "file" and location.netloc in {"", "localhost"}
    wheel = Path(url2pathname(location.path))
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == artifact

    def members(package):
        return {path.relative_to(package.parent).as_posix() for path in package.rglob("*")
                if path.is_file() and "__pycache__" not in path.parts}

    candidate = members(root / "src/plaina")
    assert members(installed_root) == candidate
    with ZipFile(wheel) as archive:
        assert {name for name in archive.namelist() if name.startswith("plaina/")} == candidate
        for name in candidate:
            expected = (root / "src" / name).read_bytes()
            assert archive.read(name) == expected, name
            assert (installed_root.parent / name).read_bytes() == expected, name
    return artifact


def rejected(code, function, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


@pytest.mark.parametrize("source,expected", [
    (AUTHORITY, FIELDS),
    ("Example.test", {"userinfo": "", "has_userinfo": False, "host": "Example.test",
                      "bracketed": False, "port": "", "has_port": False}),
    ("@host:", {"userinfo": "", "has_userinfo": True, "host": "host",
                "bracketed": False, "port": "", "has_port": True}),
    ("", {"userinfo": "", "has_userinfo": False, "host": "",
          "bracketed": False, "port": "", "has_port": False}),
    ("first@User:p%40ss@H%3A%5B%5D%2F%3F%23%zz:00000", {
        "userinfo": "first@User:p%40ss", "has_userinfo": True, "host": "H%3A%5B%5D%2F%3F%23%zz",
        "bracketed": False, "port": "00000", "has_port": True}),
    ("\u540d.e\u0301\u00a0\U0001f680:999999999999999999999999", {
        "userinfo": "", "has_userinfo": False, "host": "\u540d.e\u0301\u00a0\U0001f680",
        "bracketed": False, "port": "999999999999999999999999", "has_port": True}),
    ("[]:", {"userinfo": "", "has_userinfo": False, "host": "",
             "bracketed": True, "port": "", "has_port": True}),
    ("[Not:An:IP]", {"userinfo": "", "has_userinfo": False, "host": "Not:An:IP",
                    "bracketed": True, "port": "", "has_port": False}),
    (":", {"userinfo": "", "has_userinfo": False, "host": "",
           "bracketed": False, "port": "", "has_port": True}),
])
def test_literal_fields_and_delimiter_presence(source, expected):
    assert authority.inspect_authority(source) == expected


def test_malformed_framing_ports_and_every_ascii_control_are_sanitized():
    invalid = ["[host", "host]", "[[host]]", "[host]]", "[host]tail", "[host]:1:2",
               "ho[st]", "[host][other]", "[user]@host", "2001:DB8::1", "h:1:2",
               "h:bad", "h:+80", "h:-1", "h:1.0", "h:\u0661", "h:\uff11", "h:%38%30"]
    invalid += ["h" + char + "x" for char in "/?#"]
    invalid += [chr(octet) + "h" for octet in [*range(0x21), 0x7f]]
    invalid += ["h" + chr(octet) for octet in [*range(0x21), 0x7f]]
    for source in invalid:
        rejected("invalid_command", authority.inspect_authority, "Private:Credential@" + source)


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


def observation(text):
    return {"input": {"value": text_value(text), "sources": []}}


def sourced_observation(later):
    inputs = observation(AUTHORITY)
    first = {"kind": "state", "ref": {"workspace": "demo", "object": "text"}, "revision": "v1"}
    inputs["input"]["sources"] = [first, later]
    return inputs


def test_later_capture_requires_a_revision():
    capture = {"kind": "capture", "ref": {"workspace": "demo", "object": "capture"},
               "revision": "v2"}
    valid = sourced_observation(capture)
    assert authority.execute_inspect(None, valid) == {"value": json_value(FIELDS)}
    incomplete = deepcopy(valid)
    del incomplete["input"]["sources"][-1]["revision"]
    rejected("invalid_command", authority.execute_inspect, None, incomplete)
    rejected("invalid_command", authority.execute_inspect, None,
             sourced_observation({**capture, "revision": True}))
    assert authority.execute_inspect(None, valid) == {"value": json_value(FIELDS)}


def test_strict_types_unicode_and_complete_later_observation_data():
    for value in (None, True, 1, float("nan"), b"host", [], {}, StringSubclass("host")):
        rejected("invalid_command", authority.inspect_authority, value)
    for text in ("\ud800", "user:private@h\udfff", "\ud83d\ude80"):
        rejected("invalid_utf8", authority.inspect_authority, text)
    cycle = []
    cycle.append(cycle)
    for later in (None, float("inf"), float("nan"), cycle, DictSubclass(), StringSubclass("x"), b"x"):
        rejected("invalid_command", authority.execute_inspect, None, sourced_observation(later))
    rejected("invalid_utf8", authority.execute_inspect, None,
             sourced_observation({"revision": "\ud800"}))


def test_whole_request_and_tagged_output_envelope_budgets():
    # Independent compact wire envelope includes the output port map.
    envelope = (b'{"value":{"kind":"json","value":{"userinfo":"","has_userinfo":false,'
                b'"host":"","bracketed":false,"port":"","has_port":false}}}')
    maximum = "h" * (65536 - len(envelope))
    assert len(json.dumps({"value": json_value(authority.inspect_authority(maximum))},
                          separators=(",", ":")).encode()) == 65536
    assert authority.execute_inspect(None, observation(maximum))["value"]["value"]["host"] == maximum
    rejected("size_limit", authority.inspect_authority, maximum + "h")
    rejected("size_limit", authority.execute_inspect, None, observation(maximum + "h"))
    for text in ("\U0001f680" * 16384, '"' * 32768, "h" * 65536):
        rejected("size_limit", authority.inspect_authority, text)
    deep = 0
    for _ in range(16):
        deep = [deep]
    for later in ([0] * 16384, deep, "x" * 65536):
        rejected("size_limit", authority.execute_inspect, None, sourced_observation(later))


def test_exact_text_observation_and_detached_output():
    for inputs in (None, {}, {"input": None}, {"input": {"value": text_value("")}},
                   {"input": {"value": text_value(""), "sources": {}}},
                   {"input": {"value": json_value(""), "sources": []}},
                   {"input": {"value": {"kind": "text"}, "sources": []}},
                   {"input": {"value": {**text_value(""), "extra": 1}, "sources": []}},
                   {**observation(""), "later": 1}, DictSubclass(observation(""))):
        rejected("invalid_command", authority.execute_inspect, None, inputs)
    inputs = observation(AUTHORITY)
    original = deepcopy(inputs)
    result = authority.execute_inspect(None, inputs)
    assert result == {"value": json_value(FIELDS)}
    result["value"]["value"]["host"] = "changed"
    assert inputs == original
    assert authority.execute_inspect(None, inputs) == {"value": json_value(FIELDS)}


def retained_code(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    data = Path(module.__file__).read_bytes()
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == text_value(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def database_image(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return tuple(database.iterdump())


@contextmanager
def observed_execution():
    """Observe real external attempts and retained-code evaluation calls."""
    events, calls = [], []
    active = True
    previous = sys.getprofile()

    def audit(event, args):
        if active and (event.startswith(("socket.", "subprocess.", "urllib.", "http.client."))
                       or event in ("os.system", "os.posix_spawn", "os.spawn", "os.startfile")):
            events.append(event)

    def profile(frame, event, arg):
        if event == "call" and (frame.f_code.co_filename.startswith("capture:")
                                or frame.f_code.co_name == "inspect_authority"):
            calls.append(frame.f_code.co_name)

    sys.addaudithook(audit)
    sys.setprofile(profile)
    try:
        yield events, calls
    finally:
        active = False
        sys.setprofile(previous)


def publish_graph(runtime):
    root = command(runtime, "composition.create", {"name": "Literal authority"})["refs"]["composition"]
    modules = {"authority": authority, "parts": parts, "text": text_module,
               "library": library, "adapter": adapters}
    captured = {name: retained_code(runtime, root, module) for name, module in modules.items()}
    bodies = {"authority": authority.authority_definition(captured["authority"]),
              "parts": parts.url_parts_definition(captured["parts"]),
              "text": text_definition(captured["text"]),
              "adapter": adapters.adapter_definition(captured["adapter"], "json_to_text"),
              "select": library.node_definition(captured["library"], "select"),
              "encode": library.node_definition(captured["library"], "encode_json")}
    definitions = {name: put(runtime, body) for name, body in bodies.items()}
    nodes = edit(runtime, root, [
        add("source", definitions["text"], state={"text": URL}),
        add("parts", definitions["parts"]),
        add("select_authority", definitions["select"], {"path": json_value(["authority"])}),
        add("adapter", definitions["adapter"]), add("authority", definitions["authority"]),
        add("select_host", definitions["select"], {"path": json_value(["host"])}),
        add("encode", definitions["encode"]),
        connect("source", "parts"), connect("parts", "select_authority"),
        connect("select_authority", "adapter"), connect("adapter", "authority"),
        connect("authority", "select_host"), connect("select_host", "encode"),
    ])
    return nodes, definitions, captured, modules


def test_detached_declaration_and_real_admission(tmp_path, installed_candidate):
    with open_workspace(tmp_path) as runtime:
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        root = command(runtime, "composition.create", {"name": "Admission"})["refs"]["composition"]
        code = retained_code(runtime, root, authority)
        original = deepcopy(code)
        body = authority.authority_definition(code)
        assert body["ports"][0] == parts.url_parts_definition(code)["ports"][0]
        assert body["ports"][-1] == library.node_definition(code, "decode_json")["ports"][-1]
        assert body["ports"][1] == {"id": "run", "direction": "in", "type": {"type": "null"},
                                    "cardinality": "one", "mode": "action"}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["defaults"] == {}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_inspect"}}
        definition = put(runtime, body)
        body["implementation"]["code"]["source"]["object"] = "changed"
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        assert code == original
        assert authority.authority_definition(code)["ports"][0]["type"]["properties"]["kind"]["const"] == "text"
        nodes = edit(runtime, root, [add("authority", definition)])
        for identity, inputs, error in (("missing", {}, "missing_port"),
                                       ("tag", {"input": json_value(AUTHORITY)}, "invalid_command")):
            receipt = runtime.invoke({"id": identity, "op": "execution.submit",
                "args": submission(runtime, nodes["authority"], inputs)})
            assert receipt["disposition"] == "rejected"
            assert receipt["error"]["code"] == error
            assert receipt["refs"] == {}
        assert execution_count(runtime) == 0


def test_installed_graph_retains_literal_host_revisions_and_replay(tmp_path, installed_candidate):
    workspace = tmp_path / "workspace"
    retained = []
    with open_workspace(workspace) as runtime, observed_execution() as (events, calls):
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        nodes, definitions, captured, modules = publish_graph(runtime)
        assert execution_count(runtime) == 0
        before = database_image(runtime)
        assert evaluate(runtime, nodes["authority"])["value"] == json_value(FIELDS)
        assert evaluate(runtime, nodes["encode"])["value"] == text_value('"2001:DB8::1"')
        assert database_image(runtime) == before
        original_state = runtime.inspect(nodes["source"])["body"]["state_revision"]
        sources = [{"kind": "state", "ref": nodes["source"], "revision": original_state}]
        sources += [{"kind": "definition", **definitions[name]}
                    for name in ("text", "parts", "select", "adapter")]
        for node, expected in (("authority", json_value(FIELDS)),
                               ("encode", text_value('"2001:DB8::1"'))):
            args = submission(runtime, nodes[node])
            receipt = command(runtime, "execution.submit", args, "capture-" + node)
            execution = runtime.inspect(receipt["refs"]["execution"])["body"]
            saved = runtime.read(output_request(receipt))
            assert execution["status"] == "succeeded"
            assert execution["definition"] == definitions[node]
            assert saved["value"] == expected
            assert execution["outputs"] == {"value": saved}
            if node == "authority":
                digest = hashlib.sha256(AUTHORITY.encode()).hexdigest()
                capture = execution["inputs"]["input"]["sources"][-1]
                assert capture == {"kind": "capture", "ref": capture["ref"],
                    "revision": digest, "sha256": digest, "encoding": "utf-8"}
                assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
                    "value": text_value(AUTHORITY), "sources": [capture]}
                assert execution["inputs"] == {"input": {
                    "value": text_value(AUTHORITY), "sources": [*sources, capture]}}
                assert saved["sources"] == [*sources, capture, {"kind": "definition", **definitions[node]}]
            else:
                assert execution["inputs"]["input"]["value"] == json_value("2001:DB8::1")
                assert execution["inputs"]["input"]["sources"] == [*sources,
                    {"kind": "definition", **definitions["authority"]}]
            closure = runtime.inspect(execution["closure"])["body"]
            for name in ("parts", "authority", "adapter", "encode"):
                assert closure["nodes"][nodes[name]["object"]]["definition"] == runtime.inspect(definitions[name]["ref"])["body"]
            retained.append((args, "capture-" + node, receipt, execution, saved))
        assert execution_count(runtime) == 2
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            for name, module in modules.items():
                code = captured[name]
                assert database.execute("SELECT * FROM code WHERE sha256=? AND artifact=?",
                    (code["sha256"], installed_candidate)).fetchone() == (
                        code["sha256"], installed_candidate, Path(module.__file__).read_bytes())
        command(runtime, "state.compare_set", {"instance": nodes["source"],
            "expected_revision": original_state, "value": {"text": "https://New.Example:00080/"}})
        assert evaluate(runtime, nodes["encode"])["value"] == text_value('"New.Example"')
        assert execution_count(runtime) == 2
        assert "execute_inspect" in calls
        assert events == []
        before_reopen = database_image(runtime)
    with observed_execution() as (events, calls), open_workspace(workspace) as runtime:
        assert database_image(runtime) == before_reopen
        for args, identity, receipt, execution, saved in retained:
            assert command(runtime, "execution.submit", args, identity) == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
            assert runtime.read(output_request(receipt)) == saved
        for code in captured.values():
            assert runtime.read({"kind": "capture", "capture": code["source"]})["value"]["value"]
        assert events == calls == []
        assert database_image(runtime) == before_reopen
        fresh = command(runtime, "execution.submit", submission(runtime, nodes["authority"]), "fresh")
        current = runtime.inspect(fresh["refs"]["execution"])["body"]
        revision = runtime.inspect(nodes["source"])["body"]["state_revision"]
        assert revision != original_state
        assert current["inputs"]["input"]["value"] == text_value("New.Example:00080")
        assert current["inputs"]["input"]["sources"][0] == {
            "kind": "state", "ref": nodes["source"], "revision": revision}
        assert runtime.read(output_request(fresh))["value"] == json_value({
            "userinfo": "", "has_userinfo": False, "host": "New.Example",
            "bracketed": False, "port": "00080", "has_port": True})
        for _, _, receipt, execution, saved in retained:
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
            assert runtime.read(output_request(receipt)) == saved
        assert execution_count(runtime) == 3
        assert events == []


def test_bad_port_failure_is_retained_and_fresh_correction_recovers(tmp_path):
    with open_workspace(tmp_path) as runtime, observed_execution() as (events, calls):
        nodes, definitions, captured, modules = publish_graph(runtime)
        args = submission(runtime, nodes["authority"], {"input": text_value("Private:Credential@host:bad")})
        receipt = command(runtime, "execution.submit", args, "failed")
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed"
        assert failed["outputs"] is None
        assert failed["inputs"]["input"]["value"] == text_value("Private:Credential@host:bad")
        assert failed["error"] == {"code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}
        assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        corrected_args = submission(runtime, nodes["authority"], {"input": text_value(AUTHORITY)})
        conflict = runtime.invoke({"id": "failed", "op": "execution.submit", "args": corrected_args})
        assert conflict["error"]["code"] == "command_conflict"
        corrected = command(runtime, "execution.submit", corrected_args, "corrected")
        assert runtime.read(output_request(corrected))["value"] == json_value(FIELDS)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert execution_count(runtime) == 2
        assert events == []
        before = database_image(runtime)
    with observed_execution() as (events, calls), open_workspace(tmp_path) as runtime:
        assert command(runtime, "execution.submit", args, "failed") == receipt
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert runtime.read(output_request(corrected))["value"] == json_value(FIELDS)
        assert events == calls == []
        assert database_image(runtime) == before
