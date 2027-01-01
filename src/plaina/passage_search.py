"""Bounded literal search over caller-selected retained capture observations."""

from plaina.api import ApiError, detached, encode, validate_record
from plaina.definitions import ports, text_definition
from plaina.saved_outputs import saved_output_definition
from plaina.serialization import (
    Limits, SerializationError, decode_json, encode_json, encode_text,
)


_REQUEST_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=8192)
_OUTPUT_LIMITS = Limits(max_bytes=65536)
_TEXT_LIMITS = Limits(max_bytes=1048576)
_FIELDS = frozenset(("captures", "query", "context_chars", "max_matches"))
_PAGE_FIELDS = frozenset(("captures", "query", "context_chars", "offset", "limit"))


def _refuse(code):
    raise ApiError(code, "Passage search rejected: " + code)


def _codec(function, value, limits):
    try:
        return function(value, limits=limits)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _refuse("invalid_utf8")
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _refuse("size_limit")
        _refuse("invalid_selection")


def _request(value, *, page=False):
    # The codec rejects subclasses, cycles and resource excess before detaching.
    request = _codec(decode_json, _codec(encode_json, value, _REQUEST_LIMITS), _REQUEST_LIMITS)
    if (type(request) is not dict or not {"captures", "query"} <= request.keys()
            or request.keys() - (_PAGE_FIELDS if page else _FIELDS)):
        _refuse("invalid_selection")
    captures, query = request["captures"], request["query"]
    if type(captures) is not list or type(query) is not str or not query:
        _refuse("invalid_selection")
    if len(captures) > 16:
        _refuse("size_limit")
    _codec(encode_text, query, Limits(max_bytes=1024))
    identities = set()
    for ref in captures:
        try:
            validate_record("Ref", ref, "invalid_selection")
        except ApiError:
            _refuse("invalid_selection")
        identity = (ref["workspace"], ref["object"])
        if identity in identities:
            _refuse("invalid_selection")
        identities.add(identity)
    bounds = (("context_chars", 40, 0, 256),)
    bounds += (("offset", 0, 0, (1 << 256) - 1), ("limit", 32, 1, 64)) if page else (
        ("max_matches", 64, 1, 64),)
    for field, default, lower, upper in bounds:
        number = request.setdefault(field, default)
        if type(number) is not int or number < lower:
            _refuse("invalid_selection")
        if number > upper:
            _refuse("size_limit")
    return request


def _capture(runtime, ref):
    observation = runtime.read({"kind": "capture", "capture": ref})
    if type(observation) is dict and set(observation) == {"error"}:
        # Preserve genuine public read refusals, including missing/corrupt storage.
        validate_record("Failure", observation, "invalid_selection")
        error = observation["error"]
        failure = ApiError(error["code"], error["message"], error["refs"])
        failure.error = detached(error)
        raise failure
    try:
        validate_record("Observation", observation, "invalid_selection")
        observation = detached(observation)
    except ApiError as error:
        _refuse(error.error["code"] if error.error["code"] in ("invalid_utf8", "size_limit")
                else "invalid_selection")
    if observation["value"]["kind"] != "text" or len(observation["sources"]) != 1:
        _refuse("invalid_selection")
    source = observation["sources"][0]
    text = observation["value"]["value"]
    if (source["kind"] != "capture" or source["ref"] != ref
            or source.get("encoding") != "utf-8" or "sha256" not in source
            or source["revision"] != source["sha256"]):
        _refuse("invalid_selection")
    if "selection" in source:
        selection = source["selection"]
        if selection["end"] - selection["start"] != len(text):
            _refuse("invalid_selection")
    return text, source


def search_captures(runtime, captures, query, *, context_chars=40, max_matches=64):
    """Return a detached Observation; offsets address each returned selected text.

    Reads happen once per capture in caller order. Any refusal or excess raises
    ApiError without a partial result; this operation never retains new bytes.
    """
    request = _request({"captures": captures, "query": query,
                        "context_chars": context_chars, "max_matches": max_matches})
    return _search(runtime, request)


def search_capture_page(runtime, captures, query, *, offset=0, limit=32, context_chars=40):
    """Read one match page, validating every selected capture without retaining it.

    The match offset is global across captures in caller order. A next_offset
    exists only after observing another match; callers request each page explicitly.
    """
    request = _request({"captures": captures, "query": query, "offset": offset,
                        "limit": limit, "context_chars": context_chars}, page=True)
    return _search_page(runtime, request)


def _output_bytes(result, inherited):
    # The leaf must budget the complete public Observation. Runtime propagates
    # input and captured-definition evidence after the leaf returns, uniquely in
    # first-seen order; include it here without using Runtime's private helpers.
    sources = {}
    for source in [*result["sources"], *inherited]:
        sources.setdefault(encode(source), source)
    return _codec(encode_json, {"value": result["value"], "sources": list(sources.values())}, _OUTPUT_LIMITS)


def _search(runtime, request, inherited=()):
    matches, sources = [], []
    result = {"value": {"kind": "json", "value": {"matches": matches}}, "sources": sources}
    _output_bytes(result, inherited)
    total_bytes = 0
    query, context = request["query"], request["context_chars"]
    for ref in request["captures"]:
        text, source = _capture(runtime, ref)
        total_bytes += len(_codec(encode_text, text, _TEXT_LIMITS))
        if total_bytes > _TEXT_LIMITS.max_bytes:
            _refuse("size_limit")
        sources.append(source)
        _output_bytes(result, inherited)
        offset = 0
        while (start := text.find(query, offset)) != -1:
            if len(matches) == request["max_matches"]:
                _refuse("size_limit")
            end = start + len(query)
            excerpt_start, excerpt_end = max(0, start - context), min(len(text), end + context)
            matches.append({"source": source, "start": start, "end": end,
                            "excerpt_start": excerpt_start, "excerpt_end": excerpt_end,
                            "excerpt": text[excerpt_start:excerpt_end]})
            _output_bytes(result, inherited)
            offset = end
    # Detach repeated source dictionaries as well as the caller-owned request.
    return _codec(decode_json, _output_bytes(result, inherited), _OUTPUT_LIMITS)


def _search_page(runtime, request, inherited=()):
    matches, sources = [], []
    payload = {"matches": matches, "offset": request["offset"], "next_offset": None}
    result = {"value": {"kind": "json", "value": payload}, "sources": sources}
    total_bytes, remaining = 0, request["offset"]
    query, context = request["query"], request["context_chars"]
    for ref in request["captures"]:
        text, source = _capture(runtime, ref)
        total_bytes += len(_codec(encode_text, text, _TEXT_LIMITS))
        if total_bytes > _TEXT_LIMITS.max_bytes:
            _refuse("size_limit")
        sources.append(source)
        # Lookahead stops matching, but later storage and text budgets still apply.
        if payload["next_offset"] is not None:
            continue
        position = 0
        while (start := text.find(query, position)) != -1:
            end = start + len(query)
            position = end
            if remaining:
                remaining -= 1
                continue
            if len(matches) == request["limit"]:
                payload["next_offset"] = request["offset"] + len(matches)
                break
            excerpt_start, excerpt_end = max(0, start - context), min(len(text), end + context)
            matches.append({"source": source, "start": start, "end": end,
                            "excerpt_start": excerpt_start, "excerpt_end": excerpt_end,
                            "excerpt": text[excerpt_start:excerpt_end]})
    # Budget the completed bounded page: replacing null with a next offset can
    # shrink its encoding, and inherited capture Sources may already be present.
    return _codec(decode_json, _output_bytes(result, inherited), _OUTPUT_LIMITS)


def passage_search_definition(code):
    """Declare an empty-state read leaf without accessing or publishing sources."""
    return _definition(code, _FIELDS, "execute_search")


def passage_page_definition(code):
    """Declare the stateless page read leaf with an explicit Run action."""
    return _definition(code, _PAGE_FIELDS, "execute_page")


def wired_page_definition(code):
    """Declare a page reader over ordered saved Capture wires and editable inputs."""
    definition = _definition(code, _PAGE_FIELDS, "execute_wired_page")
    page = ports(definition)
    definition["ports"] = [
        {"id": "captures", "direction": "in", "mode": "value", "cardinality": "many",
         "type": ports(saved_output_definition(code, "capture"))["value"]["type"]},
        {"id": "query", "direction": "in", "mode": "value", "cardinality": "one",
         "type": ports(text_definition(code))["value"]["type"]},
        {"id": "options", "direction": "in", "mode": "value", "cardinality": "one",
         "type": detached(page["value"]["type"])},
        page["run"], page["value"]]
    definition["defaults"]["options"] = {"kind": "json", "value": {}}
    return definition


def _definition(code, fields, entrypoint):
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = entrypoint
    tagged = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    request = detached(tagged)
    request["properties"]["value"] = {
        "type": "object", "required": ["captures", "query"], "additionalProperties": False,
        "properties": {field: {} for field in sorted(fields)}}
    return {"ports": [
        {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
         "type": {"type": "null"}},
        {"id": "request", "direction": "in", "mode": "value", "cardinality": "one",
         "type": request},
        {"id": "value", "direction": "out", "mode": "value", "cardinality": "one", "type": tagged}],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code}}


def execute_search(context, inputs):
    """Retained Python leaf ABI; Runtime owns deliberate execution persistence."""
    return _execute(context, inputs)


def execute_page(context, inputs):
    """Retained page leaf ABI; each preview or Run reads one explicit page."""
    return _execute(context, inputs, page=True)


def _execute(context, inputs, *, page=False):
    if type(inputs) is not dict or set(inputs) != {"request"}:
        _refuse("invalid_selection")
    observation = inputs["request"]
    if type(observation) is not dict or set(observation) != {"value", "sources"}:
        _refuse("invalid_selection")
    tagged = observation["value"]
    if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
            or type(tagged["kind"]) is not str or tagged["kind"] != "json"):
        _refuse("invalid_selection")
    request = _request(tagged["value"], page=page)
    try:
        validate_record("Observation", observation, "invalid_selection")
    except ApiError as error:
        _refuse(error.error["code"] if error.error["code"] in ("invalid_utf8", "size_limit")
                else "invalid_selection")
    inherited = detached(observation["sources"]) + [{"kind": "definition", **detached(context.definition)}]
    operation = _search_page if page else _search
    return {"value": operation(context.runtime, request, inherited)}


def execute_wired_page(context, inputs):
    """Search ordered Capture values after validating all resolved observations."""
    names = ("captures", "query", "options")
    if type(inputs) is not dict or set(inputs) != set(names):
        _refuse("invalid_selection")
    try:
        inputs = detached(inputs)
        for name in names:
            validate_record("Observation", inputs[name], "invalid_selection")
        definition = validate_record("DefinitionRef", context.definition, "invalid_selection")
    except ApiError as error:
        _refuse(error.error["code"] if error.error["code"] in ("invalid_utf8", "size_limit")
                else "invalid_selection")
    values, query, options = (inputs[name]["value"] for name in names)
    if (values["kind"] != "json" or type(values["value"]) is not list or query["kind"] != "text"
            or options["kind"] != "json" or type(options["value"]) is not dict
            or options["value"].keys() - {"offset", "limit", "context_chars"}):
        _refuse("invalid_selection")
    captures = []
    for item in values["value"]:
        if (type(item) is not dict or set(item) != {"kind", "value"}
                or item["kind"] != "capture"):
            _refuse("invalid_selection")
        captures.append(item["value"])
    request = _request({"captures": captures, "query": query["value"], **options["value"]}, page=True)
    inherited = [source for name in names for source in inputs[name]["sources"]]
    inherited.append({"kind": "definition", **detached(definition)})
    return {"value": _search_page(context.runtime, request, inherited)}
