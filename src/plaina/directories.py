"""Bounded local directory metadata observations for ordinary nodes."""

import os
import stat

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["list_directory", "directory_definition", "execute_list",
           "list_directory_tree", "directory_tree_definition", "execute_tree",
           "find_unique_file", "unique_file_definition", "execute_unique_file",
           "find_file_candidates", "file_candidates_definition", "execute_file_candidates"]

_RESULT_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)


def _unicode(text):
    try:
        text.encode("utf-8", "strict")
    except UnicodeError:
        raise ApiError("invalid_utf8", "Directory text requires strict Unicode") from None


def _selection(path, max_entries):
    if type(path) is not str or not path or "\x00" in path:
        raise ApiError("invalid_command", "Directory selection requires an absolute text path")
    if len(path) > 4096:
        raise ApiError("size_limit", "Directory path exceeds the supported bounds")
    _unicode(path)
    if len(path.encode("utf-8")) > 16384:
        raise ApiError("size_limit", "Directory path exceeds the supported bounds")
    if not os.path.isabs(path):
        raise ApiError("invalid_command", "Directory selection requires an absolute text path")
    if type(max_entries) is not int or not 1 <= max_entries <= 1024:
        raise ApiError("invalid_command", "Directory entry limit must be an integer from 1 to 1024")
    return os.path.normpath(path)


def list_directory(path, *, max_entries=256):
    """Observe one complete bounded list of immediate names and native kinds.

    The selected root follows native resolution. Child metadata never follows
    links, and no child contents are read. This is not an atomic snapshot.
    """
    path = _selection(path, max_entries)
    try:
        iterator = os.scandir(path)
    except FileNotFoundError:
        raise ApiError("missing_reference", "Selected directory does not exist") from None
    except NotADirectoryError:
        raise ApiError("invalid_selection", "Selected root is not a directory") from None
    except UnicodeError:
        raise ApiError("invalid_utf8", "Directory text requires strict Unicode") from None
    except OSError:
        raise ApiError("conflict", "Directory observation could not access native metadata") from None

    entries = []
    try:
        with iterator:
            for entry in iterator:
                if len(entries) == max_entries:
                    raise ApiError("size_limit", "Directory entry count exceeds the selected bound")
                name = entry.name
                _unicode(name)
                selected = os.path.join(path, name)
                _unicode(selected)
                mode = entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISLNK(mode):
                    kind = "symlink"
                elif stat.S_ISREG(mode):
                    kind = "file"
                elif stat.S_ISDIR(mode):
                    kind = "directory"
                else:
                    kind = "other"
                entries.append({"name": name, "path": selected, "kind": kind})
            entries.sort(key=lambda entry: entry["name"])
            # A round trip validates the complete aggregate and detaches it. The
            # surrounding Runtime still applies its own Observation budgets.
            return decode_json(encode_json({"path": path, "entries": entries},
                                           limits=_RESULT_LIMITS), limits=_RESULT_LIMITS)
    except UnicodeError:
        raise ApiError("invalid_utf8", "Directory text requires strict Unicode") from None
    except OSError:
        # This includes disappearing children: a partial observation is refused.
        raise ApiError("conflict", "Directory observation could not access native metadata") from None
    except SerializationError as error:
        code = "invalid_utf8" if error.code == "invalid_unicode" else "size_limit"
        raise ApiError(code, "Directory observation exceeds the supported codec bounds") from None


def directory_definition(code):
    """Declare an empty-state read leaf; construction performs no observation."""
    code = detached(code)
    code["entrypoint"] = "execute_list"
    request = {"type": "object", "required": ["path"], "additionalProperties": False,
               "properties": {"path": {"type": "string", "minLength": 1, "maxLength": 4096},
                              "max_entries": {"type": "integer", "minimum": 1, "maximum": 1024}}}
    tagged = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": request}}
    return detached({
        "ports": [
            {"id": "request", "direction": "in", "type": tagged,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": {
                "type": "object", "required": ["kind", "value"], "additionalProperties": False,
                "properties": {"kind": {"const": "json"}, "value": {}}},
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code}})


def execute_list(context, inputs):
    """Execute the retained Python ABI with a single tagged request Observation."""
    try:
        observation = inputs.get("request") if type(inputs) is dict else None
        tagged = observation.get("value") if type(observation) is dict else None
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or tagged["kind"] != "json"):
            raise ApiError("invalid_command", "Directory request requires tagged JSON")
        request = tagged["value"]
        if (type(request) is not dict or "path" not in request
                or set(request) - {"path", "max_entries"}):
            raise ApiError("invalid_command", "Directory request requires only path and optional max_entries")
        value = list_directory(request["path"], max_entries=request.get("max_entries", 256))
        return {"value": {"kind": "json", "value": value}}
    except ApiError as error:
        if context is not None and context.execution is not None:
            try:
                validate_record("Error", error.error)
            except ApiError:
                raise ApiError("invalid_result", "Directory observation was rejected") from None
        raise


def _tree_codec(tagged):
    try:
        return decode_json(encode_json(tagged, limits=_RESULT_LIMITS), limits=_RESULT_LIMITS)
    except SerializationError as error:
        code = "invalid_utf8" if error.code == "invalid_unicode" else "size_limit"
        raise ApiError(code, "Directory observation exceeds the supported codec bounds") from None


def _tree_request(tagged, *, by_basename=False):
    if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
            or tagged["kind"] != "json"):
        raise ApiError("invalid_command", "Directory request requires tagged JSON")
    request = tagged["value"]
    required = {"path", "basename"} if by_basename else {"path"}
    if (type(request) is not dict or not required.issubset(request)
            or set(request) - required - {"max_entries", "max_depth"}):
        raise ApiError("invalid_command", "Directory tree request has unsupported properties")
    if by_basename:
        name = request["basename"]
        if (type(name) is not str or not name or name in (".", "..") or "\x00" in name
                or os.path.basename(name) != name):
            raise ApiError("invalid_command", "File selection requires a literal basename")
        if len(name) > 4096:
            raise ApiError("size_limit", "File basename exceeds the supported bounds")
        _unicode(name)
    path = _selection(request["path"], request.get("max_entries", 256))
    max_depth = request.get("max_depth", 16)
    if type(max_depth) is not int or not 1 <= max_depth <= 32:
        raise ApiError("invalid_command", "Directory depth limit must be an integer from 1 to 32")
    _tree_codec(tagged)  # Validate the entire original request before native access.
    return path, request.get("max_entries", 256), max_depth


def _tree_kind(metadata):
    if stat.S_ISLNK(metadata.st_mode):
        return "symlink"
    # Junctions and other reparse points must never become recursive directories.
    if getattr(metadata, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
        return "other"
    if stat.S_ISDIR(metadata.st_mode):
        return "directory"
    if stat.S_ISREG(metadata.st_mode):
        return "file"
    return "other"


def _scan_tree(path, max_entries, max_depth, visit):
    count = 0

    def scan(selected, parts, observed=None):
        nonlocal count
        if observed is not None:
            current = os.stat(selected, follow_symlinks=False)
            if (_tree_kind(current) != "directory"
                    or (current.st_dev, current.st_ino) != (observed.st_dev, observed.st_ino)):
                raise ApiError("conflict", "Directory identity changed before descent")
        try:
            iterator = os.scandir(selected)
        except FileNotFoundError:
            if not parts:
                raise ApiError("missing_reference", "Selected directory does not exist") from None
            raise
        except NotADirectoryError:
            if not parts:
                raise ApiError("invalid_selection", "Selected root is not a directory") from None
            raise
        children = []
        with iterator:
            for entry in iterator:
                # Globally, at most one native child beyond the count bound is yielded.
                if count == max_entries:
                    raise ApiError("size_limit", "Directory entry count exceeds the selected bound")
                count += 1
                child_parts = [*parts, entry.name]
                if len(child_parts) > max_depth:
                    raise ApiError("size_limit", "Directory depth exceeds the selected bound")
                _unicode(entry.name)
                child_path = os.path.join(selected, entry.name)
                _unicode(child_path)
                metadata = entry.stat(follow_symlinks=False)
                kind = _tree_kind(metadata)
                visit(child_path, child_parts, kind)
                if kind == "directory":
                    # Windows DirEntry.stat may omit device/inode identity. A
                    # native nonfollowing stat establishes the descent identity.
                    identity = os.stat(child_path, follow_symlinks=False)
                    if (_tree_kind(identity) != "directory"
                            or (metadata.st_ino and (metadata.st_dev, metadata.st_ino)
                                != (identity.st_dev, identity.st_ino))):
                        raise ApiError("conflict", "Directory identity changed during observation")
                    children.append((child_path, child_parts, identity))
        # Parent handles close even if a later descendant refuses the observation.
        for child in children:
            scan(*child)

    try:
        scan(path, [])
    except UnicodeError:
        raise ApiError("invalid_utf8", "Directory text requires strict Unicode") from None
    except OSError:
        raise ApiError("conflict", "Directory observation could not access native metadata") from None


def _observe_tree(path, max_entries, max_depth):
    entries = []

    def collect(child_path, parts, kind):
        entries.append({"name": parts[-1], "path": child_path, "parts": parts, "kind": kind})

    _scan_tree(path, max_entries, max_depth, collect)
    entries.sort(key=lambda entry: tuple(entry["parts"]))
    return _tree_codec({"kind": "json", "value": {"path": path, "entries": entries}})["value"]


def list_directory_tree(path, *, max_entries=256, max_depth=16):
    """Return a complete bounded hierarchy without reading bodies or following child links.

    The selected root follows native resolution. Identity checks detect observed
    replacements before descent; this is neither an atomic snapshot nor a sandbox.
    """
    selected, count, depth = _tree_request({"kind": "json", "value": {
        "path": path, "max_entries": max_entries, "max_depth": max_depth}})
    return _observe_tree(selected, count, depth)


def directory_tree_definition(code):
    """Declare a retained empty-state read leaf without enumerating anything."""
    definition = directory_definition(code)
    definition["implementation"]["code"]["entrypoint"] = "execute_tree"
    definition["ports"][0]["type"]["properties"]["value"]["properties"]["max_depth"] = {
        "type": "integer", "minimum": 1, "maximum": 32}
    return definition


def execute_tree(context, inputs):
    """Observe a strict tagged request through the retained Runtime read-node ABI."""
    return _execute_scan(context, inputs)


def _unique_path(path, count, depth, basename):
    match = None

    def select(child_path, parts, kind):
        nonlocal match
        if kind == "file" and parts[-1] == basename:
            if match is not None:
                raise ApiError("conflict", "Multiple regular files match; select a narrower directory")
            match = child_path

    _scan_tree(path, count, depth, select)
    if match is None:
        raise ApiError("missing_reference", "No regular file matches the selected basename")
    if len(match) > 4096:
        raise ApiError("size_limit", "File path exceeds the supported bounds")
    return match


def find_unique_file(path, basename, *, max_entries=256, max_depth=16):
    """Find one exact regular-file basename without materializing the tree."""
    tagged = {"kind": "json", "value": {"path": path, "basename": basename,
                                        "max_entries": max_entries, "max_depth": max_depth}}
    return _unique_path(*_tree_request(tagged, by_basename=True), basename)


def _basename_definition(code, entrypoint):
    definition = directory_tree_definition(code)
    definition["implementation"]["code"]["entrypoint"] = entrypoint
    request = definition["ports"][0]["type"]["properties"]["value"]
    request["required"].append("basename")
    request["properties"]["basename"] = {"type": "string", "minLength": 1, "maxLength": 4096}
    return definition


def unique_file_definition(code):
    """Declare a metadata read with a Text output suitable for File registration."""
    definition = _basename_definition(code, "execute_unique_file")
    definition["ports"][-1]["type"]["properties"] = {"kind": {"const": "text"}, "value": {"type": "string"}}
    return definition


def execute_unique_file(context, inputs):
    """Resolve a single regular file through the retained read-node ABI."""
    return _execute_scan(context, inputs, lookup=_unique_path, kind="text")


def _candidate_paths(path, count, depth, basename):
    matches = []

    def collect(child_path, parts, kind):
        if kind == "file" and parts[-1] == basename:
            if len(matches) == 64:
                raise ApiError("size_limit", "More than 64 regular files match; select a narrower directory")
            matches.append((parts, child_path))

    _scan_tree(path, count, depth, collect)
    paths = [child_path for parts, child_path in sorted(matches)]
    return _tree_codec({"kind": "json", "value": paths})["value"]


def find_file_candidates(path, basename, *, max_entries=256, max_depth=16):
    """List all regular files with this exact basename in relative component order."""
    tagged = {"kind": "json", "value": {"path": path, "basename": basename,
                                        "max_entries": max_entries, "max_depth": max_depth}}
    return _candidate_paths(*_tree_request(tagged, by_basename=True), basename)


def file_candidates_definition(code):
    """Declare a metadata read with generic JSON output for Select."""
    return _basename_definition(code, "execute_file_candidates")


def execute_file_candidates(context, inputs):
    """Observe matching paths through the retained read-node ABI."""
    return _execute_scan(context, inputs, lookup=_candidate_paths)


def _execute_scan(context, inputs, *, lookup=None, kind="json"):
    try:
        observation = inputs.get("request") if type(inputs) is dict else None
        tagged = observation.get("value") if type(observation) is dict else None
        path, count, depth = _tree_request(tagged, by_basename=lookup is not None)
        if lookup is None:
            value = _observe_tree(path, count, depth)
        else:
            value = lookup(path, count, depth, tagged["value"]["basename"])
        return {"value": {"kind": kind, "value": value}}
    except ApiError as error:
        if context is not None and context.execution is not None:
            try:
                validate_record("Error", error.error)
            except ApiError:
                raise ApiError("invalid_result", "Directory observation was rejected") from None
        raise
