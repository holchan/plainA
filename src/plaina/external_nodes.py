"""Ordinary captured Python leaves for injected external operation capabilities."""

from plaina.api import ApiError, detached, validate_record
from plaina.external_operations import ExternalOperation


def _json(schema):
    """Wrap a schema without changing the root for any local references."""
    value_schema = detached(schema)
    _rebase_schema_refs(value_schema)
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "$defs": {"value_schema": value_schema},
            "properties": {"kind": {"const": "json"},
                           "value": {"$ref": "#/$defs/value_schema"}}}


def _rebase_schema_refs(schema):
    """Move local references under the tagged Value envelope's $defs."""
    if type(schema) is bool:
        return
    if type(schema) is not dict:
        return
    reference = schema.get("$ref")
    if type(reference) is str and reference.startswith("#/"):
        schema["$ref"] = "#/$defs/value_schema/" + reference[2:]
    for keyword in ("properties", "$defs"):
        for child in schema.get(keyword, {}).values():
            _rebase_schema_refs(child)
    for keyword in ("items", "additionalProperties", "not", "if", "then", "else"):
        if keyword in schema:
            _rebase_schema_refs(schema[keyword])
    for keyword in ("oneOf", "anyOf", "allOf"):
        for child in schema.get(keyword, []):
            _rebase_schema_refs(child)


def _port(name, direction, schema, mode="value"):
    return {"id": name, "direction": direction, "mode": mode,
            "cardinality": "one", "type": schema}


def external_definition(code: dict, operation: ExternalOperation, capability: str,
                        *, action="invoke") -> dict:
    """Declare an explicit leaf backed by a retained copy of this module.

    The supplied Code record is published/validated by Runtime as usual. Only
    detached description metadata and a host capability name enter the definition.
    Data ports use in./out. prefixes to preserve arbitrary provider port names.
    """
    if type(action) is not str or action not in ("invoke", "inspect", "cancel"):
        raise ApiError("invalid_declaration", "Unknown external node action")
    if type(capability) is not str or not 1 <= len(capability) <= 256:
        raise ApiError("invalid_declaration", "Capability name must contain 1..256 characters")
    description = operation.describe()
    if action != "invoke" and not description["capabilities"][action]:
        raise ApiError("unsupported_operation", "Provider does not support this lifecycle action")
    binding = {"capability": capability, "description": description}
    declared = [_port("run", "in", {"type": "null"}, "action"),
                _port("binding", "in", _json({"const": binding})),
                _port("evidence", "out", _json({"type": "object"}))]
    if action == "invoke":
        declared.append(_port("preconditions", "in", _json(description["preconditions"])))
        declared.extend(_port("in." + name, "in", schema)
                        for name, schema in description["inputs"].items())
        declared.extend(_port("out." + name, "out", schema)
                        for name, schema in description["outputs"].items())
    else:
        declared.append(_port("prior", "in", _json({"type": "object"})))
    code = detached(code)
    code["entrypoint"] = "execute_" + action
    result = {
        "ports": declared,
        "defaults": {"binding": {"kind": "json", "value": binding}},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": description["execution"],
        "implementation": {"kind": "python", "code": code},
    }
    validate_record("Definition", result, "invalid_declaration")
    return detached(result)


def _operation(context, inputs):
    binding = inputs["binding"]["value"]["value"]
    operation = context.capability(binding["capability"])
    if not isinstance(operation, ExternalOperation):
        raise ApiError("unsupported_operation", "Host capability is not an external operation")
    if operation.describe() != binding["description"]:
        raise ApiError("source_changed", "Host operation differs from the captured binding")
    return operation


def execute_invoke(context, inputs):
    operation = _operation(context, inputs)
    description = operation.describe()
    request = operation.preview(context.execution["object"], {
        name: inputs["in." + name] for name in description["inputs"]},
        preconditions=inputs["preconditions"]["value"]["value"])
    result = operation.invoke(request)
    outputs = {"evidence": operation.as_observation(result)}
    # Available partial native values are evidence only. Direct data outputs
    # become available after observed native success, never after local success.
    if result["native"]["status"] == "succeeded":
        outputs.update({"out." + name: observation
                        for name, observation in result["native"]["outputs"].items()})
    return outputs


def _lifecycle(context, inputs, action):
    operation = _operation(context, inputs)
    prior = inputs["prior"]["value"]["value"]
    result = getattr(operation, action)(prior)
    return {"evidence": operation.as_observation(result)}


def execute_inspect(context, inputs):
    return _lifecycle(context, inputs, "inspect")


def execute_cancel(context, inputs):
    return _lifecycle(context, inputs, "cancel")
