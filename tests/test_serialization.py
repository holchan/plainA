"""Independent wire fixtures and failure cases for the public codec boundary."""

import json
import math
from pathlib import Path
import sys
import tracemalloc

import pytest

# This independent leaf can be checked before the package owner's packaging slice lands.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from plaina.serialization import (  # noqa: E402
    Limits,
    SerializationError,
    decode_json,
    decode_text,
    encode_json,
    encode_text,
)


def rejects(code, operation, *args, **kwargs):
    with pytest.raises(SerializationError) as caught:
        operation(*args, **kwargs)
    assert caught.value.code == code
    assert str(caught.value) == code


@pytest.mark.parametrize(
    ("wire", "value"),
    [
        (b"null", None),
        (b"false", False),
        (b"true", True),
        (b"0", 0),
        (b"-27", -27),
        (b"9007199254740993", 9007199254740993),
        (b"1.25", 1.25),
        (b'""', ""),
        (b'"null"', "null"),
        (b"[]", []),
        (b"{}", {}),
        (b'{"text":"caf\xc3\xa9","lines":["a\\nb",null,false,2]}',
         {"text": "caf\u00e9", "lines": ["a\nb", None, False, 2]}),
        (b'{"rocket":"\xf0\x9f\x9a\x80","empty":""}',
         {"rocket": "\U0001f680", "empty": ""}),
    ],
)
def test_wire_fixtures_and_independent_round_trips(wire, value):
    encoded = encode_json(value)
    assert encoded == wire
    assert json.loads(encoded.decode("utf-8")) == value
    decoded = decode_json(wire)
    assert decoded == value
    assert type(decoded) is type(value)
    assert decode_json(json.dumps(value, ensure_ascii=True)) == value


def test_number_and_object_semantics():
    value = decode_json(' {"b": 1e2, "a": -0.0, "nested": {"absent": null}} \n')
    assert list(value) == ["b", "a", "nested"]
    assert value["b"] == 100.0
    assert type(value["b"]) is float
    assert math.copysign(1, value["a"]) == -1
    assert value["nested"] == {"absent": None}
    assert "missing" not in value["nested"]
    assert decode_json("1e-400") == 0.0


@pytest.mark.parametrize("text", ["", "null", " \r\n\t", "a\x00b", "caf\u00e9", "\U0001f680", "\ufeff"])
def test_text_preserves_content(text):
    expected = text.encode("utf-8")
    assert encode_text(text) == expected
    assert decode_text(expected) == text


def test_empty_text_is_distinct_from_empty_json_and_null():
    assert decode_text(b"") == ""
    assert decode_json(b'""') == ""
    assert decode_json(b"null") is None
    rejects("invalid_json", decode_json, b"")
    rejects("invalid_json", decode_json, b" \n")
    rejects("unsupported_type", encode_text, None)


@pytest.mark.parametrize("wire", [b"\xff", b"\xc0\xaf", b"\xe2\x82", b"\xed\xa0\x80", b"\xf4\x90\x80\x80"])
def test_invalid_utf8_is_not_replaced_or_ignored(wire):
    rejects("invalid_utf8", decode_text, wire)
    rejects("invalid_utf8", decode_json, b'"' + wire + b'"')


@pytest.mark.parametrize("surrogate", ["\ud800", "\udbff", "\udc00", "\udfff", "\ud83d\ude80"])
def test_python_surrogate_code_points_are_rejected(surrogate):
    rejects("invalid_unicode", encode_text, surrogate)
    rejects("invalid_unicode", encode_json, {"nested": [surrogate]})
    rejects("invalid_unicode", encode_json, {surrogate: "value"})
    rejects("invalid_unicode", decode_json, '"' + surrogate + '"')


@pytest.mark.parametrize("escape", [r"\ud800", r"\udfff", r"\ude80\ud83d", r"\ud800x", r"\ud800\ud800"])
@pytest.mark.parametrize("wrapper", ['"%s"', '[{"text":"%s"}]', '{"%s":0}', '{"outer":{"%s":[]}}'])
def test_escaped_nested_surrogates_are_rejected(escape, wrapper):
    wire = (wrapper % escape).encode("ascii")
    # Regression oracle: the standard decoder accepts these ASCII byte sequences.
    json.loads(wire)
    rejects("invalid_unicode", decode_json, wire)


def test_valid_escaped_pairs_and_literal_escape_text():
    wire = br'{"\ud83d\ude80":["\ud83d\ude80","\\ud800","[{}]\\\""]}'
    assert decode_json(wire) == {"\U0001f680": ["\U0001f680", r"\ud800", '[{}]\\"']}
    assert decode_json(br'"\u0000\ud7ff\ue000\uffff"') == "\x00\ud7ff\ue000\uffff"


@pytest.mark.parametrize("wire", [b"NaN", b"Infinity", b"-Infinity", b"1e400", b"-1e400", b'{"a":[1e400]}'])
def test_non_finite_decode(wire):
    rejects("non_finite_number", decode_json, wire)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_encode(value):
    rejects("non_finite_number", encode_json, [value])


@pytest.mark.parametrize("value", [(), (1, 2), {1, 2}, b"text", bytearray(b"text"), object(), complex(1, 2)])
def test_unsupported_values_are_not_coerced(value):
    rejects("unsupported_type", encode_json, {"nested": value})


def test_custom_types_and_keys_are_not_coerced():
    class CustomString(str):
        pass

    rejects("unsupported_type", encode_json, CustomString("text"))
    for key in (1, None, True, CustomString("key")):
        rejects("unsupported_key", encode_json, {key: "value"})
    for data in (None, 12, bytearray(b"null"), memoryview(b"null")):
        rejects("unsupported_type", decode_json, data)
    rejects("unsupported_type", decode_text, "text")


@pytest.mark.parametrize("wire", [b"nul", b"01", b"+1", b"1.", b"1e", b"[1,]", b'{"a":}', b"{}[]", b'"\x00"', br'"\x20"', br'"\uZZZZ"', b'"open', b"[}", b"\xef\xbb\xbfnull", b"\xff\xfen\x00u\x00l\x00l\x00"])
def test_malformed_documents_are_not_partial_success(wire):
    expected = "invalid_utf8" if wire.startswith(b"\xff") else "invalid_json"
    rejects(expected, decode_json, wire)


@pytest.mark.parametrize("wire", [b'{"a":1,"a":2}', br'{"a":1,"\u0061":2}', b'{"nested":{"a":null,"a":false}}'])
def test_duplicate_keys_are_rejected(wire):
    rejects("duplicate_key", decode_json, wire)


@pytest.mark.parametrize("value,wire", [("\u00e9", b'"\xc3\xa9"'), ("\U0001f680", b'"\xf0\x9f\x9a\x80"'), ("\x00", b'"\\u0000"'), ({"a": [False, None]}, b'{"a":[false,null]}')])
def test_actual_encoded_byte_limit_includes_escaping_and_syntax(value, wire):
    exact = Limits(max_bytes=len(wire))
    short = Limits(max_bytes=len(wire) - 1)
    assert encode_json(value, limits=exact) == wire
    assert decode_json(wire, limits=exact) == value
    assert decode_json(wire.decode("utf-8"), limits=exact) == value
    rejects("byte_limit", encode_json, value, limits=short)
    rejects("byte_limit", decode_json, wire, limits=short)
    rejects("byte_limit", decode_json, wire.decode("utf-8"), limits=short)


def test_text_byte_and_json_input_budgets():
    assert encode_text("\u00e9", limits=Limits(max_bytes=2)) == b"\xc3\xa9"
    rejects("byte_limit", encode_text, "\u00e9", limits=Limits(max_bytes=1))
    rejects("byte_limit", decode_text, b"\xc3\xa9", limits=Limits(max_bytes=1))
    rejects("byte_limit", decode_json, b" null ", limits=Limits(max_bytes=4))
    rejects("byte_limit", decode_json, br'"\u0061"', limits=Limits(max_bytes=3))
    zero = Limits(max_bytes=0)
    assert encode_text("", limits=zero) == b""
    assert decode_text(b"", limits=zero) == ""
    rejects("byte_limit", encode_json, None, limits=zero)


def test_depth_is_container_nesting_and_ignores_quoted_syntax():
    limits = Limits(max_depth=2)
    value = {"a": ["[[[", 1]}
    assert encode_json(value, limits=limits) == b'{"a":["[[[",1]}'
    assert decode_json(b'{"a":["[[[",1]}', limits=limits) == value
    rejects("depth_limit", encode_json, {"a": [[]]}, limits=limits)
    rejects("depth_limit", decode_json, b'{"a":[[]]}', limits=limits)
    assert decode_json(b"null", limits=Limits(max_depth=0)) is None
    rejects("depth_limit", decode_json, b"[]", limits=Limits(max_depth=0))
    rejects("depth_limit", encode_json, {}, limits=Limits(max_depth=0))


def test_deep_input_is_rejected_before_decoder_recursion():
    rejects("depth_limit", decode_json, b"[" * 10_000 + b"0" + b"]" * 10_000)
    wire = b"[" * 128 + b"0" + b"]" * 128
    value = decode_json(wire, limits=Limits(max_depth=128))
    assert encode_json(value, limits=Limits(max_depth=128)) == wire


def test_value_budget_counts_containers_keys_and_repeated_occurrences():
    # object + key + array + null + boolean = five occurrences.
    wire = b'{"a":[null,false]}'
    value = {"a": [None, False]}
    assert decode_json(wire, limits=Limits(max_values=5)) == value
    assert encode_json(value, limits=Limits(max_values=5)) == wire
    rejects("value_limit", decode_json, wire, limits=Limits(max_values=4))
    rejects("value_limit", encode_json, value, limits=Limits(max_values=4))
    rejects("value_limit", decode_json, b"null", limits=Limits(max_values=0))
    rejects("value_limit", encode_json, None, limits=Limits(max_values=0))
    shared = [1]
    assert encode_json([shared, shared], limits=Limits(max_values=5)) == b"[[1],[1]]"
    rejects("value_limit", encode_json, [shared, shared], limits=Limits(max_values=4))
    rejects("value_limit", decode_json, b"[" + b"0," * 20_000 + b"0]", limits=Limits(max_values=5))
    rejects("value_limit", encode_json, [0] * 20_000, limits=Limits(max_values=5))


def test_value_limit_rejects_before_allocating_large_decoded_tree():
    wire = b"[" + b"0," * 100_000 + b"0]"
    # Account for the required UTF-8 text copy, but not a 100,001-entry list.
    # Construct the fixture before measuring; no wall-clock speed assertion.
    tracemalloc.start()
    try:
        rejects("value_limit", decode_json, wire, limits=Limits(max_values=5))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < len(wire) * 2


def test_large_supported_integer_keeps_precision():
    wire = b"9" * 1000
    value = 10**1000 - 1
    assert decode_json(wire) == value
    assert encode_json(value) == wire


def test_cycles_fail_without_mutating_inputs():
    cyclic = []
    cyclic.append(cyclic)
    rejects("cyclic_value", encode_json, cyclic)
    assert cyclic[0] is cyclic
    mapping = {}
    mapping["self"] = mapping
    rejects("cyclic_value", encode_json, mapping)
    value = {"a": [1, None]}
    encode_json(value)
    assert value == {"a": [1, None]}


@pytest.mark.parametrize("kwargs", [{"max_bytes": -1}, {"max_values": -1}, {"max_depth": -1}, {"max_depth": 129}, {"max_bytes": True}, {"max_values": 1.5}, {"max_depth": None}])
def test_invalid_limits_are_visible(kwargs):
    rejects("invalid_limits", Limits, **kwargs)


def test_invalid_limit_object_and_large_integer_failures():
    for operation, argument in ((encode_json, None), (decode_json, b"null"), (encode_text, ""), (decode_text, b"")):
        rejects("invalid_limits", operation, argument, limits=None)
    rejects("byte_limit", encode_json, 10**10_000, limits=Limits(max_bytes=8))
    # Exercise the real interpreter conversion guard without changing global settings.
    digits = sys.get_int_max_str_digits()
    if digits:
        rejects("number_limit", decode_json, "1" * (digits + 1))
        rejects("number_limit", encode_json, 10**digits)


def test_errors_do_not_echo_payloads():
    marker = "private-example-value"
    for value in ('{"' + marker + '":', '{"' + marker + '": NaN}', '{"' + marker + '": "\\ud800"}'):
        with pytest.raises(SerializationError) as caught:
            decode_json(value)
        assert marker not in str(caught.value)
        assert marker not in repr(caught.value)
