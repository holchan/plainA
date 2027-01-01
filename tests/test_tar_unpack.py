"""Independent USTAR byte oracles and retained installed-leaf compositions.

Run this file as a script with a fresh scratch directory to build/install the
candidate, then run pytest with the printed target directory on PYTHONPATH.
"""

from contextlib import closing
from copy import deepcopy
import bz2
import gzip
import hashlib
from io import BytesIO
import json
import lzma
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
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
    installed = target / "plaina/tar_unpack.py"
    candidate = ROOT / "src/plaina/tar_unpack.py"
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


import importlib

import pytest

from plaina.api import ApiError
import plaina.hex_nodes as hex_nodes
import plaina.node_library as node_library
import plaina.tar_unpack as unpack
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore


BLOCK = 512
EXPECTED = [{"name": "pkg/a.bin", "octets": [0, 255, 128]},
            {"name": "empty.txt", "octets": []}]
LITERAL = None


def octal(value, width):
    text = format(value, "0" + str(width - 1) + "o").encode("ascii")
    assert len(text) == width - 1
    return text + b"\0"


def manual_member(name, body=b"", *, prefix="", typeflag=b"0", gname="", pad=True):
    """Author USTAR fields directly; checksum is independently calculated here."""
    header = bytearray(BLOCK)
    encoded_name, encoded_prefix, encoded_gname = name.encode(), prefix.encode(), gname.encode()
    assert len(encoded_name) <= 100 and len(encoded_prefix) <= 155 and len(encoded_gname) <= 32
    header[0:len(encoded_name)] = encoded_name
    header[100:108] = b"0000644\0"
    header[108:116] = b"0000000\0"
    header[116:124] = b"0000000\0"
    header[124:136] = octal(len(body), 12)
    header[136:148] = b"00000000000\0"
    header[148:156] = b"        "
    header[156:157] = typeflag
    header[257:263] = b"ustar\0"
    header[263:265] = b"00"
    header[297:297 + len(encoded_gname)] = encoded_gname
    header[329:337] = b"0000000\0"
    header[337:345] = b"0000000\0"
    header[345:345 + len(encoded_prefix)] = encoded_prefix
    checksum = sum(header)
    header[148:156] = format(checksum, "06o").encode("ascii") + b"\0 "
    remainder = (-len(body)) % BLOCK
    padding = b"\0" * remainder if pad else b"X" * remainder
    return bytes(header) + body + padding


def manual_archive(*members, trailer_blocks=2):
    return b"".join(members) + b"\0" * (BLOCK * trailer_blocks)


LITERAL = manual_archive(
    manual_member("a.bin", bytes([0, 255, 128]), prefix="pkg"),
    manual_member("empty.txt"),
)


def stdlib_archive(entries):
    stream = BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, body in entries:
            info = tarfile.TarInfo(name)
            info.size = len(body)
            info.mtime = 0
            archive.addfile(info, BytesIO(body))
    return stream.getvalue()


def fail(operation, value, code):
    with pytest.raises(ApiError) as caught:
        operation(value)
    assert caught.value.error["code"] == code
    assert caught.value.error["message"] == "USTAR inspection rejected"
    assert caught.value.error["refs"] == caught.value.error["evidence"] == []
    assert "private-payload" not in str(caught.value.error)


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


def tagged(kind, value):
    return {"kind": kind, "value": value}


def test_hand_authored_literal_ustar_preserves_prefix_binary_and_empty_values():
    # This expected value is literal and does not use tarfile or the parser.
    assert unpack.unpack_tar(list(LITERAL)) == EXPECTED
    assert unpack.unpack_tar(list(b"\0" * (BLOCK * 2))) == []
    assert unpack.unpack_tar(list(b"\0" * (BLOCK * 32))) == []


def test_standard_library_ustar_fixture_has_independent_expected_values():
    data = stdlib_archive([("nested/first.txt", b"line\r\n"), ("binary.bin", b"\xff\x00")])
    assert unpack.unpack_tar(list(data)) == [
        {"name": "nested/first.txt", "octets": [108, 105, 110, 101, 13, 10]},
        {"name": "binary.bin", "octets": [255, 0]},
    ]


def test_ustar_member_name_may_begin_with_bzip_signature():
    data = stdlib_archive([("BZh9-package.bin", bytes([0, 255, 128]))])
    assert unpack.unpack_tar(list(data)) == [
        {"name": "BZh9-package.bin", "octets": [0, 255, 128]},
    ]


def test_real_compressed_streams_are_unsupported_in_helper_and_direct_abi():
    for data in (gzip.compress(LITERAL, mtime=0), bz2.compress(LITERAL), lzma.compress(LITERAL)):
        assert len(data) % BLOCK != 0
        fail(unpack.unpack_tar, list(data), "unsupported_archive")
        fail(lambda inputs: unpack.execute_unpack(None, inputs),
             {"input": {"value": tagged("json", list(data)), "sources": []}},
             "unsupported_operation")


def test_real_standalone_lzma_stream_is_unsupported_in_helper_and_direct_abi():
    compressed = lzma.compress(LITERAL, format=lzma.FORMAT_ALONE)
    with tarfile.open(fileobj=BytesIO(compressed), mode="r:*") as archive:
        assert [member.name for member in archive] == ["pkg/a.bin", "empty.txt"]
        assert archive.extractfile("pkg/a.bin").read() == bytes([0, 255, 128])
        assert archive.extractfile("empty.txt").read() == b""
    for filters in (None, [{"id": lzma.FILTER_LZMA1, "dict_size": 12288,
                            "lc": 2, "lp": 1, "pb": 1}]):
        stream = lzma.compress(LITERAL, format=lzma.FORMAT_ALONE, filters=filters)
        assert len(stream) % BLOCK != 0
        fail(unpack.unpack_tar, list(stream), "unsupported_archive")
        fail(lambda inputs: unpack.execute_unpack(None, inputs),
             {"input": {"value": tagged("json", list(stream)), "sources": []}}, "unsupported_operation")


def test_checksum_correct_numeric_fields_reject_digits_after_nul_in_later_header():
    for start, stop, field in ((100, 108, b"\0" + b"0000644"),
                               (136, 148, b"000\0" + b"00000001")):
        later = bytearray(manual_member("later"))
        later[start:stop] = field
        later[148:156] = b"        "
        later[148:156] = format(sum(later), "06o").encode() + b"\0 "
        data = manual_archive(manual_member("first", b"ok"), bytes(later))
        fail(unpack.unpack_tar, list(data), "invalid_archive")


def space_only_size_archive():
    later = bytearray(manual_member("empty.txt"))
    later[124:136] = b" " * 12
    later[148:156] = b" " * 8
    later[148:156] = format(sum(later), "06o").encode() + b"\0 "
    return manual_archive(manual_member("a.bin", bytes([0, 255, 128]), prefix="pkg"), bytes(later))


def test_checksum_correct_later_size_requires_octal_digits():
    data = space_only_size_archive()
    fail(unpack.unpack_tar, list(data), "invalid_archive")
    fail(lambda inputs: unpack.execute_unpack(None, inputs),
         {"input": {"value": tagged("json", list(data)), "sources": []}}, "invalid_command")


def test_ordinary_numeric_spaces_terminator_padding_and_all_nul_zero_are_supported():
    empty = bytearray(manual_member("empty.txt"))
    empty[124:136] = b"\0" * 12
    empty[148:156] = b" " * 8
    empty[148:156] = format(sum(empty), "06o").encode() + b"\0 "
    assert unpack.unpack_tar(list(manual_archive(bytes(empty)))) == [{"name": "empty.txt", "octets": []}]
    member = bytearray(manual_member("number.bin", b"\xff"))
    member[100:108] = b"  644\0\0 "
    member[108:116] = b"\0" * 8
    member[124:136] = b"         1\0 "
    member[148:156] = b"        "
    member[148:156] = format(sum(member[:BLOCK]), "06o").encode() + b"\0 "
    assert unpack.unpack_tar(list(manual_archive(bytes(member)))) == [
        {"name": "number.bin", "octets": [255]}]


def test_empty_and_inclusive_resource_bounds():
    assert unpack.unpack_tar(list(manual_archive(manual_member("limit.bin", b"\xff" * 8192)))) == [
        {"name": "limit.bin", "octets": [255] * 8192}]
    assert unpack.unpack_tar(list(b"\0" * 16384)) == []
    maximum_archive = manual_archive(*(manual_member(f"f{index:02}.bin") for index in range(30)))
    assert len(maximum_archive) == 16384
    assert unpack.unpack_tar(list(maximum_archive)) == [
        {"name": f"f{index:02}.bin", "octets": []} for index in range(30)]
    fail(unpack.unpack_tar, [], "invalid_archive")
    fail(unpack.unpack_tar, list(manual_archive(manual_member("large.bin", b"x" * 8193))), "size_limit")
    fail(unpack.unpack_tar, [0] * 16385, "size_limit")


def test_body_budget_counts_every_member_and_preserves_utf8_spelling():
    first = manual_member("first.bin", b"\x00" * 8191)
    last = manual_member("cafe\u0301", b"\xff", prefix="\u8cc7\u6599")
    assert unpack.unpack_tar(list(manual_archive(first, last))) == [
        {"name": "first.bin", "octets": [0] * 8191},
        {"name": "\u8cc7\u6599/cafe\u0301", "octets": [255]},
    ]
    fail(unpack.unpack_tar, list(manual_archive(first, manual_member("last", b"ab"))), "size_limit")


@pytest.mark.parametrize("data,code", [
    (b"\x1f\x8b" + b"\0" * 510, "unsupported_archive"),
    (b"V7" + b"\0" * 510, "unsupported_archive"),
    (manual_archive(manual_member("pkg", b"x", typeflag=b"x"), manual_member("later")),
     "unsupported_archive"),
    (manual_archive(manual_member("first", b"ok"), manual_member("later", b"x", typeflag=b"x")),
     "unsupported_archive"),
    (manual_archive(manual_member("pkg", b"x", typeflag=b"5")), "unsupported_archive"),
    (manual_archive(manual_member("pkg", b"x", typeflag=b"2")), "unsupported_archive"),
    (manual_archive(manual_member("../escape", b"x")), "unsafe_path"),
    (manual_archive(manual_member("same", b"a"), manual_member("same", b"b")), "unsafe_path"),
    (manual_archive(manual_member("parent", b"a"), manual_member("parent/child", b"b")), "unsafe_path"),
    (manual_archive(manual_member("parent/child", b"b"), manual_member("parent", b"a")), "unsafe_path"),
])
def test_unsupported_records_and_unsafe_names_never_return_prefix(data, code):
    fail(unpack.unpack_tar, list(data), code)


def test_later_damage_truncation_and_trailing_data_reject_complete_archive():
    two = bytearray(manual_archive(manual_member("first", b"ok"), manual_member("later", b"bad")))
    second_header = BLOCK + BLOCK
    two[second_header + 0] ^= 1
    fail(unpack.unpack_tar, list(two), "invalid_archive")

    body = manual_archive(manual_member("body", b"payload"))
    fail(unpack.unpack_tar, list(body[:-BLOCK]), "invalid_archive")
    fail(unpack.unpack_tar, list(body[:BLOCK + 3]), "invalid_archive")
    fail(unpack.unpack_tar, list(body[:BLOCK + 7]), "invalid_archive")

    hidden = bytearray(manual_archive(manual_member("first", b"ok")))
    hidden.extend(b"\0" * BLOCK)
    hidden[-1] = 1
    fail(unpack.unpack_tar, list(hidden), "invalid_archive")

    bad_padding = manual_archive(manual_member("padding", b"x", pad=False))
    fail(unpack.unpack_tar, list(bad_padding), "invalid_archive")


def test_invalid_utf8_metadata_and_non_octal_or_base256_numbers():
    bad_name = bytearray(manual_member("ok"))
    bad_name[0] = 0xff
    fail(unpack.unpack_tar, list(bytes(bad_name) + b"\0" * 1024), "invalid_utf8")

    bad_metadata = bytearray(manual_member("ok"))
    bad_metadata[297] = 0xff
    bad_metadata[148:156] = b"        "
    bad_metadata[148:156] = format(sum(bad_metadata), "06o").encode() + b"\0 "
    fail(unpack.unpack_tar, list(bytes(bad_metadata) + b"\0" * 1024), "invalid_utf8")

    malformed = bytearray(manual_member("ok"))
    malformed[124:136] = b"00000000000z"
    malformed[148:156] = b"        "
    malformed[148:156] = format(sum(malformed), "06o").encode() + b"\0 "
    fail(unpack.unpack_tar, list(bytes(malformed) + b"\0" * 1024), "invalid_archive")

    base256 = bytearray(manual_member("ok"))
    base256[124] = 0x80
    fail(unpack.unpack_tar, list(bytes(base256) + b"\0" * 1024), "unsupported_archive")


def test_octet_contract_rejects_coercions_and_helper_is_detached():
    for value in (None, b"bytes", (0,), ListSubclass([0]), [True], [IntSubclass(1)], [256], [-1]):
        fail(unpack.unpack_tar, value, "invalid_command")
    source = list(LITERAL)
    expected = deepcopy(EXPECTED)
    result = unpack.unpack_tar(source)
    result[0]["octets"].append(9)
    source[0] = 1
    assert expected == EXPECTED and unpack.unpack_tar(list(LITERAL)) == EXPECTED


def test_definition_and_direct_abi_validate_envelopes_before_parser(monkeypatch):
    code = {"source": {"workspace": "w", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    body = unpack.unpack_definition(code)
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_unpack"}
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
        ("input", "in", "value", "one"), ("run", "in", "action", "one"),
        ("value", "out", "value", "one")]
    assert body["ports"][0]["type"] == hex_nodes.hex_definition(code, "encode")["ports"][0]["type"]

    calls = []
    real_preflight = unpack._preflight

    def count(data):
        calls.append(True)
        return real_preflight(data)

    monkeypatch.setattr(unpack, "_preflight", count)
    observation = {"value": tagged("json", list(LITERAL)), "sources": []}
    assert unpack.execute_unpack(None, {"input": observation}) == {"value": tagged("json", EXPECTED)}
    assert calls == [True]
    for malformed in (None, {}, {"input": {"value": tagged("text", "bad"), "sources": []}},
                      {"input": {"value": tagged("json", [False]), "sources": []}}):
        fail(lambda value: unpack.execute_unpack(None, value), malformed, "invalid_command")
    oversized_sources = [{"kind": "state", "ref": {"workspace": "w", "object": "o"},
                          "revision": "r"}] * 4096
    fail(lambda value: unpack.execute_unpack(None, value),
         {"input": {"value": tagged("json", []), "sources": oversized_sources}}, "size_limit")
    assert calls == [True]


def command(runtime, identity, operation, args):
    receipt = runtime.invoke({"id": identity, "op": operation, "args": args})
    assert receipt["error"] is None and receipt["disposition"] == "accepted", receipt
    return receipt


def put(runtime, body, identity=None):
    receipt = command(runtime, identity or uuid.uuid4().hex, "definition.put", {"body": body})
    ref = receipt["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def connect(source, target):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}}


def captured_code(runtime, owner, module):
    installed = Path(module.__file__).resolve()
    candidate = ROOT / "src/plaina" / installed.name
    assert installed.read_bytes() == candidate.read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    if artifact is None:
        pytest.fail("retained composition requires the isolated installed wheel candidate")
    assert not installed.is_relative_to(ROOT / "src"), "Use an isolated installed wheel on PYTHONPATH"
    data = installed.read_bytes()
    file = command(runtime, "ref:" + uuid.uuid4().hex, "file.reference",
                   {"owner": owner, "path": str(installed)})["refs"]["file"]
    capture = command(runtime, "capture:" + uuid.uuid4().hex, "source.capture",
                      {"file": file})["refs"]["capture"]
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def database_rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        tables = database.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: database.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall()
                for name, in tables}


def execution_rows(runtime):
    return database_rows(runtime)["executions"]


def submission(runtime, node, identity, value=None):
    inputs = {} if value is None else {"input": value}
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": inputs, "parent": None}}


def output(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": "value"})


def state_source(runtime, node):
    body = runtime.inspect(node)["body"]
    return {"kind": "state", "ref": node, "revision": body["state_revision"]}


def put_state(runtime, node, value, identity):
    body = runtime.inspect(node)["body"]
    return runtime.invoke({"id": identity, "op": "state.compare_set", "args": {
        "instance": node, "expected_revision": body["state_revision"], "value": value}})


def test_installed_retained_composition_replay_correction_and_reopen(tmp_path, monkeypatch):
    workspace_path = tmp_path / "workspace"
    with open_workspace(workspace_path) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "root", "composition.create", {"name": "USTAR inspection"})["refs"]["composition"]
        codes = {
            "tar": captured_code(runtime, root, unpack),
            "hex": captured_code(runtime, root, hex_nodes),
            "library": captured_code(runtime, root, node_library),
            "text": captured_code(runtime, root, importlib.import_module("plaina.text")),
        }
        select_body = node_library.node_definition(codes["library"], "select")
        encode_body = hex_nodes.hex_definition(codes["hex"], "encode")
        # Select is the ordinary generic JSON leaf. Refine its declared output
        # to the existing octet Value schema so the real graph validator can
        # prove the downstream Hex input contract conservatively.
        select_body["ports"][-1]["type"] = deepcopy(encode_body["ports"][0]["type"])
        sink_path = tmp_path / "sink-effects"
        sink_path.write_bytes(b"sentinel")
        sink_source = (
            "from pathlib import Path\n"
            "def execute_sink(context, inputs):\n"
            "    path = context.runtime.inspect(context.instance)[\"body\"][\"settings\"][\"path\"]\n"
            "    with Path(path).open(\"ab\") as stream:\n"
            "        stream.write(b'activated')\n"
            "    return {\"value\": inputs[\"input\"][\"value\"]}\n"
        )
        sink_file = command(runtime, "sink-file", "file.create", {
            "owner": root, "relative_path": "tar-sink.py", "content": sink_source,
            "encoding": "utf-8", "immutable": True})["refs"]["file"]
        sink_capture = command(runtime, "sink-source", "source.capture", {"file": sink_file})["refs"]["capture"]
        sink_body = hex_nodes.hex_definition(codes["hex"], "encode")
        sink_body["ports"][0]["type"] = deepcopy(sink_body["ports"][-1]["type"])
        sink_body["implementation"]["code"] = {
            "source": sink_capture, "sha256": hashlib.sha256(sink_source.encode()).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute_sink"}
        sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
        definitions = {
            "text": put(runtime, text_definition(codes["text"])),
            "decode": put(runtime, hex_nodes.hex_definition(codes["hex"], "decode")),
            "unpack": put(runtime, unpack.unpack_definition(codes["tar"])),
            "select": put(runtime, select_body),
            "encode": put(runtime, encode_body),
            "sink": put(runtime, sink_body),
        }
        text_value = LITERAL.hex()
        edits = [add("text", definitions["text"], state={"text": text_value}),
                 add("decode", definitions["decode"]), add("unpack", definitions["unpack"]),
                 add("select", definitions["select"], {"path": tagged("json", [0, "octets"])}),
                 add("encode", definitions["encode"]),
                 add("sink", definitions["sink"], {"path": str(sink_path)})]
        edits += [connect(a, b) for a, b in [("text", "decode"), ("decode", "unpack"),
                                               ("unpack", "select"), ("select", "encode"),
                                               ("encode", "sink")]]
        graph = runtime.inspect(root)["body"]
        refs = command(runtime, "wire", "graph.edit", {"composition": root,
            "expected_revision": graph["graph_revision"], "edits": edits})["refs"]
        assert execution_rows(runtime) == []
        assert runtime.inspect(refs["select"])["body"]["settings"]["path"] == tagged("json", [0, "octets"])
        before_preview = database_rows(runtime)
        expected_values = {"decode": tagged("json", list(LITERAL)),
                           "unpack": tagged("json", EXPECTED),
                           "select": tagged("json", [0, 255, 128]),
                           "encode": tagged("text", "00ff80")}
        for _ in range(2):
            for key, expected in expected_values.items():
                result = runtime.evaluate({"node": refs[key], "port": "value"})
                assert result["value"] == expected, result
        assert sink_path.read_bytes() == b"sentinel"
        assert database_rows(runtime) == before_preview

        # Publish rejects source bytes whose digest and wheel identity do not match.
        valid = unpack.unpack_definition(codes["tar"])
        put(runtime, valid, "valid-for-pin-cache")
        for field in ("sha256", "artifact_sha256"):
            damaged = deepcopy(valid)
            damaged["implementation"]["code"][field] = "0" * 64
            refused = runtime.invoke({"id": "bad-pin-" + field, "op": "definition.put", "args": {"body": damaged}})
            assert refused["disposition"] == "rejected"
            assert refused["error"]["code"] == ("integrity_error" if field == "sha256" else "invalid_version")

        counts = []
        original_leaf = runtime._leaf

        def counted(code):
            function = original_leaf(code)

            def run(context, inputs):
                counts.append((code["sha256"], code["entrypoint"]))
                return function(context, inputs)
            return run

        monkeypatch.setattr(runtime, "_leaf", counted)
        original_text_state = state_source(runtime, refs["text"])
        command_one = submission(runtime, refs["unpack"], "retain-original")
        receipt_one = runtime.invoke(command_one)
        assert receipt_one["disposition"] == "accepted" and receipt_one["error"] is None
        first = runtime.inspect(receipt_one["refs"]["execution"])["body"]
        assert first["status"] == "succeeded"
        assert first["inputs"]["input"]["value"] == tagged("json", list(LITERAL))
        assert first["outputs"]["value"]["value"] == tagged("json", EXPECTED)
        assert sink_path.read_bytes() == b"sentinel"
        assert [entry for _, entry in counts] == ["plaina.text:text", "execute_decode", "execute_unpack"]
        closure = runtime.inspect(first["closure"])["body"]["nodes"]
        retained_code = closure[refs["unpack"]["object"]]["definition"]["implementation"]["code"]
        assert retained_code == {**codes["tar"], "entrypoint": "execute_unpack"}
        consumed_sources = [
            original_text_state,
            {"kind": "definition", **definitions["text"]},
            {"kind": "definition", **definitions["decode"]}]
        assert first["inputs"]["input"]["sources"] == consumed_sources
        assert first["outputs"]["value"] == {"value": tagged("json", EXPECTED),
            "sources": consumed_sources + [{"kind": "definition", **definitions["unpack"]}]}
        calls_after_first = list(counts)
        replay = runtime.invoke(deepcopy(command_one))
        assert replay == receipt_one and counts == calls_after_first
        conflict = deepcopy(command_one)
        conflict["args"]["inputs"] = {"input": tagged("json", [])}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"

        # Admission failures never create occurrences; semantic failures do.
        graph = runtime.inspect(root)["body"]
        placed = command(runtime, "add-unwired", "graph.edit", {"composition": root,
            "expected_revision": graph["graph_revision"], "edits": [add("unwired", definitions["unpack"])]})["refs"]
        no_input = submission(runtime, placed["unwired"], "missing-unpack-input")
        prior_occurrences = execution_rows(runtime)
        rejected = runtime.invoke(no_input)
        assert rejected["disposition"] == "rejected" and rejected["error"]["code"] == "missing_port"
        assert execution_rows(runtime) == prior_occurrences
        wrong = submission(runtime, placed["unwired"], "wrong-unpack-tag", tagged("text", "not octets"))
        rejected = runtime.invoke(wrong)
        assert rejected["disposition"] == "rejected" and rejected["error"]["code"] == "invalid_command"
        assert execution_rows(runtime) == prior_occurrences

        bad_state = put_state(runtime, refs["text"], {"text": "00"}, "set-bad-tar-text")
        assert bad_state["error"] is None
        bad_preview = runtime.evaluate({"node": refs["unpack"], "port": "value"})
        assert bad_preview["error"]["code"] == "invalid_command"
        assert sink_path.read_bytes() == b"sentinel"
        assert len(execution_rows(runtime)) == 1
        failed_receipt = runtime.invoke(submission(runtime, refs["unpack"], "retain-invalid-tar"))
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["inputs"]["input"] == {"value": tagged("json", [0]), "sources": [
            state_source(runtime, refs["text"]), *consumed_sources[1:]]}
        assert failed["error"]["code"] == "invalid_command"
        assert output(runtime, failed_receipt)["error"]["code"] == "execution_unsuccessful"

        corrected = put_state(runtime, refs["text"], {"text": text_value}, "restore-valid-tar-text")
        assert corrected["error"] is None
        current = runtime.evaluate({"node": refs["unpack"], "port": "value"})
        assert current["value"] == tagged("json", EXPECTED)
        fresh_receipt = runtime.invoke(submission(runtime, refs["unpack"], "retain-corrected-tar"))
        fresh = runtime.inspect(fresh_receipt["refs"]["execution"])["body"]
        assert fresh["status"] == "succeeded" and fresh["outputs"]["value"]["value"] == tagged("json", EXPECTED)
        assert fresh["inputs"]["input"] == {"value": tagged("json", list(LITERAL)), "sources": [
            state_source(runtime, refs["text"]), *consumed_sources[1:]]}
        changed = manual_archive(manual_member("new.bin", b"\x81\x00", typeflag=b"\0"))
        assert put_state(runtime, refs["text"], {"text": changed.hex()}, "change-archive")["error"] is None
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == tagged("text", "8100")
        assert len(execution_rows(runtime)) == 3
        changed_receipt = runtime.invoke(submission(runtime, refs["unpack"], "retain-changed"))
        latest = runtime.inspect(changed_receipt["refs"]["execution"])["body"]
        changed_sources = [state_source(runtime, refs["text"]), *consumed_sources[1:]]
        assert changed_sources[0] != original_text_state
        assert latest["inputs"] == {"input": {"value": tagged("json", list(changed)), "sources": changed_sources}}
        assert latest["outputs"] == {"value": {
            "value": tagged("json", [{"name": "new.bin", "octets": [129, 0]}]),
            "sources": changed_sources + [{"kind": "definition", **definitions["unpack"]}]}}
        assert len(execution_rows(runtime)) == 4
        assert sink_path.read_bytes() == b"sentinel"
        calls_before_read = list(counts)
        first_saved = output(runtime, receipt_one)
        assert first_saved == first["outputs"]["value"]
        assert counts == calls_before_read
        failed_saved = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed_saved == failed
        original_rows = execution_rows(runtime)
        runtime.close()

    with open_workspace(workspace_path) as reopened:
        def unexpected_leaf(code):
            pytest.fail("Saved reads and replay must never load a leaf")

        monkeypatch.setattr(reopened, "_leaf", unexpected_leaf)
        assert reopened.inspect(changed_receipt["refs"]["execution"])["body"] == latest
        assert output(reopened, changed_receipt) == latest["outputs"]["value"]
        assert reopened.inspect(receipt_one["refs"]["execution"])["body"] == first
        assert reopened.inspect(failed_receipt["refs"]["execution"])["body"] == failed_saved
        assert reopened.inspect(fresh_receipt["refs"]["execution"])["body"] == fresh
        assert output(reopened, receipt_one) == first_saved
        assert output(reopened, failed_receipt)["error"]["code"] == "execution_unsuccessful"
        assert execution_rows(reopened) == original_rows
        calls_before_reads = len(counts)
        assert reopened.invoke(deepcopy(command_one)) == receipt_one
        assert output(reopened, receipt_one) == first_saved
        assert len(counts) == calls_before_reads


@pytest.mark.parametrize("data,code", [
    pytest.param(space_only_size_archive(), "invalid_command", id="space-only-size"),
    pytest.param(lzma.compress(LITERAL, format=lzma.FORMAT_ALONE),
                 "unsupported_operation", id="standalone-lzma"),
])
def test_installed_retained_format_refusal_and_correction(tmp_path, monkeypatch, data, code):
    workspace_path = tmp_path / "workspace"
    with open_workspace(workspace_path) as runtime:
        root = command(runtime, "root", "composition.create", {"name": "USTAR correction"})["refs"]["composition"]
        codes = {"tar": captured_code(runtime, root, unpack),
                 "hex": captured_code(runtime, root, hex_nodes),
                 "text": captured_code(runtime, root, importlib.import_module("plaina.text"))}
        definitions = {"text": put(runtime, text_definition(codes["text"])),
                       "decode": put(runtime, hex_nodes.hex_definition(codes["hex"], "decode")),
                       "unpack": put(runtime, unpack.unpack_definition(codes["tar"]))}
        refs = command(runtime, "wire", "graph.edit", {
            "composition": root, "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
            "edits": [add("text", definitions["text"], state={"text": data.hex()}),
                      add("decode", definitions["decode"]), add("unpack", definitions["unpack"]),
                      connect("text", "decode"), connect("decode", "unpack")]})["refs"]
        assert execution_rows(runtime) == []
        attempt = submission(runtime, refs["unpack"], "retain-format-refusal")
        receipt = runtime.invoke(attempt)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == code
        sources = [state_source(runtime, refs["text"]),
                   {"kind": "definition", **definitions["text"]},
                   {"kind": "definition", **definitions["decode"]}]
        assert failed["inputs"] == {"input": {"value": tagged("json", list(data)), "sources": sources}}
        assert output(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert runtime.invoke(deepcopy(attempt)) == receipt
        assert len(execution_rows(runtime)) == 1

    with open_workspace(workspace_path) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert output(reopened, receipt)["error"]["code"] == "execution_unsuccessful"
        assert put_state(reopened, refs["text"], {"text": LITERAL.hex()}, "correct-format")["error"] is None
        assert reopened.evaluate({"node": refs["unpack"], "port": "value"})["value"] == tagged("json", EXPECTED)
        assert len(execution_rows(reopened)) == 1
        corrected_receipt = reopened.invoke(submission(reopened, refs["unpack"], "retain-corrected-format"))
        corrected = reopened.inspect(corrected_receipt["refs"]["execution"])["body"]
        assert corrected["status"] == "succeeded"
        assert corrected["inputs"]["input"]["value"] == tagged("json", list(LITERAL))
        assert corrected["outputs"]["value"]["value"] == tagged("json", EXPECTED)
        assert len(execution_rows(reopened)) == 2

    with open_workspace(workspace_path) as reopened:
        def unexpected_leaf(code):
            pytest.fail("Saved format failures and outputs must not reevaluate")

        monkeypatch.setattr(reopened, "_leaf", unexpected_leaf)
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert output(reopened, receipt)["error"]["code"] == "execution_unsuccessful"
        assert reopened.inspect(corrected_receipt["refs"]["execution"])["body"] == corrected
        assert output(reopened, corrected_receipt) == corrected["outputs"]["value"]
        assert reopened.invoke(deepcopy(attempt)) == receipt
        assert len(execution_rows(reopened)) == 2
