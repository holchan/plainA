"""Exact transfer-body oracles and installed FileStore/Runtime persistence.

Build with this file's script entrypoint and a fresh scratch path. Run pytest
with the installed target on PYTHONPATH, as documented in quoted-printable.md.
"""

import hashlib
import importlib.metadata
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from textwrap import dedent
from urllib.parse import unquote, urlsplit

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
    wheels, target = scratch / "wheels", scratch / "target"
    subprocess.run([sys.executable, "-B", "-m", "pip", "wheel", "--no-index", "--no-deps",
                    "--no-build-isolation", "--wheel-dir", str(wheels), str(project)],
                   cwd=scratch, env=environment, check=True)
    wheel, = wheels.glob("*.whl")
    subprocess.run([sys.executable, "-B", "-m", "pip", "install", "--no-index", "--no-deps",
                    "--no-compile", "--target", str(target), str(wheel)],
                   cwd=scratch, env=environment, check=True)
    installed = target / "plaina/quoted_printable.py"
    assert installed.read_bytes() == (ROOT / "src/plaina/quoted_printable.py").read_bytes()
    evidence = {"target": str(target), "wheel": str(wheel),
                "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "module_sha256": hashlib.sha256(installed.read_bytes()).hexdigest()}
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    install_candidate(sys.argv[1])
    raise SystemExit


import pytest

from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH, validate_record
from plaina.definitions import text_definition
import plaina.node_library as library
import plaina.quoted_printable as codec
import plaina.text as text_module
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_base64_nodes import (
    IntSubclass, ListSubclass, StringSubclass, add, captured_code, change_state,
    command, compact, connect, count_evaluations, definition_source, edit,
    evaluate, occurrence_rows, output_request, put, rows, sink, source_rows,
    submission, tagged,
)


def rejects(code, function, *args):
    with pytest.raises(ApiError) as caught:
        function(*args)
    assert caught.value.error == {"code": code, "message": "Quoted-printable body rejected",
                                  "refs": [], "evidence": []}


def inputs(kind, value, sources=None):
    return {"input": {"value": tagged(kind, value), "sources": sources or []}}


class DictSubclass(dict):
    pass


def test_literal_vectors_and_all_octets_roundtrip():
    for octets, text in [([], ""), ([65, 32, 61, 0, 255, 13, 10], "A=20=3D=00=FF=0D=0A"),
                         ([9, 31, 33, 126, 127], "=09=1F!~=7F")]:
        original = octets.copy()
        assert codec.encode_quoted_printable(octets) == text
        result = codec.decode_quoted_printable(text)
        assert result == octets and type(result) is list
        assert all(type(item) is int for item in result)
        result.append(100)
        assert octets == original
    all_octets = list(range(256))
    text = codec.encode_quoted_printable(all_octets)
    assert codec.decode_quoted_printable(text) == all_octets
    assert not text.endswith("\r\n")
    assert all(len(line) <= 76 for line in text.split("\r\n"))


def test_exact_wrap_boundaries_preserve_escape_tokens():
    cases = [([65] * 76, "A" * 76),
             ([65] * 77, "A" * 75 + "=\r\nAA"),
             ([0] * 25, "=00" * 25),
             ([0] * 26, "=00" * 25 + "=\r\n=00"),
             ([65] * 73 + [255], "A" * 73 + "=FF"),
             ([65] * 74 + [255], "A" * 74 + "=\r\n=FF"),
             ([65] * 73 + [255, 65], "A" * 73 + "=\r\n=FFA")]
    for octets, expected in cases:
        assert codec.encode_quoted_printable(octets) == expected
        assert codec.decode_quoted_printable(expected) == octets


def test_accepted_body_grammar_without_header_substitution():
    for text, expected in [("=ff=0d=0A", [255, 13, 10]), ("a_b", [97, 95, 98]),
                           ("a=\r\nb", [97, 98]), ("=\r\n", []),
                           ("a\r\nb\r\n", [97, 13, 10, 98, 13, 10]),
                           ("a \tb", [97, 32, 9, 98]), ("a =\r\nb", [97, 32, 98]),
                           ("=20=09", [32, 9])]:
        assert codec.decode_quoted_printable(text) == expected


def test_whole_grammar_refusal_including_malformed_last_escape():
    for text in ["=", "ok=0", "=00private-payload=GG", "ok=0z", "ok==00", "ok=\n",
                 "ok\r", "ok\n", "ok\rX", "ok\x00", "ok\x7f", "caf\u00e9",
                 "a ", "a\t", "a \r\nb", "a\t\r\n", "A" * 77,
                 "A" * 76 + "=\r\n", "=\r\n=00=Z0", "=\r\n\t"]:
        rejects("invalid_command", codec.decode_quoted_printable, text)
    # Even a valid prefix already exceeding the raw budget cannot hide bad grammar.
    text = ("A" * 75 + "=\r\n") * 219
    rejects("invalid_command", codec.decode_quoted_printable, text + "bad=Q0")


def test_strict_types_cycles_and_unicode_refuse_without_payloads():
    cyclic = []
    cyclic.append(cyclic)
    for value in [None, False, b"A", (65,), ListSubclass([65]), [True], [IntSubclass(1)],
                  [0, -1], [0, 256], [0, 1.0], [0, {}], [0, object()], cyclic]:
        rejects("invalid_command", codec.encode_quoted_printable, value)
    for value in [None, [], b"A", StringSubclass("A")]:
        rejects("invalid_command", codec.decode_quoted_printable, value)
    rejects("invalid_utf8", codec.decode_quoted_printable, "private-payload\ud800")
    rejects("invalid_utf8", codec.encode_quoted_printable, [0, "private-payload\udfff"])


def test_raw_and_complete_output_budgets():
    assert codec.decode_quoted_printable(codec.encode_quoted_printable([0] * 16384)) == [0] * 16384
    rejects("size_limit", codec.encode_quoted_printable, [0] * 16385)
    rejects("size_limit", codec.decode_quoted_printable, ("A" * 75 + "=\r\n") * 219)
    # Output array fits the raw cap and bare array budget; the full map does not.
    excessive = [255] * 16375 + [0] * 9
    assert len(compact(excessive)) < 65536
    assert len(compact({"value": tagged("json", excessive)})) > 65536
    text = ("=FF" * 25 + "=\r\n") * 655 + "=00" * 9
    rejects("size_limit", codec.decode_quoted_printable, text)
    # One final decimal digit makes the complete output map exactly 65536 bytes.
    exact = [255] * 16366 + [0] * 17 + [10]
    assert len(compact({"value": tagged("json", exact)})) == 65536
    # Build valid physical framing independently of the encoder under test.
    encoded = ("=FF" * 25 + "=\r\n") * 654 + "=FF" * 16 + "=00" * 9 + "=\r\n" + "=00" * 8 + "=0A"
    assert codec.decode_quoted_printable(encoded) == exact
    assert codec.execute_decode(None, inputs("text", encoded)) == {"value": tagged("json", exact)}
    rejects("size_limit", codec.decode_quoted_printable, encoded[:-3] + "=64")
    rejects("size_limit", codec.execute_decode, None, inputs("text", encoded[:-3] + "=64"))
    rejects("size_limit", codec.decode_quoted_printable, "A" * 65536)
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_complete_observations_sources_detachment_and_envelope_limits():
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    request = inputs("json", [65, 0], [source])
    assert codec.execute_encode(None, request) == {"value": tagged("text", "A=00")}
    result = codec.execute_decode(None, inputs("text", "A=00", [source]))
    result["value"]["value"][0] = 0
    assert codec.execute_decode(None, inputs("text", "A=00", [source])) == {"value": tagged("json", [65, 0])}
    assert request == inputs("json", [65, 0], [source])
    cycle = inputs("json", [])
    cycle["input"]["sources"].append(cycle)
    for bad in [None, {}, DictSubclass(request), {**request, "extra": None}, {"input": {}}, inputs("text", "A"),
                inputs("json", [True]), inputs("json", [0], [source, {}]),
                inputs("json", [0], [DictSubclass(source)]), cycle,
                {"input": {**request["input"], "extra": "private-payload"}}]:
        rejects("invalid_command", codec.execute_encode, None, bad)
    for field, value in [("revision", False), ("selection", {"kind": "private-payload"}),
                         ("selection", {"start": False, "end": 1}),
                         ("revision", StringSubclass("r")),
                         ("sha256", "private-payload"), ("extra", 1)]:
        rejects("invalid_command", codec.execute_encode, None, inputs("json", [], [source, {**source, field: value}]))
    rejects("invalid_utf8", codec.execute_encode, None, inputs("json", [], [{**source, "revision": "\ud800"}]))
    request = inputs("json", [65], [source])
    source["revision"] += '"\\\n' * 50
    source["revision"] += "r" * (65536 - len(compact(request)))
    assert len(compact(request)) == 65536
    assert codec.execute_encode(None, request) == {"value": tagged("text", "A")}
    source["revision"] += "r"
    rejects("size_limit", codec.execute_encode, None, request)
    nested = []
    for _ in range(17):
        nested = [nested]
    rejects("size_limit", codec.execute_encode, None, inputs("json", nested))
    rejects("size_limit", codec.execute_encode, None, inputs("json", [None] * 32768))


def test_both_leaves_validate_later_capture_digests_and_selections(host):
    runtime, _, codes = host
    first, = runtime.read({"kind": "capture", "capture": codes["text"]["source"]})["sources"]
    last, = runtime.read({"kind": "capture", "capture": codes["codec"]["source"],
                          "selection": {"start": 1, "end": 1}})["sources"]
    assert codec.execute_encode(None, inputs("json", [65], [first, last])) == {"value": tagged("text", "A")}
    assert codec.execute_decode(None, inputs("text", "A", [first, last])) == {"value": tagged("json", [65])}
    for malformed in [{**last, "sha256": last["sha256"] + "\n"},
                      {**last, "selection": {"start": 0.0, "end": 1}},
                      {**last, "selection": {"start": 0, "end": 1.0}},
                      {**last, "selection": {"start": 2, "end": 1}}]:
        rejects("invalid_command", codec.execute_encode, None, inputs("json", [65], [first, malformed]))
        rejects("invalid_command", codec.execute_decode, None, inputs("text", "A", [first, malformed]))


def test_detached_factory_reuses_utf8_schemas_without_source_access(monkeypatch):
    code = {"source": {"workspace": "not-opened", "object": "not-read"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    for operation in ("encode", "decode"):
        with monkeypatch.context() as guard:
            guard.setattr(Path, "read_bytes", lambda *args: pytest.fail("Factory read source"))
            body = codec.quoted_printable_definition(code, operation)
        validate_record("Definition", body)
        expected = library.node_definition(code, "encode_text" if operation == "encode" else "decode_text")
        assert body["ports"][0]["type"] == expected["ports"][-1]["type"]
        assert body["ports"][-1]["type"] == expected["ports"][0]["type"]
        assert body["ports"][1] == expected["ports"][1]
        assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
            ("input", "in", "value", "one"), ("run", "in", "action", "one"), ("value", "out", "value", "one")]
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
        body["implementation"]["code"]["source"]["object"] = "changed"
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        assert code["source"]["object"] == "not-read"
        assert codec.quoted_printable_definition(code, operation)["ports"][0]["type"] == expected["ports"][-1]["type"]
    for operation in (None, False, [], "Encode", "encode_urlsafe", StringSubclass("encode")):
        with pytest.raises(ApiError) as caught:
            codec.quoted_printable_definition(code, operation)
        assert caught.value.error["code"] == "invalid_declaration"


@pytest.fixture
def host(tmp_path):
    distribution = importlib.metadata.distribution("plaina")
    direct = json.loads(distribution.read_text("direct_url.json"))
    location = urlsplit(direct["url"])
    assert location.scheme == "file"
    path = unquote(location.path)
    wheel = Path(path.lstrip("/") if os.name == "nt" else path)
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert direct["archive_info"]["hashes"]["sha256"] == artifact
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        assert runtime.describe()["artifact_sha256"] == artifact
        root = command(runtime, "composition.create", {"name": "Quoted-printable"})["refs"]["composition"]
        codes = {name: captured_code(runtime, root, module) for name, module in
                 [("codec", codec), ("library", library), ("text", text_module)]}
        for code in codes.values():
            observed = runtime.read({"kind": "capture", "capture": code["source"]})
            assert hashlib.sha256(observed["value"]["value"].encode()).hexdigest() == code["sha256"]
        yield runtime, root, codes


def test_installed_text_octet_composition_retains_revisions_replays_and_reopens(host, tmp_path, monkeypatch):
    runtime, root, codes = host
    path = runtime.workspace.path
    original = "caf\u00e9\r\n\U0001f680\x00"
    octets = [99, 97, 102, 195, 169, 13, 10, 240, 159, 154, 128, 0]
    transfer = "caf=C3=A9=0D=0A=F0=9F=9A=80=00"
    sentinel = tmp_path / "effect"
    sentinel.write_bytes(b"unchanged")
    definitions = {"text": put(runtime, text_definition(codes["text"])),
        "utf8": put(runtime, library.node_definition(codes["library"], "encode_text")),
        "encode": put(runtime, codec.quoted_printable_definition(codes["codec"], "encode")),
        "decode": put(runtime, codec.quoted_printable_definition(codes["codec"], "decode")),
        "plain": put(runtime, library.node_definition(codes["library"], "decode_text")),
        "sink": sink(runtime, root, codes["codec"], sentinel)}
    chain = ["text", "utf8", "encode", "decode", "plain", "sink"]
    refs = edit(runtime, root, [add(key, definition, {"path": str(sentinel)} if key == "sink" else None,
                                  {"text": original} if key == "text" else None)
        for key, definition in definitions.items()] + [connect(a, b) for a, b in zip(chain, chain[1:])])
    assert occurrence_rows(runtime) == []
    before = rows(runtime)
    state = {"kind": "state", "ref": refs["text"],
             "revision": runtime.inspect(refs["text"])["body"]["state_revision"]}
    for key, expected in [("utf8", tagged("json", octets)), ("encode", tagged("text", transfer)),
                          ("decode", tagged("json", octets)), ("plain", tagged("text", original))]:
        assert evaluate(runtime, refs[key]) == {"value": expected, "sources": [state] +
            [definition_source(definitions[k]) for k in chain[:chain.index(key) + 1]]}
    assert rows(runtime) == before and sentinel.read_bytes() == b"unchanged"
    sources_before = source_rows(runtime)
    args = submission(runtime, refs["encode"])
    receipt = command(runtime, "execution.submit", args, "original-octets")
    body = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert body["status"] == "succeeded"
    assert body["inputs"] == inputs("json", octets, [state, definition_source(definitions["text"]),
                                                       definition_source(definitions["utf8"])])
    assert source_rows(runtime) == sources_before
    saved = runtime.read(output_request(receipt))
    assert saved == {"value": tagged("text", transfer), "sources": body["inputs"]["input"]["sources"] +
                    [definition_source(definitions["encode"])]}
    closure = runtime.inspect(body["closure"])["body"]["nodes"]
    for key, name, entry in [("text", "text", "plaina.text:text"), ("utf8", "library", "execute_encode_text"),
                             ("encode", "codec", "execute_encode")]:
        assert closure[refs[key]["object"]]["definition"]["implementation"]["code"] == {**codes[name], "entrypoint": entry}
    plain_args = submission(runtime, refs["plain"])
    plain_receipt = command(runtime, "execution.submit", plain_args, "original-text")
    plain_body = runtime.inspect(plain_receipt["refs"]["execution"])["body"]
    assert plain_body["inputs"]["input"]["value"] == tagged("json", octets)
    plain_saved = runtime.read(output_request(plain_receipt))
    assert plain_saved["value"] == tagged("text", original)
    change_state(runtime, refs["text"], {"text": "new\r\n"})
    assert len(occurrence_rows(runtime)) == 2
    before = rows(runtime)
    assert evaluate(runtime, refs["plain"])["value"] == tagged("text", "new\r\n")
    assert rows(runtime) == before
    fresh = command(runtime, "execution.submit", args, "changed-octets")
    fresh_body = runtime.inspect(fresh["refs"]["execution"])["body"]
    fresh_saved = runtime.read(output_request(fresh))
    assert fresh_saved["value"] == tagged("text", "new=0D=0A")
    assert fresh_body["inputs"]["input"]["sources"][0]["revision"] != state["revision"]
    runtime.close()
    with open_workspace(path) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        for retained, output, execution in [(receipt, saved, body), (plain_receipt, plain_saved, plain_body),
                                             (fresh, fresh_saved, fresh_body)]:
            assert reopened.inspect(retained["refs"]["execution"])["body"] == execution
            assert reopened.read(output_request(retained)) == output
        assert command(reopened, "execution.submit", args, "original-octets") == receipt
        assert command(reopened, "execution.submit", plain_args, "original-text") == plain_receipt
        assert counts == [] and rows(reopened) == before
        assert len(occurrence_rows(reopened)) == 3
    assert sentinel.read_bytes() == b"unchanged"


def test_semantic_failure_retains_no_output_and_correction_needs_fresh_run(host, monkeypatch):
    runtime, root, codes = host
    path = runtime.workspace.path
    text = put(runtime, text_definition(codes["text"]))
    decoder = put(runtime, codec.quoted_printable_definition(codes["codec"], "decode"))
    refs = edit(runtime, root, [add("text", text, state={"text": "A=00=Q0"}), add("decode", decoder), connect("text", "decode")])
    before = rows(runtime)
    assert evaluate(runtime, refs["decode"])["error"]["code"] == "invalid_command"
    assert rows(runtime) == before
    args = submission(runtime, refs["decode"])
    failed = command(runtime, "execution.submit", args, "bad-body")
    body = runtime.inspect(failed["refs"]["execution"])["body"]
    assert body["status"] == "failed" and body["outputs"] is None
    assert body["error"]["code"] == "invalid_command"
    assert body["inputs"]["input"]["value"] == tagged("text", "A=00=Q0")
    state = {"kind": "state", "ref": refs["text"],
             "revision": runtime.inspect(refs["text"])["body"]["state_revision"]}
    sources = body["inputs"]["input"]["sources"]
    assert sources[:2] == [state, definition_source(text)]
    capture, = sources[2:]
    assert capture["kind"] == "capture" and capture["sha256"] == hashlib.sha256(b"A=00=Q0").hexdigest()
    assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == tagged("text", "A=00=Q0")
    change_state(runtime, refs["text"], {"text": "A=00=FF"})
    assert len(occurrence_rows(runtime)) == 1
    counts = count_evaluations(monkeypatch, runtime)
    assert command(runtime, "execution.submit", args, "bad-body") == failed
    assert counts == []
    fresh = command(runtime, "execution.submit", args, "corrected-body")
    saved = runtime.read(output_request(fresh))
    assert saved["value"] == tagged("json", [65, 0, 255])
    runtime.close()
    with open_workspace(path) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.inspect(failed["refs"]["execution"])["body"] == body
        assert reopened.read(output_request(failed))["error"]["code"] == "execution_unsuccessful"
        assert reopened.read(output_request(fresh)) == saved
        assert command(reopened, "execution.submit", args, "bad-body") == failed
        assert command(reopened, "execution.submit", args, "corrected-body") == fresh
        assert counts == [] and rows(reopened) == before


def test_runtime_refuses_missing_inputs_wrong_tags_and_unpinned_code(host):
    runtime, _, codes = host
    for operation, value, expected_error in [
        ("encode", None, "missing_port"), ("decode", None, "missing_port"),
        ("encode", tagged("text", "private-payload"), "invalid_result"),
        ("encode", tagged("json", [0, True]), "invalid_result"),
        ("decode", tagged("json", [65]), "invalid_result"),
    ]:
        root = command(runtime, "composition.create", {"name": "Admission"})["refs"]["composition"]
        definition = put(runtime, codec.quoted_printable_definition(codes["codec"], operation))
        settings = {} if value is None else {"input": value}
        node = edit(runtime, root, [add("target", definition, settings)])["target"]
        sources_before = source_rows(runtime)
        result = runtime.invoke({"id": "refused-" + node["object"], "op": "execution.submit",
                                 "args": submission(runtime, node)})
        assert result["disposition"] == "rejected" and result["error"]["code"] == expected_error
        assert result["refs"] == {} and "private-payload" not in str(result)
        assert occurrence_rows(runtime) == [] and source_rows(runtime) == sources_before
    for field, value, error in [("sha256", "0" * 64, "integrity_error"),
                                 ("artifact_sha256", "0" * 64, "invalid_version"),
                                 ("source", {**codes["codec"]["source"], "object": "missing"}, "capture_missing")]:
        body = codec.quoted_printable_definition(codes["codec"], "decode")
        body["implementation"]["code"][field] = value
        result = runtime.invoke({"id": "refused-" + field, "op": "definition.put", "args": {"body": body}})
        assert result["error"]["code"] == error and result["refs"] == {}
    assert occurrence_rows(runtime) == []


def _helper_example():
    from plaina.quoted_printable import encode_quoted_printable, decode_quoted_printable

    octets = [65, 32, 61, 0, 255, 13, 10]
    assert encode_quoted_printable(octets) == "A=20=3D=00=FF=0D=0A"
    assert decode_quoted_printable("A=20=3D=00=FF=0D=0A") == octets
    assert encode_quoted_printable([]) == ""
    assert decode_quoted_printable("") == []
    assert decode_quoted_printable("a_b") == [97, 95, 98]
    assert decode_quoted_printable("=ff=\r\nA\r\n") == [255, 65, 13, 10]


def test_documented_helper_example():
    guide = ROOT / "docs/quoted-printable.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    assert example == dedent(inspect.getsource(_helper_example).split("\n", 1)[1])
    _helper_example()
