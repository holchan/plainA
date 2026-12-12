"""Pure planning for caller-driven manual, interval and selected-event triggers.

This module computes candidate occurrences only. It starts no clock, thread,
subscription or execution. Callers own persisted state and must atomically save
the state returned by :func:`claim` with their own durable delivery record when
they need recovery across process failure.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from fractions import Fraction
from hashlib import sha256
from itertools import islice
import json

from plaina import events
from plaina.api import ApiError, decode, detached, encode, validate_record, validate_schema
from plaina.serialization import Limits, SerializationError, decode_json, encode_json


MAX_TRIGGERS = 256
MAX_EVENTS = events.MAX_BATCH
MAX_CLAIMS = 1024
_STATE_LIMITS = Limits(max_bytes=1_048_576, max_depth=3, max_values=70_000)


def _text(value, name):
    if type(value) is not str or not value or len(value) > 256:
        raise ValueError(f"{name} must be a nonempty string of at most 256 characters")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeError:
        raise ValueError(f"{name} must be valid UTF-8") from None
    return value


def _number(value, name, *, positive=False):
    if type(value) not in (int, Fraction):
        raise ValueError(f"{name} must be an integer or Fraction")
    value = Fraction(value)
    if (positive and value <= 0) or (not positive and value < 0):
        raise ValueError(f"{name} is outside its valid range")
    return value


def _scope_id(scope, trigger_id):
    return (_text(scope, "scope"), _text(trigger_id, "trigger_id"))


def _bounded(values, limit, label):
    result = tuple(islice(iter(values), limit + 1))
    if len(result) > limit:
        raise ValueError(f"{label} exceeds the limit of {limit}")
    return result


@dataclass(frozen=True)
class Manual:
    """A manual definition activated only by a caller-supplied request ID."""

    id: str
    scope: str = "default"

    def __post_init__(self):
        _scope_id(self.scope, self.id)


@dataclass(frozen=True)
class Interval:
    """A fixed-cadence interval anchored at ``start`` in caller time units."""

    id: str
    every: int | Fraction
    start: int | Fraction = 0
    missed: str = "coalesce"
    scope: str = "default"

    def __post_init__(self):
        _scope_id(self.scope, self.id)
        _number(self.every, "every", positive=True)
        _number(self.start, "start")
        if self.missed not in ("all", "coalesce", "skip"):
            raise ValueError("missed must be all, coalesce or skip")


@dataclass(frozen=True, init=False)
class SelectedEvent:
    """A trigger for public ``plaina.events`` reference/kind selections."""

    id: str
    scope: str = "default"
    _selector_json: bytes = field(repr=False)

    def __init__(self, id: str, selector: dict, scope: str = "default"):
        _scope_id(scope, id)
        # Use the existing public event contract to validate selector shape.
        events.select({"changes": [], "cursor": "trigger-validation", "reset": False}, selector)
        object.__setattr__(self, "id", id)
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "_selector_json", encode(selector))

    @property
    def selector(self) -> dict:
        """Return a detached view of the retained selector."""
        return decode(self._selector_json)


@dataclass(frozen=True, init=False)
class Occurrence:
    """One proposed delivery with a deterministic identity and cause."""

    id: str
    scope: str
    trigger_id: str
    kind: str
    cause: str
    scheduled_at: Fraction | None = None
    interval_slot: int | None = None
    _event_json: bytes = field(repr=False)

    def __init__(self, id: str, scope: str, trigger_id: str, kind: str, cause: str,
                 scheduled_at: Fraction | None = None, event: dict | None = None,
                 interval_slot: int | None = None):
        object.__setattr__(self, "id", id)
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "trigger_id", trigger_id)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "cause", cause)
        object.__setattr__(self, "scheduled_at", scheduled_at)
        object.__setattr__(self, "interval_slot", interval_slot)
        object.__setattr__(self, "_event_json", encode(event))

    @property
    def event(self) -> dict | None:
        """Return detached event evidence without changing its captured identity."""
        return decode(self._event_json)


@dataclass(frozen=True)
class State:
    """Caller-owned dedupe, cancellation and interval progress snapshot."""

    claimed: frozenset[str] = frozenset()
    cancelled: frozenset[tuple[str, str]] = frozenset()
    interval_through: tuple[tuple[str, str, int], ...] = ()

    def __post_init__(self):
        if type(self.claimed) is not frozenset or len(self.claimed) > 65536:
            raise ValueError("claimed must be a bounded frozenset")
        for identity in self.claimed:
            _text(identity, "claimed occurrence ID")
        if type(self.cancelled) is not frozenset or len(self.cancelled) > MAX_TRIGGERS:
            raise ValueError("cancelled must be a bounded frozenset")
        for key in self.cancelled:
            if type(key) not in (tuple, list) or len(key) != 2:
                raise ValueError("cancelled entries must contain scope and trigger ID")
            _scope_id(*key)
        if type(self.interval_through) is not tuple or len(self.interval_through) > MAX_TRIGGERS:
            raise ValueError("interval_through must be a bounded tuple")
        seen = set()
        for row in self.interval_through:
            if type(row) is not tuple or len(row) != 3:
                raise ValueError("interval progress entries must be triples")
            scope, trigger_id, slot = row
            key = _scope_id(scope, trigger_id)
            if key in seen or type(slot) is not int or slot < 0:
                raise ValueError("interval progress must have unique IDs and nonnegative slots")
            seen.add(key)

    def cancel(self, trigger: Manual | Interval | SelectedEvent) -> "State":
        """Return state with this trigger scope cancelled; no work is emitted."""
        if not isinstance(trigger, (Manual, Interval, SelectedEvent)):
            raise ValueError("trigger must be a trigger definition")
        key = _scope_id(trigger.scope, trigger.id)
        return replace(self, cancelled=self.cancelled | {key})

    def resume(self, trigger: Manual | Interval | SelectedEvent) -> "State":
        """Return state with this trigger scope enabled again."""
        if not isinstance(trigger, (Manual, Interval, SelectedEvent)):
            raise ValueError("trigger must be a trigger definition")
        key = _scope_id(trigger.scope, trigger.id)
        return replace(self, cancelled=self.cancelled - {key})


def encode_state(state: State) -> bytes:
    """Encode a version 1 checkpoint without I/O or delivery.

    Budgets are 1 MiB of UTF-8 JSON, 3 container levels and 70,000 values
    (including keys). Set fields use Unicode lexicographic order; interval
    progress retains its tuple order. Oversize state is refused, never evicted.
    """
    if type(state) is not State:
        raise SerializationError("invalid_trigger_state")
    # Reuse the same validation as an explicitly constructed caller snapshot.
    State(state.claimed, state.cancelled, state.interval_through)
    return encode_json({
        "version": 1,
        "claimed": sorted(state.claimed),
        "cancelled": [list(key) for key in sorted(state.cancelled)],
        "interval_through": [list(row) for row in state.interval_through],
    }, limits=_STATE_LIMITS)


def decode_state(data: bytes) -> State:
    """Validate a complete version 1 checkpoint and return a new State.

    Only bytes are accepted. Refusals raise payload-free SerializationError
    (a ValueError); no existing state is changed and no work is submitted.
    """
    if type(data) is not bytes:
        raise SerializationError("unsupported_type")
    value = decode_json(data, limits=_STATE_LIMITS)
    if type(value) is not dict or value.keys() != {
            "version", "claimed", "cancelled", "interval_through"}:
        raise SerializationError("invalid_trigger_state")
    if type(value["version"]) is not int:
        raise SerializationError("invalid_trigger_state")
    if value["version"] != 1:
        raise SerializationError("unsupported_trigger_state_version")
    claimed, cancelled, progress = (value[name] for name in
                                    ("claimed", "cancelled", "interval_through"))
    if (type(claimed) is not list or type(cancelled) is not list
            or type(progress) is not list
            or any(type(identity) is not str for identity in claimed)
            or any(type(row) is not list or len(row) != 2
                   or any(type(part) is not str for part in row) for row in cancelled)
            or any(type(row) is not list or len(row) != 3 for row in progress)):
        raise SerializationError("invalid_trigger_state")
    claimed_ids = frozenset(claimed)
    cancelled_keys = frozenset(tuple(row) for row in cancelled)
    if len(claimed_ids) != len(claimed) or len(cancelled_keys) != len(cancelled):
        raise SerializationError("invalid_trigger_state")
    try:
        # State rejects duplicate progress keys instead of merging their slots.
        return State(claimed_ids, cancelled_keys, tuple(tuple(row) for row in progress))
    except ValueError:
        raise SerializationError("invalid_trigger_state") from None


@dataclass(frozen=True)
class Plan:
    """Frozen proposal container. Claiming it returns a new caller-owned State."""

    occurrences: tuple[Occurrence, ...]
    skipped_through: tuple[tuple[str, str, int], ...] = ()


def _digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return sha256(encoded).hexdigest()


def _occurrence(scope, trigger_id, kind, cause, **fields):
    identity = {"scope": scope, "trigger": trigger_id, "kind": kind, "cause": cause}
    if "event" in fields:
        identity["event"] = fields["event"]
    occurrence_id = _digest(identity)
    return Occurrence(occurrence_id, scope, trigger_id, kind, cause, **fields)


def due(triggers: Iterable[Manual | Interval | SelectedEvent], now: int | Fraction,
        event_batch: dict, state: State, *, manual_requests: Iterable[tuple[str, str, str]] = (),
        max_occurrences: int = MAX_CLAIMS) -> Plan:
    """Plan due occurrences from supplied time, event hints, requests and state.

    ``manual_requests`` contains ``(scope, trigger_id, request_id)`` triples.
    Event hints are matched through ``plaina.events``;
    duplicate identical hints collapse to one occurrence. Reset batches never
    create event occurrences. The returned plan does not mutate ``state``.
    """
    now = _number(now, "now")
    if type(state) is not State:
        raise ValueError("state must be a State snapshot")
    if type(max_occurrences) is not int or not 1 <= max_occurrences <= MAX_CLAIMS:
        raise ValueError(f"max_occurrences must be from 1 to {MAX_CLAIMS}")
    trigger_rows = _bounded(triggers, MAX_TRIGGERS, "trigger definitions")
    keys = []
    for trigger in trigger_rows:
        if not isinstance(trigger, (Manual, Interval, SelectedEvent)):
            raise ValueError("triggers must be Manual, Interval or SelectedEvent definitions")
        keys.append(_scope_id(trigger.scope, trigger.id))
    if len(keys) != len(set(keys)):
        raise ValueError("trigger IDs must be unique within each scope")

    if type(event_batch) is not dict:
        raise ValueError("event_batch must use the public event batch contract")
    # A shared validation call handles batch bounds and required fields.
    events.select(event_batch, {"refs": [{"workspace": "trigger-validation", "object": "trigger-validation"}],
                                 "kinds": ["trigger-validation"]})
    if type(event_batch["changes"]) is not list or len(event_batch["changes"]) > MAX_EVENTS:
        raise ValueError("event batch exceeds the public event limit")

    request_rows = _bounded(manual_requests, MAX_CLAIMS, "manual requests")
    requests = set()
    for request in request_rows:
        if type(request) not in (tuple, list) or len(request) != 3:
            raise ValueError("manual requests must be (scope, trigger_id, request_id) triples")
        requests.add((_text(request[0], "scope"), _text(request[1], "trigger_id"),
                      _text(request[2], "request_id")))

    progress = {(scope, trigger_id): slot for scope, trigger_id, slot in state.interval_through}
    if len(progress) != len(state.interval_through) or any(type(slot) is not int or slot < 0 for slot in progress.values()):
        raise ValueError("interval progress must contain unique IDs and nonnegative slots")
    planned = []
    skips = []
    for trigger in trigger_rows:
        scope, trigger_id = trigger.scope, trigger.id
        if (scope, trigger_id) in state.cancelled:
            continue
        if isinstance(trigger, Manual):
            for requested_scope, requested_id, request_id in sorted(requests):
                if (requested_scope, requested_id) == (scope, trigger_id):
                    occurrence = _occurrence(scope, trigger_id, "manual", request_id)
                    if occurrence.id not in state.claimed:
                        planned.append(occurrence)
        elif isinstance(trigger, Interval):
            every, start = Fraction(trigger.every), Fraction(trigger.start)
            if now < start:
                continue
            last = int((now - start) // every)
            first = progress.get((scope, trigger_id), -1) + 1
            if first > last:
                continue
            if trigger.missed == "all":
                slots = range(first, min(last + 1, first + max_occurrences))
            elif trigger.missed == "coalesce":
                slots = (last,)
            elif last > first:
                skips.append((scope, trigger_id, last))
                continue
            else:
                slots = (first,)
            for slot in slots:
                scheduled = start + every * slot
                occurrence = _occurrence(scope, trigger_id, "interval",
                    f"slot:{slot}@{scheduled.numerator}/{scheduled.denominator}",
                    scheduled_at=scheduled, interval_slot=slot)
                if occurrence.id not in state.claimed:
                    planned.append(occurrence)
        else:
            if event_batch["reset"]:
                continue
            matches = {}
            for hint in event_batch["changes"]:
                if events.match(hint, trigger.selector):
                    occurrence = _occurrence(scope, trigger_id, "event", "selected event",
                                             event=hint)
                    matches[occurrence.id] = occurrence
            planned.extend(item for identity, item in sorted(matches.items())
                           if identity not in state.claimed)

    planned.sort(key=lambda item: (item.scope, item.trigger_id,
                                   item.interval_slot if item.interval_slot is not None else -1,
                                   item.id))
    return Plan(tuple(planned[:max_occurrences]), tuple(sorted(skips)))


def claim(plan: Plan, state: State, *, occurrence_ids: Iterable[str] | None = None) -> tuple[tuple[Occurrence, ...], State]:
    """Claim selected proposals in a new snapshot, without delivering effects.

    Repeating a claim against the returned state yields no duplicate IDs.
    Persist this state with the caller's durable delivery/outbox transaction;
    this in-memory helper is not a cross-process atomic claim primitive.
    """
    if type(plan) is not Plan or type(state) is not State:
        raise ValueError("claim requires a Plan and State")
    requested = None if occurrence_ids is None else set(_bounded(occurrence_ids, MAX_CLAIMS, "occurrence IDs"))
    available = {item.id: item for item in plan.occurrences}
    if requested is not None and (any(type(item) is not str for item in requested)
                                  or not requested <= available.keys()):
        raise ValueError("occurrence_ids must select IDs from this plan")
    progress = {(scope, trigger_id): slot for scope, trigger_id, slot in state.interval_through}
    eligible = tuple(item for item in plan.occurrences
                     if item.id not in state.claimed
                     and (item.scope, item.trigger_id) not in state.cancelled
                     and (item.interval_slot is None
                          or item.interval_slot > progress.get((item.scope, item.trigger_id), -1)))
    chosen = tuple(item for item in eligible if requested is None or item.id in requested)
    if requested is not None:
        selected_slots = {}
        planned_slots = {}
        for item in eligible:
            if item.interval_slot is not None:
                key = (item.scope, item.trigger_id)
                planned_slots.setdefault(key, []).append(item.interval_slot)
                if item.id in requested:
                    selected_slots.setdefault(key, set()).add(item.interval_slot)
        for key, selected in selected_slots.items():
            slots = planned_slots[key]
            if selected != set(slots[:len(selected)]):
                raise ValueError("interval claims must select a due prefix")
    claimed_ids = state.claimed | {item.id for item in chosen}
    for scope, trigger_id, slot in plan.skipped_through:
        if (scope, trigger_id) not in state.cancelled:
            progress[(scope, trigger_id)] = max(progress.get((scope, trigger_id), -1), slot)
    for item in chosen:
        if item.interval_slot is not None:
            key = (item.scope, item.trigger_id)
            progress[key] = max(progress.get(key, -1), item.interval_slot)
    next_state = State(claimed_ids, state.cancelled,
                       tuple(sorted((scope, trigger_id, slot)
                                    for (scope, trigger_id), slot in progress.items())))
    return chosen, next_state


def manual(trigger_id: str, *, scope: str = "default") -> Manual:
    """Construct a manual trigger definition."""
    return Manual(trigger_id, scope)


def interval(trigger_id: str, every: int | Fraction, *, start: int | Fraction = 0,
             missed: str = "coalesce", scope: str = "default") -> Interval:
    """Construct an interval trigger definition."""
    return Interval(trigger_id, every, start, missed, scope)


def selected_event(trigger_id: str, selector: dict, *, scope: str = "default") -> SelectedEvent:
    """Construct a selected-event trigger definition."""
    return SelectedEvent(trigger_id, selector, scope)


def trigger_definition(code):
    """Declare a pure planner leaf backed by retained source and artifact pins."""
    code = detached(code)
    code["entrypoint"] = "execute_plan"
    validate_record("Code", code, "invalid_declaration")
    json_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    request_type = detached(json_type)
    request_type["properties"]["value"] = {"type": "object"}
    return {
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "request", "direction": "in", "mode": "value",
             "cardinality": "one", "type": request_type},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": json_type}],
        "defaults": {}, "execution": {"behavior": "pure", "effects": []},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "implementation": {"kind": "python", "code": code}}


def _request_time(value, name, *, positive=False):
    if type(value) is dict and value.keys() == {"numerator", "denominator"}:
        numerator, denominator = value["numerator"], value["denominator"]
        if type(numerator) is not int or type(denominator) is not int or denominator <= 0:
            raise ValueError("invalid rational time")
        value = Fraction(numerator, denominator)
    return _number(value, name, positive=positive)


def _plan_request(request):
    """Validate all supplied inputs before entering the existing planner once."""
    if type(request) is not dict or request.keys() != {
            "triggers", "now", "event_batch", "state", "manual_requests", "max_occurrences"}:
        raise ValueError("invalid request fields")
    rows = request["triggers"]
    if type(rows) is not list or len(rows) > MAX_TRIGGERS:
        raise ValueError("invalid trigger definitions")
    triggers = []
    for row in rows:
        if type(row) is not dict:
            raise ValueError("invalid trigger definition")
        kind = row.get("kind")
        fields = {"kind", "id", "scope"}
        if kind == "interval":
            fields |= {"every", "start", "missed"}
        elif kind == "event":
            fields |= {"selector"}
        elif kind != "manual":
            raise ValueError("invalid trigger kind")
        if row.keys() != fields:
            raise ValueError("invalid trigger fields")
        if kind == "manual":
            trigger = Manual(row["id"], row["scope"])
        elif kind == "interval":
            trigger = Interval(row["id"], _request_time(row["every"], "every", positive=True),
                               _request_time(row["start"], "start"), row["missed"], row["scope"])
        else:
            trigger = SelectedEvent(row["id"], row["selector"], row["scope"])
        triggers.append(trigger)
    keys = [(trigger.scope, trigger.id) for trigger in triggers]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate scoped trigger ID")
    now = _request_time(request["now"], "now")
    checkpoint = decode_state(encode_json(request["state"], limits=_STATE_LIMITS))
    encode_state(checkpoint)
    events.select(request["event_batch"], {
        "refs": [{"workspace": "trigger-validation", "object": "trigger-validation"}],
        "kinds": ["trigger-validation"]})
    requests = request["manual_requests"]
    if type(requests) is not list or len(requests) > MAX_CLAIMS:
        raise ValueError("invalid manual requests")
    for row in requests:
        if type(row) is not list or len(row) != 3:
            raise ValueError("invalid manual request")
        for value in row:
            _text(value, "manual request identity")
    bound = request["max_occurrences"]
    if type(bound) is not int or not 1 <= bound <= MAX_CLAIMS:
        raise ValueError("invalid occurrence bound")
    return due(triggers, now, request["event_batch"], checkpoint,
               manual_requests=requests, max_occurrences=bound)


def execute_plan(context, inputs):
    """Observe a detached JSON request; return proposals without claiming them."""
    try:
        if type(inputs) is not dict or inputs.keys() != {"request"}:
            raise ValueError("invalid planner inputs")
        observation = inputs["request"]
        validate_record("Observation", observation, "invalid_selection")
        envelope = observation["value"]
        validate_schema({"type": "object", "required": ["kind", "value"],
                         "additionalProperties": False,
                         "properties": {"kind": {"const": "json"},
                                        "value": {"type": "object"}}},
                        envelope, "invalid_selection")
        request = decode_json(encode_json(envelope["value"]))
        plan = _plan_request(request)
        occurrences = []
        for item in plan.occurrences:
            scheduled = item.scheduled_at
            occurrences.append({
                "id": item.id, "scope": item.scope, "trigger_id": item.trigger_id,
                "kind": item.kind, "cause": item.cause,
                "scheduled_at": None if scheduled is None else {
                    "numerator": scheduled.numerator, "denominator": scheduled.denominator},
                "interval_slot": item.interval_slot, "event": item.event})
        result = {"occurrences": occurrences,
                  "skipped_through": [list(row) for row in plan.skipped_through]}
        # Refuse the whole result on codec overflow; Runtime also bounds the
        # resulting observations, source evidence and cumulative evaluation.
        encode_json(result)
    except SerializationError as error:
        category = "size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "number_limit"} else "invalid_selection"
        raise ApiError(category, "Trigger plan rejected: " + error.code) from None
    except ApiError:
        raise
    except ValueError:
        raise ApiError("invalid_selection", "Trigger plan request is invalid") from None
    return {"value": {"kind": "json", "value": result}}


def trigger_claim_definition(code):
    """Declare a pure, supplied-state checkpoint proposal, with no adoption."""
    body = trigger_definition(code)
    body["implementation"]["code"]["entrypoint"] = "execute_claim"
    return body


def trigger_state_definition(code):
    """Declare a pure scoped cancellation/resume checkpoint proposal."""
    body = trigger_definition(code)
    body["implementation"]["code"]["entrypoint"] = "execute_state"
    return body


def execute_state(context, inputs):
    """Transform a supplied checkpoint without adopting state or emitting work."""
    try:
        if type(inputs) is not dict or inputs.keys() != {"request"}:
            raise ValueError("invalid state inputs")
        observation = decode_json(encode_json(inputs["request"]))
        validate_record("Observation", observation, "invalid_selection")
        envelope = observation["value"]
        validate_schema(_TRIGGER_REQUEST_SCHEMA, envelope, "invalid_selection")
        request = envelope["value"]
        if request.keys() != {"state", "trigger", "operation"}:
            raise ValueError("invalid state request fields")
        state = decode_state(encode_json(request["state"], limits=_STATE_LIMITS))
        trigger = request["trigger"]
        if type(trigger) is not dict or trigger.keys() != {"id", "scope"}:
            raise ValueError("invalid trigger identity")
        identity = Manual(trigger["id"], trigger["scope"])
        operation = request["operation"]
        if type(operation) is not str or operation not in {"cancel", "resume"}:
            raise ValueError("invalid state operation")
        proposed = state.cancel(identity) if operation == "cancel" else state.resume(identity)
        result = decode_json(encode_state(proposed), limits=_STATE_LIMITS)
        encode_json(result)
    except SerializationError as error:
        category = "size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "number_limit"} else "invalid_selection"
        raise ApiError(category, "Trigger state rejected: " + error.code) from None
    except ApiError as error:
        category = "size_limit" if error.error["code"] == "size_limit" else "invalid_selection"
        raise ApiError(category, "Trigger state request is invalid") from None
    except ValueError:
        raise ApiError("invalid_selection", "Trigger state request is invalid") from None
    return {"value": {"kind": "json", "value": result}}


def _wire_occurrence(item):
    scheduled = item.scheduled_at
    return {
        "id": item.id, "scope": item.scope, "trigger_id": item.trigger_id,
        "kind": item.kind, "cause": item.cause,
        "scheduled_at": None if scheduled is None else {
            "numerator": scheduled.numerator, "denominator": scheduled.denominator},
        "interval_slot": item.interval_slot, "event": item.event}


def _wire_plan(value):
    """Reconstruct only complete, canonical planner evidence, even if unselected."""
    if type(value) is not dict or value.keys() != {"occurrences", "skipped_through"}:
        raise ValueError("invalid plan fields")
    rows, skips = value["occurrences"], value["skipped_through"]
    if type(rows) is not list or len(rows) > MAX_CLAIMS:
        raise ValueError("invalid occurrences")
    if type(skips) is not list or len(skips) > MAX_TRIGGERS:
        raise ValueError("invalid skips")
    occurrences, identities, scopes, slots, cadences = [], set(), {}, {}, {}
    for row in rows:
        if type(row) is not dict or row.keys() != {
                "id", "scope", "trigger_id", "kind", "cause",
                "scheduled_at", "interval_slot", "event"}:
            raise ValueError("invalid occurrence fields")
        key = _scope_id(row["scope"], row["trigger_id"])
        identity = _text(row["id"], "occurrence ID")
        kind, cause = row["kind"], row["cause"]
        if type(kind) is not str or kind not in {"manual", "interval", "event"}:
            raise ValueError("invalid occurrence kind")
        if key in scopes and scopes[key] != kind:
            raise ValueError("inconsistent scoped kind")
        scopes[key] = kind
        scheduled, slot, event = row["scheduled_at"], row["interval_slot"], row["event"]
        fields = {}
        if kind == "interval":
            if (type(scheduled) is not dict
                    or scheduled.keys() != {"numerator", "denominator"}
                    or type(slot) is not int or slot < 0 or event is not None):
                raise ValueError("invalid interval evidence")
            time = _request_time(scheduled, "scheduled_at")
            if (scheduled != {"numerator": time.numerator, "denominator": time.denominator}
                    or (slot > 0 and time == 0)
                    or cause != f"slot:{slot}@{time.numerator}/{time.denominator}"):
                raise ValueError("inconsistent interval evidence")
            previous = slots.get(key)
            if previous is not None and (slot <= previous[0] or time <= previous[1]):
                raise ValueError("inconsistent interval order")
            if previous is not None:
                every = (time - previous[1]) / (slot - previous[0])
                if time - every * slot < 0 or (key in cadences and cadences[key] != every):
                    raise ValueError("inconsistent interval cadence")
                cadences[key] = every
            slots[key] = (slot, time)
            fields = {"scheduled_at": time, "interval_slot": slot}
        else:
            if scheduled is not None or slot is not None:
                raise ValueError("invalid noninterval evidence")
            if kind == "manual":
                _text(cause, "manual cause")
                if event is not None:
                    raise ValueError("invalid manual evidence")
            else:
                if cause != "selected event":
                    raise ValueError("invalid event cause")
                events.project(event, ["ref", "revision", "kind", "command_id"])
                fields = {"event": event}
        item = _occurrence(*key, kind, cause, **fields)
        if identity != item.id or identity in identities:
            raise ValueError("inconsistent occurrence identity")
        identities.add(identity)
        occurrences.append(item)
    order = lambda item: (item.scope, item.trigger_id,
                         item.interval_slot if item.interval_slot is not None else -1, item.id)
    if occurrences != sorted(occurrences, key=order):
        raise ValueError("invalid planner order")
    skip_rows, skip_keys = [], set()
    for row in skips:
        if type(row) is not list or len(row) != 3:
            raise ValueError("invalid skip fields")
        key = _scope_id(row[0], row[1])
        if type(row[2]) is not int or row[2] < 0 or key in skip_keys or key in scopes:
            raise ValueError("inconsistent skip progress")
        skip_keys.add(key)
        skip_rows.append(tuple(row))
    if len(scopes.keys() | skip_keys) > MAX_TRIGGERS or skip_rows != sorted(skip_rows):
        raise ValueError("invalid scoped progress")
    return Plan(tuple(occurrences), tuple(skip_rows))


def execute_claim(context, inputs):
    """Propose a checkpoint from supplied evidence; never adopt it or deliver."""
    try:
        if type(inputs) is not dict or inputs.keys() != {"request"}:
            raise ValueError("invalid claim inputs")
        # Strictly detach the complete observation before inspecting or hashing
        # evidence. Runtime separately bounds observations and cumulative capture.
        observation = decode_json(encode_json(inputs["request"]))
        validate_record("Observation", observation, "invalid_selection")
        envelope = observation["value"]
        validate_schema(_TRIGGER_REQUEST_SCHEMA, envelope, "invalid_selection")
        request = envelope["value"]
        if request.keys() != {"plan", "state", "occurrence_ids"}:
            raise ValueError("invalid claim request fields")
        plan = _wire_plan(request["plan"])
        state = decode_state(encode_json(request["state"], limits=_STATE_LIMITS))
        encode_state(state)
        selected = request["occurrence_ids"]
        if selected is not None:
            if type(selected) is not list or len(selected) > MAX_CLAIMS:
                raise ValueError("invalid selection")
            for identity in selected:
                _text(identity, "selected occurrence ID")
            if len(selected) != len(set(selected)):
                raise ValueError("duplicate selection")
            if not set(selected) <= {item.id for item in plan.occurrences}:
                raise ValueError("unknown selection")
        chosen, proposed = claim(plan, state, occurrence_ids=selected)
        checkpoint = encode_state(proposed)
        proposed = decode_state(checkpoint)
        result = {"occurrences": [_wire_occurrence(item) for item in chosen],
                  "state": decode_json(encode_state(proposed), limits=_STATE_LIMITS)}
        encode_json(result)
    except SerializationError as error:
        category = "size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "number_limit"} else "invalid_selection"
        raise ApiError(category, "Trigger claim rejected: " + error.code) from None
    except ApiError as error:
        category = "size_limit" if error.error["code"] == "size_limit" else "invalid_selection"
        raise ApiError(category, "Trigger claim request is invalid") from None
    except ValueError:
        raise ApiError("invalid_selection", "Trigger claim request is invalid") from None
    return {"value": {"kind": "json", "value": result}}


_TRIGGER_REQUEST_SCHEMA = {
    "type": "object", "required": ["kind", "value"], "additionalProperties": False,
    "properties": {"kind": {"const": "json"}, "value": {"type": "object"}}}


__all__ = ["Interval", "Manual", "Occurrence", "Plan", "SelectedEvent", "State",
           "claim", "decode_state", "due", "encode_state", "execute_plan", "interval", "manual",
           "selected_event", "trigger_definition", "trigger_claim_definition", "execute_claim",
           "trigger_state_definition", "execute_state"]
