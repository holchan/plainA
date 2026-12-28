"""Declaration validation and immutable Python source loading.

Python leaves are trusted code, not a sandbox. A module cache deliberately shares
globals across placements in one host; only declared state is instance-owned.
"""

from collections import defaultdict, deque
import hashlib
import importlib
from pathlib import Path
import sys
import threading
from types import ModuleType

from .api import ApiError, _equal, check_schema, detached, validate_record, validate_schema

LIMITS = {"iterations": 2, "descendants": 8, "depth": 4,
          "retained_bytes": 1048576, "deadline_ms": 30000}
MAX_NODES = 128
_MODULES = {}
_MODULE_LOCK = threading.RLock()


def ports(body):
    return {port["id"]: port for port in body["ports"]}


def children(body):
    implementation = body["implementation"]
    if implementation["kind"] == "composition":
        return implementation["children"]
    if implementation["kind"] == "repeat":
        return [implementation["body"]]
    return []


def validate_definition(body, resolve):
    validate_record("Definition", body, "invalid_declaration")
    declared = ports(body)
    if len(declared) != len(body["ports"]) or len(declared) > MAX_NODES:
        raise ApiError("invalid_declaration", "Duplicate or excessive port declarations")
    for port in declared.values():
        check_schema(port["type"])
        if port["direction"] == "out" and port["cardinality"] == "many":
            raise ApiError("unsupported_operation", "Many output ports are outside this slice")
        if port["mode"] == "action" and (port["type"] != {"type": "null"}
                                          or port["cardinality"] != "one"):
            raise ApiError("invalid_declaration", "Action ports require one null occurrence")
    validate_schema(body["state"]["schema"], body["state"]["initial"], "invalid_declaration")
    execution = body["execution"]
    if len(set(execution["effects"])) != len(execution["effects"]):
        raise ApiError("invalid_declaration", "Duplicate effect declarations")
    owned = children(body)
    if len(owned) > MAX_NODES or len({child["key"] for child in owned}) != len(owned):
        raise ApiError("invalid_declaration", "Duplicate or excessive owned children")
    definitions = {}
    for child in owned:
        if child["key"].startswith("$"):
            raise ApiError("invalid_declaration", "Child key uses a reserved prefix")
        definition = resolve(child["definition"])
        validate_schema(definition["state"]["schema"],
                        child.get("initial_state", definition["state"]["initial"]),
                        "invalid_declaration")
        definitions[child["key"]] = definition
        child_execution = definition["execution"]
        rank = {"pure": 0, "read": 1, "explicit": 2}
        if (rank[execution["behavior"]] < rank[child_execution["behavior"]]
                or set(child_execution["effects"]) - set(execution["effects"])):
            raise ApiError("invalid_declaration", "Composite understates reachable behavior/effects")
    kind = body["implementation"]["kind"]
    if kind == "composition":
        validate_graph(body, definitions)
    if kind == "repeat":
        implementation = body["implementation"]
        if execution["behavior"] != "explicit":
            raise ApiError("invalid_declaration", "Repeat requires explicit activation")
        for key, value in implementation["limits"].items():
            if value > LIMITS[key]:
                raise ApiError("invalid_declaration", "Repeat limit exceeds host admission bound")
        child = definitions[implementation["body"]["key"]]
        if child["implementation"]["kind"] != "composition":
            raise ApiError("invalid_declaration", "Repeat body must be an owned composition")
        required = {"run": ("in", "action"), "carry": ("in", "value"),
                    "index": ("in", "value"), "step": ("out", "value")}
        _required_ports(child, required)
        _required_ports(body, {"run": ("in", "action"), "seed": ("in", "value"),
                               "result": ("out", "value")})


def _required_ports(body, required):
    declared = ports(body)
    for key, (direction, mode) in required.items():
        port = declared.get(key, {})
        if port.get("direction") != direction or port.get("mode") != mode:
            raise ApiError("invalid_declaration", "Missing required runtime port")


def _acyclic(nodes, edges):
    adjacency = defaultdict(set)
    indegree = dict.fromkeys(nodes, 0)
    for source, target in edges:
        if target not in adjacency[source]:
            adjacency[source].add(target)
            indegree[target] += 1
    ready = deque(key for key, degree in indegree.items() if degree == 0)
    visited = 0
    while ready:
        source = ready.popleft()
        visited += 1
        for target in adjacency[source]:
            indegree[target] -= 1
            if indegree[target] == 0:
                ready.append(target)
    if visited != len(indegree):
        raise ApiError("invalid_declaration", "Implicit cyclic graph is unsupported")


def _compatible(source_type, target_type):
    return not target_type or _equal(source_type, target_type)


def validate_graph(body, definitions):
    graph = body["implementation"]
    if len(graph["bindings"]) > 512 or len(graph["actions"]) > 256:
        raise ApiError("size_limit", "Graph exceeds bounded edge admission")
    child_ports = {key: ports(definition) for key, definition in definitions.items()}

    def endpoint(value, direction, mode="value"):
        port = child_ports.get(value["child"], {}).get(value["port"])
        if port is None or port["direction"] != direction or port["mode"] != mode:
            raise ApiError("invalid_declaration", "Graph endpoint has no compatible declared port")
        return port

    def gate(value):
        if value is not None:
            endpoint(value["source"], "out")
            definition = definitions[value["source"]["child"]]
            if definition["execution"]["behavior"] == "explicit":
                raise ApiError("invalid_declaration", "Action gate must be evaluable without activation")

    edges = []
    targets = defaultdict(list)
    for binding in graph["bindings"]:
        source = endpoint(binding["source"], "out")
        target = endpoint(binding["target"], "in")
        if not _compatible(source["type"], target["type"]):
            raise ApiError("invalid_declaration", "Binding schemas are not conservatively compatible")
        key = (binding["target"]["child"], binding["target"]["port"])
        targets[key].append(binding["order"])
        if len(targets[key]) > 1 and target["cardinality"] != "many":
            raise ApiError("invalid_declaration", "Multiple bindings require a many input")
        edges.append((binding["source"]["child"], binding["target"]["child"]))
    for orders in targets.values():
        if len(set(orders)) != len(orders):
            raise ApiError("invalid_declaration", "Binding orders must be unique at an input")
    action_edges = []
    route_ids = set()
    for route in graph["actions"]:
        if route["edge"] in route_ids:
            raise ApiError("invalid_declaration", "Action edges must have unique identities")
        route_ids.add(route["edge"])
        source = route["source"]
        if source["child"] == "$entry":
            port = ports(body).get(source["port"], {})
            if port.get("direction") != "in" or port.get("mode") != "action":
                raise ApiError("invalid_declaration", "Unknown entry action")
        elif source["child"] not in definitions or source["port"] != "$succeeded":
            raise ApiError("invalid_declaration", "Unknown terminal action source")
        endpoint(route["target"], "in", "action")
        gate(route["gate"])
        action_edges.append((source["child"], route["target"]["child"]))
    for key, entries in graph["exposed"].items():
        port = ports(body).get(key)
        if port is None or port["mode"] != "value":
            raise ApiError("invalid_declaration", "Unknown exposed value port")
        if port["direction"] == "out" and sum(entry["gate"] is None for entry in entries) > 1:
            raise ApiError("invalid_declaration", "Exposed output has multiple unconditional sources")
        for entry in entries:
            target = endpoint(entry["source"], port["direction"])
            source_type, target_type = (port["type"], target["type"]) if port["direction"] == "in" else (target["type"], port["type"])
            if not _compatible(source_type, target_type):
                raise ApiError("invalid_declaration", "Exposed schemas are not conservatively compatible")
            gate(entry["gate"])
            if port["direction"] == "in" and (entry["read"] != "current" or entry["gate"] is not None):
                raise ApiError("invalid_declaration", "Exposed input distribution must be unconditional/current")
            if target["cardinality"] != port["cardinality"]:
                raise ApiError("invalid_declaration", "Exposed cardinality differs")
            if port["direction"] == "in":
                key = (entry["source"]["child"], entry["source"]["port"])
                # Exposures have no ordering field. Fan-out is valid; fan-in
                # requires ordinary ordered bindings, including for many inputs.
                if targets[key]:
                    raise ApiError("invalid_declaration", "Exposed input conflicts with another input writer")
                targets[key].append(None)
    _acyclic(set(definitions), edges)
    _acyclic(set(definitions) | {"$entry"}, action_edges)


def load_leaf(code, source):
    if hashlib.sha256(source).hexdigest() != code["sha256"]:
        raise ApiError("integrity_error", "Retained Python source digest differs")
    key = (code["sha256"], code["artifact_sha256"])
    with _MODULE_LOCK:
        module = _MODULES.get(key)
        if module is None:
            try:
                text = source.decode("utf-8")
                name = "_plaina_leaf_" + "_".join(key)
                module = ModuleType(name)
                module.__file__ = f"capture:{code['source']['object']}:{code['sha256']}"
                # Decorators and defining-module inspection need this identity
                # during initialization, before the successful cache is published.
                prior = sys.modules.get(name)
                sys.modules[name] = module
                try:
                    exec(compile(text, module.__file__, "exec"), module.__dict__)
                except BaseException:
                    if sys.modules.get(name) is module:
                        if prior is None:
                            del sys.modules[name]
                        else:
                            sys.modules[name] = prior
                    raise
            except (UnicodeError, SyntaxError):
                raise ApiError("invalid_declaration", "Retained Python source cannot be loaded") from None
            _MODULES[key] = module
        entrypoint = code["entrypoint"]
        if entrypoint in ("plaina.text:text", "plaina.text:join", "plaina.text:template"):
            installed = importlib.import_module("plaina.text")
            if hashlib.sha256(Path(installed.__file__).read_bytes()).hexdigest() != code["sha256"]:
                raise ApiError("integrity_error", "Installed text artifact differs from the declared source")
            operation = entrypoint.rsplit(":", 1)[1]
            # The immutable captured module supplies old code even after an edit.
            return _text_adapter(getattr(module, operation), operation)
        function = getattr(module, entrypoint, None)
        if not callable(function):
            raise ApiError("invalid_declaration", "Declared Python entrypoint is not callable")
        return function


def _text_adapter(function, operation):
    def execute(context, inputs):
        if operation == "text":
            observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
            if "error" in observation:
                raise ApiError(**{k: observation["error"][k] for k in ("code", "message", "refs")})
            return {"value": {"value": {"kind": "text", "value": function(observation["value"]["value"]["text"])},
                              "sources": observation["sources"]}}
        if operation == "template":
            try:
                value = function(inputs["pattern"]["value"]["value"],
                                 inputs["values"]["value"]["value"])
            except (TypeError, ValueError):
                raise ApiError("invalid_result", "Template pattern or values are invalid") from None
            return {"value": {"kind": "text", "value": value}}
        instance = context.runtime.inspect(context.instance)["body"]
        parts = [item["value"] for item in inputs["parts"]["value"]["value"]]
        return {"value": {"kind": "text", "value": function(parts, instance["settings"]["separator"])}}
    return execute


def text_definition(code, operation="text"):
    """Declare the package author's text leaves through a narrow ABI adapter."""
    if operation not in ("text", "join", "template"):
        raise ApiError("invalid_declaration", "Unsupported text leaf adapter")
    code = detached(code)
    code["entrypoint"] = "plaina.text:" + operation
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    output = {"id": "value", "direction": "out", "mode": "value",
              "cardinality": "one", "type": text_type}
    state = {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    result = {"ports": [output], "defaults": {},
              "execution": {"behavior": "pure", "effects": []}, "state": state,
              "implementation": {"kind": "python", "code": code}}
    if operation == "text":
        state["schema"].update(required=["text"], properties={"text": {"type": "string"}})
        state["initial"] = {"text": ""}
    elif operation == "join":
        result["ports"].insert(0, {"id": "parts", "direction": "in", "mode": "value",
                                   "cardinality": "many", "type": text_type})
        result["defaults"] = {"separator": ""}
    else:
        values_type = {"type": "object", "required": ["kind", "value"],
                       "additionalProperties": False,
                       "properties": {"kind": {"const": "json"}, "value": {
                           "type": "object", "additionalProperties": {"type": "string"}}}}
        result["ports"][:0] = [
            {"id": "pattern", "direction": "in", "mode": "value",
             "cardinality": "one", "type": text_type},
            {"id": "values", "direction": "in", "mode": "value",
             "cardinality": "one", "type": values_type}]
    result["ports"].append({"id": "run", "direction": "in", "mode": "action",
                            "cardinality": "one", "type": {"type": "null"}})
    return result
