"""Text alpha + beta -> ordered Join -> explicit Output, using public operations.

Requires the package/text and sources slices alongside the runtime. Opening and
previewing do not append to the sink. Reusing --play returns the old occurrence.
"""

import argparse
import hashlib
import importlib
import json
from pathlib import Path

from plaina.definitions import text_definition
from plaina.runtime import open_workspace


def execute_output(context, inputs):
    """One explicit local sink; a crash after append remains unknown."""
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    with Path(settings["sink"]).open("a", encoding="utf-8") as stream:
        stream.write(inputs["input"]["value"]["value"] + "\n")
    return {"value": inputs["input"]}


def accepted(runtime, command_id, operation, args):
    receipt = runtime.invoke({"id": command_id, "op": operation, "args": args})
    if receipt["error"] is not None:
        raise RuntimeError(json.dumps(receipt["error"]))
    return receipt


def create_graph(runtime, sink):
    if "file.reference" not in runtime.describe()["operations"]:
        raise RuntimeError("This example requires the separately supplied plaina.sources module")
    artifact = runtime.describe()["artifact_sha256"]
    if artifact is None:
        raise RuntimeError("Install an explicitly pinned wheel before running this example")
    root = accepted(runtime, "graph-page", "composition.create", {"name": "Text graph"})["refs"]["composition"]
    snapshot = runtime.inspect(root)
    if snapshot["body"]["children"]:
        return root, snapshot["body"]["children"]
    text_module = importlib.import_module("plaina.text")

    def code(path, entrypoint, name):
        file_ref = accepted(runtime, "graph-file-" + name, "file.reference",
            {"owner": root, "path": str(path)})["refs"]["file"]
        capture = accepted(runtime, "graph-source-" + name, "source.capture",
            {"file": file_ref})["refs"]["capture"]
        observation = runtime.read({"kind": "capture", "capture": capture})
        if "error" in observation:
            raise RuntimeError(json.dumps(observation["error"]))
        return {"source": capture, "sha256": hashlib.sha256(observation["value"]["value"].encode("utf-8")).hexdigest(),
                "entrypoint": entrypoint, "artifact_sha256": artifact}

    def put(body, name):
        ref = accepted(runtime, "graph-definition-" + name, "definition.put", {"body": body})["refs"]["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    text_code = code(Path(text_module.__file__).resolve(), "plaina.text:text", "text")
    text = put(text_definition(text_code), "text")
    join = put(text_definition(text_code, "join"), "join")
    text_type = text_definition(text_code)["ports"][0]["type"]
    output = put({"ports": [
        {"id": "run", "direction": "in", "type": {"type": "null"}, "mode": "action", "cardinality": "one"},
        {"id": "input", "direction": "in", "type": text_type, "mode": "value", "cardinality": "one"},
        {"id": "value", "direction": "out", "type": text_type, "mode": "value", "cardinality": "one"}],
        "defaults": {}, "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "implementation": {"kind": "python", "code": code(Path(__file__).resolve(), "execute_output", "output")}}, "output")
    edits = []
    for key, definition, settings, state in (
        ("a", text, {}, {"text": "alpha"}), ("b", text, {}, {"text": "beta"}),
        ("join", join, {}, None), ("output", output, {"sink": str(sink)}, None)):
        child = {"key": key, "definition": definition, "settings": settings}
        if state is not None:
            child["initial_state"] = state
        edits.append({"kind": "add", "child": child})
    for source, target, order in (("a", "join", 0), ("b", "join", 1), ("join", "output", 0)):
        edits.append({"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
            "target": {"child": target, "port": "parts" if target == "join" else "input"},
            "order": order, "read": "current"}})
    refs = accepted(runtime, "graph-build", "graph.edit", {"composition": root,
        "expected_revision": snapshot["body"]["graph_revision"], "edits": edits})["refs"]
    return root, {key: refs[key] for key in ("a", "b", "join", "output")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--play", help="Explicit occurrence id; reusing it retrieves its receipt")
    args = parser.parse_args()
    sink = args.workspace.resolve() / "output.txt"
    with open_workspace(args.workspace) as runtime:
        _, nodes = create_graph(runtime, sink)
        preview = runtime.evaluate({"node": nodes["join"], "port": "value"})
        if "error" in preview:
            raise RuntimeError(json.dumps(preview["error"]))
        print("Preview:", preview["value"]["value"])
        if args.play:
            snapshot = runtime.inspect(nodes["output"])
            receipt = accepted(runtime, args.play, "execution.submit", {"target": {"node": nodes["output"], "port": "run"},
                "expected_definition": snapshot["body"]["definition"]["revision"], "inputs": {}, "parent": None})
            result = runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})
            if "error" in result:
                raise RuntimeError(json.dumps(result["error"]))
            print("Output:", result["value"]["value"])
            print("Execution:", receipt["refs"]["execution"]["object"])
        print("Sink:", sink)


if __name__ == "__main__":
    main()
