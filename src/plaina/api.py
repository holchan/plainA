"""plainA interface records and bounded, strict UTF-8/finite JSON codecs.

The record schemas define the plaina.local/1 interface.
The schema evaluator is deliberately local and dependency-free; unsupported
keywords/references fail before any authored Python is loaded.
"""

from dataclasses import asdict, dataclass, is_dataclass
import json
import math
import re
from typing import Any

INTERFACE_ID = "plaina.local/1"
INTERFACE_SHA256 = "05fcb05a29bc1c9ad1a1743cef53910848acf09525dab9fcb69b3ea61502496e"
_COMPATIBLE_INTERFACE_SHA256 = {
    "309acdcc405f5bee0d0368679ba35f2f56acbbd718259024d3ed87d3d581e416",
    "6bbbc95be96147468da69d84be0cb0e14d5e25c8fa0379177d1a1191753c8df2",
    "e30c041e48703339a64c84fc817d5ed79d9ce14004eb0f98ff8e048f7c88dfa3",
    "932583682574417ee4ad977c5a9596461cb6e8ad76b08d612eb823ab8111edc2",
    "7c1edc98da1fc136bb5cba3ecbe0ab5bdb90d8a375cd3cbafbd79aaf20408d51",
}
MAX_BYTES = 1048576
MAX_DEPTH = 64

# Embedded interface record schemas require no runtime schema file.
_DEFS = json.loads(r'''{
"Ref":{"type":"object","required":["workspace","object"],"additionalProperties":false,"properties":{"workspace":{"type":"string","minLength":1},"object":{"type":"string","minLength":1}}},
"Revision":{"type":"string","minLength":1},
"Digest":{"type":"string","pattern":"^[0-9a-f]{64}$"},
"DefinitionRef":{"type":"object","required":["ref","revision"],"additionalProperties":false,"properties":{"ref":{"$ref":"#/$defs/Ref"},"revision":{"$ref":"#/$defs/Revision"}}},
"PortRef":{"type":"object","required":["node","port"],"additionalProperties":false,"properties":{"node":{"$ref":"#/$defs/Ref"},"port":{"type":"string","minLength":1}}},
"Selection":{"type":"object","required":["start","end"],"additionalProperties":false,"properties":{"start":{"type":"integer","minimum":0},"end":{"type":"integer","minimum":0}}},
"Value":{"oneOf":[{"type":"object","required":["kind","value"],"additionalProperties":false,"properties":{"kind":{"const":"text"},"value":{"type":"string"}}},{"type":"object","required":["kind","value"],"additionalProperties":false,"properties":{"kind":{"const":"json"},"value":{}}},{"type":"object","required":["kind","value"],"additionalProperties":false,"properties":{"kind":{"const":"ref"},"value":{"$ref":"#/$defs/Ref"}}},{"type":"object","required":["kind","value"],"additionalProperties":false,"properties":{"kind":{"const":"capture"},"value":{"$ref":"#/$defs/Ref"}}}]},
"Source":{"type":"object","required":["kind","ref","revision"],"additionalProperties":false,"properties":{"kind":{"enum":["state","file","capture","definition"]},"ref":{"$ref":"#/$defs/Ref"},"revision":{"$ref":"#/$defs/Revision"},"sha256":{"$ref":"#/$defs/Digest"},"encoding":{"const":"utf-8"},"selection":{"$ref":"#/$defs/Selection"}}},
"Observation":{"type":"object","required":["value","sources"],"additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/Value"},"sources":{"type":"array","items":{"$ref":"#/$defs/Source"}}}},
"Error":{"type":"object","required":["code","message","refs","evidence"],"additionalProperties":false,"properties":{"code":{"enum":["invalid_command","invalid_state","invalid_selection","invalid_declaration","unsupported_schema","unsupported_operation","invalid_version","invalid_child","child_conflict","activation_required","not_terminal","execution_unsuccessful","missing_port","missing_reference","capture_missing","source_changed","integrity_error","invalid_utf8","size_limit","iteration_limit","execution_limit","depth_limit","deadline","conflict","command_conflict","invalid_result","interrupted","dispatch_unknown","path_collision"]},"message":{"type":"string"},"refs":{"type":"array","items":{"$ref":"#/$defs/Ref"}},"evidence":{"type":"array","items":{"$ref":"#/$defs/Ref"}}}},
"Failure":{"type":"object","required":["error"],"additionalProperties":false,"properties":{"error":{"$ref":"#/$defs/Error"}}},
"ReadRequest":{"oneOf":[{"type":"object","required":["kind","instance"],"additionalProperties":false,"properties":{"kind":{"const":"state_current"},"instance":{"$ref":"#/$defs/Ref"}}},{"type":"object","required":["kind","file"],"additionalProperties":false,"properties":{"kind":{"const":"file_current"},"file":{"$ref":"#/$defs/Ref"},"selection":{"$ref":"#/$defs/Selection"}}},{"type":"object","required":["kind","capture"],"additionalProperties":false,"properties":{"kind":{"const":"capture"},"capture":{"$ref":"#/$defs/Ref"},"selection":{"$ref":"#/$defs/Selection"}}},{"type":"object","required":["kind","execution","port"],"additionalProperties":false,"properties":{"kind":{"const":"execution_output"},"execution":{"$ref":"#/$defs/Ref"},"port":{"type":"string","minLength":1}}},{"type":"object","required":["kind","workspace","command_id"],"additionalProperties":false,"properties":{"kind":{"const":"command_receipt"},"workspace":{"type":"string","minLength":1},"command_id":{"type":"string","minLength":1}}}]},
"ChildSlot":{"type":"object","required":["execution","edge","iteration"],"additionalProperties":false,"properties":{"execution":{"$ref":"#/$defs/Ref"},"edge":{"type":"string","minLength":1},"iteration":{"type":"integer","minimum":0}}},
"Execution":{"type":"object","required":["kind","command_id","target","definition","closure","parent","inputs","status","outputs","error","dispatch"],"additionalProperties":false,"properties":{"kind":{"const":"execution"},"command_id":{"type":"string","minLength":1},"target":{"$ref":"#/$defs/PortRef"},"definition":{"$ref":"#/$defs/DefinitionRef"},"closure":{"$ref":"#/$defs/Ref"},"parent":{"oneOf":[{"type":"null"},{"$ref":"#/$defs/ChildSlot"}]},"inputs":{"type":"object","additionalProperties":{"$ref":"#/$defs/Observation"}},"status":{"enum":["accepted","running","succeeded","failed","interrupted"]},"outputs":{"oneOf":[{"type":"null"},{"type":"object","additionalProperties":{"$ref":"#/$defs/Observation"}}]},"error":{"oneOf":[{"type":"null"},{"$ref":"#/$defs/Error"}]},"dispatch":{"enum":["not_dispatched","observed","unknown"]}},"allOf":[{"if":{"properties":{"status":{"const":"succeeded"}}},"then":{"properties":{"outputs":{"type":"object"},"error":{"type":"null"},"dispatch":{"enum":["not_dispatched","observed"]}}}},{"if":{"properties":{"status":{"enum":["failed","interrupted"]}}},"then":{"properties":{"outputs":{"type":"null"},"error":{"$ref":"#/$defs/Error"}}}},{"if":{"properties":{"status":{"enum":["accepted","running"]}}},"then":{"properties":{"outputs":{"type":"null"},"error":{"type":"null"}}}}]},
"Snapshot":{"type":"object","required":["ref","revision","body","cursor"],"additionalProperties":false,"properties":{"ref":{"$ref":"#/$defs/Ref"},"revision":{"$ref":"#/$defs/Revision"},"body":{},"cursor":{"type":"string"}}},
"Receipt":{"type":"object","required":["command_id","disposition","refs","cursor","error"],"additionalProperties":false,"properties":{"command_id":{"type":"string","minLength":1},"disposition":{"enum":["accepted","rejected"]},"refs":{"type":"object","additionalProperties":{"$ref":"#/$defs/Ref"}},"cursor":{"type":"string"},"error":{"oneOf":[{"type":"null"},{"$ref":"#/$defs/Error"}]}},"allOf":[{"if":{"properties":{"disposition":{"const":"accepted"}}},"then":{"properties":{"error":{"type":"null"}}},"else":{"properties":{"error":{"$ref":"#/$defs/Error"},"refs":{"maxProperties":0}}}}]},
"Endpoint":{"type":"object","required":["child","port"],"additionalProperties":false,"properties":{"child":{"type":"string","minLength":1},"port":{"type":"string","minLength":1}}},
"Binding":{"type":"object","required":["source","target","order","read"],"additionalProperties":false,"properties":{"source":{"$ref":"#/$defs/Endpoint"},"target":{"$ref":"#/$defs/Endpoint"},"order":{"type":"integer","minimum":0},"read":{"enum":["current","result"]}}},
"Gate":{"oneOf":[{"type":"null"},{"type":"object","required":["source","equals"],"additionalProperties":false,"properties":{"source":{"$ref":"#/$defs/Endpoint"},"equals":{"type":["string","boolean"]}}}]},
"Exposed":{"type":"object","required":["source","read","gate"],"additionalProperties":false,"properties":{"source":{"$ref":"#/$defs/Endpoint"},"read":{"enum":["current","result"]},"gate":{"$ref":"#/$defs/Gate"}}},
"ActionRoute":{"type":"object","required":["edge","source","target","gate"],"additionalProperties":false,"properties":{"edge":{"type":"string","minLength":1},"source":{"$ref":"#/$defs/Endpoint"},"target":{"$ref":"#/$defs/Endpoint"},"gate":{"$ref":"#/$defs/Gate"}}},
"Child":{"type":"object","required":["key","definition","settings"],"additionalProperties":false,"properties":{"key":{"type":"string","minLength":1},"definition":{"$ref":"#/$defs/DefinitionRef"},"settings":{"type":"object"},"initial_state":{"type":"object"}}},
"Port":{"type":"object","required":["id","direction","type","cardinality","mode"],"additionalProperties":false,"properties":{"id":{"type":"string","minLength":1},"direction":{"enum":["in","out"]},"type":{"type":"object"},"cardinality":{"enum":["one","many"]},"mode":{"enum":["value","action"]}}},
"Behavior":{"type":"object","required":["behavior","effects"],"additionalProperties":false,"properties":{"behavior":{"enum":["pure","read","explicit"]},"effects":{"type":"array","items":{"enum":["local_read","local_commit","inference"]}}},"allOf":[{"if":{"properties":{"behavior":{"const":"pure"}}},"then":{"properties":{"effects":{"maxItems":0}}}},{"if":{"properties":{"behavior":{"const":"read"}}},"then":{"properties":{"effects":{"items":{"const":"local_read"}}}}}]},
"Code":{"type":"object","required":["source","sha256","entrypoint","artifact_sha256"],"additionalProperties":false,"properties":{"source":{"$ref":"#/$defs/Ref"},"sha256":{"$ref":"#/$defs/Digest"},"entrypoint":{"type":"string","minLength":1},"artifact_sha256":{"$ref":"#/$defs/Digest"}}},
"Limits":{"type":"object","required":["iterations","descendants","depth","retained_bytes","deadline_ms"],"additionalProperties":false,"properties":{"iterations":{"type":"integer","minimum":1},"descendants":{"type":"integer","minimum":1},"depth":{"type":"integer","minimum":1},"retained_bytes":{"type":"integer","minimum":1},"deadline_ms":{"type":"integer","minimum":1}}},
"Definition":{"type":"object","required":["ports","defaults","execution","state","implementation"],"additionalProperties":false,"properties":{"ports":{"type":"array","items":{"$ref":"#/$defs/Port"}},"defaults":{"type":"object"},"execution":{"$ref":"#/$defs/Behavior"},"state":{"type":"object","required":["schema","initial"],"additionalProperties":false,"properties":{"schema":{"type":"object"},"initial":{"type":"object"}}},"implementation":{"oneOf":[{"type":"object","required":["kind","code"],"additionalProperties":false,"properties":{"kind":{"const":"python"},"code":{"$ref":"#/$defs/Code"}}},{"type":"object","required":["kind","children","bindings","actions","exposed"],"additionalProperties":false,"properties":{"kind":{"const":"composition"},"children":{"type":"array","items":{"$ref":"#/$defs/Child"}},"bindings":{"type":"array","items":{"$ref":"#/$defs/Binding"}},"actions":{"type":"array","items":{"$ref":"#/$defs/ActionRoute"}},"exposed":{"type":"object","additionalProperties":{"type":"array","minItems":1,"items":{"$ref":"#/$defs/Exposed"}}}}},{"type":"object","required":["kind","code","body","limits"],"additionalProperties":false,"properties":{"kind":{"const":"repeat"},"code":{"$ref":"#/$defs/Code"},"body":{"$ref":"#/$defs/Child"},"limits":{"$ref":"#/$defs/Limits"}}}]}}},
"MessageRef":{"type":"object","required":["file","capture"],"additionalProperties":false,"properties":{"file":{"$ref":"#/$defs/Ref"},"capture":{"$ref":"#/$defs/Ref"}}},
"ConversationState":{"type":"object","required":["scope","messages","governing","run"],"additionalProperties":false,"properties":{"scope":{"type":"string","minLength":1},"messages":{"type":"array","maxItems":16,"items":{"$ref":"#/$defs/MessageRef"}},"governing":{"type":"object","required":["text","sources"],"additionalProperties":false,"properties":{"text":{"type":"string"},"sources":{"type":"array","items":{"$ref":"#/$defs/Ref"}}}},"run":{"oneOf":[{"type":"null"},{"type":"string","minLength":1}]}}},
"Reply":{"oneOf":[{"type":"object","required":["kind","text"],"additionalProperties":false,"properties":{"kind":{"const":"final"},"text":{"type":"string"}}},{"type":"object","required":["kind","call_id","operation","file"],"additionalProperties":false,"properties":{"kind":{"const":"tool"},"call_id":{"type":"string","minLength":1},"operation":{"const":"local_read"},"file":{"$ref":"#/$defs/Ref"}}}]},
"ToolResult":{"type":"object","required":["request_execution","call_id","tool_execution","capture","text"],"additionalProperties":false,"properties":{"request_execution":{"$ref":"#/$defs/Ref"},"call_id":{"type":"string","minLength":1},"tool_execution":{"$ref":"#/$defs/Ref"},"capture":{"$ref":"#/$defs/Ref"},"text":{"type":"string"}}},
"Step":{"oneOf":[{"type":"object","required":["kind","carry"],"additionalProperties":false,"properties":{"kind":{"const":"again"},"carry":{}}},{"type":"object","required":["kind","value"],"additionalProperties":false,"properties":{"kind":{"const":"done"},"value":{"$ref":"#/$defs/Value"}}}]},
"Edit":{"oneOf":[{"type":"object","required":["kind","child","settings"],"additionalProperties":false,"properties":{"kind":{"const":"settings"},"child":{"type":"string","minLength":1},"settings":{"type":"object"}}},{"type":"object","required":["kind","child"],"additionalProperties":false,"properties":{"kind":{"const":"add"},"child":{"$ref":"#/$defs/Child"}}},{"type":"object","required":["kind","binding"],"additionalProperties":false,"properties":{"kind":{"const":"connect"},"binding":{"$ref":"#/$defs/Binding"}}},{"type":"object","required":["kind","route"],"additionalProperties":false,"properties":{"kind":{"const":"route"},"route":{"$ref":"#/$defs/ActionRoute"}}},{"type":"object","required":["kind","binding"],"additionalProperties":false,"properties":{"kind":{"const":"disconnect"},"binding":{"$ref":"#/$defs/Binding"}}},{"type":"object","required":["kind","edge"],"additionalProperties":false,"properties":{"kind":{"const":"unroute"},"edge":{"type":"string","minLength":1}}},{"type":"object","required":["kind","child","definition"],"additionalProperties":false,"properties":{"kind":{"const":"adopt"},"child":{"type":"string","minLength":1},"definition":{"$ref":"#/$defs/DefinitionRef"}}}]},
"Command":{"type":"object","required":["id","op","args"],"additionalProperties":false,"properties":{"id":{"type":"string","minLength":1},"op":{"type":"string"},"args":{"type":"object"}},"oneOf":[{"properties":{"op":{"const":"definition.put"},"args":{"type":"object","required":["body"],"additionalProperties":false,"properties":{"body":{"$ref":"#/$defs/Definition"}}}}},{"properties":{"op":{"const":"composition.create"},"args":{"type":"object","required":["name"],"additionalProperties":false,"properties":{"name":{"type":"string"},"entry_action":{"type":"string","minLength":1}}}}},{"properties":{"op":{"const":"graph.edit"},"args":{"type":"object","required":["composition","expected_revision","edits"],"additionalProperties":false,"properties":{"composition":{"$ref":"#/$defs/Ref"},"expected_revision":{"$ref":"#/$defs/Revision"},"edits":{"type":"array","minItems":1,"items":{"$ref":"#/$defs/Edit"}}}}}},{"properties":{"op":{"const":"state.compare_set"},"args":{"type":"object","required":["instance","expected_revision","value"],"additionalProperties":false,"properties":{"instance":{"$ref":"#/$defs/Ref"},"expected_revision":{"$ref":"#/$defs/Revision"},"value":{"type":"object"}}}}},{"properties":{"op":{"const":"object.rename"},"args":{"type":"object","required":["target","expected_revision","name"],"additionalProperties":false,"properties":{"target":{"$ref":"#/$defs/Ref"},"expected_revision":{"$ref":"#/$defs/Revision"},"name":{"type":"string"}}}}},{"properties":{"op":{"const":"file.reference"},"args":{"type":"object","required":["owner","path"],"additionalProperties":false,"properties":{"owner":{"$ref":"#/$defs/Ref"},"path":{"type":"string","minLength":1}}}}},{"properties":{"op":{"const":"file.create"},"args":{"type":"object","required":["owner","relative_path","content","encoding","immutable"],"additionalProperties":false,"properties":{"owner":{"$ref":"#/$defs/Ref"},"relative_path":{"type":"string","minLength":1},"content":{"type":"string"},"encoding":{"const":"utf-8"},"immutable":{"const":true}}}}},{"properties":{"op":{"const":"source.capture"},"args":{"type":"object","required":["file"],"additionalProperties":false,"properties":{"file":{"$ref":"#/$defs/Ref"},"selection":{"$ref":"#/$defs/Selection"}}}}},{"properties":{"op":{"const":"execution.submit"},"args":{"type":"object","required":["target","expected_definition","inputs","parent"],"additionalProperties":false,"properties":{"target":{"$ref":"#/$defs/PortRef"},"expected_definition":{"$ref":"#/$defs/Revision"},"inputs":{"type":"object","additionalProperties":{"$ref":"#/$defs/Value"}},"parent":{"oneOf":[{"type":"null"},{"$ref":"#/$defs/ChildSlot"}]},"clear_draft":{"type":"object","required":["instance","expected_revision"],"additionalProperties":false,"properties":{"instance":{"$ref":"#/$defs/Ref"},"expected_revision":{"$ref":"#/$defs/Revision"}}}}}}}]},
"PublicCall":{"oneOf":[{"type":"object","required":["method","command","returns"],"additionalProperties":false,"properties":{"method":{"const":"invoke"},"command":{"$ref":"#/$defs/Command"},"returns":{"$ref":"#/$defs/Receipt"}}},{"type":"object","required":["method","ref","returns"],"additionalProperties":false,"properties":{"method":{"const":"inspect"},"ref":{"$ref":"#/$defs/Ref"},"returns":{"oneOf":[{"$ref":"#/$defs/Snapshot"},{"$ref":"#/$defs/Failure"}]}}},{"type":"object","required":["method","request","returns"],"additionalProperties":false,"properties":{"method":{"const":"read"},"request":{"$ref":"#/$defs/ReadRequest"},"returns":{"oneOf":[{"$ref":"#/$defs/Observation"},{"$ref":"#/$defs/Failure"}]}}},{"type":"object","required":["method","port","frame","returns"],"additionalProperties":false,"properties":{"method":{"const":"evaluate"},"port":{"$ref":"#/$defs/PortRef"},"frame":{"oneOf":[{"type":"null"},{"$ref":"#/$defs/Ref"}]},"returns":{"oneOf":[{"$ref":"#/$defs/Observation"},{"$ref":"#/$defs/Failure"}]}}}]}
}''')


class ApiError(ValueError):
    """An explicit public refusal; messages must never contain leaf payloads."""

    def __init__(self, code: str, message: str, refs=()):
        self.error = {"code": code, "message": message, "refs": list(refs), "evidence": []}
        super().__init__(message)


class DispatchRefused(ApiError):
    """A trusted leaf guarantees that it refused without dispatching an effect.

    Use only for validation before dispatch or a definite delegated refusal.
    Exceptions after possible dispatch must remain ordinary ApiError (or other
    exceptions), so Runtime preserves their unknown outcome.
    """


def plain(value):
    return asdict(value) if is_dataclass(value) else value


def _finite(value, depth=0):
    if depth > MAX_DEPTH:
        raise ApiError("size_limit", "JSON nesting exceeds the supported depth")
    if value is None or type(value) in (bool, int, str):
        return
    if type(value) is float and math.isfinite(value):
        return
    if type(value) is list:
        for item in value:
            _finite(item, depth + 1)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for item in value.values():
            _finite(item, depth + 1)
        return
    raise ApiError("invalid_command", "Only finite JSON values with string keys are supported")


def encode(value) -> bytes:
    value = plain(value)
    _finite(value)
    try:
        result = json.dumps(value, ensure_ascii=False, allow_nan=False,
                            sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (UnicodeError, ValueError):
        raise ApiError("invalid_utf8", "Value is not strict UTF-8 JSON") from None
    if len(result) > MAX_BYTES:
        raise ApiError("size_limit", "JSON exceeds the retained byte limit")
    return result


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ApiError("invalid_command", "Duplicate JSON object key")
        result[key] = value
    return result


def decode(data: bytes, record: str | None = None):
    if type(data) is not bytes:
        raise ApiError("invalid_command", "The JSON codec requires bytes")
    if len(data) > MAX_BYTES:
        raise ApiError("size_limit", "JSON exceeds the retained byte limit")
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    except UnicodeError:
        raise ApiError("invalid_utf8", "JSON is not strict UTF-8") from None
    except (ValueError, RecursionError):
        raise ApiError("invalid_command", "Malformed JSON") from None
    encode(value)
    if record is not None:
        validate_record(record, value)
    return value


def detached(value):
    return decode(encode(value))


_KEYWORDS = frozenset(("$schema", "$id", "$defs", "$ref", "title", "description",
    "type", "properties", "required", "additionalProperties", "items", "minItems",
    "maxItems", "maxProperties", "minLength", "maxLength", "minimum", "maximum",
    "pattern", "enum", "const", "oneOf", "anyOf", "allOf", "not", "if", "then", "else"))
_TYPES = {"null", "boolean", "integer", "number", "string", "array", "object"}


def check_schema(schema, root=None, depth=0):
    """Admit the supported, self-contained JSON Schema vocabulary strictly."""
    if type(schema) is bool:
        return
    if type(schema) is not dict or depth > MAX_DEPTH:
        raise ApiError("unsupported_schema", "Schema must be bounded and self-contained")
    if set(schema) - _KEYWORDS:
        raise ApiError("unsupported_schema", "Unsupported schema keyword")
    root = schema if root is None else root
    for key, value in schema.items():
        if key in ("properties", "$defs"):
            if type(value) is not dict:
                raise ApiError("unsupported_schema", "Schema map must be an object")
            for child in value.values():
                check_schema(child, root, depth + 1)
        elif key in ("items", "additionalProperties", "not", "if", "then", "else"):
            check_schema(value, root, depth + 1)
        elif key in ("oneOf", "anyOf", "allOf"):
            if type(value) is not list or not value:
                raise ApiError("unsupported_schema", "Schema alternatives must be a nonempty list")
            for child in value:
                check_schema(child, root, depth + 1)
        elif key == "$ref":
            if type(_resolve(root, value)) not in (bool, dict):
                raise ApiError("unsupported_schema", "Reference does not name a schema")
        elif key == "$schema" and value != "https://json-schema.org/draft/2020-12/schema":
            raise ApiError("unsupported_schema", "Only JSON Schema draft 2020-12 is supported")
        elif key == "type":
            values = value if type(value) is list else [value]
            if not values or any(type(v) is not str or v not in _TYPES for v in values):
                raise ApiError("unsupported_schema", "Unknown schema type")
        elif key == "required":
            if (type(value) is not list or any(type(v) is not str for v in value)
                    or len(set(value)) != len(value)):
                raise ApiError("unsupported_schema", "Invalid required property list")
        elif key in ("minItems", "maxItems", "maxProperties", "minLength", "maxLength"):
            if type(value) is not int or value < 0:
                raise ApiError("unsupported_schema", "Schema bound must be a nonnegative integer")
        elif key in ("minimum", "maximum"):
            if (type(value) not in (int, float)
                    or (type(value) is float and not math.isfinite(value))):
                raise ApiError("unsupported_schema", "Schema bound must be finite")
        elif key == "pattern":
            try:
                if type(value) is not str:
                    raise TypeError
                re.compile(value)
            except (re.error, TypeError):
                raise ApiError("unsupported_schema", "Invalid schema pattern") from None
        elif key == "enum" and (type(value) is not list or not value):
            raise ApiError("unsupported_schema", "Invalid schema enum")
        elif key in ("$schema", "$id", "title", "description") and type(value) is not str:
            raise ApiError("unsupported_schema", "Schema annotation must be a string")


def _resolve(root, reference):
    if type(reference) is not str or not reference.startswith("#/"):
        raise ApiError("unsupported_schema", "Only local JSON schema references are supported")
    result = root
    try:
        for part in reference[2:].split("/"):
            result = result[part.replace("~1", "/").replace("~0", "~")]
    except (KeyError, TypeError):
        raise ApiError("unsupported_schema", "Unresolved schema reference") from None
    return result


def _equal(left, right):
    # JSON booleans must not compare equal to Python numbers.
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left == right
    if type(left) is dict and type(right) is dict:
        return left.keys() == right.keys() and all(_equal(left[k], right[k]) for k in left)
    if type(left) is list and type(right) is list:
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right))
    return left == right


def _matches(schema, value, root, depth=0):
    if depth > MAX_DEPTH:
        return False
    if type(schema) is bool:
        return schema
    if "$ref" in schema and not _matches(_resolve(root, schema["$ref"]), value, root, depth + 1):
        return False
    types = schema.get("type", [])
    types = types if type(types) is list else [types]
    kind = {type(None): "null", bool: "boolean", int: "integer", float: "number",
            str: "string", list: "array", dict: "object"}[type(value)]
    if types and kind not in types and not (kind == "integer" and "number" in types):
        # JSON Schema permits integral floating-point numbers as integers.
        if not (kind == "number" and value.is_integer() and "integer" in types):
            return False
    if "const" in schema and not _equal(value, schema["const"]):
        return False
    if "enum" in schema and not any(_equal(value, v) for v in schema["enum"]):
        return False
    for keyword in ("oneOf", "anyOf", "allOf"):
        if keyword not in schema:
            continue
        matches = sum(_matches(s, value, root, depth + 1) for s in schema[keyword])
        if keyword == "oneOf" and matches != 1:
            return False
        if keyword == "anyOf" and matches == 0:
            return False
        if keyword == "allOf" and matches != len(schema[keyword]):
            return False
    if "not" in schema and _matches(schema["not"], value, root, depth + 1):
        return False
    if "if" in schema:
        branch = "then" if _matches(schema["if"], value, root, depth + 1) else "else"
        if branch in schema and not _matches(schema[branch], value, root, depth + 1):
            return False
    if type(value) is dict:
        if any(key not in value for key in schema.get("required", [])):
            return False
        if len(value) > schema.get("maxProperties", len(value)):
            return False
        properties = schema.get("properties", {})
        for key, child in value.items():
            rule = properties.get(key, schema.get("additionalProperties", True))
            if not _matches(rule, child, root, depth + 1):
                return False
    if type(value) is list:
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
            return False
        if any(not _matches(schema.get("items", True), v, root, depth + 1) for v in value):
            return False
    if type(value) is str:
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", len(value)):
            return False
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            return False
    if type(value) in (int, float):
        if value < schema.get("minimum", value) or value > schema.get("maximum", value):
            return False
    return True


def validate_schema(schema, value, code="invalid_state"):
    encode(value)
    check_schema(schema)
    if not _matches(schema, value, schema):
        raise ApiError(code, "Value does not satisfy its declared schema")


def validate_record(name, value, code="invalid_command"):
    value = plain(value)
    encode(value)
    if name not in _DEFS:
        raise ApiError("invalid_version", "Unknown public record")
    if not _matches(_DEFS[name], value, {"$defs": _DEFS}):
        raise ApiError(code, f"Invalid {name} record")
    return value


class Record:
    def to_dict(self):
        return detached(asdict(self))

    @classmethod
    def from_dict(cls, value):
        validate_record(cls.__name__, value)
        return cls(**detached(value))


@dataclass(frozen=True)
class Ref(Record):
    workspace: str
    object: str


@dataclass(frozen=True)
class DefinitionRef(Record):
    ref: Ref | dict
    revision: str


@dataclass(frozen=True)
class PortRef(Record):
    node: Ref | dict
    port: str


@dataclass(frozen=True)
class Value(Record):
    kind: str
    value: Any


@dataclass(frozen=True)
class Observation(Record):
    value: Value | dict
    sources: list


@dataclass(frozen=True)
class Command(Record):
    id: str
    op: str
    args: dict


@dataclass(frozen=True)
class Snapshot(Record):
    ref: Ref | dict
    revision: str
    body: Any
    cursor: str


@dataclass(frozen=True)
class Receipt(Record):
    command_id: str
    disposition: str
    refs: dict
    cursor: str
    error: dict | None


def require_capabilities(runtime, interface_sha256, operations=(), *, graph_edits=()):
    capabilities = runtime.describe()
    if (interface_sha256 != capabilities["interface_sha256"]
            and not (capabilities["interface_sha256"] == INTERFACE_SHA256
                     and interface_sha256 in _COMPATIBLE_INTERFACE_SHA256)):
        raise ApiError("invalid_version", "Required interface pin does not match")
    if set(operations) - set(capabilities["operations"]):
        raise ApiError("unsupported_operation", "Required operations are unavailable")
    if set(graph_edits) - set(capabilities.get("capabilities", {}).get("graph_edits", ())):
        raise ApiError("unsupported_operation", "Required graph edits are unavailable")
    return capabilities
