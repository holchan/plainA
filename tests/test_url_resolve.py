"""Literal HTTP resolution oracles and retained installed-wheel workflows."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.parse import unquote, urlsplit

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
import plaina.text as text_module
import plaina.url_resolve as resolver

from test_node_library import (
    add, command, connect, edit, evaluate, execution_count,
    output_request, put, submission, text_value,
)

BASE = "https://example.invalid/a/b?old=1"
REFERENCE = "../c?x=1#part"
RESULT = "https://example.invalid/c?x=1#part"
MESSAGE = "HTTP URL resolution rejected the request"


@pytest.fixture(scope="module", autouse=True)
def installed_candidate():
    """Require the actual candidate's installed bytes and wheel provenance."""
    root = Path(__file__).resolve().parents[1]
    metadata = importlib.metadata.distribution("plaina")
    receipt = json.loads(metadata.read_text("direct_url.json"))
    location = urlsplit(receipt["url"])
    assert location.scheme == "file"
    path = unquote(location.path)
    wheel = Path(path.lstrip("/") if os.name == "nt" else path)
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == artifact
    for module in (resolver, text_module):
        installed = Path(module.__file__).resolve()
        assert not installed.is_relative_to(root / "src")
        assert installed.read_bytes() == (root / "src" / "plaina" / installed.name).read_bytes()
    return artifact


def rejected(code, function, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_literal_relative_and_absolute_resolution():
    vectors = [
        (REFERENCE, RESULT),
        ("?page=2", "https://example.invalid/a/b?page=2"),
        ("#next", "https://example.invalid/a/b?old=1#next"),
        ("//other.invalid/z", "https://other.invalid/z"),
        ("", BASE),
        ("http://other.invalid:8080/z", "http://other.invalid:8080/z"),
        ("./c/../d/./e", "https://example.invalid/a/d/e"),
        ("../../../../c", "https://example.invalid/c"),
        ("/root/../z", "https://example.invalid/z"),
        ("../%2f/%2E%2e?x=%23%3f%2f#%25", "https://example.invalid/%2f/%2E%2e?x=%23%3f%2f#%25"),
        ("?next=a%26b%3Dc", "https://example.invalid/a/b?next=a%26b%3Dc"),
        ("//[2001:db8::1]:443/z", "https://[2001:db8::1]:443/z"),
        ("//[v1.a:b!$&'()*+,;=._~-]:443/z", "https://[v1.a:b!$&'()*+,;=._~-]:443/z"),
    ]
    for reference, expected in vectors:
        assert resolver.resolve_url(BASE, reference) == expected
    assert resolver.resolve_url("http://example.invalid:0", "x") == "http://example.invalid:0/x"
    assert resolver.resolve_url("https://example.invalid:65535/", "x") == "https://example.invalid:65535/x"
    assert resolver.resolve_url("https://example.invalid/a%2fb#old", "") == "https://example.invalid/a%2fb#old"


def test_bracketed_authorities_validate_the_entire_literal_before_resolution():
    for authority in ("[v1.x[]", "[v1.x>]", "[v1.x%20]", "[v1.x|]",
                      "[v1.x]]", "[[::1]]", "[::1%25>]", "[::1%25|]",
                      "[::1%25]", "[::1%25zone:bad]", "[::1%25zone|bad]"):
        rejected("invalid_command", resolver.resolve_url, BASE, "//" + authority + "/resource")
        # Absolute replacement must not hide an invalid supplied base.
        rejected("invalid_command", resolver.resolve_url,
                 "https://" + authority + "/old", "https://valid.invalid/new")
    assert resolver.resolve_url("https://[2001:db8::1]/a/b", "../c") == "https://[2001:db8::1]/c"
    assert resolver.resolve_url("https://[vFf.a:b]/a/b", "../c") == "https://[vFf.a:b]/c"


def test_invalid_authorities_schemes_and_later_percent_escapes():
    invalid = [
        "javascript:alert(1)", "file:///tmp/link", "ftp://example.invalid/x",
        "https:relative", "https:///missing", "//", "//:80/x",
        "https://user:password@example.invalid/x", "//user@example.invalid/x",
        "https://[broken/x", "https://[not-ip]/x", "https://[::1]junk/x",
        "https://host[::1]/x", "https://[::1]:/x", "https://[::1]:65536/x",
        "https://host:/x", "https://host:abc/x", "https://host:-1/x",
        "https://host:65536/x", "https://host:80:90/x", "1bad:path",
        "../ok%20first/then%", "?ok=%2f&bad=%2G", "#ok%20bad%a",
        "../x\\y", "https://host/x\\y", "../caf\u00e9", "//\u00e9.invalid/x",
    ]
    for value in invalid:
        rejected("invalid_command", resolver.resolve_url, BASE, value)
        rejected("invalid_command", resolver.resolve_url, value, "https://valid.invalid/")
    for base in ("", "../path", "//example.invalid/x", "/root"):
        rejected("invalid_command", resolver.resolve_url, base, "")


def test_raw_controls_and_space_cannot_be_silently_stripped():
    for char in [*(chr(value) for value in range(0x21)), "\x7f"]:
        for value in (char + BASE, BASE + char, "https://example.invalid/a" + char + "b"):
            rejected("invalid_command", resolver.resolve_url, value, "")
            rejected("invalid_command", resolver.resolve_url, BASE, value)
    rejected("invalid_command", resolver.resolve_url, BASE, "../x\r\nHost:evil")


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


def observations(base=BASE, reference=REFERENCE):
    return {name: {"value": text_value(value), "sources": []}
            for name, value in (("base", base), ("reference", reference))}


def test_strict_types_unicode_and_no_input_mutation():
    for value in (None, False, 1, b"x", [], {}, StringSubclass(BASE)):
        rejected("invalid_command", resolver.resolve_url, value, "")
        rejected("invalid_command", resolver.resolve_url, BASE, value)
    for value in ("\ud800", "../x\udfff", "#\ud83d\ude80"):
        rejected("invalid_utf8", resolver.resolve_url, value, "")
        rejected("invalid_utf8", resolver.resolve_url, BASE, value)
    inputs = observations()
    before = deepcopy(inputs)
    result = resolver.execute_resolve(None, inputs)
    assert result == {"value": text_value(RESULT)}
    result["value"]["value"] = "changed"
    assert inputs == before
    assert resolver.execute_resolve(None, inputs) == {"value": text_value(RESULT)}


def test_complete_combined_request_and_tagged_result_byte_boundaries():
    # Both literal compact envelopes cost exactly 26 bytes, independently of
    # the implementation's serializer. Empty reference preserves the whole base.
    assert len(b'{"base":"","reference":""}') == 26
    assert len(b'{"kind":"text","value":""}') == 26
    prefix = "https://example.invalid/"
    largest = prefix + "x" * (65536 - 26 - len(prefix))
    assert resolver.resolve_url(largest, "") == largest
    rejected("size_limit", resolver.resolve_url, largest + "x", "")
    # A long superseded base still counts, even when the result would be tiny.
    replacement = "https://other.invalid/"
    combined = largest[:-len(replacement)]
    assert resolver.resolve_url(combined, replacement) == replacement
    rejected("size_limit", resolver.resolve_url, combined + "x", replacement)
    # JSON escaping is counted, rather than just the raw string lengths.
    escaped = prefix + '"' * ((65536 - 26 - len(prefix)) // 2)
    assert resolver.resolve_url(escaped, "") == escaped
    rejected("size_limit", resolver.resolve_url, escaped + '"', "")


def test_malformed_observations_and_complete_metadata_limits():
    malformed = [None, {}, {"base": None}, DictSubclass(observations()),
                 {**observations(), "extra": 1}]
    for name in ("base", "reference"):
        for observation in (None, {"value": text_value(BASE)},
                            {"value": text_value(BASE), "sources": ()},
                            {"value": {"kind": "json", "value": BASE}, "sources": []},
                            {"value": {"kind": "text"}, "sources": []},
                            {"value": {"kind": "text", "value": BASE, "extra": 1}, "sources": []},
                            {"value": text_value(StringSubclass(BASE)), "sources": []},
                            {"value": text_value(1), "sources": []}):
            malformed.append({**observations(), name: observation})
    for inputs in malformed:
        rejected("invalid_command", resolver.execute_resolve, None, inputs)
    cycle = []
    cycle.append(cycle)
    for later in (float("nan"), float("inf"), cycle, DictSubclass(), StringSubclass("x")):
        inputs = observations()
        inputs["reference"]["sources"] = [later]
        rejected("invalid_command", resolver.execute_resolve, None, inputs)
    deep = 0
    for _ in range(16):
        deep = [deep]
    for later in ([0] * 16384, deep, "x" * 65536):
        inputs = observations()
        inputs["reference"]["sources"] = [later]
        rejected("size_limit", resolver.execute_resolve, None, inputs)
    inputs = observations()
    inputs["reference"]["sources"] = [{"later": "\ud800"}]
    rejected("invalid_utf8", resolver.execute_resolve, None, inputs)


@contextmanager
def observed_execution(*, include_files=False):
    events, calls = [], []
    active = True
    previous = sys.getprofile()

    def audit(event, args):
        if active and (event.startswith(("socket.", "subprocess.", "urllib.", "http.client."))
                       or event in ("os.system", "os.posix_spawn", "os.spawn", "os.startfile")
                       or include_files and event == "open"):
            events.append(event)

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name in ("execute_resolve", "resolve_url"):
            calls.append(frame.f_code.co_name)

    sys.addaudithook(audit)
    sys.setprofile(profile)
    try:
        yield events, calls
    finally:
        active = False
        sys.setprofile(previous)


def test_pure_helper_has_no_file_network_or_process_access():
    with observed_execution(include_files=True) as (events, calls):
        assert resolver.resolve_url(BASE, REFERENCE) == RESULT
        assert resolver.execute_resolve(None, observations()) == {"value": text_value(RESULT)}
    assert events == []
    assert "execute_resolve" in calls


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


def publish_graph(runtime):
    root = command(runtime, "composition.create", {"name": "Resolve supplied link"})["refs"]["composition"]
    codes = {name: retained_code(runtime, root, module) for name, module in
             (("resolve", resolver), ("text", text_module))}
    bodies = {"resolve": resolver.resolve_definition(codes["resolve"]),
              "text": text_definition(codes["text"]),
              "join": text_definition(codes["text"], "join")}
    definitions = {name: put(runtime, body) for name, body in bodies.items()}
    nodes = edit(runtime, root, [
        add("base", definitions["text"], state={"text": BASE}),
        add("reference", definitions["text"], state={"text": REFERENCE}),
        add("resolve", definitions["resolve"]), add("join", definitions["join"]),
        connect("base", "resolve", "base"), connect("reference", "resolve", "reference"),
        connect("resolve", "join", "parts"),
    ])
    return nodes, definitions, codes


def set_reference(runtime, node, value):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": value}})


def test_definition_is_detached_required_pure_text(tmp_path, installed_candidate):
    with open_workspace(tmp_path) as runtime:
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        root = command(runtime, "composition.create", {"name": "Declaration"})["refs"]["composition"]
        code = retained_code(runtime, root, resolver)
        before = deepcopy(code)
        body = resolver.resolve_definition(code)
        assert body["implementation"] == {"kind": "python", "code": {**before, "entrypoint": "execute_resolve"}}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        expected_type = {"type": "object", "required": ["kind", "value"],
                         "additionalProperties": False,
                         "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
        assert body["ports"] == [
            {"id": name, "direction": direction, "type": expected_type,
             "cardinality": "one", "mode": "value"}
            for name, direction in (("base", "in"), ("reference", "in"), ("value", "out"))
        ] + [{"id": "run", "direction": "in", "type": {"type": "null"},
              "cardinality": "one", "mode": "action"}]
        put(runtime, body)
        body["implementation"]["code"]["source"]["object"] = "changed"
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        assert code == before
        assert resolver.resolve_definition(code)["ports"][0]["type"] == expected_type
        assert execution_count(runtime) == 0


def test_installed_graph_retains_success_failure_revisions_and_replay(tmp_path, installed_candidate):
    workspace = tmp_path / "workspace"
    snapshots = []
    with open_workspace(workspace) as runtime, observed_execution() as (events, calls):
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        nodes, definitions, codes = publish_graph(runtime)
        assert execution_count(runtime) == 0
        before = database_image(runtime)
        assert evaluate(runtime, nodes["resolve"])["value"] == text_value(RESULT)
        assert evaluate(runtime, nodes["join"])["value"] == text_value(RESULT)
        assert database_image(runtime) == before
        args = submission(runtime, nodes["resolve"])
        original = command(runtime, "execution.submit", args, "original")
        execution = runtime.inspect(original["refs"]["execution"])["body"]
        saved = runtime.read(output_request(original))
        assert execution["status"] == "succeeded"
        assert execution["definition"] == definitions["resolve"]
        assert saved["value"] == text_value(RESULT)
        assert execution["outputs"] == {"value": saved}
        for name, value in (("base", BASE), ("reference", REFERENCE)):
            consumed = execution["inputs"][name]
            capture = consumed["sources"][-1]
            digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
            assert consumed == {"value": text_value(value), "sources": [
                {"kind": "state", "ref": nodes[name], "revision": "s0"},
                {"kind": "definition", **definitions["text"]},
                {"kind": "capture", "ref": capture["ref"], "revision": digest,
                 "sha256": digest, "encoding": "utf-8"}]}
            assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
                "value": text_value(value), "sources": [capture]}
        closure = runtime.inspect(execution["closure"])["body"]
        for name in ("base", "reference", "resolve"):
            definition_name = "resolve" if name == "resolve" else "text"
            assert closure["nodes"][nodes[name]["object"]]["definition"] == runtime.inspect(definitions[definition_name]["ref"])["body"]
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            for name, module in (("resolve", resolver), ("text", text_module)):
                code = codes[name]
                assert database.execute("SELECT * FROM code WHERE sha256=? AND artifact=?",
                    (code["sha256"], installed_candidate)).fetchone() == (
                        code["sha256"], installed_candidate, Path(module.__file__).read_bytes())
        snapshots.append((args, "original", original, execution, saved))

        joined_args = submission(runtime, nodes["join"])
        joined = command(runtime, "execution.submit", joined_args, "join-original")
        joined_execution = runtime.inspect(joined["refs"]["execution"])["body"]
        joined_saved = runtime.read(output_request(joined))
        assert joined_execution["status"] == "succeeded"
        assert joined_saved["value"] == text_value(RESULT)
        consumed = joined_execution["inputs"]["parts"]
        assert consumed["value"] == {"kind": "json", "value": [text_value(RESULT)]}
        for name in ("base", "reference"):
            assert {"kind": "state", "ref": nodes[name], "revision": "s0"} in consumed["sources"]
        assert {"kind": "definition", **definitions["resolve"]} in consumed["sources"]
        snapshots.append((joined_args, "join-original", joined, joined_execution, joined_saved))

        set_reference(runtime, nodes["reference"], "../d")
        before = database_image(runtime)
        assert evaluate(runtime, nodes["join"])["value"] == text_value("https://example.invalid/d")
        assert database_image(runtime) == before
        assert execution_count(runtime) == 2
        fresh = command(runtime, "execution.submit", args, "fresh")
        fresh_execution = runtime.inspect(fresh["refs"]["execution"])["body"]
        fresh_saved = runtime.read(output_request(fresh))
        assert fresh_saved["value"] == text_value("https://example.invalid/d")
        assert fresh_execution["inputs"]["reference"]["value"] == text_value("../d")
        state = runtime.inspect(nodes["reference"])["body"]["state_revision"]
        assert state != "s0"
        assert {"kind": "state", "ref": nodes["reference"], "revision": state} in fresh_execution["inputs"]["reference"]["sources"]
        snapshots.append((args, "fresh", fresh, fresh_execution, fresh_saved))

        for identity, reference in (("malformed-percent", "../bad%2G"),
                                    ("malformed-authority", "//[v1.x[]/resource"),
                                    ("malformed-scoped-ipv6", "//[::1%25>]/resource")):
            count = execution_count(runtime)
            set_reference(runtime, nodes["reference"], reference)
            assert execution_count(runtime) == count
            failed_receipt = command(runtime, "execution.submit", args, identity)
            failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
            assert failed["status"] == "failed" and failed["outputs"] is None
            assert failed["dispatch"] == "not_dispatched"
            assert failed["error"] == {"code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}
            assert failed["inputs"]["reference"]["value"] == text_value(reference)
            failed_output = runtime.read(output_request(failed_receipt))
            assert failed_output["error"]["code"] == "execution_unsuccessful"
            snapshots.append((args, identity, failed_receipt, failed, failed_output))
        set_reference(runtime, nodes["reference"], "../corrected")
        call_count = len(calls)
        for args, identity, receipt, _, _ in snapshots[-2:]:
            assert command(runtime, "execution.submit", args, identity) == receipt
        assert len(calls) == call_count
        assert execution_count(runtime) == 6
        corrected = command(runtime, "execution.submit", args, "corrected")
        corrected_execution = runtime.inspect(corrected["refs"]["execution"])["body"]
        corrected_saved = runtime.read(output_request(corrected))
        assert corrected_execution["status"] == "succeeded"
        assert corrected_saved["value"] == text_value("https://example.invalid/corrected")
        snapshots.append((args, "corrected", corrected, corrected_execution, corrected_saved))
        assert execution_count(runtime) == 7
        assert "execute_resolve" in calls and "resolve_url" in calls
        assert events == []
        before = database_image(runtime)
    with open_workspace(workspace) as runtime, observed_execution() as (events, calls):
        assert database_image(runtime) == before
        for args, identity, receipt, execution, saved in snapshots:
            assert command(runtime, "execution.submit", args, identity) == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
            assert runtime.read(output_request(receipt)) == saved
        assert execution_count(runtime) == 7
        assert database_image(runtime) == before
        assert events == calls == []


def test_pre_admission_and_source_integrity_refusals(tmp_path):
    with open_workspace(tmp_path) as runtime:
        nodes, definitions, codes = publish_graph(runtime)
        # Overrides exercise admission separately from well-tagged semantic errors.
        receipt = runtime.invoke({"id": "wrong-tag", "op": "execution.submit",
            "args": submission(runtime, nodes["resolve"], {"reference": {"kind": "json", "value": "x"}})})
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == "invalid_command"
        root = command(runtime, "composition.create", {"name": "Unbound"})["refs"]["composition"]
        unbound = edit(runtime, root, [add("resolve", definitions["resolve"])])["resolve"]
        receipt = runtime.invoke({"id": "missing", "op": "execution.submit",
            "args": submission(runtime, unbound)})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == "missing_port"
        for field, expected in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            receipt = runtime.invoke({"id": field, "op": "definition.put", "args": {
                "body": resolver.resolve_definition({**codes["resolve"], field: "0" * 64})}})
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == expected
        assert execution_count(runtime) == 0
