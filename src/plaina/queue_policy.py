"""Pure queue ordering and finite plans; raw claims remain caller-owned."""

from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass
from fractions import Fraction
from itertools import islice

from plaina.api import validate_record


MAX_ITEMS = 4096


def _exact(value, name, *, minimum=None):
    if type(value) not in (int, Fraction):
        raise ValueError(f"{name} must be an integer or Fraction")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} is below its minimum")
    return Fraction(value)


def _count(value, name, maximum=MAX_ITEMS):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{name} must be an integer from 1 to {maximum}")
    return value


def _bounded(values, maximum):
    result = tuple(islice(values, maximum + 1))
    if len(result) > maximum:
        raise ValueError("Item count exceeds the configured limit")
    return result


def _ids(values):
    result = _bounded(values, MAX_ITEMS)
    if any(type(item) is not str or not item for item in result):
        raise ValueError("Item IDs must be nonempty strings")
    if len(set(result)) != len(result):
        raise ValueError("Item IDs must be unique")
    return result


@dataclass(frozen=True)
class Item:
    """Policy projection, not queue storage or authority to claim an item."""

    id: str
    priority: int | Fraction
    queued_at: int | Fraction
    sequence: int
    eligible: bool = True

    def __post_init__(self):
        if type(self.id) is not str or not self.id:
            raise ValueError("Item ID must be a nonempty string")
        _exact(self.priority, "priority")
        _exact(self.queued_at, "queued_at", minimum=0)
        if type(self.sequence) is not int or self.sequence < 0:
            raise ValueError("sequence must be a nonnegative integer")
        if type(self.eligible) is not bool:
            raise ValueError("eligible must be boolean")


@dataclass(frozen=True)
class Policy:
    aging_seconds: int | Fraction = 30
    max_items: int = 1024

    def __post_init__(self):
        if _exact(self.aging_seconds, "aging_seconds") <= 0:
            raise ValueError("aging_seconds must be positive")
        _count(self.max_items, "max_items")


def order(items: Iterable[Item], now: int | Fraction, policy: Policy) -> tuple[str, ...]:
    """Score descending, then sequence ascending, then ID lexicographically.

    Age grows continuously by one priority point per aging_seconds. All times
    use the caller's single clock domain; future queued times are refused.
    """
    if type(policy) is not Policy:
        raise ValueError("policy must be a Policy")
    now = _exact(now, "now", minimum=0)
    snapshot = _bounded(items, policy.max_items)
    if any(type(item) is not Item for item in snapshot):
        raise ValueError("items must contain Item projections")
    _ids(item.id for item in snapshot)
    if any(item.queued_at > now for item in snapshot):
        raise ValueError("queued_at is later than now; check the clock domain")
    aging = Fraction(policy.aging_seconds)
    eligible = (item for item in snapshot if item.eligible)
    ranked = sorted(eligible, key=lambda item: (
        -(Fraction(item.priority) + (now - item.queued_at) / aging),
        item.sequence, item.id,
    ))
    return tuple(item.id for item in ranked)


def plan(action: str, ordered_ids: Iterable[str], batch_size: int = 1) -> tuple[str, ...]:
    """Capture a finite immutable scope without reading or claiming a queue."""
    if type(action) is not str or action not in ("next", "batch", "drain"):
        raise ValueError("action must be next, batch or drain")
    _count(batch_size, "batch_size")
    snapshot = _ids(ordered_ids)
    count = {"next": 1, "batch": batch_size, "drain": len(snapshot)}[action]
    return snapshot[:count]


@dataclass(frozen=True)
class ReleaseResult:
    claimed: tuple[str, ...]
    remaining: tuple[str, ...]
    receipts: tuple[dict, ...]
    refusal: dict | None = None


class ClaimError(RuntimeError):
    """The attempted item's outcome is unknown; prior receipts remain visible."""

    def __init__(self, result: ReleaseResult):
        super().__init__("Claim outcome is unknown; inspect the raw queue before continuing")
        self.result = result
        self.unknown_item = result.remaining[0]


def release(planned_ids: Iterable[str], claim: Callable[[tuple[str, ...]], dict], *,
            command_ids: dict[str, str] | None = None, owner: dict | None = None) -> ReleaseResult:
    """Call an injected raw claim port once per ID, stopping at the first refusal.

    The port binds runtime, owner, claimant, timestamp, lease and command ID.
    It returns the public claim receipt (not merely an execution submission
    receipt). No retry, rollback, resource accounting or dispatch occurs here.
    Optional command_ids and owner bind receipts to the caller's expected CAS
    commands and queue state owner; otherwise the port owns that correlation.
    """
    frozen = _ids(planned_ids)
    if not callable(claim):
        raise ValueError("claim must be callable")
    if command_ids is not None:
        command_ids = deepcopy(command_ids)
        if type(command_ids) is not dict or set(command_ids) != set(frozen):
            raise ValueError("command_ids must map every planned ID to its command ID")
        _ids(command_ids.values())
        try:
            for command_id in command_ids.values():
                command_id.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise ValueError("Command IDs must be strict-Unicode strings") from None
    if owner is not None:
        owner = deepcopy(owner)
        validate_record("Ref", owner)
    receipts = []
    confirmed_commands = set()
    for index, item_id in enumerate(frozen):
        try:
            receipt = deepcopy(claim((item_id,)))
            validate_record("Receipt", receipt, "invalid_result")
            if (receipt["command_id"] in confirmed_commands
                    or (command_ids is not None and receipt["command_id"] != command_ids[item_id])):
                raise ValueError("Raw claim receipt belongs to a different command")
            accepted = receipt["disposition"] == "accepted"
            if accepted and owner is not None and receipt["refs"] != {"instance": owner}:
                raise ValueError("Raw claim receipt does not identify the queue state owner")
        except Exception as error:
            raise ClaimError(ReleaseResult(frozen[:index], frozen[index:], tuple(receipts))) from error
        if not accepted:
            return ReleaseResult(frozen[:index], frozen[index:], tuple(receipts), receipt)
        receipts.append(receipt)
        confirmed_commands.add(receipt["command_id"])
    return ReleaseResult(frozen, (), tuple(receipts))


def _json_exact(value):
    if isinstance(value, dict):
        if type(value) is not dict or set(value) != {"numerator", "denominator"}:
            raise ValueError("Rational objects must be built-in dicts with exactly numerator and denominator")
        numerator, denominator = value["numerator"], value["denominator"]
        if type(numerator) is not int or type(denominator) is not int or denominator <= 0:
            raise ValueError("Rational components must be integers with a positive denominator")
        return Fraction(numerator, denominator)
    return _exact(value, "number")


def execute(context, inputs):
    """Pure leaf ABI: one JSON request Observation produces a JSON plan."""
    observation = inputs["request"]
    request = observation["value"]["value"]
    if type(request) is not dict or set(request) != {
            "items", "now", "aging_seconds", "max_items", "action", "batch_size"}:
        raise ValueError("Request must be a built-in dict with exactly items, now, aging_seconds, "
                         "max_items, action and batch_size")
    if type(request["items"]) is not list:
        raise ValueError("items must be a built-in list")
    policy = Policy(_json_exact(request["aging_seconds"]), request["max_items"])
    rows = _bounded(request["items"], policy.max_items)
    for row in rows:
        if type(row) is not dict or set(row) != {"id", "priority", "queued_at", "sequence", "eligible"}:
            raise ValueError("Each item must be a built-in dict with exactly id, priority, queued_at, "
                             "sequence and eligible")
    now = _json_exact(request["now"])
    projections = [(row["id"], _json_exact(row["priority"]), _json_exact(row["queued_at"]),
                    row["sequence"], row["eligible"]) for row in rows]
    items = [Item(*values) for values in projections]
    ids = order(items, now, policy)
    result = plan(request["action"], ids, request["batch_size"])
    return {"plan": {"value": {"kind": "json", "value": list(result)},
                     "sources": deepcopy(observation["sources"])}}


def definition(code: dict) -> dict:
    """Declare the pure planner with caller-supplied source/artifact binding.

    The runtime validates the Code record, capture digest and artifact. This
    factory neither captures source nor installs or invokes a definition.
    """
    code = deepcopy(code)
    code["entrypoint"] = "execute"
    def port(name, direction, payload):
        return {"id": name, "direction": direction, "cardinality": "one", "mode": "value",
                "type": {"type": "object", "required": ["kind", "value"],
                         "additionalProperties": False,
                         "properties": {"kind": {"const": "json"}, "value": payload}}}
    return {
        "ports": [{"id": "run", "direction": "in", "cardinality": "one", "mode": "action",
                   "type": {"type": "null"}},
                  port("request", "in", {"type": "object"}),
                  port("plan", "out", {"type": "array", "maxItems": MAX_ITEMS,
                                       "items": {"type": "string", "minLength": 1}})],
        "defaults": {}, "execution": {"behavior": "pure", "effects": []},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "implementation": {"kind": "python", "code": code},
    }
