"""Bounded dashboard snapshots derived from canonical execution history."""

from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime
import math
import re

from plaina.api import ApiError, detached, validate_record, validate_schema
from plaina.run_history import RunHistory
from plaina.serialization import SerializationError, decode_json, encode_json


_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d"
    r"(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", re.IGNORECASE)


def _number(value):
    if type(value) not in (int, float) or value < 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _timestamp(value):
    # Match the dashboard's explicit epoch-millisecond or zoned ISO contract.
    if type(value) in (int, float):
        return value if abs(value) <= 8.64e15 and math.isfinite(value) else None
    if type(value) is str and _TIMESTAMP.fullmatch(value):
        try:
            datetime.fromisoformat(value.upper())
        except ValueError:
            return None
        return value
    return None


def _execution(record, labels):
    execution = deepcopy(record)
    execution_id = record["execution_id"]
    label = labels.get(execution_id, execution_id)
    if type(label) is not str:
        raise TypeError("Execution labels must be strings")
    source = record.get("timings")
    source = source if isinstance(source, dict) else {}
    timings = {key: _timestamp(source.get(key))
               for key in ("accepted_at", "started_at", "finished_at")}
    dashboard_start = timings["started_at"]
    if source.get("finished_at") is not None and timings["finished_at"] is None:
        # A null dashboard finish permits its active clock. Withhold only the
        # start alias so an invalid supplied finish keeps elapsed time unknown.
        dashboard_start = None
    duration = source.get("duration_ms")
    timings["duration_ms"] = duration if _number(duration) else None
    source_usage = record.get("usage")
    usage = None
    if isinstance(source_usage, dict):
        if any(type(key) is not str for key in source_usage):
            raise TypeError("Usage metric names must be strings")
        usage = {key: value if _number(value) else None
                 for key, value in source_usage.items()}
    execution.update(id=execution_id, label=label, timings=timings,
                     startedAt=dashboard_start, finishedAt=timings["finished_at"],
                     usage=usage)
    return execution


class Telemetry:
    """Borrow RunHistory without owning workspace lifecycle or caller UI state."""

    def __init__(self, history: RunHistory):
        if not isinstance(history, RunHistory):
            raise TypeError("Telemetry requires RunHistory")
        self.history = history

    def snapshot(self, *, limit=100, cursor=None, status=None, target=None, parent=None,
                 labels=None):
        """Return {executions, next_cursor, through}, newest creation first.

        Parent is None (all), 'root', or an execution Ref (direct children).
        Limit, cursor and exact filters follow RunHistory.page. Labels optionally
        map execution IDs to caller-owned display text, never historical names.
        No receipt, status or dispatch observation is interpreted as another.
        """
        if labels is None:
            labels = {}
        if not isinstance(labels, Mapping):
            raise TypeError("Execution labels must be a mapping")
        page = self.history.page(limit=limit, cursor=cursor, status=status, target=target,
                                 parent=parent)
        return {"executions": [_execution(record, labels) for record in page["records"]],
                "next_cursor": deepcopy(page["next_cursor"]), "through": page["through"]}


_JSON = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}
_REQUEST = deepcopy(_JSON)
_REQUEST["properties"]["value"] = {
    "type": "object", "additionalProperties": False,
    "properties": {"limit": {}, "cursor": {}, "status": {}, "target": {},
                   "parent": {"oneOf": [
                       {"type": "null"}, {"const": "root"},
                       {"type": "object", "required": ["workspace", "object"],
                        "additionalProperties": False,
                        "properties": {"workspace": {"type": "string", "minLength": 1},
                                       "object": {"type": "string", "minLength": 1}}}]},
                   "labels": {"type": ["object", "null"],
                              "additionalProperties": {"type": "string"}}}}


def telemetry_definition(code):
    """Declare a read node backed by caller-retained source and artifact pins."""
    code = detached(code)
    code["entrypoint"] = "execute_snapshot"
    return detached({
        "ports": [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "request", "direction": "in", "mode": "value", "cardinality": "one",
             "type": _REQUEST},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": _JSON}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code}})


def _bounded_json(value):
    try:
        return decode_json(encode_json(value))
    except SerializationError as error:
        code = "size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "number_limit"} else "invalid_selection"
        raise ApiError(code, "Telemetry value rejected: " + error.code) from None


def execute_snapshot(context, inputs):
    """Observe one bounded canonical page using the runtime's open workspace.

    The Runtime supplies Observations on input and retains output only for an
    explicit occurrence. Current evaluation creates no execution or saved result.
    """
    inputs = _bounded_json(inputs)
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_selection", "Telemetry requires one request observation")
    observation = inputs["request"]
    validate_record("Observation", observation, "invalid_selection")
    validate_schema(_REQUEST, observation["value"], "invalid_selection")
    request = observation["value"]["value"]
    snapshot = Telemetry(RunHistory(context.runtime.workspace)).snapshot(**request)
    return {"value": {"kind": "json", "value": _bounded_json(snapshot)}}
