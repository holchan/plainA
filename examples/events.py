"""Inspect/select hints; explicitly tick a selected Output. Opening sends nothing."""

import argparse
import hashlib
import json
import os
from pathlib import Path

from plaina import events, text
from plaina.definitions import text_definition
from plaina.runtime import open_workspace


def execute_output(context, inputs):
    """Native local sink. --crash demonstrates an unknown post-effect window."""
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    with Path(settings["sink"]).open("a", encoding="utf-8") as stream:
        stream.write(inputs["input"]["value"]["value"] + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    if inputs["crash"]["value"]["value"]:
        os._exit(23)
    return {"value": inputs["input"]}


def accepted(runtime, identity, operation, args):
    receipt = runtime.invoke({"id": identity, "op": operation, "args": args})
    if receipt["error"] is not None:
        raise RuntimeError(json.dumps(receipt["error"]))
    return receipt["refs"]


def setup(runtime, sink):
    """Create ordinary Text/Output/selection/inspector/tick nodes via public calls."""
    artifact = runtime.describe()["artifact_sha256"]
    if artifact is None or "source.capture" not in runtime.describe()["operations"]:
        raise RuntimeError("Install a wheel containing the core, File, Text and event modules")
    root = accepted(runtime, "events-page", "composition.create", {"name": "Selected events"})["composition"]
    snapshot = runtime.inspect(root)
    if snapshot["body"]["children"]:
        return snapshot["body"]["children"]

    def code(path, entrypoint, name):
        file = accepted(runtime, "events-file-" + name, "file.reference",
                        {"owner": root, "path": str(path)})["file"]
        capture = accepted(runtime, "events-capture-" + name, "source.capture", {"file": file})["capture"]
        source = runtime.read({"kind": "capture", "capture": capture})
        if "error" in source:
            raise RuntimeError(json.dumps(source["error"]))
        return {"source": capture, "sha256": hashlib.sha256(source["value"]["value"].encode("utf-8")).hexdigest(),
                "entrypoint": entrypoint, "artifact_sha256": artifact}

    def definition(body, name):
        ref = accepted(runtime, "events-definition-" + name, "definition.put", {"body": body})["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    text_body = text_definition(code(Path(text.__file__).resolve(), "plaina.text:text", "text"))
    source = definition(text_body, "text")
    output = definition({"ports": [
        {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}},
        {"id": "input", "direction": "in", "mode": "value", "cardinality": "one", "type": text_body["ports"][0]["type"]},
        {"id": "crash", "direction": "in", "mode": "value", "cardinality": "one", "type": {}},
        {"id": "value", "direction": "out", "mode": "value", "cardinality": "one", "type": {}}],
        "defaults": {}, "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "implementation": {"kind": "python", "code": code(Path(__file__).resolve(), "execute_output", "output")}}, "output")
    event_code = code(Path(events.__file__).resolve(), "execute_select", "events")
    definitions = {name: definition(events.event_definition(event_code, name), name)
                   for name in ("select", "match", "project", "inspect", "tick")}
    children = [{"kind": "add", "child": {"key": "text", "definition": source,
                 "settings": {}, "initial_state": {"text": "ready"}}},
                {"kind": "add", "child": {"key": "output", "definition": output,
                 "settings": {"sink": str(sink)}}}]
    children.extend({"kind": "add", "child": {"key": name, "definition": body, "settings": {}}}
                    for name, body in definitions.items())
    children.append({"kind": "connect", "binding": {
        "source": {"child": "text", "port": "value"}, "target": {"child": "output", "port": "input"},
        "order": 0, "read": "current"}})
    refs = accepted(runtime, "events-build", "graph.edit", {"composition": root,
                    "expected_revision": snapshot["body"]["graph_revision"], "edits": children})
    return {name: refs[name] for name in ("text", "output", *definitions)}


def authorization(runtime, nodes, identity, crash=False):
    return {"source": nodes["text"], "command": {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": nodes["output"], "port": "run"},
        "expected_definition": runtime.inspect(nodes["output"])["body"]["definition"]["revision"],
        "inputs": {"crash": {"kind": "json", "value": crash}}, "parent": None}}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--edit", help="Edit Text only; does not tick")
    parser.add_argument("--tick", help="Explicit occurrence identity; use a new identity only for a deliberate repeat")
    parser.add_argument("--crash", action="store_true", help="Exit after the sink write, before acknowledgement")
    args = parser.parse_args()
    with open_workspace(args.workspace) as runtime:
        nodes = setup(runtime, args.workspace.resolve() / "output.txt")
        if args.edit is not None:
            current = runtime.inspect(nodes["text"])
            accepted(runtime, "events-edit-" + hashlib.sha256((current["body"]["state_revision"] + args.edit).encode()).hexdigest(),
                     "state.compare_set", {"instance": nodes["text"], "expected_revision": current["body"]["state_revision"],
                                           "value": {"text": args.edit}})
        print("Preview:", runtime.evaluate({"node": nodes["text"], "port": "value"})["value"]["value"])
        if args.tick:
            request = {"selector": {"refs": [nodes["text"]], "kinds": ["instance", "state"]},
                       "authorizations": [authorization(runtime, nodes, args.tick, args.crash)],
                       "bounds": {"milliseconds": 30000}}
            result = accepted(runtime, "events-tick-" + args.tick, "execution.submit", {
                "target": {"node": nodes["tick"], "port": "run"},
                "expected_definition": runtime.inspect(nodes["tick"])["body"]["definition"]["revision"],
                "inputs": {"request": {"kind": "json", "value": request}}, "parent": None})
            print("Tick:", json.dumps(runtime.inspect(result["execution"])["body"]))
        print("Trigger state:", json.dumps(runtime.read({"kind": "state_current", "instance": nodes["tick"]})["value"]["value"]))


if __name__ == "__main__":
    main()
