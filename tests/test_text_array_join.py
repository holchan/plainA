"""Independent pure and retained-boundary checks for the single-array Text leaf."""

import pytest

from plaina.api import ApiError
from plaina import text
from plaina.text_array_join import array_join_definition, execute_join, join_array


def error_code(callable_, *args):
    with pytest.raises(ApiError) as raised:
        callable_(*args)
    return raised.value.error["code"]


@pytest.mark.parametrize("values,separator,expected", [
    (["Ada", "", "Lin", "Ada"], " | ", "Ada |  | Lin | Ada"),
    ([], ",", ""),
    ([""], ",", ""),
    (["", ""], "/", "/"),
    (["a\x00", "e\u0301", "\U0001f9ed"], "\r\n", "a\x00\r\ne\u0301\r\n\U0001f9ed"),
    (["$x", "${x}", "\\x"], "[|]", "$x[|]${x}[|]\\x"),
])
def test_join_array_literal_oracles(values, separator, expected):
    assert join_array(values, separator) == expected


@pytest.mark.parametrize("values,separator", [
    ("not-a-list", ","),
    (("a",), ","),
    (["ok", None], ","),
    (["ok", False], ","),
    (["ok", 3], ","),
    (["ok", {}], ","),
    (["ok", ["nested"]], ","),
    (["ok"], None),
    (["ok"], 1),
    (["ok"], object()),
    (["ok"], "\ud800"),
])
def test_join_array_rejects_malformed_or_invalid_text(values, separator):
    assert error_code(join_array, values, separator) in {"invalid_command", "invalid_utf8"}


def test_join_array_checks_later_members_and_bounds_before_joining():
    assert error_code(join_array, ["ok"] * 1025, ",") == "size_limit"
    assert join_array(["x"] * 1024, "") == "x" * 1024
    assert error_code(join_array, ["x"] * 1024, "xx" * 65536) == "size_limit"
    assert error_code(join_array, ["x" * 65536, "x"], "") == "size_limit"
    assert error_code(join_array, ["x"] * 1024, "x" * 64) == "size_limit"
    assert error_code(join_array, ["ok", "\ud800"], ",") == "invalid_utf8"


def test_tagged_output_escaping_budget_has_an_exact_boundary():
    # Empty members make the expanded output much larger than the detached
    # request, allowing the tagged-value envelope to be the limiting boundary.
    exact = ["x" * 38] + [""] * 1023
    one_over = ["x" * 39] + [""] * 1023
    result = join_array(exact, "x" * 64)
    assert len(result.encode("utf-8")) == 65510
    assert error_code(join_array, one_over, "x" * 64) == "size_limit"


def test_join_array_delegates_once_with_detached_values(monkeypatch):
    calls = []

    def observed(parts, separator):
        calls.append((parts, separator))
        return separator.join(parts)

    monkeypatch.setattr(text, "join", observed)
    values = ["Ada", "", "Lin"]
    assert join_array(values, " | ") == "Ada |  | Lin"
    assert len(calls) == 1
    assert calls[0] == (values, " | ")
    assert calls[0][0] is not values


def test_execute_join_requires_tagged_inputs_and_returns_text():
    inputs = {
        "input": {"value": {"kind": "json", "value": ["Ada", "Lin"]}, "sources": []},
        "separator": {"value": {"kind": "text", "value": " | "}, "sources": []},
    }
    assert execute_join(None, inputs) == {
        "value": {"kind": "text", "value": "Ada | Lin"}}
    assert error_code(execute_join, None, {}) == "invalid_command"
    assert error_code(execute_join, None, {"input": {"value": {"kind": "json", "value": "Ada"}, "sources": []},
                                           "separator": {"value": {"kind": "text", "value": ","}, "sources": []}}) == "invalid_command"


def test_definition_is_detached_and_declares_generic_json_input():
    code = {"source": {"workspace": "w", "object": "capture"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "old"}
    definition = array_join_definition(code)
    assert definition["implementation"]["code"]["entrypoint"] == "execute_join"
    assert definition["execution"] == {"behavior": "pure", "effects": []}
    assert definition["state"]["initial"] == {}
    assert [port["id"] for port in definition["ports"]] == ["input", "separator", "run", "value"]
    assert definition["ports"][0]["type"]["properties"]["value"] == {}
    code["source"]["object"] = "changed"
    assert definition["implementation"]["code"]["source"]["object"] == "capture"
