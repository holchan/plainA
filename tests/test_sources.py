"""Real bounded filesystem/SQLite boundaries, independent literal byte oracles."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from plaina.sources import FileStore, MAX_BYTES, SourceError, validate_owned_relative_path


OWNER = {"workspace": "notes", "object": "Research"}
RAW = b"alpha\n\xce\xb2eta\r\n\xf0\x9f\xa7\xad"


@pytest.fixture
def store(tmp_path):
    return FileStore(tmp_path / "workspace", "notes")


def reference(store, path, operation_id="link"):
    return store.handle("file.reference", {"owner": OWNER, "path": str(path)},
                        operation_id=operation_id)["file"]


def create(store, *, path="Research/messages/question.json", content='{"text":"Read the file"}\n',
           operation_id="message"):
    return store.handle("file.create", {"owner": OWNER, "relative_path": path,
                        "content": content, "encoding": "utf-8", "immutable": True},
                        operation_id=operation_id)


def current(store, file, **kwargs):
    return store.read({"kind": "file_current", "file": file, **kwargs})


def captured(store, capture, **kwargs):
    return store.read({"kind": "capture", "capture": capture, **kwargs})


def sql(store, query, parameters=()):
    with closing(sqlite3.connect(store.database)) as db, db:
        return db.execute(query, parameters).fetchall()


def capture_count(store):
    return sql(store, "SELECT count(*) FROM source_captures")[0][0]


def persistent_bytes(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("path", ["Research/notes.txt", "combining/e\u0301.txt", "\u7814\u7a76/\U0001f9ed.txt",
                                  "x" * 255, "/".join(["x" * 255] * 3 + ["x" * 254, "x"])])
def test_pure_owned_relative_path_preserves_valid_names_without_workspace(path):
    assert validate_owned_relative_path(path) == path


@pytest.mark.parametrize("path,code", [
    (None, "invalid_command"), ("", "invalid_command"), ("../escape", "invalid_command"),
    ("bad/\ud800", "invalid_utf8"), ("x" * 1025, "size_limit"),
    ("x" * 256, "invalid_command"), ("folder/CON .txt", "invalid_command"),
    ("folder/cOnIn$.txt", "invalid_command"), ("CoNoUt$/file.txt", "invalid_command"),
    *(("folder/" + device + suffix + ".txt", "invalid_command")
      for device in ["cOm", "LpT"] for suffix in "\u00b9\u00b2\u00b3"),
])
def test_pure_owned_relative_path_error_categories_without_workspace(path, code):
    with pytest.raises(SourceError) as caught:
        validate_owned_relative_path(path)
    assert caught.value.error["code"] == code


def child(script, *args):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, *map(str, args)],
                          env=env, capture_output=True, text=True, encoding="utf-8", timeout=15,
                          creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)


@pytest.mark.parametrize("selected", [False, True])
def test_capture_text_verification_uses_saved_bytes_without_writes_or_live_reads(store, tmp_path, monkeypatch, selected):
    path = tmp_path / "external.py"
    prefix = "# retained prefix 🧭\n"
    program = 'def execute(context, inputs):\n    return {"value": {"kind": "text", "value": "range"}}\n'
    whole = (prefix + program + "# suffix\n").encode("utf-8")
    path.write_bytes(whole)
    file = reference(store, path)
    selection = {"start": 20, "end": 107}
    capture = store.handle("source.capture", {"file": file,
        **({"selection": selection} if selected else {})}, operation_id="capture")["capture"]
    expected = program if selected else whole.decode("utf-8")
    before = persistent_bytes(store.root)
    path.unlink()

    def forbidden(*args, **kwargs):
        raise AssertionError("Verification must use retained authority, without reads of the current File")

    monkeypatch.setattr(store, "read", forbidden)
    monkeypatch.setattr(store, "_read_path", forbidden)
    # Inspect SQLite's query_only flag on the real connection, rather than replacing storage.
    original_connect = store._connect
    statements = []

    def connect():
        db = original_connect()
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(store, "_connect", connect)
    assert store.verify_capture_text(capture, expected) is None
    substitute = expected.replace('"range"', '"other"')
    assert len(substitute) == len(expected)
    for changed in [substitute, expected + "\n", whole.decode("utf-8") if selected else program]:
        with pytest.raises(SourceError) as error:
            store.verify_capture_text(capture, changed)
        assert error.value.error["code"] == "integrity_error"
    assert "PRAGMA query_only=ON" in statements
    assert persistent_bytes(store.root) == before
    reopened = FileStore(store.root, store.workspace)
    assert reopened.verify_capture_text(capture, expected) is None
    assert persistent_bytes(store.root) == before


@pytest.mark.parametrize("damage, code", [("foreign", "missing_reference"), ("missing", "capture_missing"),
    ("file", "capture_missing"), ("container", "integrity_error"), ("surrogate", "invalid_utf8")])
def test_capture_text_verification_refuses_invalid_authority(store, damage, code):
    refs = create(store, content="🧭 range\n")
    capture, text = refs["capture"], "🧭 range\n"
    if damage == "foreign":
        capture = {**capture, "workspace": "foreign"}
    elif damage == "missing":
        capture = {**capture, "object": "absent"}
    elif damage == "file":
        capture = refs["file"]
    elif damage == "surrogate":
        text = "\ud800"
    else:
        digest = sha256(text.encode("utf-8")).hexdigest()
        with closing(sqlite3.connect(store.database)) as db, db:
            rowid = db.execute("SELECT rowid FROM source_bodies WHERE digest=?", (digest,)).fetchone()[0]
            with db.blobopen("source_bodies", "body", rowid) as body:
                body.write(b"!")
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as error:
        store.verify_capture_text(capture, text)
    assert error.value.error["code"] == code
    assert persistent_bytes(store.root) == before


@pytest.mark.parametrize("data, selection, code", [
    (b"\xff", None, "invalid_utf8"),
    (b"range", '{"start":-1,"end":3}', "invalid_selection"),
    (b"range", '{"start":0,"end":6}', "invalid_selection"),
    (b"range", "{", "integrity_error"),
])
def test_capture_text_verification_validates_retained_encoding_and_selection(store, data, selection, code):
    # Model malformed retained storage without dropping immutability triggers.
    digest = sha256(data).hexdigest()
    with closing(sqlite3.connect(store.database)) as db, db:
        db.execute("INSERT INTO source_bodies VALUES (?, ?)", (digest, data))
        db.execute("INSERT INTO source_captures VALUES ('invalid', NULL, ?, ?, NULL, '[]')", (digest, selection))
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as error:
        store.verify_capture_text({"workspace": "notes", "object": "invalid"}, "range")
    assert error.value.error["code"] == code
    assert persistent_bytes(store.root) == before


def test_reference_and_inspection_read_no_source_bytes(store, tmp_path, monkeypatch):
    missing = tmp_path / "not-created.txt"
    def forbidden_open(*args, **kwargs):
        raise AssertionError("A reference must not open the source")
    monkeypatch.setattr(os, "open", forbidden_open)
    file = reference(store, missing)
    revision, record = store.inspect(file)
    assert revision
    assert record == {"kind": "file", "owner": OWNER, "path": str(missing), "owned": False,
                      "immutable": False, "encoding": "utf-8"}
    assert sql(store, "SELECT count(*) FROM source_bodies") == [(0,)]
    assert not missing.exists()


def test_current_and_historical_unicode_selection_delete_and_fresh_reopen(store, tmp_path):
    path = tmp_path / "reference.txt"
    path.write_bytes(RAW)
    file = reference(store, path)
    observation = current(store, file, selection={"start": 6, "end": 10})
    capture = observation["value"]["value"]
    assert observation == {"value": {"kind": "capture", "value": capture}, "sources": [{
        "kind": "file", "ref": file, "revision": sha256(RAW).hexdigest(),
        "sha256": sha256(RAW).hexdigest(), "encoding": "utf-8", "selection": {"start": 6, "end": 10}}]}
    assert captured(store, capture)["value"] == {"kind": "text", "value": "\u03b2eta"}
    assert sql(store, "SELECT body FROM source_bodies") == [(RAW,)]
    assert path.read_bytes() == RAW
    path.write_bytes(b"replacement\n")
    latest = current(store, file)["value"]["value"]
    assert captured(store, latest)["value"]["value"] == "replacement\n"
    path.unlink()
    result = child("""
import json,sys
from plaina.sources import FileStore
s=FileStore(sys.argv[1], 'notes')
c=json.loads(sys.argv[2])
print(json.dumps(s.read({'kind':'capture','capture':c})))
""", store.root, json.dumps(capture))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["value"] == {"kind": "text", "value": "\u03b2eta"}
    with pytest.raises(SourceError, match="Current source is missing") as exc:
        current(store, file)
    assert exc.value.error["code"] == "missing_reference"


def test_same_size_same_mtime_edits_are_new_bytes_not_cached(store, tmp_path):
    path = tmp_path / "scratch.txt"
    path.write_bytes(b"alpha\n")
    file = reference(store, path)
    first = current(store, file)["value"]["value"]
    before = path.stat()
    path.write_bytes(b"bravo\n")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    second = current(store, file)["value"]["value"]
    assert first != second
    assert captured(store, first)["value"]["value"] == "alpha\n"
    assert captured(store, second)["value"]["value"] == "bravo\n"


@pytest.mark.parametrize("change", ["in_place", "replace"])
def test_observed_mutation_during_read_does_not_publish(store, tmp_path, change):
    path = tmp_path / "scratch.txt"
    path.write_bytes(b"alpha\n")
    file = reference(store, path)
    before = persistent_bytes(store.root)
    def mutate(point):
        if point != ("source_closed" if change == "replace" else "source_read"):
            return
        if change == "replace":
            replacement = tmp_path / "replacement.txt"
            replacement.write_bytes(b"bravo\n")
            os.replace(replacement, path)
        else:
            stamp = path.stat()
            path.write_bytes(b"bravo\n")
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
    store.checkpoint = mutate
    with pytest.raises(SourceError) as exc:
        current(store, file)
    assert exc.value.error["code"] == "source_changed"
    assert persistent_bytes(store.root) == before


@pytest.mark.parametrize("selection,expected", [
    (None, "alpha\n\u03b2eta\r\n\U0001f9ed"),
    ({"start": 0, "end": 0}, ""),
    ({"start": 6, "end": 10}, "\u03b2eta"),
    ({"start": 12, "end": 13}, "\U0001f9ed"),
])
def test_code_point_selectors_keep_full_exact_body(store, selection, expected):
    capture = store.retain(RAW, selection=selection)
    assert captured(store, capture)["value"]["value"] == expected
    assert sql(store, "SELECT body FROM source_bodies") == [(RAW,)]
    assert store.inspect(capture)[1]["selection"] == selection


class IntegerSubclass(int):
    pass


class IndexOnly:
    def __index__(self):
        return 1


@pytest.mark.parametrize("offset", [True, 1.0, 1.5, None, "1", b"1", float("nan"),
                                   float("inf"), [], {}, IntegerSubclass(1), IndexOnly()])
def test_invalid_offset_types_rejected_before_storage(store, offset, monkeypatch):
    before = persistent_bytes(store.root)
    def forbidden_connect():
        raise AssertionError("Invalid offset must not reach storage")
    monkeypatch.setattr(store, "_connect", forbidden_connect)
    for position in ("start", "end"):
        selection = {"start": 0, "end": 1, position: offset}
        with pytest.raises(SourceError) as exc:
            store.handle("source.capture", {"file": OWNER, "selection": selection}, operation_id="bad")
        assert exc.value.error["code"] == "invalid_selection"
    assert persistent_bytes(store.root) == before


@pytest.mark.parametrize("selection", [{"start": -1, "end": 2}, {"start": 2, "end": 1},
                                        {"start": 0, "end": 14}, None, {"start": 0},
                                        {"start": 0, "end": 1, "bytes": True}])
def test_bad_public_selection_does_not_publish(store, tmp_path, selection):
    path = tmp_path / "scratch.txt"
    path.write_bytes(RAW)
    file = reference(store, path)
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        current(store, file, selection=selection)
    assert exc.value.error["code"] == "invalid_selection"
    assert persistent_bytes(store.root) == before


@pytest.mark.parametrize("raw,code", [(b"\xff", "invalid_utf8"), (b"\xed\xa0\x80", "invalid_utf8"),
                                      (b"x" * (MAX_BYTES + 1), "size_limit")],
                         ids=["invalid-byte", "encoded-surrogate", "over-budget"])
def test_invalid_source_bytes_do_not_publish(store, tmp_path, raw, code):
    path = tmp_path / "scratch.txt"
    path.write_bytes(raw)
    file = reference(store, path)
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        current(store, file)
    assert exc.value.error["code"] == code
    assert persistent_bytes(store.root) == before


def test_empty_and_exact_utf8_byte_budget(store, tmp_path):
    empty = store.retain(b"")
    assert captured(store, empty)["value"]["value"] == ""
    small = FileStore(tmp_path / "small", "notes", byte_limit=4)
    capture = small.retain(b"\xf0\x9f\xa7\xad")
    assert captured(small, capture)["value"]["value"] == "\U0001f9ed"
    before = persistent_bytes(small.root)
    with pytest.raises(SourceError) as exc:
        create(small, content="\U0001f9edx")
    assert exc.value.error["code"] == "size_limit"
    assert persistent_bytes(small.root) == before


@pytest.mark.parametrize("content", ["\ud800", "ok\udfff"])
def test_surrogates_rejected_before_staging(store, content):
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        create(store, content=content)
    assert exc.value.error["code"] == "invalid_utf8"
    assert persistent_bytes(store.root) == before


@pytest.mark.parametrize("case,code", [("extra-field", "invalid_command"),
                                      ("mutable-create", "invalid_command"),
                                      ("foreign-owner", "missing_reference"),
                                      ("invalid-read-kind", "invalid_command"),
                                      ("non-file-read", "unsupported_operation")])
def test_invalid_boundary_records_publish_nothing(store, case, code):
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        if case == "extra-field":
            store.handle("file.reference", {"owner": OWNER, "path": "missing", "copy": True}, operation_id="bad")
        elif case == "mutable-create":
            store.handle("file.create", {"owner": OWNER, "relative_path": "Research/a.txt", "content": "text",
                         "encoding": "utf-8", "immutable": False}, operation_id="bad")
        elif case == "foreign-owner":
            store.handle("file.reference", {"owner": {"workspace": "other", "object": "Research"},
                         "path": "missing"}, operation_id="bad")
        elif case == "invalid-read-kind":
            store.read({"kind": [], "file": OWNER})
        else:
            store.read({"kind": "state_current", "instance": OWNER})
    assert exc.value.error["code"] == code
    assert persistent_bytes(store.root) == before


def test_capture_operation_retry_does_not_read_latest(store, tmp_path):
    path = tmp_path / "scratch.txt"
    path.write_bytes(b"alpha\n")
    file = reference(store, path)
    args = {"file": file}
    first = store.handle("source.capture", args, operation_id="read-once")
    path.unlink()
    assert store.handle("source.capture", args, operation_id="read-once") == first
    assert captured(store, first["capture"])["value"]["value"] == "alpha\n"
    assert capture_count(store) == 1
    with pytest.raises(SourceError) as exc:
        store.handle("source.capture", {**args, "selection": {"start": 0, "end": 0}},
                     operation_id="read-once")
    assert exc.value.error["code"] == "command_conflict"


def test_owned_message_initial_capture_and_rename_preserve_identity(store):
    refs = create(store, content='{"text":"caf\u00e9"}\r\n')
    expected = b'{"text":"caf\xc3\xa9"}\r\n'
    path = store.storage / "files/Research/messages/question.json"
    assert path.read_bytes() == expected
    assert sql(store, "SELECT body FROM source_bodies") == [(expected,)]
    assert captured(store, refs["capture"])["value"]["value"] == '{"text":"caf\u00e9"}\r\n'
    revision = store.inspect(refs["file"])[0]
    args = {"target": refs["file"], "expected_revision": revision, "name": "accepted.json"}
    assert store.handle("object.rename", args, operation_id="rename") == {"target": refs["file"]}
    assert not path.exists()
    assert path.with_name("accepted.json").read_bytes() == expected
    new_revision, body = store.inspect(refs["file"])
    assert new_revision != revision
    assert body["path"] == "Research/messages/accepted.json"
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        store.handle("object.rename", {**args, "name": "stale.json"}, operation_id="stale")
    assert exc.value.error["code"] == "conflict"
    assert persistent_bytes(store.root) == before
    assert store.handle("object.rename", args, operation_id="rename") == {"target": refs["file"]}
    path.with_name("accepted.json").unlink()
    reopened = FileStore(store.root, "notes")
    assert captured(reopened, refs["capture"])["value"]["value"] == '{"text":"caf\u00e9"}\r\n'


@pytest.mark.parametrize("path", ["../escape", "/absolute", "C:/escape", "a\\b", "a//b",
                                  "a/./b", "a/../b", "a/CON.txt", "a/LPT1", "a/end.", "a/end ",
                                  "a/stream:ads", "a/\x00bad"])
def test_owned_path_escape_and_reserved_names_reject_without_mutation(store, path):
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        create(store, path=path)
    assert exc.value.error["code"] == "invalid_command"
    assert persistent_bytes(store.root) == before


def test_create_collision_and_case_collision_do_not_overwrite(store):
    create(store)
    before = persistent_bytes(store.root)
    for path in ("Research/messages/question.json", "research/messages/QUESTION.JSON"):
        with pytest.raises(SourceError) as exc:
            create(store, path=path, content="different", operation_id=path)
        assert exc.value.error["code"] == "path_collision"
    assert persistent_bytes(store.root) == before
    assert create(store) == create(store)


def test_parent_file_collision_does_not_stage_or_overwrite(store):
    files = store.storage / "files"
    files.mkdir()
    (files / "Research").write_bytes(b"unrelated")
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        create(store)
    assert exc.value.error["code"] == "path_collision"
    assert persistent_bytes(store.root) == before


def test_real_owned_junction_or_symlink_escape_is_refused(store, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept.txt").write_bytes(b"unrelated")
    files = store.storage / "files"
    files.mkdir()
    link = files / "Research"
    if os.name == "nt":
        result = subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                                capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
        assert result.returncode == 0, result.stderr
    else:
        link.symlink_to(outside, target_is_directory=True)
    before_database = store.database.read_bytes()
    with pytest.raises(SourceError) as exc:
        create(store)
    assert exc.value.error["code"] == "conflict"
    assert store.database.read_bytes() == before_database
    assert persistent_bytes(outside) == {"kept.txt": b"unrelated"}
    assert not (store.storage / "staging").exists()


def test_rename_case_collision_and_external_rename_leave_sources_untouched(store, tmp_path):
    refs = create(store)
    revision = store.inspect(refs["file"])[0]
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        store.handle("object.rename", {"target": refs["file"], "expected_revision": revision,
                     "name": "QUESTION.JSON"}, operation_id="case")
    assert exc.value.error["code"] == "path_collision"
    assert persistent_bytes(store.root) == before
    path = tmp_path / "external.txt"
    path.write_bytes(b"external")
    file = reference(store, path)
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        store.handle("object.rename", {"target": file, "expected_revision": store.inspect(file)[0],
                     "name": "new.txt"}, operation_id="external-rename")
    assert exc.value.error["code"] == "unsupported_operation"
    assert persistent_bytes(store.root) == before
    assert path.read_bytes() == b"external"


@pytest.mark.parametrize("operation", ["create", "rename"])
@pytest.mark.parametrize("name", ["x" * 256, "x" * 270, "\U0001f9ed" * 128,
                                  "CON .txt", "COM\u00b9.txt", "CONIN$", "bad?.json"])
def test_invalid_destination_leaves_no_publication_and_retained_reads_reopen(store, tmp_path, operation, name):
    refs = create(store, content="prior\r\n\U0001f9ed")
    before = persistent_bytes(store.root)
    if len(name) >= 128:
        with pytest.raises(OSError):
            (tmp_path / name).write_bytes(b"native boundary control")
    with pytest.raises(SourceError) as exc:
        if operation == "create":
            create(store, path="Research/messages/" + name, operation_id="invalid")
        else:
            store.handle("object.rename", {"target": refs["file"],
                         "expected_revision": store.inspect(refs["file"])[0], "name": name},
                         operation_id="invalid")
    assert exc.value.error["code"] == "invalid_command"
    assert persistent_bytes(store.root) == before
    assert sql(store, "SELECT count(*) FROM source_pending") == [(0,)]
    assert sql(store, "SELECT count(*) FROM source_results WHERE operation_id='invalid'") == [(0,)]
    assert captured(store, refs["capture"])["value"]["value"] == "prior\r\n\U0001f9ed"
    reopened = FileStore(store.root, "notes")
    create(reopened, path="Research/next.json", content="next", operation_id="next")
    result = child("""
import json,sys
from plaina.sources import FileStore
s=FileStore(sys.argv[1], 'notes')
print(json.dumps(s.read({'kind':'capture','capture':json.loads(sys.argv[2])})['value']))
""", store.root, json.dumps(refs["capture"]))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"kind": "text", "value": "prior\r\n\U0001f9ed"}
    print(json.dumps({"operation": operation, "name_codepoints": len(name),
                      "error": exc.value.error, "pending": 0, "fresh_read": json.loads(result.stdout)}))


@pytest.mark.parametrize("operation", ["create", "rename"])
@pytest.mark.parametrize("name", ["x" * 255,
                                  "\u00e9" * (255 if os.name == "nt" else 127) + ("" if os.name == "nt" else "x"),
                                  "\U0001f9ed" * (127 if os.name == "nt" else 63) + ("x" if os.name == "nt" else "xxx")])
def test_native_component_boundary_unicode_bytes_and_codepoints_recover(store, operation, name):
    native_units = lambda value: len(value.encode("utf-16-le")) // 2 if os.name == "nt" else len(os.fsencode(value))
    assert native_units(name) == 255
    assert native_units(name + "x") == 256
    prior = create(store, path="Research/retained.txt", operation_id="prior", content="keep")
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as caught:
        if operation == "create":
            create(store, path="Research/" + name + "x", operation_id="overflow")
        else:
            store.handle("object.rename", {"target": prior["file"],
                         "expected_revision": store.inspect(prior["file"])[0], "name": name + "x"},
                         operation_id="overflow")
    assert caught.value.error["code"] == "invalid_command"
    assert persistent_bytes(store.root) == before
    assert captured(FileStore(store.root, "notes"), prior["capture"])["value"]["value"] == "keep"
    refs = create(store, path="Research/" + (name if operation == "create" else "prior.txt"),
                  content="alpha\n\u03b2eta\r\n\U0001f9ed")
    if operation == "rename":
        store.handle("object.rename", {"target": refs["file"],
                     "expected_revision": store.inspect(refs["file"])[0], "name": name},
                     operation_id="rename")
    assert (store.storage / "files/Research" / name).read_bytes() == RAW
    reopened = FileStore(store.root, "notes")
    assert captured(reopened, refs["capture"], selection={"start": 12, "end": 13})["value"] == {
        "kind": "text", "value": "\U0001f9ed"}
    assert sorted(sql(store, "SELECT body FROM source_bodies")) == sorted([(RAW,), (b"keep",)])
    assert sql(store, "SELECT count(*) FROM source_pending") == [(0,)]


def test_overlong_parent_component_does_not_stage_or_fence(store):
    refs = create(store, content="prior")
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError, match="255"):
        create(store, path="x" * 256 + "/valid.txt", operation_id="invalid-parent")
    assert persistent_bytes(store.root) == before
    assert captured(FileStore(store.root, "notes"), refs["capture"])["value"]["value"] == "prior"


def test_owned_out_of_band_tamper_is_not_new_history(store):
    refs = create(store, content="original")
    (store.storage / "files/Research/messages/question.json").write_bytes(b"tampered")
    with pytest.raises(SourceError) as exc:
        current(store, refs["file"])
    assert exc.value.error["code"] == "integrity_error"
    assert captured(store, refs["capture"])["value"]["value"] == "original"
    assert capture_count(store) == 1


def test_derivation_single_pass_order_duplicates_and_referenced_evidence(store):
    refs = create(store, content="source")
    first = refs["capture"]
    second = store.retain(b"second", file=refs["file"])
    class Once:
        count = 0
        def __iter__(self):
            self.count += 1
            assert self.count == 1
            yield second
            yield first
            yield second
    supplied = Once()
    derived = store.retain(b"projection", file=refs["file"], parent=first, derived_from=supplied)
    assert supplied.count == 1
    assert store.inspect(derived)[1]["derived_from"] == [second, first, second]
    assert store.inspect(derived)[1]["parent"] == first
    assert json.loads(sql(store, "SELECT derivation FROM source_captures WHERE id=?",
                          (derived["object"],))[0][0]) == [second, first, second]
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        store.retain(b"bad", derived_from=iter([first, {"workspace": "notes", "object": "missing"}]))
    assert exc.value.error["code"] == "capture_missing"
    assert persistent_bytes(store.root) == before
    def broken():
        yield first
        raise ValueError("producer failed")
    with pytest.raises(ValueError, match="producer failed"):
        store.retain(b"bad", derived_from=broken())
    assert persistent_bytes(store.root) == before
    other = create(store, path="Research/other.txt", content="other", operation_id="other")
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        store.retain(b"bad", file=other["file"], parent=first)
    assert exc.value.error["code"] == "conflict"
    assert persistent_bytes(store.root) == before


def test_derivation_budget_stops_an_unbounded_iterator(store):
    first = store.retain(b"source")
    supplied = []
    def forever():
        while True:
            supplied.append(1)
            yield first
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        store.retain(b"too many", derived_from=forever())
    assert exc.value.error["code"] == "size_limit"
    assert len(supplied) == 257
    assert persistent_bytes(store.root) == before


@pytest.mark.parametrize("damage,expected", [("missing", "capture_missing"), ("corrupt", "integrity_error")])
def test_missing_or_corrupt_retained_body_never_falls_back_to_latest(store, tmp_path, damage, expected):
    path = tmp_path / "source.txt"
    path.write_bytes(b"alpha\n")
    file = reference(store, path)
    capture = current(store, file)["value"]["value"]
    with closing(sqlite3.connect(store.database)) as db, db:
        if damage == "missing":
            db.execute("DROP TRIGGER source_bodies_no_delete")
            db.execute("DELETE FROM source_bodies")
        else:
            db.execute("DROP TRIGGER source_bodies_no_update")
            db.execute("UPDATE source_bodies SET body=?", (b"WRONG",))
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        captured(FileStore(store.root, "notes"), capture)
    assert exc.value.error["code"] == expected
    assert persistent_bytes(store.root) == before
    if damage == "corrupt":
        with pytest.raises(SourceError) as exc:
            current(store, file)
        assert exc.value.error["code"] == "integrity_error"
        assert persistent_bytes(store.root) == before


def test_retained_records_and_bodies_are_immutable_in_sql(store):
    store.retain(b"original")
    for table in ("source_captures", "source_bodies"):
        for statement in (f"DELETE FROM {table}",
                          f"UPDATE {table} SET {'derivation' if table == 'source_captures' else 'body'}=?"):
            with closing(sqlite3.connect(store.database)) as db, db, pytest.raises(sqlite3.IntegrityError):
                db.execute(statement, () if statement.startswith("DELETE") else ("changed",))
    assert sql(store, "SELECT body FROM source_bodies") == [(b"original",)]


CREATE_CHILD = """
import os,sys
from plaina.sources import FileStore
point=sys.argv[2]
def barrier(name):
    if name==point: os._exit(89)
s=FileStore(sys.argv[1], 'notes', checkpoint=barrier)
s.handle('file.create', {'owner':{'workspace':'notes','object':'Research'},
    'relative_path':'Research/messages/question.json','content':'crash-safe\\r\\n',
    'encoding':'utf-8','immutable':True}, operation_id='message')
"""


@pytest.mark.parametrize("point", ["staged", "journaled", "published", "committed"])
def test_create_process_exit_and_publication_recovery(store, point):
    result = child(CREATE_CHILD, store.root, point)
    assert result.returncode == 89, result.stderr
    assert capture_count(store) == (1 if point == "committed" else 0)
    assert sql(store, "SELECT count(*) FROM source_files") == [(1 if point == "committed" else 0,)]
    assert sql(store, "SELECT count(*) FROM source_pending") == [(1 if point in {"journaled", "published"} else 0,)]
    stage_before = set((store.storage / "staging").iterdir())
    reopened = FileStore(store.root, "notes")
    refs = create(reopened, content="crash-safe\r\n")
    assert (store.storage / "files/Research/messages/question.json").read_bytes() == b"crash-safe\r\n"
    assert captured(reopened, refs["capture"])["value"]["value"] == "crash-safe\r\n"
    assert capture_count(reopened) == 1
    assert sql(store, "SELECT count(*) FROM source_pending") == [(0,)]
    if point in {"staged", "committed"}:
        assert all(p.exists() for p in stage_before)  # Unjournaled orphans are preserved.
    assert create(reopened, content="crash-safe\r\n") == refs
    assert sql(store, "PRAGMA quick_check") == [("ok",)]


@pytest.mark.parametrize("foreign_bytes", [b"unrelated", b"crash-safe\r\n"])
def test_pending_create_never_overwrites_an_unrelated_destination(store, foreign_bytes):
    result = child(CREATE_CHILD, store.root, "journaled")
    assert result.returncode == 89, result.stderr
    target = store.storage / "files/Research/messages/question.json"
    target.parent.mkdir(parents=True)
    target.write_bytes(foreign_bytes)
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        FileStore(store.root, "notes")
    assert exc.value.error["code"] == "path_collision"
    assert persistent_bytes(store.root) == before
    assert capture_count(store) == 0
    assert sql(store, "SELECT count(*) FROM source_pending") == [(1,)]
    target.unlink()  # Explicit reconciliation of this test's own obstruction.
    reopened = FileStore(store.root, "notes")
    assert target.read_bytes() == b"crash-safe\r\n"
    refs = create(reopened, content="crash-safe\r\n")
    assert captured(reopened, refs["capture"])["value"]["value"] == "crash-safe\r\n"


@pytest.mark.parametrize("point", ["journaled", "published"])
def test_missing_create_stage_never_adopts_equal_byte_destination(store, point):
    prior = store.retain(b"prior\r\n")
    result = child(CREATE_CHILD, store.root, point)
    assert result.returncode == 89, result.stderr
    details = json.loads(sql(store, "SELECT details FROM source_pending")[0][0])
    stage = store.storage / details["stage"]
    assert stage.read_bytes() == b"crash-safe\r\n"
    target = store.storage / "files/Research/messages/question.json"
    if target.exists():
        target.unlink()
    stage.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"crash-safe\r\n")
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError, match="ownership is unknown") as exc:
        FileStore(store.root, "notes")
    assert exc.value.error["code"] == "conflict"
    assert persistent_bytes(store.root) == before
    assert target.read_bytes() == b"crash-safe\r\n"
    assert sql(store, "SELECT count(*) FROM source_pending") == [(1,)]
    assert sql(store, "SELECT count(*) FROM source_files") == [(0,)]
    assert sql(store, "SELECT count(*) FROM source_results") == [(0,)]
    assert sql(store, "SELECT digest FROM source_captures WHERE id=?", (prior["object"],)) == [
        (sha256(b"prior\r\n").hexdigest(),)]
    print(json.dumps({"point": point, "error": exc.value.error, "pending": 1,
                      "foreign_hex": target.read_bytes().hex(), "prior_capture_retained": True}))


RENAME_CHILD = """
import json,os,sys
from plaina.sources import FileStore
def barrier(name):
    if name==sys.argv[2]: os._exit(89)
s=FileStore(sys.argv[1], 'notes', checkpoint=barrier)
target=json.loads(sys.argv[3])
s.handle('object.rename', {'target':target, 'expected_revision':sys.argv[4],
    'name':'renamed.json'}, operation_id='rename')
"""


@pytest.mark.parametrize("point", ["journaled", "published", "committed"])
def test_rename_process_exit_relocate_and_recover(store, tmp_path, point):
    refs = create(store, content="original\n")
    revision = store.inspect(refs["file"])[0]
    result = child(RENAME_CHILD, store.root, point, json.dumps(refs["file"]), revision)
    assert result.returncode == 89, result.stderr
    copied = tmp_path / "relocated"
    # Moving the workspace preserves filesystem identity; copying does not.
    shutil.move(store.root, copied)
    reopened = FileStore(copied, "notes")
    assert not (copied / ".plaina/files/Research/messages/question.json").exists()
    assert (copied / ".plaina/files/Research/messages/renamed.json").read_bytes() == b"original\n"
    assert captured(reopened, refs["capture"])["value"]["value"] == "original\n"
    assert reopened.inspect(refs["file"])[1]["path"] == "Research/messages/renamed.json"
    assert sql(reopened, "SELECT count(*) FROM source_pending") == [(0,)]


def test_rename_recovery_requires_original_identity_even_for_equal_bytes(store):
    refs = create(store, content="original\r\n")
    revision = store.inspect(refs["file"])[0]
    result = child(RENAME_CHILD, store.root, "published", json.dumps(refs["file"]), revision)
    assert result.returncode == 89, result.stderr
    target = store.storage / "files/Research/messages/renamed.json"
    held = target.with_name("held-original.json")
    target.rename(held)  # Keep the original alive so the OS cannot reuse its identity.
    target.write_bytes(b"original\r\n")
    assert not os.path.samefile(held, target)
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError, match="identity differs") as exc:
        FileStore(store.root, "notes")
    assert exc.value.error["code"] == "conflict"
    assert persistent_bytes(store.root) == before
    assert target.read_bytes() == held.read_bytes() == b"original\r\n"
    assert sql(store, "SELECT count(*) FROM source_pending") == [(1,)]
    assert sql(store, "SELECT count(*) FROM source_results WHERE operation_id='rename'") == [(0,)]
    target.unlink()  # Explicit reconciliation of this fixture's foreign destination.
    held.rename(target)
    reopened = FileStore(store.root, "notes")
    assert reopened.inspect(refs["file"])[1]["path"].endswith("/renamed.json")
    assert captured(reopened, refs["capture"])["value"]["value"] == "original\r\n"


@pytest.mark.parametrize("point", ["journaled", "published"])
def test_copied_pending_rename_requires_identity_reconciliation(store, tmp_path, point):
    refs = create(store, content="original\n")
    result = child(RENAME_CHILD, store.root, point, json.dumps(refs["file"]), store.inspect(refs["file"])[0])
    assert result.returncode == 89, result.stderr
    copied = tmp_path / "copied"
    shutil.copytree(store.root, copied)
    before = persistent_bytes(copied)
    with pytest.raises(SourceError, match="identity differs"):
        FileStore(copied, "notes")
    assert persistent_bytes(copied) == before
    assert captured(FileStore(store.root, "notes"), refs["capture"])["value"]["value"] == "original\n"


@pytest.mark.parametrize("point", ["journaled", "published"])
def test_earlier_rename_journal_requires_source_when_identity_is_unavailable(store, point):
    refs = create(store, content="original\n")
    result = child(RENAME_CHILD, store.root, point, json.dumps(refs["file"]), store.inspect(refs["file"])[0])
    assert result.returncode == 89, result.stderr
    details = json.loads(sql(store, "SELECT details FROM source_pending")[0][0])
    del details["identity"]  # Reconstruct the earlier persisted journal format.
    with closing(sqlite3.connect(store.database)) as db, db:
        db.execute("UPDATE source_pending SET details=?", (json.dumps(details),))
    if point == "published":
        before = persistent_bytes(store.root)
        with pytest.raises(SourceError, match="ownership is unknown"):
            FileStore(store.root, "notes")
        assert persistent_bytes(store.root) == before
        assert sql(store, "SELECT count(*) FROM source_pending") == [(1,)]
    else:
        reopened = FileStore(store.root, "notes")
        assert captured(reopened, refs["capture"])["value"]["value"] == "original\n"
        assert sql(store, "SELECT count(*) FROM source_pending") == [(0,)]
    assert (store.storage / "files/Research/messages/renamed.json").read_bytes() == b"original\n"


@contextmanager
def windows_read_handle_without_delete_sharing(path):
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        assert kernel.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="Requires an actual Windows sharing-denial handle")
def test_windows_locked_rename_remains_journaled_until_handle_release(store):
    refs = create(store, content="original\n")
    revision = store.inspect(refs["file"])[0]
    path = store.storage / "files/Research/messages/question.json"
    with windows_read_handle_without_delete_sharing(path):
        with pytest.raises(SourceError) as exc:
            store.handle("object.rename", {"target": refs["file"], "expected_revision": revision,
                         "name": "renamed.json"}, operation_id="rename")
        assert exc.value.error["code"] == "conflict"
        assert isinstance(exc.value.__cause__, OSError)
        assert exc.value.__cause__.winerror in {5, 32}
        assert sql(store, "SELECT count(*) FROM source_pending") == [(1,)]
        assert path.read_bytes() == b"original\n"
        with pytest.raises(SourceError, match="Pending File publication"):
            captured(store, refs["capture"])
    reopened = FileStore(store.root, "notes")
    assert (path.with_name("renamed.json")).read_bytes() == b"original\n"
    assert captured(reopened, refs["capture"])["value"]["value"] == "original\n"


def test_existing_legacy_store_and_unknown_schema_are_not_rewritten(tmp_path):
    legacy = tmp_path / "legacy/.plainA"
    legacy.mkdir(parents=True)
    with closing(sqlite3.connect(legacy / "sources.sqlite")) as db, db:
        db.execute("CREATE TABLE workspace (body TEXT)")
        db.execute("INSERT INTO workspace VALUES ('original')")
    before = persistent_bytes(tmp_path)
    with pytest.raises(SourceError) as exc:
        FileStore(legacy.parent, "notes")
    assert exc.value.error["code"] == "invalid_version"
    assert persistent_bytes(tmp_path) == before
    store = FileStore(tmp_path / "unknown", "notes")
    with closing(sqlite3.connect(store.database)) as db, db:
        db.execute("UPDATE source_schema SET version=99")
    before = persistent_bytes(store.root)
    with pytest.raises(SourceError) as exc:
        FileStore(store.root, "notes")
    assert exc.value.error["code"] == "invalid_version"
    assert persistent_bytes(store.root) == before


def test_shared_database_leaves_other_owners_tables_and_version_intact(tmp_path):
    root = tmp_path / "shared"
    storage = root / ".plaina"
    storage.mkdir(parents=True)
    with closing(sqlite3.connect(storage / "workspace.sqlite3")) as db, db:
        db.execute("PRAGMA user_version=17")
        db.execute("CREATE TABLE instance_state (id TEXT PRIMARY KEY, body TEXT)")
        db.execute("INSERT INTO instance_state VALUES ('owner', 'untouched')")
    store = FileStore(root, "notes")
    create(store)
    assert sql(store, "PRAGMA user_version") == [(17,)]
    assert sql(store, "SELECT * FROM instance_state") == [("owner", "untouched")]
    before = persistent_bytes(root)
    with pytest.raises(SourceError) as exc:
        FileStore(root, "another-workspace")
    assert exc.value.error["code"] == "invalid_version"
    assert persistent_bytes(root) == before


def test_read_reopen_under_real_reserved_sqlite_writer(store):
    capture = store.retain(b"retained\n")
    before = persistent_bytes(store.root)
    lock = None
    try:
        with sqlite3.connect(store.database) as lock:
            lock.execute("BEGIN IMMEDIATE")
            with closing(sqlite3.connect(store.database, timeout=0)) as other, other:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    other.execute("BEGIN IMMEDIATE")
            reopened = FileStore(store.root, "notes")
            assert captured(reopened, capture)["value"]["value"] == "retained\n"
            lock.rollback()
    finally:
        if lock is not None:
            lock.close()
    for connection in (lock, other):
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")
    assert persistent_bytes(store.root) == before


class CountedCursor:
    def __init__(self, cursor, counts):
        self.cursor = cursor
        self.counts = counts

    def fetchone(self):
        row = self.cursor.fetchone()
        if row is not None:
            self.counts["fetched_bytes"] += sum(len(v.encode("utf-8")) if isinstance(v, str)
                                                else len(v) if isinstance(v, bytes) else 0 for v in row)
        return row


class CountedConnection(sqlite3.Connection):
    def execute(self, query, parameters=()):
        verb = query.split()[0].upper()
        if verb == "SELECT":
            self.counts["selects"] += 1
        if verb in {"INSERT", "UPDATE", "DELETE"}:
            self.counts["writes"] += 1
            self.counts["bound_bytes"] += sum(len(v.encode("utf-8")) if isinstance(v, str)
                                              else len(v) if isinstance(v, bytes) else 0 for v in parameters)
        if query == "BEGIN IMMEDIATE":
            self.counts["writers"] += 1
        return CountedCursor(super().execute(query, parameters), self.counts)


def test_targeted_io_growth_at_8_32_128_retained_bodies(tmp_path):
    observations = []
    for count in (8, 32, 128):
        store = FileStore(tmp_path / f"{count:03d}", "notes")
        first = None
        for index in range(count):
            body = f"{index:04d}|".encode("ascii") + b"x" * 4091
            capture = store.retain(body)
            if first is None:
                first = capture
        assert sql(store, "SELECT sum(length(body)), count(*) FROM source_bodies") == [(count * 4096, count)]
        tiny = tmp_path / f"tiny-{count:03d}.txt"
        tiny.write_bytes(b"tiny\n")
        file = reference(store, tiny)
        original_connect = store._connect
        def measured(operation):
            counts = dict(selects=0, writers=0, writes=0, fetched_bytes=0, bound_bytes=0)
            def connect():
                db = sqlite3.connect(store.database, factory=CountedConnection)
                db.row_factory = sqlite3.Row
                db.counts = counts
                return db
            store._connect = connect
            try:
                result = operation()
            finally:
                store._connect = original_connect
            assert counts["selects"] <= 16
            assert counts["fetched_bytes"] < 12_288
            assert counts["bound_bytes"] < 8192
            return counts, result
        before = persistent_bytes(store.root)
        read_counts, retained = measured(lambda: captured(store, first))
        assert retained["value"]["value"] == "0000|" + "x" * 4091
        assert read_counts["writers"] == read_counts["writes"] == 0
        assert persistent_bytes(store.root) == before
        current_counts, observation = measured(lambda: current(store, file))
        assert captured(store, observation["value"]["value"])["value"]["value"] == "tiny\n"
        duplicate_counts, duplicate = measured(lambda: store.retain(b"0000|" + b"x" * 4091))
        assert captured(store, duplicate)["value"]["value"] == "0000|" + "x" * 4091
        new_counts, new_capture = measured(lambda: store.retain(b"new!|" + b"y" * 4091))
        assert captured(store, new_capture)["value"]["value"] == "new!|" + "y" * 4091
        assert sql(store, "SELECT sum(length(body)), count(*) FROM source_bodies") == [((count + 1) * 4096 + 5, count + 2)]
        assert capture_count(store) == count + 3
        observations.append({"retained": read_counts, "current": current_counts,
                             "duplicate": duplicate_counts, "new": new_counts})
        print(json.dumps({"captures_before": count, "retained_bytes_before": count * 4096,
                          "operations": observations[-1]}, sort_keys=True))
        assert sql(store, "PRAGMA quick_check") == [("ok",)]
    assert observations[0] == observations[1] == observations[2]
