"""Read-only projections of canonical workspace definitions; never load leaves."""

from plaina.api import (ApiError, check_schema, decode, detached, encode, plain,
                        validate_record, validate_schema)


MAX_REQUEST_BYTES = 65536
_OMITTED = object()
_DEFAULT_FIELDS = frozenset(("text", "implementation_kind", "behavior", "effect",
                             "port_id", "direction", "mode", "cardinality", "port_type",
                             "required_ports", "offset", "limit"))
_QUERY_FIELDS = _DEFAULT_FIELDS | {"code"}


def _code_key(code):
    return code["entrypoint"], code["sha256"], code["artifact_sha256"]


def _validated_code(code):
    try:
        code = validate_record("Code", detached(code), "invalid_selection")
    except ApiError as error:
        if error.error["code"] not in ("invalid_command", "invalid_utf8"):
            raise
        raise ApiError("invalid_selection", "Code must be valid JSON") from None
    if len(code["sha256"]) != 64 or len(code["artifact_sha256"]) != 64:
        raise ApiError("invalid_selection", "Code digests must be 64 hex digits")
    return code


def _required_port_shapes(required_ports):
    if required_ports is _OMITTED:
        return set()
    if type(required_ports) is not list or not 1 <= len(required_ports) <= 32:
        raise ApiError("invalid_selection", "Required ports must be a list of 1..32 ports")
    try:
        required_ports = detached(required_ports)
    except ApiError as error:
        if error.error["code"] not in ("invalid_command", "invalid_utf8"):
            raise
        raise ApiError("invalid_selection", "Required ports must be valid JSON") from None
    shapes = set()
    ids = set()
    for port in required_ports:
        validate_record("Port", port, "invalid_selection")
        if port["id"] in ids:
            raise ApiError("invalid_selection", "Required port IDs must be distinct")
        ids.add(port["id"])
        check_schema(port["type"])
        shapes.add(encode(port))
    return shapes


def _validate_port_id(port_id):
    if port_id is None:
        return
    if type(port_id) is not str or not port_id:
        raise ApiError("invalid_selection", "Port ID must be a nonempty string or None")
    try:
        encode(port_id)
    except ApiError as error:
        if error.error["code"] != "invalid_utf8":
            raise
        raise ApiError("invalid_selection", "Port ID must be strict Unicode") from None


def _query_parameters(text="", *, implementation_kind=None, behavior=None, effect=None,
                      port_id=None, direction=None, mode=None, cardinality=None, port_type=None,
                      required_ports=_OMITTED, code=_OMITTED, offset=0, limit=100):
    _validate_port_id(port_id)
    if code is not _OMITTED:
        code = _validated_code(code)
    if type(text) is not str:
        raise ApiError("invalid_selection", "Search text must be a string")
    for name, value in (("implementation_kind", implementation_kind),
                        ("behavior", behavior), ("effect", effect)):
        if value is not None and (type(value) is not str or not value):
            raise ApiError("invalid_selection", f"{name} must be a nonempty string or None")
    if direction is not None and direction not in ("in", "out"):
        raise ApiError("invalid_selection", "Direction must be in, out or None")
    if mode is not None and mode not in ("value", "action"):
        raise ApiError("invalid_selection", "Mode must be value, action or None")
    if cardinality is not None and (type(cardinality) is not str
                                    or cardinality not in ("one", "many")):
        raise ApiError("invalid_selection", "Cardinality must be one, many or None")
    if (type(offset) is not int or offset < 0
            or type(limit) is not int or not 1 <= limit <= 1000):
        raise ApiError("invalid_selection", "Offset must be nonnegative; limit must be 1..1000")
    if port_type is not None:
        port_type = detached(plain(port_type))
        if type(port_type) is not dict:
            raise ApiError("invalid_selection", "Port type must be a schema object or None")
        check_schema(port_type)
    return (text.casefold(), None if port_type is None else encode(port_type),
            _required_port_shapes(required_ports), code)


def _entry(ref, revision, body):
    implementation = body["implementation"]
    kind = implementation["kind"]
    # Definitions have no authored display name in plaina.local/1. Instance
    # names belong to placements and must not become definition metadata.
    label = implementation["code"]["entrypoint"] if kind == "python" else kind
    return {"definition": {"ref": ref, "revision": revision},
            "label": label,
            "label_source": "python_entrypoint" if kind == "python" else "implementation_kind",
            "implementation_kind": kind, "ports": body["ports"],
            "execution": body["execution"], "capabilities": None}


class DefinitionCatalog:
    """Observe an already-open Workspace without owning its lifetime or state.

    Calls raise ApiError on invalid arguments, stale/missing references or a
    closed workspace. Returned dictionaries are detached observations.
    """

    def __init__(self, workspace):
        self.workspace = workspace

    def inspect(self, definition):
        """Read the complete declaration at an exact public DefinitionRef."""
        definition = detached(plain(definition))
        validate_record("DefinitionRef", definition, "invalid_selection")
        with self.workspace.read() as connection:
            row = self.workspace.get(connection, definition["ref"], "definition")
            if row["revision"] != definition["revision"]:
                raise ApiError("missing_reference", "Definition revision differs", [definition["ref"]])
            return {"ref": row["ref"], "revision": row["revision"],
                    "body": row["body"], "cursor": self.workspace.cursor(connection)}

    def query(self, text="", *, implementation_kind=None, behavior=None, effect=None,
              port_id=None, direction=None, mode=None, cardinality=None, port_type=None,
              required_ports=_OMITTED, code=_OMITTED, offset=0, limit=100):
        """Search declaration metadata, combining supplied filters with AND.

        Single-port filters must match one port. Every required port must also
        occur on that definition. Code matches Python entrypoint, selected bytes
        and artifact, not capture identity. Matches do not prove connectability
        or availability.
        """
        needle, encoded_type, required, code = _query_parameters(
            text, implementation_kind=implementation_kind, behavior=behavior, effect=effect,
            port_id=port_id, direction=direction, mode=mode, cardinality=cardinality, port_type=port_type,
            required_ports=required_ports, code=code, offset=offset, limit=limit)
        code_key = None
        if code is not _OMITTED:
            self.workspace.object_id(code["source"])
            code_key = _code_key(code)
        entries = []
        total = 0
        with self.workspace.read() as connection:
            cursor = self.workspace.cursor(connection)
            rows = connection.execute(
                "SELECT id,revision,body FROM objects WHERE kind='definition' ORDER BY id")
            for row in rows:
                body = decode(row["body"])
                implementation = body["implementation"]
                if code_key is not None and (implementation["kind"] != "python"
                                             or _code_key(implementation["code"]) != code_key):
                    continue
                entry = _entry(self.workspace.ref(row["id"]), row["revision"], body)
                execution = entry["execution"]
                if (implementation_kind is not None and implementation_kind != entry["implementation_kind"]
                        or behavior is not None and behavior != execution["behavior"]
                        or effect is not None and effect not in execution["effects"]):
                    continue
                if any(value is not None for value in (port_id, direction, mode, cardinality, port_type)):
                    if not any((port_id is None or port["id"] == port_id)
                               and (direction is None or port["direction"] == direction)
                               and (mode is None or port["mode"] == mode)
                               and (cardinality is None or port["cardinality"] == cardinality)
                               and (encoded_type is None or encode(port["type"]) == encoded_type)
                               for port in entry["ports"]):
                        continue
                if required and not required.issubset(encode(port) for port in entry["ports"]):
                    continue
                terms = [entry["label"], row["id"], row["revision"], entry["implementation_kind"],
                         execution["behavior"], *execution["effects"],
                         *(port["id"] for port in entry["ports"])]
                if needle and not any(needle in term.casefold() for term in terms):
                    continue
                if offset <= total < offset + limit:
                    entries.append(entry)
                total += 1
        return {"entries": entries, "total": total, "offset": offset, "cursor": cursor}


def catalog_definition(code, *, allow_code=False):
    """Declare a stateless read leaf backed by a retained copy of this module.

    Runtime publication verifies the source capture, digest and installed artifact.
    The required request has no implicit default; an explicit empty object uses
    the ordinary query defaults. Opt in to a Code selector with allow_code=True.
    """
    if type(allow_code) is not bool:
        raise ApiError("invalid_declaration", "allow_code must be a boolean")
    fields = _QUERY_FIELDS if allow_code else _DEFAULT_FIELDS
    code = detached(code)
    code["entrypoint"] = "execute_query"
    validate_record("Code", code, "invalid_declaration")
    json_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    request_type = detached(json_type)
    request_type["properties"]["value"] = {
        "type": "object", "additionalProperties": False,
        "properties": {name: {} for name in sorted(fields)}}
    return {"ports": [
        {"id": "run", "direction": "in", "mode": "action",
         "cardinality": "one", "type": {"type": "null"}},
        {"id": "request", "direction": "in", "mode": "value",
         "cardinality": "one", "type": request_type},
        {"id": "value", "direction": "out", "mode": "value",
         "cardinality": "one", "type": json_type}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code}}


def execute_query(context, inputs):
    """Validate and detach the entire request before observing the workspace."""
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_selection", "Catalog query requires one request input")
    observation = inputs["request"]
    # Check the additive selector before the generic codec can reject its type
    # or Unicode with a less specific error. All other observation checks remain.
    if type(observation) is dict and type(observation.get("value")) is dict:
        request = observation["value"].get("value")
        if type(request) is dict and "port_id" in request:
            _validate_port_id(request["port_id"])
    validate_record("Observation", observation, "invalid_selection")
    tagged = observation["value"]
    if len(encode(tagged)) > MAX_REQUEST_BYTES:
        raise ApiError("size_limit", "Catalog query request exceeds 64 KiB")
    tagged = detached(tagged)
    validate_schema({"type": "object", "required": ["kind", "value"],
                     "additionalProperties": False,
                     "properties": {"kind": {"const": "json"},
                                    "value": {"type": "object"}}},
                    tagged, "invalid_selection")
    request = tagged["value"]
    if set(request) - _QUERY_FIELDS:
        raise ApiError("invalid_selection", "Unknown catalog query parameter")
    _query_parameters(**request)
    result = DefinitionCatalog(context.runtime.workspace).query(**request)
    return {"value": {"kind": "json", "value": result}}
