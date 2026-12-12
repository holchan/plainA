"""Strict boolean decisions as ordinary retained-source pure leaves."""

from plaina.api import ApiError, detached, validate_record, validate_schema

__all__ = ["all_values", "any_values", "negate", "logic_definition"]


def _boolean(value):
    if type(value) is not bool:
        raise ApiError("invalid_command", "Operand must be a built-in boolean")


def _values(values):
    if type(values) is not list:
        raise ApiError("invalid_command", "Operands must be a built-in list")
    if len(values) > 1024:
        raise ApiError("size_limit", "Boolean operand count exceeds 1024")
    # Validate the entire selection, including after a decisive false/true.
    for value in values:
        _boolean(value)


def all_values(values: list[bool]) -> bool:
    """Return AND over at most 1024 built-in booleans; empty AND is true."""
    _values(values)
    return all(values)


def any_values(values: list[bool]) -> bool:
    """Return OR over at most 1024 built-in booleans; empty OR is false."""
    _values(values)
    return any(values)


def negate(value: bool) -> bool:
    """Invert one built-in boolean without truthiness conversion."""
    _boolean(value)
    return not value


def _value_type():
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {"type": "boolean"}}}


def _operand(inputs, name, many=False):
    # Use the public strict codec and Observation validator at the leaf boundary
    # too. Runtime still owns resolution, provenance and its admission budgets.
    inputs = detached(inputs)
    if type(inputs) is not dict or set(inputs) != {name}:
        raise ApiError("invalid_command", "Logic inputs must match the declared ports")
    observation = inputs[name]
    validate_record("Observation", observation)
    schema = _value_type()
    if many:
        schema["properties"]["value"] = {"type": "array", "items": _value_type()}
    validate_schema(schema, observation["value"], "invalid_command")
    value = observation["value"]["value"]
    return [item["value"] for item in value] if many else value


def execute_all(context, inputs):
    return {"value": {"kind": "json", "value": all_values(_operand(inputs, "values", True))}}


def execute_any(context, inputs):
    return {"value": {"kind": "json", "value": any_values(_operand(inputs, "values", True))}}


def execute_not(context, inputs):
    return {"value": {"kind": "json", "value": negate(_operand(inputs, "input"))}}


def logic_definition(code: dict, operation: str) -> dict:
    """Select an entrypoint in a detached Code record, without source access.

    Supply a retained capture of this module, its digest and the installed host
    artifact identity. Runtime owns publication and source/artifact validation.
    """
    if type(operation) is not str or operation not in ("all", "any", "not"):
        raise ApiError("invalid_declaration", "Unsupported boolean operation")
    code = detached(code)
    code["entrypoint"] = "execute_" + operation
    return {
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "input" if operation == "not" else "values", "direction": "in",
             "mode": "value", "cardinality": "one" if operation == "not" else "many",
             "type": _value_type()},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": _value_type()},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }
