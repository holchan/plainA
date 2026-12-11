"""Literal URL-safe oracles and real installed-wheel retained compositions.

Build the candidate with test_base64_nodes.py's script entrypoint, then put its
isolated target on PYTHONPATH before running both codec test modules.
"""

import hashlib
from pathlib import Path

import pytest

from plaina.api import ApiError, validate_record
import plaina.base64_nodes as codec
from plaina.definitions import text_definition
import plaina.node_library as library
from plaina.runtime import open_workspace

from test_base64_nodes import (
    IntSubclass, ListSubclass, StringSubclass, add, change_state, command,
    compact, connect, count_evaluations, definition_source, edit, evaluate, host,
    occurrence_rows, output_request, put, rejects, rows, sink, source_rows,
    submission, tagged,
)


@pytest.mark.parametrize("octets,text", [
    ([], ""), ([102], "Zg"), ([251], "-w"), ([255], "_w"), ([251, 255], "-_8"),
    ([102, 111], "Zm8"), ([102, 111, 111], "Zm9v"), ([0, 255, 16], "AP8Q"),
    ([0, 13, 10], "AA0K"),
])
def test_literal_vectors_and_detachment(octets, text):
    original = octets.copy()
    encoded = codec.encode_base64url(octets)
    decoded = codec.decode_base64url(text)
    assert type(encoded) is str and encoded == text
    assert set(encoded) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    assert type(decoded) is list and decoded == original
    assert all(type(item) is int for item in decoded)
    assert decoded is not octets
    decoded.append(17)
    assert octets == original


class Coercible:
    def __int__(self):
        pytest.fail("Octets must never be coerced")

    def __index__(self):
        pytest.fail("Octets must never be coerced")


@pytest.mark.parametrize("value", [
    None, False, 0, "private-payload", b"abc", bytearray(b"abc"), (1, 2),
    {0, 1}, iter([0, 1]), ListSubclass([0]), [False], [0, True], [0, IntSubclass(1)],
    [0, -1], [0, 256], [0, 1.0], [0, "private-payload"], [0, None],
    [0, []], [0, {"nested": "private-payload"}], [0, "\ud800"], [0, Coercible()],
    [0] * 16384 + [True],
])
def test_encode_rejects_types_and_complete_later_suffix(value):
    rejects(codec.encode_base64url, value)


@pytest.mark.parametrize("value", [
    None, [], b"Zg", StringSubclass("Zg"), "Zh", "Zm9", "A", "AAAAA",
    "Zg=", "Zg==", "-w==", "_w==", "=", "====", "+w", "/w", "+_8", "-/8",
    " Zg", "Zg ", "Zg\n", "Zg\r\n", "Z g", "Zg\t", "Zg\x00", "Zg{}", "Zg[]",
    "Zg.private-payload", "data:application/octet-stream;base64,Zg", "é", "\ud800", "Zg\udfff",
])
def test_decode_refuses_noncanonical_complete_documents(value):
    rejects(codec.decode_base64url, value)


def test_fixed_payload_free_errors_and_standard_policy_remains_strict():
    messages = []
    for value in ("Zh", "private-payload!", "Zg==", "+w"):
        with pytest.raises(ApiError) as caught:
            codec.decode_base64url(value)
        messages.append(caught.value.error)
    assert all(error == messages[0] for error in messages)
    assert messages[0] == {"code": "invalid_command",
        "message": "Base64url requires canonical unpadded URL-safe text or integer octets",
        "refs": [], "evidence": []}
    assert codec.encode_base64([251, 255]) == "+/8="
    assert codec.decode_base64("+/8=") == [251, 255]
    for text in ("Zg", "-w", "_w", "-_8"):
        rejects(codec.decode_base64, text)


def test_exact_inclusive_raw_and_compact_payload_limits():
    zeroes = [0] * 16384
    assert codec.encode_base64url(zeroes) == "A" * 21846
    assert codec.decode_base64url("A" * 21846) == zeroes
    rejects(codec.encode_base64url, zeroes + [0], "size_limit", "raw octet count")
    rejects(codec.decode_base64url, "A" * 21847, "size_limit", "raw octet count")
    exact = [255] * 16383 + [10]
    assert len(compact(exact)) == 65536
    assert codec.encode_base64url(exact) == "_" * 21844 + "Cg"
    assert codec.decode_base64url("_" * 21844 + "Cg") == exact
    excessive = [255] * 16383 + [100]
    assert len(compact(excessive)) == 65537
    rejects(codec.encode_base64url, excessive, "size_limit", "compact JSON")
    rejects(codec.decode_base64url, "_" * 21844 + "ZA", "size_limit", "compact JSON")
    # 65534 ASCII characters plus the JSON quotes exactly meet the text budget.
    rejects(codec.decode_base64url, "A" * 65534, "size_limit", "raw octet count")
    rejects(codec.decode_base64url, "A" * 65535, "size_limit", "compact JSON")
    rejects(codec.decode_base64url, "A" * 65536, "size_limit", "compact JSON")
    rejects(codec.decode_base64url, "A" * 65537, "size_limit", "UTF-8 bytes")


def observation(kind, value):
    return {"input": {"value": tagged(kind, value), "sources": []}}


def test_leaf_validates_complete_tagged_result_and_detaches():
    # The complete tagged JSON result has 24 bytes beyond its array payload.
    exact = [255] * 16371 + [0] * 12 + [10]
    value = tagged("json", exact)
    assert len(compact(value)) == 65536
    text = "_" * 21828 + "AAAAAAAAAAAAAAAACg"
    result = codec.execute_decode_urlsafe(None, observation("text", text))
    assert result == {"value": value}
    validate_record("Value", result["value"])
    result["value"]["value"][0] = 0
    assert codec.execute_decode_urlsafe(None, observation("text", text)) == {"value": value}
    # Changing ten to one hundred adds exactly one byte to the complete tag.
    over_text = "_" * 21828 + "AAAAAAAAAAAAAAAAZA"
    assert len(compact(tagged("json", [255] * 16371 + [0] * 12 + [100]))) == 65537
    rejects(lambda supplied: codec.execute_decode_urlsafe(None, observation("text", supplied)),
            over_text, "size_limit", "compact JSON")
    assert codec.execute_encode_urlsafe(None, observation("json", [251, 255])) == {
        "value": tagged("text", "-_8")}


@pytest.mark.parametrize("inputs", [
    {}, {"input": {}}, observation("json", [0, True]), observation("text", "private-payload"),
    {"input": {"value": tagged("json", [0]), "sources": [], "extra": "private-payload"}},
    {**observation("json", [0]), "extra": {}},
])
def test_leaf_refuses_malformed_observations(inputs):
    rejects(lambda value: codec.execute_encode_urlsafe(None, value), inputs)


@pytest.mark.parametrize("operation,standard", [("encode_urlsafe", "encode"), ("decode_urlsafe", "decode")])
def test_factory_uses_existing_schemas_and_pure_empty_state(operation, standard, monkeypatch):
    code = {"source": {"workspace": "not-opened", "object": "not-read"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    expected = codec.base64_definition(code, standard)
    expected["implementation"]["code"]["entrypoint"] = "execute_" + operation
    with monkeypatch.context() as guard:
        guard.setattr(Path, "read_bytes", lambda *args: pytest.fail("Factory must not read source"))
        body = codec.base64_definition(code, operation)
    assert body == expected
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert code["source"]["object"] == "not-read"
    assert codec.base64_definition(code, operation) == expected


@pytest.mark.parametrize("operation", ["base64url", "encode_base64url", "decode_base64url", StringSubclass("encode_urlsafe")])
def test_factory_refuses_implicit_policies(operation):
    rejects(lambda value: codec.base64_definition({}, value), operation, "invalid_declaration")


@pytest.mark.parametrize("operation,initial,changed,first,second", [
    ("decode_urlsafe", "Zg", "Zm8", [102], [102, 111]),
    ("encode_urlsafe", "f", "fo", "Zg", "Zm8"),
])
def test_installed_editable_composition_retains_originals_and_reopens(
        host, tmp_path, monkeypatch, operation, initial, changed, first, second):
    runtime, root, codes = host
    path = runtime.workspace.path
    sentinel = tmp_path / "effect"
    sentinel.write_bytes(b"unchanged")
    definitions = {"text": put(runtime, text_definition(codes["text"])),
        "codec": put(runtime, codec.base64_definition(codes["codec"], operation)),
        "utf8": put(runtime, library.node_definition(codes["library"],
            "decode_text" if operation == "decode_urlsafe" else "encode_text")),
        "sink": sink(runtime, root, codes["codec"], sentinel)}
    chain = ["text", "codec", "utf8", "sink"] if operation == "decode_urlsafe" else ["text", "utf8", "codec", "sink"]
    refs = edit(runtime, root, [add(key, definition,
        {"path": str(sentinel)} if key == "sink" else None,
        {"text": initial} if key == "text" else None) for key, definition in definitions.items()] +
        [connect(a, b) for a, b in zip(chain, chain[1:])])
    assert occurrence_rows(runtime) == []
    before = rows(runtime)
    kind = "json" if operation == "decode_urlsafe" else "text"
    assert evaluate(runtime, refs["codec"])["value"] == tagged(kind, first)
    if operation == "decode_urlsafe":
        assert evaluate(runtime, refs["utf8"])["value"] == tagged("text", "f")
    assert rows(runtime) == before
    for name, code in codes.items():
        captured = runtime.read({"kind": "capture", "capture": code["source"]})
        assert hashlib.sha256(captured["value"]["value"].encode()).hexdigest() == code["sha256"]
    counts = count_evaluations(monkeypatch, runtime)
    args = submission(runtime, refs["codec"])
    receipt = command(runtime, "execution.submit", args, "original")
    saved = runtime.read(output_request(receipt))
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded" and saved["value"] == tagged(kind, first)
    sources = [{"kind": "state", "ref": refs["text"],
                "revision": runtime.inspect(refs["text"])["body"]["state_revision"]}]
    upstream = chain[:chain.index("codec")]
    sources += [definition_source(definitions[key]) for key in upstream]
    assert execution["inputs"]["input"]["sources"][:len(sources)] == sources
    if operation == "decode_urlsafe":
        assert execution["inputs"]["input"]["value"] == tagged("text", "Zg")
        capture_source, = execution["inputs"]["input"]["sources"][len(sources):]
        assert capture_source["sha256"] == hashlib.sha256(b"Zg").hexdigest()
    else:
        assert execution["inputs"] == {"input": {"value": tagged("json", [102]), "sources": sources}}
    assert saved["sources"] == execution["inputs"]["input"]["sources"] + [definition_source(definitions["codec"])]
    closure = runtime.inspect(execution["closure"])["body"]["nodes"]
    code_for = {"text": ("text", "plaina.text:text"), "codec": ("codec", "execute_" + operation),
                "utf8": ("library", "execute_decode_text" if operation == "decode_urlsafe" else "execute_encode_text")}
    for key, (module, entry) in code_for.items():
        assert closure[refs[key]["object"]]["definition"]["implementation"]["code"] == {**codes[module], "entrypoint": entry}
    assert closure[root["object"]]["definition"]["implementation"]["bindings"] == [
        connect(a, b)["binding"] for a, b in zip(chain, chain[1:])]
    change_state(runtime, refs["text"], {"text": changed})
    assert len(occurrence_rows(runtime)) == 1
    before = rows(runtime)
    assert evaluate(runtime, refs["codec"])["value"] == tagged(kind, second)
    assert rows(runtime) == before
    fresh = command(runtime, "execution.submit", args, "changed")
    fresh_saved = runtime.read(output_request(fresh))
    fresh_execution = runtime.inspect(fresh["refs"]["execution"])["body"]
    assert fresh_saved["value"] == tagged(kind, second)
    assert fresh_execution["inputs"]["input"]["sources"][0]["revision"] != sources[0]["revision"]
    counts.clear()
    before = rows(runtime)
    assert command(runtime, "execution.submit", args, "original") == receipt
    assert runtime.read(output_request(receipt)) == saved
    assert counts == [] and rows(runtime) == before
    runtime.close()
    with open_workspace(path) as reopened:
        counts = count_evaluations(monkeypatch, reopened)
        before = rows(reopened)
        for retained, output, body in ((receipt, saved, execution), (fresh, fresh_saved, fresh_execution)):
            assert reopened.read(output_request(retained)) == output
            assert reopened.inspect(retained["refs"]["execution"])["body"] == body
        assert command(reopened, "execution.submit", args, "original") == receipt
        assert counts == [] and rows(reopened) == before
        assert len(occurrence_rows(reopened)) == 2
    assert sentinel.read_bytes() == b"unchanged"


def test_invalid_token_retains_failure_until_fresh_explicit_command(host, monkeypatch):
    runtime, root, codes = host
    path = runtime.workspace.path
    text = put(runtime, text_definition(codes["text"]))
    decoder = put(runtime, codec.base64_definition(codes["codec"], "decode_urlsafe"))
    refs = edit(runtime, root, [add("text", text, state={"text": "Zh"}), add("decode", decoder), connect("text", "decode")])
    before = rows(runtime)
    assert evaluate(runtime, refs["decode"])["error"]["code"] == "invalid_command"
    assert rows(runtime) == before
    args = submission(runtime, refs["decode"])
    failed = command(runtime, "execution.submit", args, "invalid-token")
    body = runtime.inspect(failed["refs"]["execution"])["body"]
    assert body["status"] == "failed" and body["outputs"] is None
    assert body["error"]["code"] == "invalid_command"
    assert body["inputs"]["input"]["value"] == tagged("text", "Zh")
    assert runtime.read(output_request(failed))["error"]["code"] == "execution_unsuccessful"
    change_state(runtime, refs["text"], {"text": "Zg"})
    assert len(occurrence_rows(runtime)) == 1
    counts = count_evaluations(monkeypatch, runtime)
    assert command(runtime, "execution.submit", args, "invalid-token") == failed
    assert counts == []
    fresh = command(runtime, "execution.submit", args, "corrected-token")
    saved = runtime.read(output_request(fresh))
    assert saved["value"] == tagged("json", [102])
    runtime.close()
    with open_workspace(path) as reopened:
        assert reopened.inspect(failed["refs"]["execution"])["body"] == body
        assert reopened.read(output_request(failed))["error"]["code"] == "execution_unsuccessful"
        assert reopened.read(output_request(fresh)) == saved
        assert len(occurrence_rows(reopened)) == 2


@pytest.mark.parametrize("operation,settings,error", [
    ("encode_urlsafe", {}, "missing_port"), ("decode_urlsafe", {}, "missing_port"),
    ("encode_urlsafe", {"input": tagged("text", "private-payload")}, "invalid_result"),
    ("decode_urlsafe", {"input": tagged("json", [0])}, "invalid_result"),
    ("encode_urlsafe", {"input": tagged("json", [0, True])}, "invalid_result"),
    ("encode_urlsafe", {"input": tagged("json", [0, 256])}, "invalid_result"),
])
def test_real_admission_rejects_bad_tags_without_occurrences(host, operation, settings, error):
    runtime, root, codes = host
    definition = put(runtime, codec.base64_definition(codes["codec"], operation))
    node = edit(runtime, root, [add("target", definition, settings)])["target"]
    sources = source_rows(runtime)
    result = runtime.invoke({"id": "refused", "op": "execution.submit", "args": submission(runtime, node)})
    assert result["disposition"] == "rejected" and result["error"]["code"] == error
    assert result["refs"] == {} and "private-payload" not in str(result)
    assert occurrence_rows(runtime) == [] and source_rows(runtime) == sources


@pytest.mark.parametrize("operation", ["encode_urlsafe", "decode_urlsafe"])
@pytest.mark.parametrize("damage,error", [("digest", "integrity_error"), ("artifact", "invalid_version"), ("source", "capture_missing")])
def test_installed_source_digest_and_artifact_refusal(host, operation, damage, error):
    runtime, _, codes = host
    body = codec.base64_definition(codes["codec"], operation)
    put(runtime, body)
    if damage == "source":
        body["implementation"]["code"]["source"]["object"] = "absent-capture"
    else:
        body["implementation"]["code"]["sha256" if damage == "digest" else "artifact_sha256"] = "0" * 64
    sources = source_rows(runtime)
    result = runtime.invoke({"id": "refused-code", "op": "definition.put", "args": {"body": body}})
    assert result["error"]["code"] == error and result["refs"] == {}
    assert occurrence_rows(runtime) == [] and source_rows(runtime) == sources
