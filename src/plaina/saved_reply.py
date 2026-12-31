"""Retain named observations and resolve a choice within one exact saved reply."""

from plaina.api import ApiError, decode, encode, validate_record, validate_schema
from plaina.sources import FileStore

__all__ = ["retain_reply", "read_reply", "resolve_choice"]

_FORMAT = "plaina.saved-reply/1"
_REPLY_SCHEMA = {
    "type": "object", "required": ["reply_id", "caption", "choices"],
    "additionalProperties": False,
    "properties": {
        "reply_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "caption": {"type": "string", "maxLength": 1024},
        "choices": {
            "type": "array", "minItems": 1, "maxItems": 64,
            "items": {
                "type": "object", "required": ["label", "text", "capture"],
                "additionalProperties": False,
                "properties": {
                    "label": {"type": "string", "minLength": 1, "maxLength": 64},
                    "text": {"type": "string", "maxLength": 1024},
                    "capture": {"type": "object"},
                },
            },
        },
    },
}
_SELECTION_SCHEMA = {
    "type": "object", "required": ["reply_id", "label"],
    "additionalProperties": False,
    "properties": {
        "reply_id": _REPLY_SCHEMA["properties"]["reply_id"],
        "label": _REPLY_SCHEMA["properties"]["choices"]["items"]["properties"]["label"],
    },
}


def _local_ref(store, ref):
    validate_record("Ref", ref)
    if ref["workspace"] != store.workspace:
        raise ApiError("missing_reference", "Reference belongs to another workspace", [ref])


def _validate_reply(store, reply):
    validate_schema(_REPLY_SCHEMA, reply, "invalid_command")
    labels = set()
    for choice in reply["choices"]:
        _local_ref(store, choice["capture"])
        if choice["label"] in labels:
            raise ApiError("invalid_command", "Labels must be unique within the retained reply")
        labels.add(choice["label"])


def retain_reply(store: FileStore, reply: dict) -> dict:
    """Save the bounded view as a capture; return its host-owned reference."""
    _validate_reply(store, reply)
    captures = [choice["capture"] for choice in reply["choices"]]
    for capture in captures:
        _, body = store.inspect(capture)
        if body["kind"] != "capture":
            raise ApiError("invalid_command", "A choice requires an existing capture", [capture])
    return store.retain(encode({"format": _FORMAT, "reply": reply}), derived_from=captures)


def read_reply(store: FileStore, retained_reply: dict) -> dict:
    """Reopen the shared view without rereading any choice's current source."""
    _local_ref(store, retained_reply)
    observation = store.read({"kind": "capture", "capture": retained_reply})
    saved = decode(observation["value"]["value"].encode("utf-8"))
    if (type(saved) is not dict or set(saved) != {"format", "reply"}
            or saved["format"] != _FORMAT):
        raise ApiError("invalid_version", "Expected a plaina.saved-reply/1 capture", [retained_reply])
    _validate_reply(store, saved["reply"])
    return saved["reply"]


def resolve_choice(store: FileStore, retained_reply: dict, selection: dict) -> dict:
    """Return an ordinary capture Observation, never a current-file substitute."""
    validate_schema(_SELECTION_SCHEMA, selection, "invalid_command")
    reply = read_reply(store, retained_reply)
    if selection["reply_id"] != reply["reply_id"]:
        raise ApiError("invalid_selection", "Selection does not name this retained reply", [retained_reply])
    for choice in reply["choices"]:
        if choice["label"] == selection["label"]:
            return store.read({"kind": "capture", "capture": choice["capture"]})
    raise ApiError("invalid_selection", "Label is absent from this retained reply", [retained_reply])
