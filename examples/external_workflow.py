"""Captured manifest -> Decode JSON -> external operation -> retained File.

Deterministic protocol fixtures, not model providers. Run with an installed wheel;
use --help for explicit editing, Play and outcome-observation commands.
"""

import argparse
import hashlib
import json
from pathlib import Path

from plaina.api import ApiError, detached
from plaina.external_nodes import external_definition
from plaina.external_operations import CONTRACT, ExternalOperation
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.serialization import decode_json, encode_json
import plaina.node_library as data_nodes
import plaina.external_nodes as external_nodes


JSON = {"type": "object", "required": ["kind", "value"],
        "additionalProperties": False,
        "properties": {"kind": {"const": "json"}, "value": {}}}
TEXT = {**JSON, "properties": {
    "kind": {"const": "text"}, "value": {"type": "string"}}}
CAPTURE = {**JSON, "properties": {
    "kind": {"const": "capture"}, "value": {"type": "object"}}}
PRECONDITIONS = {"type": "object", "required": ["approved"],
                 "additionalProperties": False,
                 "properties": {"approved": {"const": True}}}


def observation(value):
    return {"value": {"kind": "json", "value": value}, "sources": []}


def native(request, status, *, handle=None, outputs=None):
    return {**{key: request[key] for key in (
        "provider_id", "operation_id", "invocation_id")},
        "revision": "native-1", "handle": handle, "status": status,
        "outputs": outputs, "error": None}


def declaration(provider, operation, revision, inspect):
    return {"provider_id": provider, "operation_id": operation, "revision": revision,
            "inputs": {"manifest": {}}, "outputs": {"report": {}},
            "preconditions": PRECONDITIONS,
            "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "capabilities": {"inspect": inspect, "cancel": False}}


def record_call(directory, request):
    """Fixture-owned journal, independently readable across host restarts."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "calls.jsonl").open("ab") as stream:
        stream.write(encode_json(request) + b"\n")


class ImmediateReport:
    """One immediate, deterministic external operation."""

    def __init__(self, directory):
        self.directory = Path(directory)

    def describe(self, operation_id):
        if operation_id != "sum":
            raise ApiError("invalid_selection", "Unknown immediate operation")
        return declaration("fixture.immediate", "sum", "tool-1", False)

    def invoke(self, request):
        if request["expected_revision"] != "tool-1" or request["preconditions"] != {"approved": True}:
            raise ApiError("conflict", "Immediate operation preconditions changed")
        manifest = request["inputs"]["manifest"]["value"]["value"]
        total = sum(manifest["values"])
        record_call(self.directory, request)
        return native(request, "succeeded", outputs={"report": observation({
            "message": manifest["message"], "total": total})})


class ReportHarness:
    """Independent deferred provider; its job files outlive the canvas host.

    No worker progresses these fixtures automatically. A separate explicit
    observation supplies the harness outcome; inspection only reads the job.
    """

    def __init__(self, directory):
        self.directory = Path(directory)

    def describe(self, operation_id):
        if operation_id != "build-report":
            raise ApiError("invalid_selection", "Unknown harness operation")
        return declaration("fixture.harness", "build-report", "harness-1", True)

    def invoke(self, request):
        if request["expected_revision"] != "harness-1" or request["preconditions"] != {"approved": True}:
            raise ApiError("conflict", "Harness preconditions changed")
        # Each attempt is real: even identical invocation IDs append another call.
        record_call(self.directory, request)
        handle = {"job": hashlib.sha256(encode_json(request)).hexdigest()}
        result = native(request, "accepted", handle=handle)
        path = self.directory / (handle["job"] + ".json")
        with path.open("xb") as stream:
            stream.write(encode_json({"request": request, "native": result}))
        return result

    def inspect(self, request):
        job = decode_json((self.directory / (request["handle"]["job"] + ".json")).read_bytes())
        if job["request"] != {key: value for key, value in request.items() if key != "handle"}:
            raise ApiError("invalid_selection", "Readback request does not match the retained job")
        return job["native"]


def select_provider(selection, directory):
    """Explicit selection is inert and preserves each provider's native identity."""
    if selection == "immediate":
        return ExternalOperation(ImmediateReport(directory), "sum")
    if selection == "harness":
        return ExternalOperation(ReportHarness(directory), "build-report")
    raise ApiError("invalid_selection", "Choose immediate or harness")


def provider_bindings(directory):
    """Return the host-owned bindings used by every workflow occurrence.

    The table is fixed when the Runtime opens. Graph edits choose a compatible
    binding by adopting a definition; they never replace this live capability
    table or dispatch a provider call.
    """
    return {name: select_provider(name, directory) for name in ("immediate", "harness")}


def supply_outcome(directory, outcome):
    """Fixture boundary: publish an explicitly supplied, matching native outcome.

    This simulates provider-owned progress, not a model result or remote proof.
    Original accepted evidence in the workspace remains immutable.
    """
    job_id = outcome["handle"]["job"]
    if len(job_id) != 64 or any(c not in "0123456789abcdef" for c in job_id):
        raise ApiError("invalid_selection", "Invalid fixture job handle")
    path = Path(directory) / (job_id + ".json")
    job = decode_json(path.read_bytes())
    if outcome["handle"] != job["native"]["handle"] or outcome["status"] != "succeeded":
        raise ApiError("invalid_selection", "Expected a matching succeeded outcome")
    candidate = {"contract": CONTRACT, "request": job["request"],
                 "dispatch": "observed", "native": outcome, "error": None}
    select_provider("harness", directory).as_observation(candidate)
    temporary = path.with_suffix(".pending")
    temporary.write_bytes(encode_json({"request": job["request"], "native": outcome}))
    temporary.replace(path)


def require(result):
    if result.get("error") is not None:
        error = result["error"]
        raise ApiError(error["code"], error["message"], error["refs"])
    return result


def command(runtime, identity, operation, args):
    return require(runtime.invoke({"id": identity, "op": operation, "args": args}))


def execute_capture(context, inputs):
    return {"value": require(context.runtime.read({
        "kind": "capture", "capture": inputs["capture"]["value"]["value"]}))}


def execute_retain(context, inputs):
    refs = command(context.runtime, "retain-" + context.execution["object"], "file.create", {
        "owner": context.instance,
        "relative_path": "reports/" + context.execution["object"] + ".json",
        "content": encode_json(inputs["input"]["value"]["value"]).decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]
    return {"value": observation(refs)}


def port(name, direction, schema, mode="value"):
    return {"id": name, "direction": direction, "type": schema,
            "mode": mode, "cardinality": "one"}


def definition(code, inputs, *, output=JSON, behavior="explicit", effects=None):
    return {"ports": [port("run", "in", {"type": "null"}, "action"),
                      *[port(name, "in", schema) for name, schema in inputs.items()],
                      port("value", "out", output)],
            "defaults": {}, "execution": {"behavior": behavior, "effects": effects or []},
            "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
            "implementation": {"kind": "python", "code": code}}


def create_workflow(runtime, manifest, directory, *, artifact_sha256=None,
                    operations=None, setup_id="initial"):
    """Build once with public commands; subsequent opens return the same graph.

    Source tests may explicitly name a synthetic host artifact. The CLI requires
    the installed wheel's actual artifact identity and never substitutes one.
    """
    page = command(runtime, "workflow-page", "composition.create", {
        "name": "External workflow"})["refs"]["composition"]
    children = runtime.inspect(page)["body"]["children"]
    if children:
        return children["workflow"]
    artifact = artifact_sha256 or runtime.describe()["artifact_sha256"]
    if artifact is None:
        raise RuntimeError("Install a plainA wheel before running this example")

    def capture(path, name):
        file = command(runtime, "reference-" + name, "file.reference", {
            "owner": page, "path": str(Path(path).resolve())})["refs"]["file"]
        return command(runtime, "capture-" + name, "source.capture", {
            "file": file})["refs"]["capture"]

    source = command(runtime, "capture-manifest-" + setup_id, "source.capture", {
        "file": command(runtime, "reference-manifest-" + setup_id, "file.reference", {
            "owner": page, "path": str(Path(manifest).resolve())})["refs"]["file"]
    })["refs"]["capture"]
    example_code = capture(__file__, "example")
    data_code = capture(data_nodes.__file__, "data")
    external_code = capture(external_nodes.__file__, "external-node")
    operations = operations or provider_bindings(directory)

    def code(source, entrypoint):
        content = require(runtime.read({"kind": "capture", "capture": source}))["value"]["value"]
        return {"source": source, "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "entrypoint": entrypoint, "artifact_sha256": artifact}

    def put(body, name):
        ref = command(runtime, "definition-" + name, "definition.put", {"body": body})["refs"]["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    external = external_definition(code(external_code, "execute_invoke"),
                                   operations["immediate"], "immediate")
    evidence_schema = next(port["type"] for port in external["ports"]
                           if port["id"] == "evidence")
    definitions = {
        "capture": put(definition(code(example_code, "execute_capture"), {"capture": CAPTURE},
            output=TEXT, behavior="read", effects=["local_read"]), "capture"),
        "decode": put(node_definition(code(data_code, "execute_decode_json"), "decode_json"), "decode"),
        "external": put(external, "external"),
        "retain": put(definition(code(example_code, "execute_retain"),
            {"input": detached(evidence_schema)},
            effects=["local_commit"]), "retain"),
    }
    settings = {"capture": {"capture": {"kind": "capture", "value": source}},
                "external": {"preconditions": {"kind": "json", "value": {"approved": True}}}}
    body = definition({}, {}, effects=["local_read", "local_commit"])
    body["implementation"] = {"kind": "composition", "children": [
        {"key": name, "definition": ref, "settings": settings.get(name, {})}
        for name, ref in definitions.items()], "bindings": [
            {"source": {"child": source, "port": source_port},
             "target": {"child": target, "port": input}, "order": 0, "read": read}
            for source, source_port, target, input, read in (
                ("capture", "value", "decode", "input", "current"),
                ("decode", "value", "external", "in.manifest", "current"),
                ("external", "evidence", "retain", "input", "result"))],
        "actions": [{"edge": edge, "source": {"child": source, "port": source_port},
                     "target": {"child": target, "port": "run"}, "gate": None}
                    for edge, source, source_port, target in (
                        ("invoke", "$entry", "run", "external"),
                        ("retain", "external", "$succeeded", "retain"))],
        "exposed": {"value": [{"source": {"child": "retain", "port": "value"},
                                "read": "result", "gate": None}]}}
    workflow = put(body, "workflow")
    return command(runtime, "place-workflow", "graph.edit", {"composition": page,
        "expected_revision": runtime.inspect(page)["body"]["graph_revision"],
        "edits": [{"kind": "add", "child": {
            "key": "workflow", "definition": workflow, "settings": {}}}]})["refs"]["workflow"]


def configure(runtime, workflow, identity, *, provider, prior=None, operations=None,
              directory=None):
    """An ordinary revision-checked graph edit, never an invocation."""
    snapshot = runtime.inspect(workflow)["body"]
    external = snapshot["children"]["external"]
    settings = {}
    if operations is None:
        if directory is None:
            raise ValueError("directory is required when operations are not supplied")
        operations = provider_bindings(directory)
    operation = operations[provider]
    source = runtime.inspect(external)["body"]["definition"]["ref"]
    code = runtime.inspect(source)["body"]["implementation"]["code"]
    action = "inspect" if prior is not None else "invoke"
    replacement = external_definition(code, operation, provider, action=action)
    graph = runtime.inspect(snapshot["definition"]["ref"])["body"]["implementation"]
    binding = {"source": {"child": "decode", "port": "value"},
               "target": {"child": "external", "port": "in.manifest"},
               "order": 0, "read": "current"}
    # Lifecycle definitions consume prior evidence instead of manifest inputs.
    # Reconcile from current topology so repeated inspection and returning to
    # invocation work, and validation never sees a partially changed graph.
    edits = []
    if prior is not None and binding in graph["bindings"]:
        edits.append({"kind": "disconnect", "binding": binding})
    elif prior is None and binding not in graph["bindings"]:
        edits.append({"kind": "connect", "binding": binding})
    ref = command(runtime, identity + "-definition", "definition.put", {"body": replacement})[
        "refs"]["definition"]
    adopted = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
    if prior is not None:
        settings["prior"] = {"kind": "json", "value": prior}
    else:
        settings["preconditions"] = {"kind": "json", "value": {"approved": True}}
    return command(runtime, identity, "graph.edit", {"composition": workflow,
        "expected_revision": snapshot["graph_revision"],
        "edits": [*edits,
                  {"kind": "adopt", "child": "external", "definition": adopted},
                  {"kind": "settings", "child": "external", "settings": settings}]})


def play(runtime, workflow, identity):
    return command(runtime, identity, "execution.submit", {
        "target": {"node": workflow, "port": "run"},
        "expected_definition": runtime.inspect(workflow)["body"]["definition"]["revision"],
        "inputs": {}, "parent": None})


def retained(runtime, receipt):
    refs = require(runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                                 "port": "value"}))["value"]["value"]
    text = require(runtime.read({"kind": "capture", "capture": refs["capture"]}))["value"]["value"]
    return refs, decode_json(text.encode("utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--manifest", type=Path, default=Path("manifest.json"), help="Captured on first creation only")
    parser.add_argument("--setup-id", default="initial",
                        help="Fresh setup attempt ID after correcting a rejected prerequisite")
    parser.add_argument("--provider", choices=("immediate", "harness"), help="Edit provider for a future Play")
    parser.add_argument("--edit-id", help="Fresh graph command ID, required for provider/readback edits")
    parser.add_argument("--prior", type=Path, help="Retained evidence JSON to inspect instead of invoking")
    parser.add_argument("--outcome", type=Path, help="Publish a matching fixture-native succeeded observation")
    parser.add_argument("--play", help="Explicit occurrence ID")
    args = parser.parse_args()
    if (args.provider or args.prior) and not args.edit_id:
        parser.error("--provider and --prior edits require --edit-id")
    directory = args.workspace.resolve() / "fixture-provider"
    if args.outcome:
        supply_outcome(directory, decode_json(args.outcome.read_bytes()))
    with open_workspace(args.workspace, capabilities=provider_bindings(directory)) as runtime:
        workflow = create_workflow(runtime, args.manifest, directory,
                                   operations=provider_bindings(directory), setup_id=args.setup_id)
        if args.provider or args.prior:
            configure(runtime, workflow, args.edit_id, provider=args.provider or "harness",
                      prior=decode_json(args.prior.read_bytes()) if args.prior else None,
                      operations=provider_bindings(directory))
        print("Workflow:", json.dumps(runtime.inspect(workflow)))
        if args.play:
            receipt = play(runtime, workflow, args.play)
            refs, result = retained(runtime, receipt)
            print("Receipt:", json.dumps(receipt))
            print("Evidence:", json.dumps(result))
            print("Retained:", json.dumps(runtime.inspect(refs["file"])))


if __name__ == "__main__":
    main()
