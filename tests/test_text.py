from collections import defaultdict
from collections.abc import Mapping
from types import MappingProxyType

import pytest

from plaina.text import join, template, text


def test_text_preserves_exact_code_points_and_whitespace():
    value = " \t\r\nCafé / Cafe\u0301 / 東京 / 🧩\x00\n "
    assert text(value) == " \t\r\nCafé / Cafe\u0301 / 東京 / 🧩\x00\n "
    assert text(value) is value
    assert text() == ""


@pytest.mark.parametrize("value", [None, 12, b"text", ["text"], lambda: "text"])
def test_text_rejects_implicit_conversion_or_resolution(value):
    with pytest.raises(TypeError, match="value must be a string"):
        text(value)


def test_join_preserves_order_duplicates_empty_values_and_inputs():
    parts = ["東京", "", " café\r\n", "東京"]
    assert join(parts, "🧩") == "東京🧩🧩 café\r\n🧩東京"
    assert parts == ["東京", "", " café\r\n", "東京"]
    assert join(()) == ""
    assert join(("", ""), "/") == "/"
    assert join(("x",)) == "x"


def test_join_handles_many_chunks_without_losing_boundaries():
    parts = ["α", "", "β\n"] * 10_000
    result = join(parts, "|")
    assert result == "α||β\n|" * 9_999 + "α||β\n"
    assert len(parts) == 30_000


@pytest.mark.parametrize("parts", ["ab", b"ab", bytearray(b"ab"), {"a", "b"}, {"a": "b"}, None])
def test_join_rejects_ambiguous_or_unordered_containers(parts):
    with pytest.raises(TypeError, match="ordered sequence"):
        join(parts)


def test_join_rejects_iterator_before_consuming_it():
    parts = iter(["a", "b"])
    with pytest.raises(TypeError, match="ordered sequence"):
        join(parts)
    assert next(parts) == "a"


@pytest.mark.parametrize("parts", [["valid", None], [1], [b"bytes"], [lambda: "value"]])
def test_join_rejects_non_text_elements(parts):
    with pytest.raises(TypeError, match=r"parts\[\d+\] must be a string"):
        join(parts)


@pytest.mark.parametrize("separator", [None, 0, b"\n"])
def test_join_validates_separator_even_for_empty_input(separator):
    with pytest.raises(TypeError, match="separator must be a string"):
        join([], separator)


def test_template_substitutes_once_preserving_text_and_mapping():
    values = {"body": " Cafe\u0301\r\n東京 ${other} ", "other": "unused", "Name": "α"}
    assert template("$$${Name}:\n${body}|$Name", MappingProxyType(values)) == (
        "$α:\n Cafe\u0301\r\n東京 ${other} |α"
    )
    assert values == {"body": " Cafe\u0301\r\n東京 ${other} ", "other": "unused", "Name": "α"}
    assert template("", {}) == ""
    assert template("${empty}$$", {"empty": ""}) == "$"
    assert template("{literal braces}", {}) == "{literal braces}"


@pytest.mark.parametrize("pattern", ["$", "${name", "${a.b}", "$9", "${}"])
def test_template_rejects_malformed_placeholders(pattern):
    with pytest.raises(ValueError, match="invalid placeholder"):
        template(pattern, {"name": "value"})


def test_template_rejects_missing_and_case_mismatched_names():
    with pytest.raises(ValueError, match="missing template value"):
        template("$name", {"Name": "value"})


@pytest.mark.parametrize("factory", [str, int])
@pytest.mark.parametrize("read_only", [False, True])
def test_template_rejects_missing_default_names_without_fallback_or_mutation(factory, read_only):
    calls = []

    def default():
        calls.append("called")
        return factory()

    backing = defaultdict(default, {"body": "café / 東京"})
    values = MappingProxyType(backing) if read_only else backing
    with pytest.raises(ValueError, match="missing template value"):
        template("Request: ${absent}", values)
    assert calls == []
    assert dict(backing) == {"body": "café / 東京"}
    assert template("Request: ${body}", values) == "Request: café / 東京"
    assert calls == []
    assert dict(backing) == {"body": "café / 東京"}


def test_template_uses_enumerated_values_without_unvalidated_dynamic_lookup():
    class Unvalidated:
        def __str__(self):
            pytest.fail("unvalidated lookup result must not be coerced")

    class DynamicValues(Mapping):
        def __init__(self):
            self.lookups = []

        def __iter__(self):
            return iter(("body",))

        def __len__(self):
            return 1

        def items(self):
            return (("body", "validated 東京"),)

        def __getitem__(self, name):
            self.lookups.append(name)
            return Unvalidated()

    values = DynamicValues()
    with pytest.raises(ValueError, match="missing template value"):
        template("Request: ${absent}", values)
    assert values.lookups == []
    assert template("Request: ${body}", values) == "Request: validated 東京"
    assert values.lookups == []


@pytest.mark.parametrize("name", ["", "9name", "a.b", "a b", "café"])
def test_template_rejects_invalid_names_even_if_unused(name):
    with pytest.raises(ValueError, match="ASCII identifiers"):
        template("literal", {name: "value"})


@pytest.mark.parametrize(
    ("pattern", "values"),
    [(None, {}), (b"$name", {}), ("literal", None), ("literal", [("a", "b")]),
     ("literal", {1: "value"}), ("literal", {"unused": 1})],
)
def test_template_rejects_wrong_parameter_types(pattern, values):
    with pytest.raises(TypeError):
        template(pattern, values)


def test_composed_requests_are_independent_and_use_current_arguments():
    original = template("Review:\n$body", {"body": join((text("A"), text("B")), "\n")})
    changed = template("Review:\n$body", {"body": join((text("new A"), text("B")), "\n")})
    assert original == "Review:\nA\nB"
    assert changed == "Review:\nnew A\nB"
