"""Native lexical oracles and retained installed-wheel path inspections."""

import builtins
from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib.metadata
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.parse import unquote, urlsplit

import pytest

from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
import plaina.node_library as library
import plaina.path_parts as parts
import plaina.text as text_module
from plaina.runtime import Evaluation, open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore
from test_node_library import (
    add, command, connect, edit, evaluate, execution_count, json_value,
    output_request, put, submission, text_value,
)


PATH = r"C:\inputs\report.tar.gz" if os.name == "nt" else "/inputs/report.tar.gz"
PARTS = {"drive": "C:" if os.name == "nt" else "",
         "directory": r"C:\inputs" if os.name == "nt" else "/inputs",
         "name": "report.tar.gz", "stem": "report.tar", "suffix": ".gz", "is_absolute": True}
RELATIVE = {"drive": "", "directory": "notes", "name": ".env", "stem": ".env",
            "suffix": "", "is_absolute": False}
MESSAGE = "Native path inspection rejected the request"
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


@pytest.fixture(scope="module", autouse=True)
def installed_candidate():
    """Require this checkout's exact bytes in an independently installed wheel."""
    root = Path(__file__).resolve().parents[1]
    metadata = importlib.metadata.distribution("plaina")
    receipt = json.loads(metadata.read_text("direct_url.json"))
    location = urlsplit(receipt["url"])
    assert location.scheme == "file"
    path = unquote(location.path)
    wheel = Path(path.lstrip("/") if os.name == "nt" else path)
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == artifact
    for module in (parts, library, text_module):
        installed = Path(module.__file__).resolve()
        assert not installed.is_relative_to(root / "src")
        assert installed.read_bytes() == (root / "src" / "plaina" / installed.name).read_bytes()
    return artifact


def rejected(code, function, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def observation(path, sources=None):
    return {"path": {"value": text_value(path), "sources": sources or []}}


def test_native_literal_oracles():
    cases = [
        (PATH, PARTS), ("notes/.env", RELATIVE),
        ("", {"drive": "", "directory": "", "name": "", "stem": "", "suffix": "", "is_absolute": False}),
        ("notes/", {"drive": "", "directory": "notes", "name": "", "stem": "", "suffix": "", "is_absolute": False}),
        ("notes/../$HOME/%TEMP%/~.tar.gz", {"drive": "", "directory": "notes/../$HOME/%TEMP%",
            "name": "~.tar.gz", "stem": "~.tar", "suffix": ".gz", "is_absolute": False}),
        ("\u6771\u4eac/e\u0301.\u00e9", {"drive": "", "directory": "\u6771\u4eac", "name": "e\u0301.\u00e9",
            "stem": "e\u0301", "suffix": ".\u00e9", "is_absolute": False}),
        ("...", {"drive": "", "directory": "", "name": "...", "stem": "...", "suffix": "", "is_absolute": False}),
        ("a..", {"drive": "", "directory": "", "name": "a..", "stem": "a.", "suffix": ".", "is_absolute": False}),
    ]
    if os.name == "nt":
        cases += [
            ("C:\\", {"drive": "C:", "directory": "C:\\", "name": "", "stem": "", "suffix": "", "is_absolute": True}),
            ("C:", {"drive": "C:", "directory": "C:", "name": "", "stem": "", "suffix": "", "is_absolute": False}),
            ("C:a.txt", {"drive": "C:", "directory": "C:", "name": "a.txt", "stem": "a", "suffix": ".txt", "is_absolute": False}),
            ("\\", {"drive": "", "directory": "\\", "name": "", "stem": "", "suffix": "", "is_absolute": False}),
            (r"\\server\share", {"drive": r"\\server\share", "directory": r"\\server\share", "name": "", "stem": "", "suffix": "", "is_absolute": True}),
            (r"\\server\share\dir\a.txt", {"drive": r"\\server\share", "directory": r"\\server\share\dir",
                "name": "a.txt", "stem": "a", "suffix": ".txt", "is_absolute": True}),
        ]
    else:
        cases += [
            ("/", {"drive": "", "directory": "/", "name": "", "stem": "", "suffix": "", "is_absolute": True}),
            ("//", {"drive": "", "directory": "//", "name": "", "stem": "", "suffix": "", "is_absolute": True}),
            (r"C:\inputs\report.tar.gz", {"drive": "", "directory": "", "name": r"C:\inputs\report.tar.gz",
                "stem": r"C:\inputs\report.tar", "suffix": ".gz", "is_absolute": False}),
        ]
    for path, expected in cases:
        assert parts.path_parts(path) == expected
        assert set(expected) == {"drive", "directory", "name", "stem", "suffix", "is_absolute"}


class String(str):
    pass


class Object(dict):
    pass


class Array(list):
    pass


def test_strict_text_bounds_and_payload_free_errors():
    for path in (None, False, True, 1, 1.0, b"path", [], {}, Path("path"), String("path")):
        rejected("invalid_command", parts.path_parts, path)
    rejected("invalid_command", parts.path_parts, "private\x00name")
    for path in ("\ud800", "path/\udfff", "\ud83d\ude80"):
        rejected("invalid_utf8", parts.path_parts, path)
    for path in ("a" * 4096, "\U0001f9ed" * 4096, "\x01" * 4096):
        result = parts.path_parts(path)
        assert result["name"] == result["stem"] == path
        assert len(encode_json({"value": json_value(result)}, limits=LIMITS)) <= 65536
    rejected("size_limit", parts.path_parts, "a" * 4097)
    rejected("size_limit", parts.path_parts, "\U0001f9ed" * 4097)


def source():
    return {"kind": "state", "ref": {"workspace": "w", "object": "producer"}, "revision": "r"}


def test_entire_observation_and_every_source_are_validated():
    original = observation(PATH, [source(), {**source(), "selection": {"start": 0, "end": 1}}])
    before = deepcopy(original)
    result = parts.execute_parts(None, original)
    assert result == {"value": json_value(PARTS)}
    result["value"]["value"]["name"] = "changed"
    assert original == before
    assert parts.execute_parts(None, original) == {"value": json_value(PARTS)}
    for request in (None, {}, Object(original), {**original, "extra": None},
                    {"path": text_value(PATH)}, {"path": {"value": json_value(PATH), "sources": []}},
                    {"path": {"value": text_value(PATH), "sources": Array()}},
                    {"path": {"value": {**text_value(PATH), "extra": None}, "sources": []}}):
        rejected("invalid_command", parts.execute_parts, None, request)
    cycle = []
    cycle.append(cycle)
    for later in (None, {}, {**source(), "extra": 0}, {**source(), "revision": True},
                  {**source(), "ref": {"workspace": "w", "object": 1}},
                  {**source(), "selection": {"start": True, "end": 1}},
                  {**source(), "selection": {"start": 0, "end": False}},
                  Object(source()), {**source(), "revision": String("r")},
                  {**source(), "later": cycle}, float("inf"), float("nan")):
        rejected("invalid_command", parts.execute_parts, None, observation(PATH, [source(), later]))
    rejected("invalid_utf8", parts.execute_parts, None, observation(PATH, [source(), {**source(), "revision": "\ud800"}]))


def test_combined_observation_codec_limits():
    # All source records are individually valid; the combined request is bounded.
    request = observation("", [source()])
    overhead = len(encode_json(request, limits=LIMITS)) - 1
    request["path"]["sources"][0]["revision"] = "x" * (65536 - overhead)
    assert len(encode_json(request, limits=LIMITS)) == 65536
    assert parts.execute_parts(None, request)["value"]["value"]["name"] == ""
    request["path"]["sources"][0]["revision"] += "x"
    rejected("size_limit", parts.execute_parts, None, request)
    request = observation("", [source()] * 1500)
    rejected("size_limit", parts.execute_parts, None, request)
    # Value count exceeds the budget while the JSON byte size stays below it.
    rejected("size_limit", parts.execute_parts, None, observation("", [0] * 16384))
    nested = 0
    for _ in range(16):
        nested = [nested]
    rejected("size_limit", parts.execute_parts, None, observation("", [source(), nested]))


def test_import_construction_and_nonexistent_inspection_do_no_native_io(monkeypatch, tmp_path):
    missing = str(tmp_path / "nonexistent" / "report.tar.gz")
    code = {"source": {"workspace": "w", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    reads = []

    def forbidden(*args, **kwargs):
        reads.append(True)
        raise AssertionError("Unexpected native access or path expansion")

    with monkeypatch.context() as patch:
        for owner, keys in ((builtins, ("open",)), (io, ("open",)),
                            (os, ("open", "stat", "lstat", "listdir", "scandir", "readlink", "getcwd")),
                            (os.path, ("abspath", "realpath", "normpath", "expandvars", "expanduser"))):
            for key in keys:
                patch.setattr(owner, key, forbidden)
        patch.delitem(sys.modules, parts.__name__)
        patch.delattr(sys.modules["plaina"], "path_parts")
        import plaina.path_parts as fresh_parts

        assert fresh_parts is not parts
        assert fresh_parts.__file__ == parts.__file__
        namespace = vars(fresh_parts)
        namespace["path_parts_definition"](code)
        assert namespace["path_parts"](missing)["name"] == "report.tar.gz"
        assert namespace["execute_parts"](None, observation(missing))["value"]["value"]["suffix"] == ".gz"
        for path, expected in (("", ""), ("notes/.env", ".env"), ("notes/", ""),
                               ("notes/../$HOME/%TEMP%/~.tar.gz", "~.tar.gz")):
            assert namespace["path_parts"](path)["name"] == expected
            assert namespace["execute_parts"](None, observation(path))["value"]["value"]["name"] == expected
    assert reads == []
    assert sys.modules[parts.__name__] is parts
    assert sys.modules["plaina"].path_parts is parts
    assert not (tmp_path / "nonexistent").exists()


def test_definition_validates_code_and_detaches_ordinary_ports():
    code = {"source": {"workspace": "w", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    before = deepcopy(code)
    body = parts.path_parts_definition(code)
    validate_record("Definition", body)
    text_port = library.node_definition(code, "decode_json")["ports"][0]
    assert body["ports"][0] == {**text_port, "id": "path"}
    assert body["ports"][-1] == library.node_definition(code, "decode_json")["ports"][-1]
    assert body["ports"][1] == {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_parts"}}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert code == before
    assert parts.path_parts_definition(code)["ports"][0]["type"] == text_port["type"]
    for bad in ({}, {**code, "sha256": "wrong"}, {**code, "artifact_sha256": None},
                {key: value for key, value in code.items() if key != "entrypoint"}):
        with pytest.raises(ApiError) as caught:
            parts.path_parts_definition(bad)
        assert caught.value.error["code"] == "invalid_declaration"


def retained_code(runtime, root, module=None, *, data=None, name=None):
    assert isinstance(runtime.sources, FileStore)
    data = Path(module.__file__).read_bytes() if module else data
    file = command(runtime, "file.create", {"owner": root, "relative_path": name or Path(module.__file__).name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == text_value(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def database_image(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return tuple(database.iterdump())


def consumed_sources(runtime, path, sources, node, revision, definition):
    digest = hashlib.sha256(path.encode("utf-8")).hexdigest()
    capture = sources[-1]
    assert capture == {"kind": "capture", "ref": capture["ref"], "revision": digest,
                       "sha256": digest, "encoding": "utf-8"}
    assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
        "value": text_value(path), "sources": [capture]}
    return [{"kind": "state", "ref": node, "revision": revision},
            {"kind": "definition", **definition}, capture]


@contextmanager
def no_leaf_calls(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Retained reads or replay reevaluated a leaf")
    with monkeypatch.context() as patch:
        patch.setattr(Evaluation, "output", forbidden)
        yield


def publish_graph(runtime, sentinel):
    root = command(runtime, "composition.create", {"name": "Native path report"})["refs"]["composition"]
    captured = {name: retained_code(runtime, root, module) for name, module in
                (("parts", parts), ("text", text_module), ("library", library))}
    bodies = {"parts": parts.path_parts_definition(captured["parts"]), "text": text_definition(captured["text"])}
    bodies.update({name: library.node_definition(captured["library"], name) for name in ("select", "encode_json")})
    sink_code = retained_code(runtime, root, name="sink.py", data=b'''def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with open(path, "ab") as stream:
        stream.write(b"DOWNSTREAM EFFECT")
    return {"value": inputs["input"]["value"]}
''')
    sink = library.node_definition(captured["library"], "encode_json")
    sink["ports"][0]["type"] = sink["ports"][-1]["type"]
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink["implementation"]["code"] = {**sink_code, "entrypoint": "execute"}
    bodies["sink"] = sink
    definitions = {name: put(runtime, body) for name, body in bodies.items()}
    nodes = edit(runtime, root, [
        add("source", definitions["text"], state={"text": PATH}), add("parts", definitions["parts"]),
        add("select", definitions["select"], {"path": json_value(["suffix"])}),
        add("encode", definitions["encode_json"]), add("sink", definitions["sink"], {"path": str(sentinel)}),
        connect("source", "parts", "path"), connect("parts", "select"),
        connect("select", "encode"), connect("encode", "sink"),
    ])
    return nodes, definitions, captured


def test_installed_composition_retains_full_parts_correction_and_reopen(tmp_path, installed_candidate, monkeypatch):
    sentinel = tmp_path / "effect.txt"
    sentinel.write_bytes(b"untouched")
    workspace = tmp_path / "workspace"
    retained = []
    with open_workspace(workspace) as runtime:
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        nodes, definitions, captured = publish_graph(runtime, sentinel)
        assert execution_count(runtime) == 0
        files = runtime.sources.query()
        before = database_image(runtime)
        assert evaluate(runtime, nodes["parts"])["value"] == json_value(PARTS)
        assert evaluate(runtime, nodes["encode"])["value"] == text_value('".gz"')
        assert database_image(runtime) == before
        assert execution_count(runtime) == 0
        assert sentinel.read_bytes() == b"untouched"
        original_revision = runtime.inspect(nodes["source"])["body"]["state_revision"]
        args = submission(runtime, nodes["parts"])
        receipt = command(runtime, "execution.submit", args, "original")
        body = runtime.inspect(receipt["refs"]["execution"])["body"]
        expected_sources = consumed_sources(runtime, PATH, body["inputs"]["path"]["sources"],
                                            nodes["source"], original_revision, definitions["text"])
        assert body["status"] == "succeeded"
        assert body["definition"] == definitions["parts"]
        assert body["inputs"] == {"path": {"value": text_value(PATH), "sources": expected_sources}}
        saved = runtime.read(output_request(receipt))
        assert saved == {"value": json_value(PARTS), "sources": [*expected_sources, {"kind": "definition", **definitions["parts"]}]}
        assert body["outputs"] == {"value": saved}
        closure = runtime.inspect(body["closure"])["body"]
        assert closure["nodes"][nodes["parts"]["object"]]["definition"] == runtime.inspect(definitions["parts"]["ref"])["body"]
        assert closure["nodes"][nodes["source"]["object"]]["instance"]["definition"] == definitions["text"]
        retained.append(("original", args, receipt, body))
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            for name, module in (("parts", parts), ("text", text_module), ("library", library)):
                code = captured[name]
                assert database.execute("SELECT * FROM code WHERE sha256=? AND artifact=?",
                    (code["sha256"], installed_candidate)).fetchone() == (
                        code["sha256"], installed_candidate, Path(module.__file__).read_bytes())
        for identity, path, expected in (("failed", "private\x00path", None), ("corrected", "notes/.env", RELATIVE)):
            revision = runtime.inspect(nodes["source"])["body"]["state_revision"]
            command(runtime, "state.compare_set", {"instance": nodes["source"], "expected_revision": revision, "value": {"text": path}})
            new_revision = runtime.inspect(nodes["source"])["body"]["state_revision"]
            assert new_revision != revision
            count, before = execution_count(runtime), database_image(runtime)
            preview = evaluate(runtime, nodes["parts"])
            if expected is None:
                assert preview["error"]["code"] == "invalid_command"
            else:
                assert preview["value"] == json_value(expected)
                assert evaluate(runtime, nodes["encode"])["value"] == text_value('""')
            assert database_image(runtime) == before
            assert execution_count(runtime) == count
            current_args = submission(runtime, nodes["parts"])
            current = command(runtime, "execution.submit", current_args, identity)
            current_body = runtime.inspect(current["refs"]["execution"])["body"]
            expected_sources = consumed_sources(runtime, path, current_body["inputs"]["path"]["sources"],
                                                nodes["source"], new_revision, definitions["text"])
            assert current_body["inputs"]["path"] == {"value": text_value(path), "sources": expected_sources}
            if expected is None:
                assert current_body["status"] == "failed" and current_body["outputs"] is None
                assert current_body["error"] == {"code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}
                failed_args = current_args
            else:
                assert current_body["status"] == "succeeded"
                assert runtime.read(output_request(current))["value"] == json_value(expected)
            retained.append((identity, current_args, current, current_body))
        # A changed explicit argument under the failed identity cannot replace evidence.
        conflict = runtime.invoke({"id": "failed", "op": "execution.submit",
            "args": {**failed_args, "inputs": {"path": text_value("corrected")}}})
        assert conflict["error"]["code"] == "command_conflict"
        assert execution_count(runtime) == 3
        assert runtime.read(output_request(receipt)) == saved
        assert runtime.sources.query() == files
        assert sentinel.read_bytes() == b"untouched"
        image = database_image(runtime)
    with open_workspace(workspace) as runtime, no_leaf_calls(monkeypatch):
        assert database_image(runtime) == image
        for identity, args, receipt, body in retained:
            assert command(runtime, "execution.submit", args, identity) == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == body
            output = runtime.read(output_request(receipt))
            if body["status"] == "failed":
                assert output["error"]["code"] == "execution_unsuccessful"
            else:
                assert output == body["outputs"]["value"]
        assert database_image(runtime) == image
        assert sentinel.read_bytes() == b"untouched"


def test_runtime_refuses_wrong_source_and_artifact_pins(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = command(runtime, "composition.create", {"name": "Pins"})["refs"]["composition"]
        code = retained_code(runtime, root, parts)
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            receipt = runtime.invoke({"id": field, "op": "definition.put", "args": {
                "body": parts.path_parts_definition({**code, field: "0" * 64})}})
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert execution_count(runtime) == 0
