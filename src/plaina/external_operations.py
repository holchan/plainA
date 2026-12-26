"""Injected external operations; provider-owned lifecycle, no scheduling or retry."""

from typing import Protocol

from plaina.api import ApiError, check_schema, validate_record, validate_schema
from plaina.serialization import Limits, SerializationError, decode_json, encode_json


CONTRACT = "plaina.external-operation/1"
MAX_RECORD_BYTES = 65_536
_RECORD_LIMITS = Limits(max_bytes=MAX_RECORD_BYTES, max_depth=32, max_values=10_000)
_REQUEST_LIMITS = Limits(max_bytes=16_384, max_depth=24, max_values=4096)
_NATIVE_LIMITS = Limits(max_bytes=32_768, max_depth=24, max_values=4096)
_ID = {"type": "string", "minLength": 1, "maxLength": 256}


def _object(properties, required=None):
    return {"type": "object", "properties": properties,
            "required": list(properties) if required is None else required,
            "additionalProperties": False}


_DESCRIPTION = _object({
    "provider_id": _ID, "operation_id": _ID, "revision": _ID,
    "inputs": {"type": "object", "maxProperties": 32,
               "additionalProperties": {"type": "object"}},
    "outputs": {"type": "object", "maxProperties": 32,
                "additionalProperties": {"type": "object"}},
    "preconditions": {"type": "object"},
    "execution": {"type": "object"},
    "capabilities": _object({"inspect": {"type": "boolean"},
                              "cancel": {"type": "boolean"}}),
})
_REQUEST = _object({
    "provider_id": _ID, "operation_id": _ID, "invocation_id": _ID,
    "expected_revision": _ID, "preconditions": {"type": "object"},
    "inputs": {"type": "object", "maxProperties": 32},
})
_NATIVE = _object({
    "provider_id": _ID, "operation_id": _ID, "invocation_id": _ID,
    "revision": {"anyOf": [_ID, {"type": "null"}]},
    "handle": {},
    "status": {"enum": ["unknown", "accepted", "running", "succeeded",
                         "failed", "cancelled"]},
    "outputs": {"anyOf": [{"type": "object", "maxProperties": 32},
                            {"type": "null"}]},
    "error": {"anyOf": [{"type": "object"}, {"type": "null"}]},
})
_RESULT = _object({
    "contract": {"const": CONTRACT}, "request": _REQUEST,
    "dispatch": {"enum": ["observed", "unknown"]}, "native": _NATIVE,
    "error": {"anyOf": [{"type": "object"}, {"type": "null"}]},
})


class Provider(Protocol):
    """Description is inert; invocation alone starts work.

    Providers advertising inspect/cancel also implement methods of those names,
    taking a detached request plus ``handle`` and returning the same native
    observation shape as invoke (or None for an absent observation). Inspection
    must only read existing work; cancellation must never start it again.
    Preconditions and semantic state are enforced by the provider at consequence.
    """

    def describe(self, operation_id: str) -> dict: ...

    def invoke(self, request: dict) -> dict | None: ...


def _bounded(value, code, limits):
    try:
        return decode_json(encode_json(value, limits=limits), limits=limits)
    except SerializationError as error:
        category = "size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "number_limit"} else code
        raise ApiError(category, "External operation requires bounded finite UTF-8 JSON") from None


def _error(code, message):
    return ApiError(code, message).error


def _ports(ports, observations, code, *, complete):
    if type(observations) is not dict or set(observations) - set(ports):
        raise ApiError(code, "Observation ports differ from the declared capabilities")
    if complete and set(observations) != set(ports):
        raise ApiError(code, "Required observation ports are missing")
    for name, observation in observations.items():
        validate_record("Observation", observation, code)
        validate_schema(ports[name], observation["value"], code)


def _request(description, value):
    request = _bounded(value, "invalid_selection", _REQUEST_LIMITS)
    validate_schema(_REQUEST, request, "invalid_selection")
    if any(request[key] != description[key] for key in ("provider_id", "operation_id")):
        raise ApiError("invalid_selection", "Request belongs to another provider or operation")
    if request["expected_revision"] != description["revision"]:
        raise ApiError("source_changed", "Operation description revision changed")
    _ports(description["inputs"], request["inputs"], "invalid_selection", complete=True)
    validate_schema(description["preconditions"], request["preconditions"], "invalid_selection")
    return request


def _preview(description, invocation_id, inputs, preconditions):
    return _request(description, {
        "provider_id": description["provider_id"], "operation_id": description["operation_id"],
        "invocation_id": invocation_id, "expected_revision": description["revision"],
        "preconditions": {} if preconditions is None else preconditions, "inputs": inputs})


def request_preview_definition(code: dict, operation: "ExternalOperation", capability: str) -> dict:
    """Project the invoke inputs onto a pure leaf retaining this module's Code."""
    from plaina.external_nodes import external_definition

    definition = external_definition(code, operation, capability)
    definition["ports"] = [port for port in definition["ports"] if port["direction"] == "in"]
    definition["ports"].extend([
        {"id": "draft_id", "direction": "in", "mode": "value", "cardinality": "one",
         "type": _object({"kind": {"const": "text"}, "value": {"type": "string"}})},
        {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
         "type": _object({"kind": {"const": "json"}, "value": {}})},
    ])
    definition["execution"] = {"behavior": "pure", "effects": []}
    definition["implementation"]["code"]["entrypoint"] = "execute_request_preview"
    validate_record("Definition", definition, "invalid_declaration")
    return definition


def execute_request_preview(context, inputs):
    """Return a draft, not an execution identity or a provider observation."""
    description = inputs["binding"]["value"]["value"]["description"]
    observations = {key[3:]: value for key, value in inputs.items() if key.startswith("in.")}
    request = _preview(description, inputs["draft_id"]["value"]["value"], observations,
                       inputs["preconditions"]["value"]["value"])
    return {"value": {"kind": "json", "value": request}}


class ExternalOperation:
    """One explicitly injected provider and pinned operation description.

    No mutable lifecycle cache, registry, background activity, persistence,
    idempotency promise, or automatic retry is provided. Callers retain results.
    Each explicit invoke is a new dispatch attempt, even with a repeated ID.
    """

    def __init__(self, provider: Provider, operation_id: str):
        validate_schema(_ID, operation_id, "invalid_selection")
        description = _bounded(provider.describe(operation_id), "invalid_declaration",
                               _REQUEST_LIMITS)
        validate_schema(_DESCRIPTION, description, "invalid_declaration")
        if description["operation_id"] != operation_id:
            raise ApiError("invalid_declaration", "Provider described another operation")
        validate_record("Behavior", description["execution"], "invalid_declaration")
        if description["execution"]["behavior"] != "explicit":
            raise ApiError("invalid_declaration", "External invocation must be explicit")
        for ports in (description["inputs"], description["outputs"]):
            for name, schema in ports.items():
                validate_schema(_ID, name, "invalid_declaration")
                check_schema(schema)
        check_schema(description["preconditions"])
        for method in ("invoke", "inspect", "cancel"):
            if (method == "invoke" or description["capabilities"][method]) and not callable(
                    getattr(provider, method, None)):
                raise ApiError("invalid_declaration", "Advertised provider method is unavailable")
        self._provider = provider
        self._description = encode_json(description, limits=_REQUEST_LIMITS)

    def describe(self) -> dict:
        """Return a detached declaration, without consulting or invoking work."""
        return decode_json(self._description, limits=_REQUEST_LIMITS)

    def preview(self, invocation_id: str, inputs: dict, *, preconditions=None) -> dict:
        """Validate/capture an editable request; do not invoke any provider work."""
        return _preview(self.describe(), invocation_id, inputs, preconditions)

    def _native(self, value, request):
        native = _bounded(value, "invalid_result", _NATIVE_LIMITS)
        validate_schema(_NATIVE, native, "invalid_result")
        if any(native[key] != request[key] for key in (
                "provider_id", "operation_id", "invocation_id")):
            raise ApiError("invalid_result", "Provider observation correlation differs")
        if native["error"] is not None:
            validate_record("Error", native["error"], "invalid_result")
        status = native["status"]
        if status == "succeeded" and (native["outputs"] is None or native["error"] is not None):
            raise ApiError("invalid_result", "Native success requires outputs and no error")
        if status == "failed" and native["error"] is None:
            raise ApiError("invalid_result", "Native failure requires error evidence")
        if native["outputs"] is not None:
            _ports(self.describe()["outputs"], native["outputs"], "invalid_result",
                   complete=status == "succeeded")
        return native

    def _unknown(self, request, handle=None):
        return {**{key: request[key] for key in ("provider_id", "operation_id", "invocation_id")},
                "revision": None, "handle": handle, "status": "unknown",
                "outputs": None, "error": None}

    def _result(self, value):
        result = _bounded(value, "invalid_selection", _RECORD_LIMITS)
        validate_schema(_RESULT, result, "invalid_selection")
        _request(self.describe(), result["request"])
        if result["dispatch"] == "unknown":
            # This local envelope can grow when a short revision becomes null.
            # Use the retained record budget, preserving the complete route,
            # and require canonical unknown evidence rather than native claims.
            if result["native"] != self._unknown(result["request"], result["native"]["handle"]):
                raise ApiError("invalid_selection", "Unknown dispatch requires an unknown native envelope")
        else:
            self._native(result["native"], result["request"])
        if result["error"] is not None:
            validate_record("Error", result["error"], "invalid_selection")
        return result

    def _call(self, method, request, handle=None):
        result = {"contract": CONTRACT, "request": request, "dispatch": "unknown",
                  "native": self._unknown(request, handle), "error": None}
        argument = request if method == "invoke" else {**request, "handle": handle}
        # Provider exceptions are ambiguous after crossing the dispatch boundary.
        # Never expose exception payloads or retry a possibly accepted operation.
        try:
            response = getattr(self._provider, method)(
                _bounded(argument, "invalid_selection", _RECORD_LIMITS))
        except Exception:
            result["error"] = _error("dispatch_unknown", "Provider call raised; reconcile existing work")
        else:
            if response is None:
                result["error"] = _error("dispatch_unknown", "No provider observation; reconcile existing work")
            else:
                try:
                    native = self._native(response, request)
                    # Readback may omit a fresh handle. Bound the combined native
                    # record as well as the response before accepting evidence.
                    if native["handle"] is None:
                        native["handle"] = handle
                    native = self._native(native, request)
                except ApiError as error:
                    result["error"] = error.error
                else:
                    result.update(dispatch="observed", native=native)
        try:
            self._observation(result)
        except ApiError as error:
            if result["dispatch"] != "observed" or error.error["code"] != "size_limit":
                raise
            result.update(dispatch="unknown", error=error.error,
                          native=self._unknown(request, result["native"]["handle"]))
            self._observation(result)
        return result

    def invoke(self, request: dict) -> dict:
        """Deliberately dispatch once. The provider checks native preconditions."""
        return self._call("invoke", _request(self.describe(), request))

    def _lifecycle(self, method, result):
        previous = self._result(result)
        if not self.describe()["capabilities"][method]:
            raise ApiError("unsupported_operation", "Provider does not support this lifecycle operation")
        if previous["native"]["handle"] is None:
            raise ApiError("missing_reference", "No native handle; reconcile with the provider")
        return self._call(method, previous["request"], previous["native"]["handle"])

    def inspect(self, result: dict) -> dict:
        """Read existing work only; never invoke, retry or advance it locally."""
        return self._lifecycle("inspect", result)

    def cancel(self, result: dict) -> dict:
        """Request native cancellation; its response determines observed status."""
        return self._lifecycle("cancel", result)

    def as_observation(self, result: dict) -> dict:
        """Wrap evidence as an ordinary runtime JSON Observation, retaining sources.

        A node successfully returning this value establishes local evidence
        capture, not provider completion. Consumers must inspect native.status.
        """
        return self._observation(self._result(result))

    def _observation(self, result):
        observations = list(result["request"]["inputs"].values())
        observations.extend((result["native"]["outputs"] or {}).values())
        sources = []
        for observation in observations:
            for source in observation["sources"]:
                if source not in sources:
                    sources.append(source)
        observation = {"value": {"kind": "json", "value": result}, "sources": sources}
        observation = _bounded(observation, "invalid_result", _RECORD_LIMITS)
        validate_record("Observation", observation, "invalid_result")
        return observation
