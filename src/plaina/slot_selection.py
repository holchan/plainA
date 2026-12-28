"""Select a saved child execution by the slot its parent actually used."""

from plaina.api import ApiError, detached, validate_record
from plaina.definitions import children, ports
from plaina.serialization import Limits, SerializationError, decode_json, encode_json
from plaina.workspace import digest

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _port(name, direction="out"):
    schema = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return {"id": name, "direction": direction, "type": schema, "cardinality": "one", "mode": "value"}


def slot_selection_definition(code):
    """Declare a local read whose selection wires to a saved reader's request."""
    code = detached(code)
    code["entrypoint"] = "execute_slot_selection"
    run = {"id": "run", "direction": "in", "type": {"type": "null"}, "cardinality": "one", "mode": "action"}
    return {
        "ports": [_port("request", "in"), run, _port("selection"), _port("summary")],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code},
    }


def _bounded(value, code):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code == "invalid_unicode":
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        raise ApiError(code, "Slot selection requires bounded strict JSON") from None


def _request(inputs):
    inputs = _bounded(inputs, "invalid_selection")
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_selection", "Expected one slot request")
    tagged = validate_record("Observation", inputs["request"], "invalid_selection")["value"]
    request = tagged["value"]
    if (tagged["kind"] != "json" or type(request) is not dict
            or set(request) != {"parent", "edge", "iteration", "port"}):
        raise ApiError("invalid_selection", "Expected JSON with parent, edge, iteration and port")
    validate_record("Ref", request["parent"], "invalid_selection")
    if any(type(request[key]) is not str or not request[key] for key in ("edge", "port")):
        raise ApiError("invalid_selection", "Edge and port must be nonempty strings")
    if type(request["iteration"]) is not int or not 0 <= request["iteration"] < 2**63:
        raise ApiError("invalid_selection", "Iteration must be a nonnegative SQLite integer")
    return request


def _execution(workspace, connection, ref, *, requested=False):
    try:
        body = workspace.get(connection, ref, "execution")["body"]
        validate_record("Execution", body)
    except (ApiError, UnicodeDecodeError) as error:
        if requested and isinstance(error, ApiError) and error.error["code"] == "missing_reference":
            raise
        raise ApiError("integrity_error", "Cannot read recorded execution", [ref]) from error
    refs = [body["closure"], body["target"]["node"], body["definition"]["ref"]]
    if body["parent"] is not None:
        refs.append(body["parent"]["execution"])
        if type(body["parent"]["iteration"]) is not int:
            raise ApiError("integrity_error", "Invalid recorded iteration", [ref])
    if any(link["workspace"] != workspace.id for link in refs):
        raise ApiError("integrity_error", "Execution has a foreign reference", [ref])
    return body


def _captured_node(nodes, execution):
    target = execution["target"]["node"]
    captured = nodes.get(target["object"])
    if type(captured) is not dict or captured.get("ref") != target:
        raise ApiError("integrity_error", "Execution target is missing from its closure", [target])
    instance = captured.get("instance")
    if (type(instance) is not dict or instance.get("kind") != "instance"
            or instance.get("definition") != execution["definition"]):
        raise ApiError("integrity_error", "Execution differs from its captured instance", [target])
    definition = validate_record("Definition", captured.get("definition"), "integrity_error")
    action = ports(definition).get(execution["target"]["port"], {})
    if ("definition-" + digest(definition) != execution["definition"]["revision"]
            or instance.get("implementation_kind") != definition["implementation"]["kind"]
            or action.get("direction") != "in" or action.get("mode") != "action"):
        raise ApiError("integrity_error", "Captured definition or action differs", [target])
    return captured


def _matches_route(node, owner, child):
    slot = child["parent"]
    implementation = node["definition"]["implementation"]
    if implementation["kind"] == "repeat":
        if slot["edge"] != "body" or slot["iteration"] >= implementation["limits"]["iterations"]:
            return False
        key, port = implementation["body"]["key"], "run"
    elif implementation["kind"] == "composition":
        iteration = 0 if owner["parent"] is None else owner["parent"]["iteration"]
        routes = [route for route in implementation["actions"] if route["edge"] == slot["edge"]]
        if len(routes) != 1 or slot["iteration"] != iteration:
            return False
        source, target = routes[0]["source"], routes[0]["target"]
        if source["child"] == "$entry" and source["port"] != owner["target"]["port"]:
            return False
        key, port = target["child"], target["port"]
    else:
        return False
    placed = node["instance"].get("children")
    declared = [entry["definition"] for entry in children(node["definition"]) if entry["key"] == key]
    return (type(placed) is dict and child["target"] == {"node": placed.get(key), "port": port}
            and declared == [child["definition"]])


def _check_closure(workspace, connection, owner, child):
    ref = owner["closure"]
    try:
        closure = workspace.get(connection, ref, "closure")["body"]
    except (ApiError, UnicodeDecodeError) as error:
        raise ApiError("integrity_error", "Cannot read the recorded execution closure", [ref]) from error
    if (type(closure) is not dict or closure.get("kind") != "closure"
            or type(closure.get("nodes")) is not dict):
        raise ApiError("integrity_error", "Malformed execution closure", [ref])
    parent = _captured_node(closure["nodes"], owner)
    instance = _captured_node(closure["nodes"], child)["instance"]
    if instance.get("owner") != owner["target"]["node"] or not _matches_route(parent, owner, child):
        raise ApiError("integrity_error", "Child differs from the captured action route", [ref])


def _child_ref(workspace, connection, slot, incoming):
    parent = slot["execution"]
    try:
        row = connection.execute(
            "SELECT child FROM slots WHERE parent=? AND edge=? AND iteration=?",
            (parent["object"], slot["edge"], slot["iteration"])).fetchone()
        prior = connection.execute("SELECT parent,edge,iteration FROM slots WHERE child=?",
                                   (parent["object"],)).fetchone()
    except UnicodeDecodeError as error:
        raise ApiError("integrity_error", "Unreadable action slot", [parent]) from error
    if row is None:
        raise ApiError("missing_reference", "No execution occupies this parent slot", [parent])
    if type(row["child"]) is not str or not row["child"]:
        raise ApiError("integrity_error", "Invalid child reference", [parent])
    execution = workspace.ref(row["child"])
    expected = incoming and (incoming["execution"]["object"], incoming["edge"], incoming["iteration"])
    if (prior and tuple(prior)) != expected or (incoming and incoming["execution"] in (parent, execution)):
        raise ApiError("integrity_error", "Contradictory incoming action slot", [parent])
    return execution


def execute_slot_selection(context, inputs):
    """Resolve exactly one durable slot without reading or running its output."""
    request = _request(inputs)
    parent, edge, iteration = request["parent"], request["edge"], request["iteration"]
    slot = {"execution": parent, "edge": edge, "iteration": iteration}
    workspace = context.runtime.workspace
    with workspace.read() as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.text_factory = bytes.decode
        owner = _execution(workspace, connection, parent, requested=True)
        execution = _child_ref(workspace, connection, slot, owner["parent"])
        child = _execution(workspace, connection, execution)
        if child["parent"] != slot or execution == parent or child["closure"] != owner["closure"]:
            raise ApiError("integrity_error", "Child does not match the parent slot", [execution])
        _check_closure(workspace, connection, owner, child)

    selection = {"execution": execution, "port": request["port"]}
    summary = {"parent": parent, "edge": edge, "iteration": iteration, "execution": execution,
               "target": child["target"], "definition": child["definition"],
               "status": child["status"], "dispatch": child["dispatch"]}
    return _bounded({"selection": {"kind": "json", "value": selection},
                     "summary": {"kind": "json", "value": summary}}, "integrity_error")
