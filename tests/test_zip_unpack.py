"""Supplied ZIP oracles and installed retained-source workspace compositions.

Run this file as a script with a fresh scratch directory to build/install the
candidate, then run pytest with the printed target directory on PYTHONPATH.
"""

import hashlib
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from textwrap import dedent
import uuid


ROOT = Path(__file__).resolve().parents[1]


def install_candidate(scratch):
    """Build a copied candidate and install only into task-owned directories."""
    scratch = Path(scratch).resolve()
    scratch.mkdir(parents=True, exist_ok=False)
    project = scratch / "candidate"
    project.mkdir()
    for name in ("pyproject.toml", "README.md"):
        shutil.copy2(ROOT / name, project / name)
    shutil.copytree(ROOT / "src", project / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info"))
    wheels, target = scratch / "wheels", scratch / "target"
    temporary = scratch / "temporary"
    temporary.mkdir()
    environment = dict(os.environ, TMP=str(temporary), TEMP=str(temporary),
                       PIP_CACHE_DIR=str(scratch / "pip-cache"))
    subprocess.run([sys.executable, "-B", "-m", "pip", "wheel", "--no-index", "--no-deps",
                    "--no-build-isolation", "--wheel-dir", str(wheels), str(project)],
                   cwd=scratch, env=environment, check=True)
    wheel, = wheels.glob("*.whl")
    subprocess.run([sys.executable, "-B", "-m", "pip", "install", "--no-index", "--no-deps",
                    "--target", str(target), str(wheel)], cwd=scratch, env=environment, check=True)
    installed = target / "plaina/zip_unpack.py"
    candidate = ROOT / "src/plaina/zip_unpack.py"
    assert installed.read_bytes() == candidate.read_bytes()
    evidence = {"wheel": str(wheel), "target": str(target),
                "artifact_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "module_sha256": hashlib.sha256(installed.read_bytes()).hexdigest()}
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps(evidence, indent=2))
    return target


if __name__ == "__main__":
    install_candidate(sys.argv[1])
    raise SystemExit


from copy import deepcopy
from io import BytesIO
import importlib
import random
import struct
import zipfile

import pytest

from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
from plaina.definitions import text_definition
import plaina.hex_nodes as hex_nodes
import plaina.json_projection as projection
import plaina.node_library as library
import plaina.zip_unpack as unpack
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_hex_nodes import (add, captured_code, change_state, command, connect,
                            count_evaluations, definition_source, edit, evaluate,
                            leaf_input, occurrence_rows, output_request, put,
                            rows, source_rows, submission, tagged)


EXPECTED = [{"name": "reports/", "directory": True, "octets": []},
            {"name": "reports/a.txt", "directory": False, "octets": [65, 13, 10]},
            {"name": "raw.bin", "directory": False, "octets": [0, 255]}]
ENTRIES = [("reports/", b""), ("reports/a.txt", b"A\r\n"), ("raw.bin", b"\x00\xff")]


def zipped(entries=ENTRIES, compression=zipfile.ZIP_STORED, comment=b""):
    """Author fixtures using stdlib, independently of product ZIP operations."""
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w", compression=compression) as archive:
        for name, body in entries:
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = compression
            archive.writestr(info, body)
        archive.comment = comment
    return stream.getvalue()


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def rejects(operation, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        operation(value)
    assert caught.value.error == {"code": code, "message": "ZIP inspection rejected",
                                  "refs": [], "evidence": []}


def test_order_raw_bytes_empty_members_and_detachment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for compression in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        supplied = list(zipped(compression=compression))
        original = supplied.copy()
        result = unpack.unpack_zip(supplied)
        assert result == EXPECTED
        result[1]["octets"].append(99)
        assert unpack.unpack_zip(supplied) == EXPECTED and supplied == original
    assert unpack.unpack_zip(list(zipped([]))) == []
    assert unpack.unpack_zip(list(zipped([("Empty/", b""), ("Empty/zero", b"")]))) == [
        {"name": "Empty/", "directory": True, "octets": []},
        {"name": "Empty/zero", "directory": False, "octets": []}]
    assert list(tmp_path.iterdir()) == []


def damaged_last_member():
    damaged = bytearray(zipped())
    with zipfile.ZipFile(BytesIO(damaged)) as archive:
        info = archive.getinfo("raw.bin")
        name, extra = struct.unpack_from("<HH", damaged, info.header_offset + 26)
        damaged[info.header_offset + 30 + name + extra] ^= 1
    with zipfile.ZipFile(BytesIO(damaged)) as archive:
        assert archive.testzip() == "raw.bin"
    return bytes(damaged)


def test_complete_refusals_no_partial_members_or_writes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cases = [(damaged_last_member(), "invalid_command"), (b"private-payload", "invalid_command"),
             (zipped()[:-1], "invalid_command"), (zipped() + b"tail", "invalid_command"),
             (zipped([("good", b"a"), ("../private-payload", b"b")]), "invalid_selection"),
             (zipped([("Good", b"a"), ("good", b"b")]), "invalid_selection"),
             (zipped(ENTRIES, zipfile.ZIP_BZIP2), "unsupported_operation"),
             (zipped([(str(i), b"") for i in range(33)]), "size_limit"),
             (zipped([("later", high_octets(16385))], zipfile.ZIP_DEFLATED), "size_limit"),
             (zipped([("a", high_octets(8192)), ("b", high_octets(8193))], zipfile.ZIP_DEFLATED), "size_limit"),
             (zipped([("ratio", b"x" * 12000)], zipfile.ZIP_DEFLATED), "size_limit")]
    for data, code in cases:
        rejects(unpack.unpack_zip, list(data), code)
        rejects(lambda request: unpack.execute_unpack(None, request), leaf_input("json", list(data)), code)
    assert list(tmp_path.iterdir()) == []


def test_strict_complete_octets_and_tagged_input_serialization():
    class Integers(int):
        pass

    class Octets(list):
        pass

    valid = list(zipped())
    for value in (None, b"PK", (0, 1), Octets(valid), valid + [True], valid + [Integers(1)],
                  valid + [-1], valid + [256], valid + [1.0], valid + ["private-payload"]):
        rejects(unpack.unpack_zip, value)
    rejects(unpack.unpack_zip, [0] * 16385, "size_limit")
    rejects(unpack.unpack_zip, [0] * 16385 + [False])
    exact = [255] * 16377 + [10]
    assert len(compact(tagged("json", exact))) == 65536
    # Malformed ZIP reaches archive validation only after the exact codec boundary.
    rejects(unpack.unpack_zip, exact)
    over = [255] * 16377 + [100]
    assert len(compact(tagged("json", over))) == 65537
    rejects(unpack.unpack_zip, over, "size_limit")
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def high_octets(count):
    generator = random.Random(19)
    return bytes(generator.choice((254, 255)) for _ in range(count))


def test_expanded_byte_limit_independent_of_json_size(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = bytes(random.Random(19).choices((0, 1), k=16384))
    for entries, output_size in (([("a", data)], 32845),
                                 ([("a", data[:8192]), ("b", data[8192:])], 32887)):
        records = [{"name": name, "directory": False, "octets": list(body)} for name, body in entries]
        expected = {"value": tagged("json", records)}
        assert len(compact(expected)) == output_size
        exact = list(zipped(entries, zipfile.ZIP_DEFLATED))
        assert unpack.unpack_zip(exact) == records
        assert unpack.execute_unpack(None, leaf_input("json", exact)) == expected

        name, body = entries[-1]
        over = list(zipped([*entries[:-1], (name, body + b"\x01")], zipfile.ZIP_DEFLATED))
        records[-1]["octets"].append(1)
        assert len(compact(expected)) == output_size + 2 < 65536
        assert len(over) < 16384
        rejects(unpack.unpack_zip, over, "size_limit")
        rejects(lambda request: unpack.execute_unpack(None, request), leaf_input("json", over), "size_limit")
    assert list(tmp_path.iterdir()) == []


def test_inclusive_archive_and_complete_result_bounds():
    entries = [(str(i), b"") for i in range(32)]
    assert unpack.unpack_zip(list(zipped(entries))) == [
        {"name": str(i), "directory": False, "octets": []} for i in range(32)]
    empty = zipped([])
    exact = zipped([], comment=b"a" * (16384 - len(empty)))
    assert len(exact) == 16384 and unpack.unpack_zip(list(exact)) == []
    rejects(unpack.unpack_zip, list(zipped([], comment=b"a" * (16385 - len(empty)))), "size_limit")
    data = high_octets(16384)
    # Literal independent output, and a real DEFLATE input below both ratio/count bounds.
    expected = [{"name": "x", "directory": False, "octets": list(data)}]
    # The archive accepts 16384 expanded bytes; JSON expansion exceeds its own bound.
    from plaina.archives import Limits, open_archive
    archive = zipped([("x", data)], zipfile.ZIP_DEFLATED)
    assert open_archive(archive, limits=Limits(archive_bytes=16384, entries=32,
                        member_bytes=16384, total_bytes=16384)).members[0].data == data
    assert len(compact(tagged("json", expected))) == 65603
    rejects(unpack.unpack_zip, list(archive), "size_limit")
    data = high_octets(16367)
    expected = [{"name": "xx", "directory": False, "octets": list(data)}]
    assert len(compact(tagged("json", expected))) == 65536
    assert unpack.unpack_zip(list(zipped([("xx", data)], zipfile.ZIP_DEFLATED))) == expected
    assert len(compact(tagged("json", [{**expected[0], "name": "xxx"}]))) == 65537
    rejects(unpack.unpack_zip, list(zipped([("xxx", data)], zipfile.ZIP_DEFLATED)), "size_limit")
    data = high_octets(16364)
    expected = [{"name": "xxxx", "directory": False, "octets": list(data)}]
    assert len(compact({"value": tagged("json", expected)})) == 65536
    assert unpack.execute_unpack(None, leaf_input("json", list(zipped(
        [("xxxx", data)], zipfile.ZIP_DEFLATED)))) == {"value": tagged("json", expected)}
    over = list(zipped([("xxxxx", data)], zipfile.ZIP_DEFLATED))
    assert unpack.unpack_zip(over) == [{**expected[0], "name": "xxxxx"}]
    rejects(lambda value: unpack.execute_unpack(None, value), leaf_input("json", over), "size_limit")


def test_later_member_exceeds_combined_tagged_budget_by_one_byte(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = high_octets(16354)
    first = {"name": "first", "directory": False, "octets": [65]}
    last = {"name": "last1", "directory": False, "octets": list(data)}
    assert len(compact(tagged("json", [first, last]))) == 65536
    exact = zipped([("first", b"A"), ("last1", data)], zipfile.ZIP_DEFLATED)
    assert unpack.unpack_zip(list(exact)) == [first, last]
    longer = {**last, "name": "last12"}
    assert len(compact(tagged("json", [first, longer]))) == 65537
    over = zipped([("first", b"A"), ("last12", data)], zipfile.ZIP_DEFLATED)
    rejects(unpack.unpack_zip, list(over), "size_limit")
    rejects(lambda request: unpack.execute_unpack(None, request), leaf_input("json", list(over)), "size_limit")
    assert list(tmp_path.iterdir()) == []


def test_leaf_envelopes_complete_provenance_budget_and_unicode():
    data = list(zipped([]))
    for request in (None, {}, {"input": {}}, leaf_input("text", "private-payload"),
                    leaf_input("json", data, [{}]), {"input": {"value": tagged("json", data)}}):
        rejects(lambda value: unpack.execute_unpack(None, value), request)
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    request = leaf_input("json", data, [source])
    source["revision"] += "r" * (65536 - len(compact(request)))
    assert len(compact(request)) == 65536
    assert unpack.execute_unpack(None, request) == {"value": tagged("json", [])}
    source["revision"] += "r"
    rejects(lambda value: unpack.execute_unpack(None, value), request, "size_limit")
    source["revision"] = "private-payload\ud800"
    rejects(lambda value: unpack.execute_unpack(None, value), request, "invalid_utf8")


def test_declaration_compatible_detached_and_inert(monkeypatch):
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    with monkeypatch.context() as guard:
        def forbidden(*args, **kwargs):
            pytest.fail("Declaration must not access source or parse archives")
        guard.setattr(Path, "read_bytes", forbidden)
        guard.setattr(unpack, "open_archive", forbidden)
        body = unpack.unpack_definition(code)
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
        ("input", "in", "value", "one"), ("run", "in", "action", "one"), ("value", "out", "value", "one")]
    assert body["ports"][1]["type"] == {"type": "null"}
    assert body["ports"][0]["type"] == hex_nodes.hex_definition(code, "decode")["ports"][-1]["type"]
    assert body["ports"][-1]["type"] == library.node_definition(code, "select")["ports"][0]["type"]
    assert body["implementation"]["code"] == {**original, "entrypoint": "execute_unpack"}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert code == original
    assert unpack.unpack_definition(code)["ports"][0]["type"] == hex_nodes.hex_definition(code, "decode")["ports"][-1]["type"]


def test_public_archive_and_serialization_limits_with_real_validation(monkeypatch):
    calls, codecs = [], []
    real_open, real_encode, real_decode = unpack.open_archive, unpack.encode_json, unpack.decode_json
    supplied = list(zipped())

    def open_real(data, *, limits):
        calls.append((data, vars(limits)))
        supplied[0] = 0  # The parser must already own detached input bytes.
        return real_open(data, limits=limits)

    def encode_real(value, *, limits):
        codecs.append(("encode", vars(limits)))
        return real_encode(value, limits=limits)

    def decode_real(value, *, limits):
        codecs.append(("decode", vars(limits)))
        return real_decode(value, limits=limits)

    monkeypatch.setattr(unpack, "open_archive", open_real)
    monkeypatch.setattr(unpack, "encode_json", encode_real)
    monkeypatch.setattr(unpack, "decode_json", decode_real)
    assert unpack.execute_unpack(None, leaf_input("json", supplied)) == {"value": tagged("json", EXPECTED)}
    assert calls == [(zipped(), {"archive_bytes": 16384, "entries": 32, "member_bytes": 16384,
                                "total_bytes": 16384, "ratio": 100, "depth": 16,
                                "path_chars": 1024, "component_chars": 255})]
    assert {operation for operation, _ in codecs} == {"encode", "decode"}
    assert all(limits == {"max_bytes": 65536, "max_depth": 16, "max_values": 32768}
               for _, limits in codecs)
    rejects(unpack.unpack_zip, list(zipped()) + [False])
    assert len(calls) == 1


def supplied_hex_example():
    from io import BytesIO
    from zipfile import ZipFile, ZIP_STORED
    from plaina.hex_nodes import decode_hex
    from plaina.zip_unpack import unpack_zip
    from plaina.json_projection import project_values
    from plaina.serialization import encode_json

    stream = BytesIO()
    with ZipFile(stream, "w", compression=ZIP_STORED) as archive:
        archive.writestr("reports/", b"")
        archive.writestr("reports/a.txt", b"A\r\n")
        archive.writestr("raw.bin", bytes([0, 255]))
    supplied_hex = stream.getvalue().hex()
    members = unpack_zip(decode_hex(supplied_hex))
    assert members == [
        {"name": "reports/", "directory": True, "octets": []},
        {"name": "reports/a.txt", "directory": False, "octets": [65, 13, 10]},
        {"name": "raw.bin", "directory": False, "octets": [0, 255]},
    ]
    assert encode_json(project_values(members, ["name"])).decode("utf-8") == (
        '["reports/","reports/a.txt","raw.bin"]')


def test_documented_supplied_hex_example():
    guide = (ROOT / "docs/zip-unpack.md").read_text(encoding="utf-8")
    example = guide.split("```python\n", 1)[1].split("```", 1)[0]
    body = inspect.getsource(supplied_hex_example).split("\n", 1)[1]
    assert example == dedent(body)
    supplied_hex_example()


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Inspect supplied ZIP"})["refs"]["composition"]
        modules = {"unpack": unpack, "hex": hex_nodes, "library": library,
                   "projection": projection, "text": importlib.import_module("plaina.text")}
        codes = {key: captured_code(runtime, root, module) for key, module in modules.items()}
        for key, code in codes.items():
            observed = runtime.read({"kind": "capture", "capture": code["source"]})
            assert observed["value"]["value"].encode("utf-8") == Path(modules[key].__file__).read_bytes()
            assert observed["sources"][-1]["sha256"] == code["sha256"]
        yield runtime, root, codes


def setup_graph(runtime, root, codes, supplied_hex):
    definitions = {
        "text": put(runtime, text_definition(codes["text"])),
        "decode": put(runtime, hex_nodes.hex_definition(codes["hex"], "decode")),
        "unpack": put(runtime, unpack.unpack_definition(codes["unpack"])),
        "select": put(runtime, library.node_definition(codes["library"], "select")),
        "project": put(runtime, projection.projection_definition(codes["projection"])),
        "report": put(runtime, library.node_definition(codes["library"], "encode_json"))}
    refs = edit(runtime, root, [
        add("text", definitions["text"], state={"text": supplied_hex}),
        add("decode", definitions["decode"]), add("unpack", definitions["unpack"]),
        add("select", definitions["select"], {"path": tagged("json", [2, "octets"])}),
        add("project", definitions["project"], {"path": tagged("json", ["name"])}),
        add("report", definitions["report"]),
        connect("text", "decode"), connect("decode", "unpack"),
        connect("unpack", "select"), connect("unpack", "project"), connect("project", "report")])
    return refs, definitions


def tree_bytes(root):
    # Windows deliberately denies reads of the foreground host's locked byte.
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*")
            if path.is_file() and path.name != "host.lock"}


def test_installed_composition_retention_revisions_reopen_and_replay(host, monkeypatch):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    operations = []
    real_invoke = runtime.invoke

    def invoke(request):
        operations.append(request["op"])
        return real_invoke(request)

    monkeypatch.setattr(runtime, "invoke", invoke)
    # Independently supplied protocol hex, authored by stdlib ZIP, never a pack node.
    supplied_hex = zipped().hex()
    refs, definitions = setup_graph(runtime, root, codes, supplied_hex)
    assert occurrence_rows(runtime) == []
    before, files = rows(runtime), tree_bytes(workspace)
    state = {"kind": "state", "ref": refs["text"],
             "revision": runtime.inspect(refs["text"])["body"]["state_revision"]}
    for _ in range(2):
        assert evaluate(runtime, refs["unpack"]) == {
            "value": tagged("json", EXPECTED), "sources": [state] + [
                definition_source(definitions[k]) for k in ("text", "decode", "unpack")]}
        assert evaluate(runtime, refs["select"])["value"] == tagged("json", [0, 255])
        assert evaluate(runtime, refs["report"])["value"] == tagged(
            "text", '["reports/","reports/a.txt","raw.bin"]')
    assert rows(runtime) == before and tree_bytes(workspace) == files
    counts = count_evaluations(monkeypatch, runtime)
    sources = source_rows(runtime)
    args = submission(runtime, refs["unpack"])
    receipt = command(runtime, "execution.submit", args, "retain-supplied-zip")
    assert [entry for _, entry in counts] == ["plaina.text:text", "execute_decode", "execute_unpack"]
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded" and execution["error"] is None
    consumed = {"input": {"value": tagged("json", list(zipped())), "sources": [state] + [
        definition_source(definitions[k]) for k in ("text", "decode")]}}
    assert execution["inputs"] == consumed
    saved = runtime.read(output_request(receipt))
    assert saved == {"value": tagged("json", EXPECTED),
                     "sources": consumed["input"]["sources"] + [definition_source(definitions["unpack"])]}
    closure = runtime.inspect(execution["closure"])["body"]["nodes"]
    for node, module, entry in (("text", "text", "plaina.text:text"),
                                ("decode", "hex", "execute_decode"), ("unpack", "unpack", "execute_unpack")):
        assert closure[refs[node]["object"]]["definition"]["implementation"]["code"] == {
            **codes[module], "entrypoint": entry}
    assert len(occurrence_rows(runtime)) == 1 and source_rows(runtime) == sources
    # Mutating returned evidence cannot rewrite the canonical occurrence.
    copy = runtime.read(output_request(receipt))
    copy["value"]["value"][1]["octets"][0] = 99
    assert runtime.read(output_request(receipt)) == saved
    changed_expected = [{"name": "next", "directory": False, "octets": [66]}]
    changed_hex = zipped([("next", b"B")]).hex()
    change_state(runtime, refs["text"], {"text": changed_hex})
    assert len(occurrence_rows(runtime)) == 1
    after_edit = rows(runtime)
    preview = evaluate(runtime, refs["unpack"])
    assert preview["value"] == tagged("json", changed_expected)
    assert preview["sources"][0] != state
    assert rows(runtime) == after_edit
    counts.clear()
    assert command(runtime, "execution.submit", args, "retain-supplied-zip") == receipt
    assert runtime.read(output_request(receipt)) == saved
    assert counts == [] and rows(runtime) == after_edit
    fresh = command(runtime, "execution.submit", args, "retain-revised-zip")
    revised = runtime.read(output_request(fresh))
    assert revised == preview
    fresh_execution = runtime.inspect(fresh["refs"]["execution"])["body"]
    assert fresh_execution["inputs"]["input"]["value"] == tagged("json", list(bytes.fromhex(changed_hex)))
    assert fresh_execution["inputs"]["input"]["sources"][0] == preview["sources"][0]
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
    assert source_rows(runtime) == sources
    assert not any(op.startswith(("file.", "source.", "publication.")) for op in operations)
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before, files = rows(reopened), tree_bytes(workspace)
        assert reopened.read(output_request(receipt)) == saved
        assert reopened.read(output_request(fresh)) == revised
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == execution
        assert command(reopened, "execution.submit", args, "retain-supplied-zip") == receipt
        assert counts == [] and rows(reopened) == before and tree_bytes(workspace) == files
        assert len(occurrence_rows(reopened)) == 2


@pytest.mark.parametrize("invalid_zip", [b"PRK", damaged_last_member()], ids=["malformed", "later-crc"])
def test_semantic_invalid_zip_failed_record_correction_and_reopen(host, monkeypatch, invalid_zip):
    runtime, root, codes = host
    workspace = runtime.workspace.path
    refs, _ = setup_graph(runtime, root, codes, invalid_zip.hex())
    before = rows(runtime)
    assert evaluate(runtime, refs["unpack"])["error"]["code"] == "invalid_command"
    assert rows(runtime) == before
    args = submission(runtime, refs["unpack"])
    sources = source_rows(runtime)
    receipt = command(runtime, "execution.submit", args, "invalid-zip")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": "invalid_command", "message": "ZIP inspection rejected",
                               "refs": [], "evidence": []}
    assert failed["inputs"]["input"]["value"] == tagged("json", list(invalid_zip))
    assert failed["inputs"]["input"]["sources"][0] == {
        "kind": "state", "ref": refs["text"],
        "revision": runtime.inspect(refs["text"])["body"]["state_revision"]}
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    change_state(runtime, refs["text"], {"text": zipped().hex()})
    before = rows(runtime)
    assert evaluate(runtime, refs["unpack"])["value"] == tagged("json", EXPECTED)
    assert rows(runtime) == before and len(occurrence_rows(runtime)) == 1
    fresh = command(runtime, "execution.submit", args, "corrected-zip")
    saved = runtime.read(output_request(fresh))
    assert saved["value"] == tagged("json", EXPECTED)
    assert source_rows(runtime) == sources
    runtime.close()
    with open_workspace(workspace) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert reopened.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert reopened.read(output_request(fresh)) == saved
        assert command(reopened, "execution.submit", args, "invalid-zip") == receipt
        assert command(reopened, "execution.submit", args, "corrected-zip") == fresh
        assert counts == [] and rows(reopened) == before and len(occurrence_rows(reopened)) == 2


def test_missing_and_wrong_tags_refuse_admission_without_occurrences(host):
    runtime, root, codes = host
    definition = put(runtime, unpack.unpack_definition(codes["unpack"]))
    refs = edit(runtime, root, [add("empty", definition)])
    for inputs, error in (({}, "missing_port"), ({"input": tagged("text", "private-payload")}, "invalid_command"),
                          ({"input": tagged("json", [0, 1, 256])}, "invalid_command")):
        before = source_rows(runtime)
        receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": "execution.submit",
                                  "args": submission(runtime, refs["empty"], inputs)})
        assert receipt["error"]["code"] == error and receipt["refs"] == {}
        assert occurrence_rows(runtime) == [] and source_rows(runtime) == before


def test_source_and_artifact_mismatches_refuse_after_valid_publication(host):
    runtime, _, codes = host
    put(runtime, unpack.unpack_definition(codes["unpack"]))
    for field, value, error in (("sha256", "0" * 64, "integrity_error"),
                                ("artifact_sha256", "0" * 64, "invalid_version"),
                                ("source", {"workspace": codes["unpack"]["source"]["workspace"],
                                            "object": "absent-capture"}, "capture_missing")):
        body = unpack.unpack_definition(codes["unpack"])
        body["implementation"]["code"][field] = value
        before = source_rows(runtime)
        receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": "definition.put", "args": {"body": body}})
        assert receipt["error"]["code"] == error and receipt["refs"] == {}
        assert occurrence_rows(runtime) == [] and source_rows(runtime) == before
