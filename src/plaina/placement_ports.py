"""Derive connected-port requests and review a pinned replacement's input supply."""

from plaina.api import ApiError, detached, encode, validate_record, validate_schema
from plaina.catalog import MAX_REQUEST_BYTES, catalog_definition


_NAME = {"type": "string", "minLength": 1}
_REF = {"type": "object", "required": ["workspace", "object"], "additionalProperties": False,
        "properties": {"workspace": _NAME, "object": _NAME}}
_SELECTOR = {
    "type": "object", "required": ["kind", "value"], "additionalProperties": False,
    "properties": {"kind": {"const": "json"}, "value": {
        "type": "object", "required": ["composition", "expected_revision", "child"],
        "additionalProperties": False,
        "properties": {"composition": _REF, "expected_revision": _NAME, "child": _NAME}}}}
_CANDIDATE = {
    "type": "object", "required": ["kind", "value"], "additionalProperties": False,
    "properties": {"kind": {"const": "json"}, "value": {
        "type": "object", "required": ["ref", "revision"], "additionalProperties": False,
        "properties": {"ref": _REF, "revision": _NAME}}}}


def placement_ports_definition(code):
    """Publish the catalog's exact request type as a wireable output."""
    declaration = catalog_definition(code)
    declaration["implementation"]["code"]["entrypoint"] = "execute_placement_ports"
    ports = {port["id"]: port for port in declaration["ports"]}
    declaration["ports"] = [
        ports["run"],
        {"id": "selector", "direction": "in", "mode": "value", "cardinality": "one",
         "type": detached(_SELECTOR)},
        dict(ports["request"], direction="out"),
        dict(ports["value"], id="placement")]
    return declaration


def replacement_input_gaps_definition(code):
    """Declare a local read of authored supply for one exact candidate."""
    declaration = catalog_definition(code)
    declaration["implementation"]["code"]["entrypoint"] = "execute_replacement_input_gaps"
    ports = {port["id"]: port for port in declaration["ports"]}
    declaration["ports"] = [
        ports["run"],
        dict(ports["request"], id="selector", type=detached(_SELECTOR)),
        dict(ports["request"], id="candidate", type=detached(_CANDIDATE)),
        ports["value"]]
    return declaration


def _inspect(runtime, ref):
    snapshot = runtime.inspect(ref)
    if "error" in snapshot:
        error = snapshot["error"]
        raise ApiError(error["code"], error["message"], error["refs"])
    validate_record("Snapshot", snapshot, "integrity_error")
    if snapshot["ref"] != ref:
        raise ApiError("integrity_error", "Inspection returned a different object")
    return snapshot


def _definition(runtime, pinned):
    validate_record("DefinitionRef", pinned, "integrity_error")
    snapshot = _inspect(runtime, pinned["ref"])
    if snapshot["revision"] != pinned["revision"]:
        raise ApiError("integrity_error", "Placement definition revision differs from its pin")
    validate_record("Definition", snapshot["body"], "integrity_error")
    return snapshot["body"]


def _connected_ports(graph, owner_ports, child, declared):
    roles = set()
    suppliers = {}

    def include(endpoint, direction, mode="value"):
        if endpoint["child"] == child:
            roles.add((endpoint["port"], direction, mode))

    def include_gate(gate):
        if gate is not None:
            include(gate["source"], "out")

    for binding in graph["bindings"]:
        include(binding["source"], "out")
        include(binding["target"], "in")
        if binding["target"]["child"] == child:
            suppliers[binding["target"]["port"]] = "binding"
    for route in graph["actions"]:
        include(route["target"], "in", "action")
        include_gate(route["gate"])
    for port in owner_ports:
        for exposure in graph["exposed"].get(port["id"], []):
            include(exposure["source"], port["direction"])
            if port["direction"] == "in" and exposure["source"]["child"] == child:
                suppliers.setdefault(exposure["source"]["port"], "owner_exposure")
            include_gate(exposure["gate"])

    required = [port for port in declared
                if (port["id"], port["direction"], port["mode"]) in roles]
    if len(required) != len(roles):
        raise ApiError("integrity_error", "Connected endpoints differ from declared child ports")
    if not 1 <= len(required) <= 32:
        raise ApiError("invalid_selection", "Select a placement with 1..32 connected ports")
    return required, suppliers


def _placement(runtime, observation):
    validate_record("Observation", observation, "invalid_selection")
    validate_schema(_SELECTOR, observation["value"], "invalid_selection")
    selector = detached(observation["value"]["value"])
    composition, child = selector["composition"], selector["child"]
    owner = _inspect(runtime, composition)["body"]
    if (owner.get("kind") != "instance" or owner.get("implementation_kind") != "composition"):
        raise ApiError("invalid_selection", "Select a composition instance")
    if owner["graph_revision"] != selector["expected_revision"]:
        raise ApiError("conflict", "Expected graph revision is stale")
    graph = owner["graph"]
    owner_definition = _definition(runtime, owner["definition"])
    if encode(graph) != encode(owner_definition["implementation"]):
        raise ApiError("integrity_error", "Graph differs from its owner definition")
    selected = next((item for item in graph["children"] if item["key"] == child), None)
    if selected is None:
        raise ApiError("invalid_selection", "Unknown child in selected composition")
    instance = owner["children"].get(child)
    validate_record("Ref", instance, "integrity_error")
    placed = _inspect(runtime, instance)["body"]
    pinned = selected["definition"]
    definition = _definition(runtime, pinned)
    current = _inspect(runtime, composition)["body"]
    if current["graph_revision"] != selector["expected_revision"]:
        raise ApiError("conflict", "Graph changed during placement inspection")
    if (current["children"].get(child) != instance or current["definition"] != owner["definition"]
            or placed.get("kind") != "instance" or placed.get("owner") != composition
            or placed.get("definition") != pinned):
        raise ApiError("integrity_error", "Selected child does not match the owner graph")

    required, suppliers = _connected_ports(graph, owner_definition["ports"], child, definition["ports"])
    placement = {**selector, "instance": instance, "definition": pinned,
                 "owner_definition": owner["definition"]}
    return placement, required, suppliers, selected["settings"]


def execute_placement_ports(context, inputs):
    """Read a placement without loading its implementation or querying the catalog."""
    if type(inputs) is not dict or set(inputs) != {"selector"}:
        raise ApiError("invalid_selection", "One placement selector is required")
    placement, required, _, _ = _placement(context.runtime, inputs["selector"])
    request = {"kind": "json", "value": {"required_ports": required}}
    if len(encode(request)) > MAX_REQUEST_BYTES:
        raise ApiError("size_limit", "Connected ports exceed the catalog request limit")
    sources = [{"kind": "definition", **placement[key]} for key in ("owner_definition", "definition")]
    return {"request": {"value": request, "sources": sources},
            "placement": {"value": {"kind": "json", "value": placement}, "sources": sources}}


def execute_replacement_input_gaps(context, inputs):
    """Compare declarations without resolving inputs or loading either implementation."""
    if type(inputs) is not dict or set(inputs) != {"selector", "candidate"}:
        raise ApiError("invalid_selection", "A placement selector and candidate pin are required")
    observation = inputs["candidate"]
    validate_record("Observation", observation, "invalid_selection")
    validate_schema(_CANDIDATE, observation["value"], "invalid_selection")
    candidate = detached(observation["value"]["value"])
    definition = _definition(context.runtime, candidate)
    placement, required, suppliers, overrides = _placement(context.runtime, inputs["selector"])
    shapes = {encode(port) for port in definition["ports"]}
    if any(encode(port) not in shapes for port in required):
        raise ApiError("invalid_selection", "Candidate does not match all connected ports")

    inventory = []
    for port in definition["ports"]:
        if port["direction"] != "in" or port["mode"] != "value" or port["cardinality"] != "one":
            continue
        key = port["id"]
        if key in suppliers:
            source = suppliers[key]
        elif key in overrides:
            source = "authored_override"
        elif key in definition["defaults"]:
            source = "candidate_default"
        else:
            source = "missing"
        inventory.append({"port": key, "source": source})
    report = {**placement, "candidate": candidate, "inputs": inventory,
              "missing": [item["port"] for item in inventory if item["source"] == "missing"]}
    sources = [{"kind": "definition", **report[key]}
               for key in ("owner_definition", "definition", "candidate")]
    return {"value": {"value": {"kind": "json", "value": report}, "sources": sources}}
