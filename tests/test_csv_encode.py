"""Literal wire oracles and retained encoding through installed public modules."""

from contextlib import closing, contextmanager
from copy import deepcopy
import csv
import hashlib
import importlib
import io
import json
from pathlib import Path
import sqlite3
import sys

import pytest

import plaina.csv_encode as encoder
from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits
from plaina.sources import FileStore
from test_node_library import file_sink
from test_runtime import add, binding, command, edit, page, put, saved


def compact(value):
    """Independent strict-JSON byte measurement, without the product codec."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def text_value(text):
    return {"kind": "text", "value": text}


def json_value(value):
    return {"kind": "json", "value": value}


def rejects(code, rows, delimiter=","):
    with pytest.raises(ApiError) as caught:
        encoder.encode_rows(rows, delimiter=delimiter)
    messages = {
        "invalid_command": "CSV encoding requires string rows and a comma or tab delimiter",
        "invalid_utf8": "CSV encoding requires strict Unicode text",
        "size_limit": "CSV encoding exceeds a resource limit",
    }
    assert caught.value.error == {
        "code": code, "message": messages[code], "refs": [], "evidence": []}
    validate_record("Error", caught.value.error)
    assert str(caught.value) == messages[code]


@pytest.mark.parametrize("delimiter,rows,expected,octets", [
    (",", [], "", b""),
    (",", [[]], "\r\n", b"\r\n"),
    (",", [[""]], '""\r\n', b'""\r\n'),
    ("\t", [], "", b""),
    ("\t", [[]], "\r\n", b"\r\n"),
    ("\t", [[""]], '""\r\n', b'""\r\n'),
    (",", [["name", "note"], ["Ada", "x,y"], ["Lin", 'say "hi"']],
     'name,note\r\nAda,"x,y"\r\nLin,"say ""hi"""\r\n',
     b'name,note\r\nAda,"x,y"\r\nLin,"say ""hi"""\r\n'),
    ("\t", [["name", "note"], ["Ada", "x\ty"], ["Lin", 'say "hi"']],
     'name\tnote\r\nAda\t"x\ty"\r\nLin\t"say ""hi"""\r\n',
     b'name\tnote\r\nAda\t"x\ty"\r\nLin\t"say ""hi"""\r\n'),
    (",", [["comma,", "tab\t", "CRLF\r\nLF\nCR\r"]],
     '"comma,",tab\t,"CRLF\r\nLF\nCR\r"\r\n',
     b'"comma,",tab\t,"CRLF\r\nLF\nCR\r"\r\n'),
    ("\t", [["comma,", "tab\t", "CRLF\r\nLF\nCR\r"]],
     'comma,\t"tab\t"\t"CRLF\r\nLF\nCR\r"\r\n',
     b'comma,\t"tab\t"\t"CRLF\r\nLF\nCR\r"\r\n'),
    (",", [["caf\u00e9", "e\u0301", "\U0001f680", "\x00", "\ufeff", "  x  ", ""]],
     "caf\u00e9,e\u0301,\U0001f680,\x00,\ufeff,  x  ,\r\n",
     b"caf\xc3\xa9,e\xcc\x81,\xf0\x9f\x9a\x80,\x00,\xef\xbb\xbf,  x  ,\r\n"),
    ("\t", [["caf\u00e9", "e\u0301", "\U0001f680", "\x00", "\ufeff", "  x  ", ""]],
     "caf\u00e9\te\u0301\t\U0001f680\t\x00\t\ufeff\t  x  \t\r\n",
     b"caf\xc3\xa9\te\xcc\x81\t\xf0\x9f\x9a\x80\t\x00\t\xef\xbb\xbf\t  x  \t\r\n"),
    (",", [["a", "", "a"], ["a", "", "a"], [], [""], ["tail", "wide", "", ""]],
     'a,,a\r\na,,a\r\n\r\n""\r\ntail,wide,,\r\n',
     b'a,,a\r\na,,a\r\n\r\n""\r\ntail,wide,,\r\n'),
    ("\t", [["a", "", "a"], ["a", "", "a"], [], [""], ["tail", "wide", "", ""]],
     'a\t\ta\r\na\t\ta\r\n\r\n""\r\ntail\twide\t\t\r\n',
     b'a\t\ta\r\na\t\ta\r\n\r\n""\r\ntail\twide\t\t\r\n'),
    (",", [["=SUM(A1:A2)", "+1", "-1", "@cmd", "${name}", "file:///absent", "\\n"]],
     "=SUM(A1:A2),+1,-1,@cmd,${name},file:///absent,\\n\r\n",
     b"=SUM(A1:A2),+1,-1,@cmd,${name},file:///absent,\\n\r\n"),
])
def test_literal_text_and_octets(delimiter, rows, expected, octets):
    before = deepcopy(rows)
    for _ in range(2):
        actual = encoder.encode_rows(rows, delimiter=delimiter)
        assert actual == expected
        assert actual.encode("utf-8") == octets
        # Independent reader consumes the actual emitted bytes with newline
        # translation disabled. Its rows are compared to the authored fixture.
        with io.TextIOWrapper(io.BytesIO(actual.encode("utf-8")), encoding="utf-8", newline="") as stream:
            assert list(csv.reader(stream, delimiter=delimiter, quotechar='"',
                                   doublequote=True, escapechar=None,
                                   quoting=csv.QUOTE_MINIMAL, strict=True)) == rows
    assert rows == before


class ListSubclass(list):
    pass


class StringSubclass(str):
    pass


class NoCoercion:
    def __str__(self):
        pytest.fail("CSV encoding coerced a cell")


@pytest.mark.parametrize("rows", [
    None, True, 1, 1.5, "rows", b"rows", (), {}, iter([]), ListSubclass(),
    [None], [("cell",)], [ListSubclass(["cell"])], [[StringSubclass("cell")]],
    [[1]], [[False]], [[None]], [[b"cell"]], [[{}]], [[[]]], [[NoCoercion()]],
    [["first"], ["later", 7]], [["first"], "later"],
])
def test_strict_shapes_and_later_members(rows):
    rejects("invalid_command", rows)


@pytest.mark.parametrize("delimiter", [None, False, 1, b",", StringSubclass(","),
                                         "", ";", "||", "\r", "\n", '"', "\x00", "\U0001f680"])
def test_invalid_delimiter_is_not_ignored_on_empty_table(delimiter):
    rejects("invalid_command", [], delimiter)


@pytest.mark.parametrize("rows,delimiter", [
    ([["\ud800"]], ","), ([["valid"], ["later", "\udfff"]], ","),
    ([["\ud800\udc00"]], ","), ([], "\ud800"), ([], "\udfff"),
])
def test_invalid_unicode_has_a_fixed_payload_free_error(rows, delimiter):
    rejects("invalid_utf8", rows, delimiter)


def test_inclusive_row_and_combined_cell_limits():
    assert encoder.encode_rows([[] for _ in range(1024)]) == "\r\n" * 1024
    rejects("size_limit", [[] for _ in range(1025)])
    assert encoder.encode_rows([[""] * 16384]) == "," * 16383 + "\r\n"
    assert encoder.encode_rows([[""] * 8192, [""] * 8192]) == ("," * 8191 + "\r\n") * 2
    rejects("size_limit", [[""] * 16385])
    rejects("size_limit", [[""] * 8192, [""] * 8193])


@pytest.mark.parametrize("delimiter,cell", [
    (",", "a" * 65505),
    ("\t", "a" * 65504),
    (",", "\U0001f680" * 16376 + "a"),
    (",", "\x00" * 10917 + "aaa"),
], ids=["comma-ascii", "tab-ascii", "astral", "nul-escaping"])
def test_combined_input_exact_byte_limit_and_one_over(delimiter, cell):
    rows = [[cell]]
    assert len(compact({"rows": rows, "delimiter": delimiter})) == 65536
    assert encoder.encode_rows(rows, delimiter=delimiter) == cell + "\r\n"
    assert len(compact({"rows": [[cell + "a"]], "delimiter": delimiter})) == 65537
    rejects("size_limit", [[cell + "a"]], delimiter)


@pytest.mark.parametrize("cell,expected", [
    ("a" * 65501 + ",", '"' + "a" * 65501 + ',"\r\n'),
    ('"' * 16375 + "aa", '"' + '""' * 16375 + 'aa"\r\n'),
    ("\x00" * 10916 + "aaaaa,", '"' + "\x00" * 10916 + 'aaaaa,"\r\n'),
    ("\U0001f680" * 16375 + "a,", '"' + "\U0001f680" * 16375 + 'a,"\r\n'),
], ids=["quoted-comma", "doubled-quotes", "nul-escaping", "astral"])
def test_exact_tagged_output_envelope_and_one_over(cell, expected):
    assert len(compact({"rows": [[cell + "a"]], "delimiter": ","})) <= 65536
    assert len(compact(text_value(expected))) == 65536
    actual = encoder.encode_rows([[cell]])
    assert actual == expected
    assert len(actual.encode("utf-8")) <= 65536
    rejects("size_limit", [[cell + "a"]])


@pytest.mark.parametrize("raw_bytes", [65536, 65537])
def test_raw_output_boundary_cannot_bypass_combined_input_or_value_envelope(raw_bytes):
    # With this dialect a valid request is larger than its raw output. The
    # tagged-Value budget can be reached first, as tested independently above.
    cell = "a" * (raw_bytes - 2)
    assert len((cell + "\r\n").encode("utf-8")) == raw_bytes
    assert len(compact({"rows": [[cell]], "delimiter": ","})) > 65536
    rejects("size_limit", [[cell]])


def test_all_validation_precedes_writer_and_uses_public_request_limits(monkeypatch):
    original_writer = csv.writer
    original_encode, original_decode = encoder.encode_json, encoder.decode_json
    boundaries = []
    writes = []

    def encode(value, *, limits):
        if type(value) is dict and "rows" in value:
            boundaries.append(("encode", deepcopy(value), limits))
        return original_encode(value, limits=limits)

    def decode(value, *, limits):
        result = original_decode(value, limits=limits)
        boundaries.append(("decode", deepcopy(result), limits))
        return result

    def writer(*args, **kwargs):
        writes.append(True)
        return original_writer(*args, **kwargs)

    monkeypatch.setattr(encoder, "encode_json", encode)
    monkeypatch.setattr(encoder, "decode_json", decode)
    monkeypatch.setattr(csv, "writer", writer)
    for rows, delimiter, error in [
        ([["valid"], ["private", 1]], ",", "invalid_command"),
        ([["valid"], ["private", "\ud800"]], ",", "invalid_utf8"),
        ([["valid"], ["a" * 65536]], ",", "size_limit"),
        ([], "\ud800", "invalid_utf8"), ([], ";", "invalid_command"),
    ]:
        rejects(error, rows, delimiter)
        assert writes == []
    boundaries.clear()
    rows = [["first"], ["last"]]
    assert encoder.encode_rows(rows, delimiter="\t") == "first\r\nlast\r\n"
    request = {"rows": rows, "delimiter": "\t"}
    assert boundaries == [("encode", request, Limits(65536, 16, 32768)),
                          ("decode", request, Limits(65536, 16, 32768))]
    assert len(writes) == 1


def test_writer_receives_detached_rows_and_does_not_change_global_csv_configuration(monkeypatch):
    original_writer = csv.writer
    rows = [["first"], ["last"]]
    limit, dialects = csv.field_size_limit(), csv.list_dialects()

    def writer(*args, **kwargs):
        # Mutate caller data after real serialization, before the real writer.
        rows[1][0] = "changed outside the detached request"
        rows.append(["new"])
        return original_writer(*args, **kwargs)

    monkeypatch.setattr(csv, "writer", writer)
    assert encoder.encode_rows(rows) == "first\r\nlast\r\n"
    assert csv.field_size_limit() == limit
    assert csv.list_dialects() == dialects


def test_expanded_output_stops_at_first_excess_record(monkeypatch):
    original_writer = csv.writer
    attempted = []
    row = ['"' * 1000]
    rows = [row.copy() for _ in range(30)]
    assert len(compact({"rows": rows, "delimiter": ","})) <= 65536
    literal_record = '"' + '""' * 1000 + '"\r\n'
    assert len(compact(text_value(literal_record * 16))) <= 65536
    assert len(compact(text_value(literal_record * 17))) > 65536

    class ObservedWriter:
        def __init__(self, stream, **dialect):
            self.writer = original_writer(stream, **dialect)

        def writerow(self, fields):
            attempted.append(None)
            return self.writer.writerow(fields)

    monkeypatch.setattr(csv, "writer", ObservedWriter)
    rejects("size_limit", rows)
    assert len(attempted) == 17


def test_execute_returns_fresh_detached_tagged_text():
    inputs = {"input": {"value": json_value([["one", "two"]]), "sources": []},
              "delimiter": {"value": text_value(","), "sources": []}}
    original = deepcopy(inputs)
    first = encoder.execute_encode(None, inputs)
    assert first == {"value": text_value("one,two\r\n")}
    first["value"]["value"] = "changed"
    assert encoder.execute_encode(None, inputs) == {"value": text_value("one,two\r\n")}
    assert inputs == original


def database_rows(runtime):
    """Read all canonical tables independently, including receipts and sources."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def module_code(runtime, root, module):
    """Publish installed, unmodified module bytes through real public commands."""
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "This suite requires the installed candidate wheel"
    path = Path(module.__file__).resolve()
    data = path.read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == text_value(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, text):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})


def definition_source(declaration):
    return {"kind": "definition", **declaration}


def state_source(node, revision):
    return {"kind": "state", "ref": node, "revision": revision}


def assert_capture(runtime, observation, expected):
    captures = [source for source in observation["sources"] if source["kind"] == "capture"]
    assert len(captures) == 1
    capture = captures[0]
    digest = hashlib.sha256(expected.encode("utf-8")).hexdigest()
    assert capture == {"kind": "capture", "ref": capture["ref"], "revision": digest,
                       "sha256": digest, "encoding": "utf-8"}
    assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
        "value": text_value(expected), "sources": captures}


@contextmanager
def encoder_calls(code):
    """Observe real retained executions without substituting a leaf or writer."""
    # Runtime shares compiled modules by digest/artifact across workspaces; the
    # first capture's object identity can therefore appear in later code frames.
    suffix = ":" + code["sha256"]
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        filename = frame.f_code.co_filename
        if (event == "call" and frame.f_code.co_name == "encode_rows"
                and filename.startswith("capture:") and filename.endswith(suffix)):
            calls.append(None)
        if previous is not None:
            previous(frame, event, arg)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def test_definition_is_detached_and_has_ordinary_consumer_schemas(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = module_code(runtime, root, encoder)
        before, original = database_rows(runtime), deepcopy(code)
        body = encoder.csv_encode_definition(code)
        assert database_rows(runtime) == before
        json_schema = library.node_definition(code, "decode_json")["ports"][-1]["type"]
        text_schema = text_definition(code)["ports"][0]["type"]
        assert body["ports"] == [
            {"id": "input", "direction": "in", "type": json_schema, "mode": "value", "cardinality": "one"},
            {"id": "delimiter", "direction": "in", "type": text_schema, "mode": "value", "cardinality": "one"},
            {"id": "run", "direction": "in", "type": {"type": "null"}, "mode": "action", "cardinality": "one"},
            {"id": "value", "direction": "out", "type": text_schema, "mode": "value", "cardinality": "one"}]
        assert body["ports"][-1]["type"] == library.node_definition(code, "encode_text")["ports"][0]["type"]
        assert body["ports"][-1]["type"] == text_definition(code, "join")["ports"][0]["type"]
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["defaults"] == {}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_encode"}}
        expected = deepcopy(body)
        body["ports"][1]["type"]["properties"].clear()
        body["implementation"]["code"]["source"].clear()
        body["state"]["initial"]["new"] = True
        assert code == original
        assert encoder.csv_encode_definition(code) == expected
        assert database_rows(runtime) == before
        leaf = put(runtime, expected)
        assert runtime.inspect(leaf["ref"])["body"] == expected
        assert occurrences(runtime) == 0


ORIGINAL_JSON = '[["name","note"],["Ada","line one\\r\\nline two"]]'
ORIGINAL_ROWS = [["name", "note"], ["Ada", "line one\r\nline two"]]
LATER_JSON = '[["name","note"],["Lin","say \\"hi\\""]]'


def composition(runtime, sink, delimiter):
    root = page(runtime)
    modules = {"encoder": encoder, "text": importlib.import_module("plaina.text"), "data": library}
    source_bytes = {Path(module.__file__).resolve(): Path(module.__file__).read_bytes()
                    for module in modules.values()}
    codes = {key: module_code(runtime, root, module) for key, module in modules.items()}
    before = database_rows(runtime)
    bodies = {"text": text_definition(codes["text"]),
              "decode": library.node_definition(codes["data"], "decode_json"),
              "encoder": encoder.csv_encode_definition(codes["encoder"]),
              "utf8": library.node_definition(codes["data"], "encode_text")}
    assert database_rows(runtime) == before
    declarations = {key: put(runtime, body) for key, body in bodies.items()}
    declarations["sink"] = file_sink(runtime, codes["data"])
    assert occurrences(runtime) == 0 and sink.read_bytes() == b""
    refs = edit(runtime, root, [
        add("text", declarations["text"], initial={"text": "unsent draft"}),
        add("decode", declarations["decode"]),
        add("encoder", declarations["encoder"], {"delimiter": text_value(delimiter)}),
        add("utf8", declarations["utf8"]),
        add("sink", declarations["sink"], {"sink": str(sink)}),
    ])["refs"]
    assert occurrences(runtime) == 0 and sink.read_bytes() == b""
    edit(runtime, root, [binding(("text", "value"), ("decode", "input")),
        binding(("decode", "value"), ("encoder", "input")),
        binding(("encoder", "value"), ("utf8", "input")),
        binding(("encoder", "value"), ("sink", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert occurrences(runtime) == 0 and sink.read_bytes() == b""
    set_text(runtime, refs["text"], ORIGINAL_JSON)
    assert occurrences(runtime) == 0 and sink.read_bytes() == b""
    assert {path: path.read_bytes() for path in source_bytes} == source_bytes
    # SQL readback binds the actual executed code to both source and artifact.
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        for name, code in codes.items():
            module_bytes = source_bytes[Path(modules[name].__file__).resolve()]
            assert db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                              (code["sha256"], code["artifact_sha256"])).fetchall() == [(module_bytes,)]
    return refs, declarations, codes, source_bytes


@pytest.mark.parametrize("delimiter,expected,octets,later,later_octets", [
    (",", 'name,note\r\nAda,"line one\r\nline two"\r\n',
     b'name,note\r\nAda,"line one\r\nline two"\r\n',
     'name,note\r\nLin,"say ""hi"""\r\n', b'name,note\r\nLin,"say ""hi"""\r\n'),
    ("\t", 'name\tnote\r\nAda\t"line one\r\nline two"\r\n',
     b'name\tnote\r\nAda\t"line one\r\nline two"\r\n',
     'name\tnote\r\nLin\t"say ""hi"""\r\n', b'name\tnote\r\nLin\t"say ""hi"""\r\n'),
])
def test_editable_composition_capture_publication_reopen_and_replay(
        tmp_path, delimiter, expected, octets, later, later_octets):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"")
    with open_workspace(workspace) as runtime:
        refs, declarations, codes, source_bytes = composition(runtime, sink, delimiter)
        state_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        before = database_rows(runtime)
        with encoder_calls(codes["encoder"]) as calls:
            for _ in range(3):
                assert runtime.evaluate({"node": refs["encoder"], "port": "value"})["value"] == text_value(expected)
                assert runtime.evaluate({"node": refs["utf8"], "port": "value"})["value"] == json_value(list(octets))
            assert len(calls) == 6
        assert database_rows(runtime) == before
        assert occurrences(runtime) == 0 and sink.read_bytes() == b""
        original_request = request(runtime, refs["encoder"], "retain-original")
        with encoder_calls(codes["encoder"]) as calls:
            receipt = runtime.invoke(original_request)
            assert len(calls) == 1
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        original = saved(runtime, receipt)
        assert original["value"] == text_value(expected)
        assert original["value"]["value"].encode("utf-8") == octets
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["outputs"] == {"value": original}
        assert evidence["definition"] == declarations["encoder"] and evidence["parent"] is None
        assert evidence["inputs"]["input"] == {"value": json_value(ORIGINAL_ROWS), "sources": [
            state_source(refs["text"], state_revision), definition_source(declarations["text"]),
            definition_source(declarations["decode"])]}
        assert_capture(runtime, evidence["inputs"]["delimiter"], delimiter)
        # Retained input maps use Runtime's canonical JSON key ordering.
        assert original["sources"] == (evidence["inputs"]["delimiter"]["sources"] +
            evidence["inputs"]["input"]["sources"] + [definition_source(declarations["encoder"])])
        closure = runtime.inspect(evidence["closure"])["body"]
        for name, module_key in (("text", "text"), ("decode", "data"), ("encoder", "encoder"), ("utf8", "data")):
            captured = closure["nodes"][refs[name]["object"]]
            body = runtime.inspect(declarations[name]["ref"])["body"]
            assert captured["definition"] == body
            assert captured["instance"]["definition"] == declarations[name]
            assert body["implementation"]["code"]["source"] == codes[module_key]["source"]
            assert body["implementation"]["code"]["sha256"] == codes[module_key]["sha256"]
            assert body["implementation"]["code"]["artifact_sha256"] == runtime.describe()["artifact_sha256"]
        assert occurrences(runtime) == 1 and sink.read_bytes() == b""
        sink_request = request(runtime, refs["sink"], "publish-once")
        sink_receipt = runtime.invoke(sink_request)
        assert sink_receipt["error"] is None
        sink_result = saved(runtime, sink_receipt)
        assert sink_result["value"] == text_value(expected)
        assert_capture(runtime, sink_result, expected)
        assert sink.read_bytes() == octets and occurrences(runtime) == 2
        set_text(runtime, refs["text"], LATER_JSON)
        later_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        assert later_revision != state_revision
        assert runtime.evaluate({"node": refs["encoder"], "port": "value"})["value"] == text_value(later)
        assert runtime.evaluate({"node": refs["utf8"], "port": "value"})["value"] == json_value(list(later_octets))
        later_request = request(runtime, refs["encoder"], "retain-later")
        later_receipt = runtime.invoke(later_request)
        assert later_receipt["error"] is None
        later_result = saved(runtime, later_receipt)
        assert later_result["value"] == text_value(later)
        assert state_source(refs["text"], later_revision) in later_result["sources"]
        assert occurrences(runtime) == 3 and sink.read_bytes() == octets
        before = database_rows(runtime)
        with encoder_calls(codes["encoder"]) as calls:
            assert saved(runtime, receipt) == original
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
            assert runtime.invoke(original_request) == receipt
            assert runtime.invoke(sink_request) == sink_receipt
            assert calls == []
        assert database_rows(runtime) == before
    with open_workspace(workspace) as runtime:
        assert database_rows(runtime) == before
        with encoder_calls(codes["encoder"]) as calls:
            for _ in range(3):
                assert saved(runtime, receipt) == original
                assert saved(runtime, later_receipt) == later_result
                assert saved(runtime, sink_receipt) == sink_result
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
                assert runtime.invoke(original_request) == receipt
                assert runtime.invoke(sink_request) == sink_receipt
            conflict = deepcopy(original_request)
            conflict["args"]["target"]["node"] = refs["sink"]
            assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
            assert calls == []
        assert database_rows(runtime) == before
        assert sink.read_bytes() == octets and occurrences(runtime) == 3
        assert {path: path.read_bytes() for path in source_bytes} == source_bytes
        assert runtime.evaluate({"node": refs["encoder"], "port": "value"})["value"] == text_value(later)
        # Returned observations cannot mutate retained SQLite evidence.
        changed = saved(runtime, receipt)
        changed["value"]["value"] = "changed caller result"
        changed["sources"].clear()
        assert saved(runtime, receipt) == original
        assert database_rows(runtime) == before


@pytest.mark.parametrize("settings,inputs,error", [
    ({}, {}, "missing_port"),
    ({"delimiter": text_value(",")}, {}, "missing_port"),
    ({"input": json_value([])}, {}, "missing_port"),
    ({"input": text_value("[]"), "delimiter": text_value(",")}, {}, "invalid_result"),
    ({"input": json_value([]), "delimiter": json_value(",")}, {}, "invalid_result"),
    ({}, {"input": text_value("[]"), "delimiter": text_value(",")}, "invalid_command"),
    ({}, {"input": json_value([]), "delimiter": json_value(",")}, "invalid_command"),
    ({}, {"input": {"value": []}, "delimiter": text_value(",")}, "invalid_command"),
])
def test_missing_and_wrong_tags_are_refused_before_admission(tmp_path, settings, inputs, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = module_code(runtime, root, encoder)
        declaration = put(runtime, encoder.csv_encode_definition(code))
        node = edit(runtime, root, [add("encoder", declaration, settings)])["refs"]["encoder"]
        with encoder_calls(code) as calls:
            receipt = runtime.invoke(request(runtime, node, "refused", inputs))
            assert calls == []
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == error
        assert occurrences(runtime) == 0


def test_transformation_failures_are_retained_and_corrected_at_same_producer(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"")
    failures = []
    with open_workspace(workspace) as runtime:
        refs, _, codes, _ = composition(runtime, sink, ",")
        for identity, document, rows, error in [
            ("not-rows", '{"private":"sentinel"}', {"private": "sentinel"}, "invalid_command"),
            ("later-cell", '[["ok"],["private",7]]', [["ok"], ["private", 7]], "invalid_command"),
            ("expanded", json.dumps([['"' * 17000]]), [['"' * 17000]], "size_limit"),
        ]:
            set_text(runtime, refs["text"], document)
            original_request = request(runtime, refs["encoder"], identity)
            with encoder_calls(codes["encoder"]) as calls:
                receipt = runtime.invoke(original_request)
                assert len(calls) == 1
            assert receipt["disposition"] == "accepted" and receipt["error"] is None
            evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert evidence["status"] == "failed" and evidence["outputs"] is None
            assert evidence["inputs"]["input"]["value"] == json_value(rows)
            expected_message = ("CSV encoding exceeds a resource limit" if error == "size_limit" else
                                "CSV encoding requires string rows and a comma or tab delimiter")
            assert evidence["error"] == {"code": error, "message": expected_message, "refs": [], "evidence": []}
            assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
            failures.append((original_request, receipt, evidence))
            assert sink.read_bytes() == b""
        assert occurrences(runtime) == 3
        set_text(runtime, refs["text"], ORIGINAL_JSON)
        success = runtime.invoke(request(runtime, refs["encoder"], "corrected"))
        assert success["error"] is None
        assert saved(runtime, success)["value"] == text_value('name,note\r\nAda,"line one\r\nline two"\r\n')
        assert occurrences(runtime) == 4 and sink.read_bytes() == b""
        before = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        assert database_rows(runtime) == before
        with encoder_calls(codes["encoder"]) as calls:
            for original_request, receipt, evidence in failures:
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
                assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
                assert runtime.invoke(original_request) == receipt
            assert calls == []
        assert database_rows(runtime) == before
        assert occurrences(runtime) == 4 and sink.read_bytes() == b""


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_source_digest_and_installed_artifact_validation_remain_real(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = module_code(runtime, root, encoder)
        code[field] = "0" * 64
        with encoder_calls(code) as calls:
            receipt = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {
                "body": encoder.csv_encode_definition(code)}})
            assert calls == []
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert occurrences(runtime) == 0


def test_documented_retained_composition(tmp_path, monkeypatch):
    document = Path(__file__).resolve().parents[1] / "docs" / "csv-encoding.md"
    example = document.read_text(encoding="utf-8").split("<!-- retained-csv-example -->")[1]
    example = example.split("```python\n", 1)[1].split("```", 1)[0]
    monkeypatch.chdir(tmp_path)
    exec(compile(example, str(document), "exec"), {})
