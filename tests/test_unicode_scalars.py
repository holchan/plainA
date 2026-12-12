"""Literal scalar oracles and installed retained-node persistence boundaries."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import sqlite3
import sys

import pytest

from plaina import unicode_scalars as scalars
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_runtime import EMPTY_STATE, JSON, TEXT, add, binding, command, edit, page, port, put, saved


MESSAGE = "A\U0001f9ede\u0301\r\n"
VALUES = [65, 129517, 101, 769, 13, 10]


def tagged(value, kind="json"):
    return {"kind": kind, "value": value}


def observations(value, kind="json", sources=None):
    return {"input": {"value": tagged(value, kind), "sources": sources or []}}


def assert_error(call, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.error == {"code": code, "message": {
        "invalid_command": "Unicode scalars require strict Text or an array of scalar integers",
        "invalid_utf8": "Unicode scalars require strict Unicode",
        "size_limit": "Unicode scalars exceed resource limits",
    }[code], "refs": [], "evidence": []}


def wire_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


@pytest.mark.parametrize("text,expected", [
    ("", []), (MESSAGE, VALUES), ("\0\ufeff\U0010ffff", [0, 65279, 1114111]),
    ("\ud7ff\ue000", [55295, 57344]), ("\u00e9e\u0301", [233, 101, 769]),
])
def test_literal_scalar_sequences_in_both_directions(text, expected):
    assert scalars.text_to_scalars(text) == expected
    assert scalars.scalars_to_text(expected) == text
    assert scalars.execute_encode(None, observations(text, "text")) == {"value": tagged(expected)}
    assert scalars.execute_decode(None, observations(expected)) == {"value": tagged(text, "text")}


class StringSubclass(str):
    pass


class ListSubclass(list):
    pass


class IntSubclass(int):
    pass


def test_builtin_types_and_invalid_later_members_are_atomic(monkeypatch):
    class NoCoercion:
        def __int__(self):
            raise AssertionError("Scalar conversion must not coerce")

        def __str__(self):
            raise AssertionError("Scalar conversion must not coerce")

    for value in (None, False, 65, 65.0, b"private", [], {}, StringSubclass("A"), NoCoercion()):
        assert_error(lambda: scalars.text_to_scalars(value))
    for value in (None, "A", (), {}, ListSubclass([65])):
        assert_error(lambda: scalars.scalars_to_text(value))
    invalid = [True, 65.0, IntSubclass(65), -1, 55296, 57343, 1114112,
               10 ** 5000, None, "private", {}, [], NoCoercion()]

    def no_construction(value):
        raise AssertionError("Validate all members before constructing any text")

    with monkeypatch.context() as patch:
        patch.setattr(scalars, "chr", no_construction, raising=False)
        for later in invalid:
            values = [65, later]
            assert_error(lambda: scalars.scalars_to_text(values))
            assert_error(lambda: scalars.execute_decode(None, observations(values)))
            assert values[0] == 65 and values[1] is later
    assert scalars.scalars_to_text([65, 129517]) == "A\U0001f9ed"


def test_invalid_unicode_is_not_normalized_or_silently_discarded():
    for text in ("private\ud800", "\udfff", "\ud83e\udded"):
        assert_error(lambda: scalars.text_to_scalars(text), "invalid_utf8")
        assert_error(lambda: scalars.execute_encode(None, observations(text, "text")), "invalid_utf8")
    # Invalid discarded data in a wrong-family operand is still validated.
    assert_error(lambda: scalars.scalars_to_text({"unused": "private\ud800"}), "invalid_utf8")
    assert_error(lambda: scalars.text_to_scalars({"unused": "private\ud800"}), "invalid_utf8")


def test_scalar_count_and_complete_request_byte_value_depth_budgets():
    assert scalars.text_to_scalars("\U0010ffff" * 4096) == [1114111] * 4096
    assert scalars.scalars_to_text([0] * 4096) == "\0" * 4096
    assert scalars.execute_decode(None, observations([1114111] * 4096)) == {
        "value": tagged("\U0010ffff" * 4096, "text")}
    for call in (lambda: scalars.text_to_scalars("a" * 4097),
                 lambda: scalars.scalars_to_text([0] * 4097)):
        assert_error(call, "size_limit")
    # Scalar count caps valid envelopes below 64 KiB. Wrong-family operands
    # still exercise the full envelope's byte/value/depth budgets before refusal.
    operand = {"opaque": ""}
    envelope = {"input": tagged(operand)}
    operand["opaque"] = "x" * (65536 - wire_size(envelope))
    assert wire_size(envelope) == 65536
    assert_error(lambda: scalars.scalars_to_text(operand))
    assert_error(lambda: scalars.execute_decode(None, observations(operand)))
    operand["opaque"] += "x"
    assert wire_size(envelope) == 65537
    assert_error(lambda: scalars.scalars_to_text(operand), "size_limit")
    assert_error(lambda: scalars.execute_decode(None, observations(operand)), "size_limit")
    # Root, input key, tagged object, its keys/kind, outer/inner lists = 8.
    assert_error(lambda: scalars.scalars_to_text([[0] * 16376]))
    assert_error(lambda: scalars.scalars_to_text([[0] * 16377]), "size_limit")
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert_error(lambda: scalars.scalars_to_text(nested))
    assert_error(lambda: scalars.scalars_to_text([nested]), "size_limit")
    # Invalid contents beyond the selected data are neither ignored nor repaired.
    assert_error(lambda: scalars.text_to_scalars({"overwritten": "\0" * 11000}), "size_limit")


def test_observation_sources_are_validated_under_unchanged_runtime_bounds():
    source = {"kind": "state", "ref": {"workspace": "opaque", "object": "not-resolved"},
              "revision": "r"}
    supplied = observations(VALUES, sources=[source])
    before = deepcopy(supplied)
    assert scalars.execute_decode(None, supplied) == {"value": tagged(MESSAGE, "text")}
    assert supplied == before
    # Source metadata uses Runtime's 1 MiB boundary, not the leaf's 64 KiB budget.
    source["revision"] = "r" * 70000
    assert scalars.execute_decode(None, observations([], sources=[source])) == {"value": tagged("", "text")}
    source["revision"] = ""
    supplied = observations([], sources=[source])
    source["revision"] = "r" * (1048576 - wire_size(supplied))
    assert wire_size(supplied) == 1048576
    assert scalars.execute_decode(None, supplied) == {"value": tagged("", "text")}
    source["revision"] += "r"
    assert_error(lambda: scalars.execute_decode(None, supplied), "size_limit")
    source["revision"] = "r" * 1048576
    assert_error(lambda: scalars.execute_decode(None, observations([], sources=[source])), "size_limit")
    for bad in ({**before["input"]["sources"][0], "revision": "private\ud800"},
                {"kind": "state", "ref": {"workspace": "x", "object": "x"}},
                {**before["input"]["sources"][0], "extra": "private"}):
        assert_error(lambda: scalars.execute_decode(None, observations([], sources=[bad])),
                     "invalid_utf8" if "\ud800" in bad.get("revision", "") else "invalid_command")
    inputs = observations([])
    inputs["input"]["sources"] = ListSubclass()
    assert_error(lambda: scalars.execute_decode(None, inputs))


def test_malformed_abi_and_mutation_isolation():
    invalid = [{}, {"other": {}}, {"input": tagged([])}, observations([], "text"),
               observations("A", "json")]
    for inputs in invalid:
        assert_error(lambda: scalars.execute_encode(None, inputs))
        assert_error(lambda: scalars.execute_decode(None, inputs))
    for mutation in (lambda x: x["input"].update(extra=True),
                     lambda x: x["input"]["value"].update(extra="private\ud800")):
        inputs = observations([])
        mutation(inputs)
        assert_error(lambda: scalars.execute_decode(None, inputs),
                     "invalid_utf8" if "extra" in inputs["input"]["value"] else "invalid_command")
    inputs = observations(MESSAGE, "text")
    first = scalars.execute_encode(None, inputs)
    first["value"]["value"].append(0)
    assert scalars.execute_encode(None, inputs) == {"value": tagged(VALUES)}
    inputs = observations(VALUES.copy())
    result = scalars.execute_decode(None, inputs)
    inputs["input"]["value"]["value"].clear()
    assert result == {"value": tagged(MESSAGE, "text")}


def test_declarations_are_detached_and_use_exact_existing_schemas():
    code = {"source": {"workspace": "opaque", "object": "unread"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    before = deepcopy(code)
    for operation, incoming, outgoing in (("encode", TEXT, JSON), ("decode", JSON, TEXT)):
        body = scalars.scalar_definition(code, operation)
        assert body == {"ports": [port("input", "in", incoming), port("run", "in", action=True),
                                  port("value", schema=outgoing)],
                        "defaults": {}, "state": EMPTY_STATE,
                        "execution": {"behavior": "pure", "effects": []},
                        "implementation": {"kind": "python", "code": {
                            **code, "entrypoint": "execute_" + operation}}}
        body["implementation"]["code"]["source"].clear()
        body["ports"][0]["type"].clear()
    assert code == before
    for operation in (None, [], "Encode", StringSubclass("encode")):
        with pytest.raises(ApiError) as caught:
            scalars.scalar_definition(code, operation)
        assert caught.value.error["code"] == "invalid_declaration"


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def publish(runtime, root, name):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Test against an isolated installed wheel"
    source = Path(importlib.import_module(name).__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src" / Path(*name.split(".")).with_suffix(".py")
    assert source != candidate.resolve()
    data = source.read_bytes()
    assert data == candidate.read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"), "text")
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def correct(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})
    return runtime.inspect(node)["body"]["state_revision"]


@contextmanager
def scalar_calls():
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name in {"execute_encode", "execute_decode"}:
            if frame.f_code.co_filename.startswith("capture:"):
                calls.append(frame.f_code.co_name)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def graph(runtime):
    root = page(runtime)
    scalar_code = publish(runtime, root, "plaina.unicode_scalars")
    text_code = publish(runtime, root, "plaina.text")
    library_code = publish(runtime, root, "plaina.node_library")
    defs = {"text": put(runtime, text_definition(text_code)),
            "join": put(runtime, text_definition(text_code, "join")),
            **{op: put(runtime, scalars.scalar_definition(scalar_code, op)) for op in ("encode", "decode")},
            **{op: put(runtime, node_definition(library_code, op))
               for op in ("select", "encode_json", "decode_json")}}
    refs = edit(runtime, root, [add("text", defs["text"], initial={"text": "draft"}),
        add("encode", defs["encode"]), add("select", defs["select"], {"path": tagged([1])}),
        add("json", defs["encode_json"]), add("list", defs["text"], initial={"text": "[]"}),
        add("parse", defs["decode_json"]), add("decode", defs["decode"]),
        add("join", defs["join"], {"separator": ""})])["refs"]
    assert occurrences(runtime) == 0
    edit(runtime, root, [binding(("text", "value"), ("encode", "input")),
        binding(("encode", "value"), ("select", "input")),
        binding(("select", "value"), ("json", "input")),
        binding(("list", "value"), ("parse", "input")),
        binding(("parse", "value"), ("decode", "input")),
        binding(("decode", "value"), ("join", "parts"))])
    assert occurrences(runtime) == 0
    return root, refs, defs, scalar_code


def test_installed_compositions_retain_original_revisions_and_replay_without_evaluation(tmp_path):
    workspace = tmp_path / "workspace"
    retained = []
    corrected = []
    with open_workspace(workspace) as runtime:
        root, refs, defs, code = graph(runtime)
        text_revision = correct(runtime, refs["text"], MESSAGE)
        list_revision = correct(runtime, refs["list"], "[65,129517,101,769,13,10]")
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == tagged(VALUES)
        assert runtime.evaluate({"node": refs["json"], "port": "value"})["value"] == tagged("129517", "text")
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == tagged(MESSAGE, "text")
        assert rows(runtime) == before and occurrences(runtime) == 0
        for index, (op, producer, revision, incoming, outgoing) in enumerate((
            ("encode", "text", text_revision, tagged(MESSAGE, "text"), tagged(VALUES)),
            ("decode", "list", list_revision, tagged(VALUES), tagged(MESSAGE, "text")),
        ), 1):
            original_request = request(runtime, refs[op], "retain-" + op)
            with scalar_calls() as calls:
                receipt = runtime.invoke(original_request)
            assert calls == ["execute_" + op]
            assert receipt["disposition"] == "accepted" and receipt["error"] is None
            assert occurrences(runtime) == index
            evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert evidence["status"] == "succeeded" and evidence["definition"] == defs[op]
            consumed = evidence["inputs"]["input"]
            assert consumed["value"] == incoming
            assert {"kind": "state", "ref": refs[producer], "revision": revision} in consumed["sources"]
            assert {"kind": "definition", **defs["text"]} in consumed["sources"]
            if op == "decode":
                assert consumed["sources"] == [{"kind": "state", "ref": refs[producer], "revision": revision},
                    {"kind": "definition", **defs["text"]}, {"kind": "definition", **defs["decode_json"]}]
            else:
                capture = consumed["sources"][-1]
                assert consumed["sources"][:-1] == [{"kind": "state", "ref": refs[producer], "revision": revision},
                                                       {"kind": "definition", **defs["text"]}]
                assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
                    "value": incoming, "sources": [capture]}
                assert capture["sha256"] == hashlib.sha256(b"A\xf0\x9f\xa7\xade\xcc\x81\r\n").hexdigest()
            closure = runtime.inspect(evidence["closure"])["body"]
            assert closure["nodes"][refs[op]["object"]]["definition"]["implementation"]["code"] == {
                **code, "entrypoint": "execute_" + op}
            producer = closure["nodes"][refs[producer]["object"]]
            assert producer["definition"] == runtime.inspect(defs["text"]["ref"])["body"]
            original = saved(runtime, receipt)
            assert original == {"value": outgoing, "sources": consumed["sources"] + [{"kind": "definition", **defs[op]}]}
            retained.append((original_request, receipt, evidence, original))
        correct(runtime, refs["text"], "Q")
        correct(runtime, refs["list"], "[0,65279,1114111]")
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == tagged([81])
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == tagged("\0\ufeff\U0010ffff", "text")
        assert rows(runtime) == before and occurrences(runtime) == 2
        for op, expected in (("encode", tagged([81])), ("decode", tagged("\0\ufeff\U0010ffff", "text"))):
            receipt = runtime.invoke(request(runtime, refs[op], "corrected-" + op))
            assert receipt["error"] is None and saved(runtime, receipt)["value"] == expected
            corrected.append((receipt, saved(runtime, receipt)))
        for _, receipt, evidence, original in retained:
            assert saved(runtime, receipt) == original
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        before = rows(runtime)
        with scalar_calls() as calls:
            for original_request, receipt, evidence, original in retained:
                returned = saved(runtime, receipt)
                assert returned == original
                returned["value"].clear()
                assert saved(runtime, receipt) == original
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
                assert runtime.invoke(original_request) == receipt
            for receipt, expected in corrected:
                assert saved(runtime, receipt) == expected
        assert calls == [] and rows(runtime) == before and occurrences(runtime) == 4


def test_admission_and_retained_failures_require_explicit_fresh_correction(tmp_path):
    workspace = tmp_path / "workspace"
    failures = []
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        code = publish(runtime, root, "plaina.unicode_scalars")
        for op in ("encode", "decode"):
            leaf = put(runtime, scalars.scalar_definition(code, op))
            node = edit(runtime, root, [add(op, leaf)])["refs"][op]
            for suffix, inputs, error in (("missing", {}, "missing_port"),
                ("family", {"input": tagged([], "json") if op == "encode" else tagged("A", "text")}, "invalid_command")):
                before = occurrences(runtime)
                with scalar_calls() as calls:
                    receipt = runtime.invoke(request(runtime, node, op + suffix, inputs))
                assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
                assert occurrences(runtime) == before and calls == []
            cases = [("x" * 4097, "size_limit"), ("\0" * 11000, "size_limit")] if op == "encode" else [
                ([65, 55296], "invalid_command"), ([65, 1114112], "invalid_command"),
                ([65, True], "invalid_command"), ([65, 65.0], "invalid_command"),
                ({"private": "x"}, "invalid_command"), ([0] * 4097, "size_limit"),
                ({"private": "x" * 65536}, "size_limit"), ([[0] * 16377], "size_limit")]
            kind = "text" if op == "encode" else "json"
            for index, (value, error) in enumerate(cases):
                failed_request = request(runtime, node, op + str(index), {"input": tagged(value, kind)})
                receipt = runtime.invoke(failed_request)
                assert receipt["disposition"] == "accepted" and receipt["error"] is None
                evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
                assert evidence["status"] == "failed" and evidence["outputs"] is None
                assert evidence["inputs"]["input"]["value"] == tagged(value, kind)
                assert evidence["error"]["code"] == error and "private" not in str(evidence["error"])
                assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
                failures.append((failed_request, receipt, evidence))
            good = MESSAGE if op == "encode" else VALUES
            success = command(runtime, "execution.submit", request(runtime, node, "unused", {
                "input": tagged(good, kind)})["args"], "corrected-" + op)
            expected = tagged(VALUES) if op == "encode" else tagged(MESSAGE, "text")
            assert saved(runtime, success)["value"] == expected
            maximum = "\U0010ffff" * 4096 if op == "encode" else [0] * 4096
            boundary = runtime.invoke(request(runtime, node, "maximum-" + op, {
                "input": tagged(maximum, kind)}))
            assert boundary["error"] is None
            expected = tagged([1114111] * 4096) if op == "encode" else tagged("\0" * 4096, "text")
            assert saved(runtime, boundary)["value"] == expected
    with open_workspace(workspace) as runtime:
        before = rows(runtime)
        with scalar_calls() as calls:
            for failed_request, receipt, evidence in failures:
                assert runtime.invoke(failed_request) == receipt
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert calls == [] and rows(runtime) == before


def test_source_and_artifact_refusals_do_not_publish_or_execute(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = publish(runtime, root, "plaina.unicode_scalars")
        for field, expected in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            bad = {**code, field: "0" * 64}
            receipt = runtime.invoke({"id": field, "op": "definition.put", "args": {
                "body": scalars.scalar_definition(bad, "encode")}})
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == expected
            assert occurrences(runtime) == 0
