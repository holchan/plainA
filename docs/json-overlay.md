# Compose a supplied request with dynamic overrides

`plaina.json_overlay` combines two complete supplied JSON objects. For each
shared top-level literal key, the override's entire value replaces the base
value. New override keys are added; other base members survive. This ordinary
pure node has no state, defaults or effects.

For example, a base of
`{"prompt":"draft","options":{"temperature":0.2,"seed":7},"keep":false}`
and overrides of
`{"prompt":"Review notes","options":{"temperature":0},"extra":null}`
produce exactly
`{"prompt":"Review notes","options":{"temperature":0},"keep":false,"extra":null}`.
The nested `seed` disappears: replacement is shallow. Null is a literal value,
never deletion. Empty objects work after complete validation.

Merge in the [node library](node-library.md) still requires disjoint keys and
refuses these duplicate keys. Overlay adds keys as well as replacing existing
ones. An existing-path replacement operation instead targets a specific existing
location; Overlay never interprets paths or descends into a shared member.
Empty, dotted, slashed, `__proto__` and Unicode keys are exact literal strings.
Reference-shaped JSON is opaque data and is never dereferenced.

## Helpers, ports and limits

`overlay_objects(base, overrides)` returns a detached built-in object. Both
operands must be built-in objects with at most 1024 members each, and the result
must have at most 1024 distinct members. Lists and objects inside values are
preserved, including duplicates in lists, null, false, supported large integers,
integer/float distinctions and the signs of floating zeros. Object insertion
order and original JSON spelling are not Runtime guarantees.

The complete combined `{"base":base,"overrides":overrides}` is validated and
detached before composition with public serialization
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. The complete tagged
result `{"kind":"json","value":result}` is validated under the same limits.
Wrappers, keys, UTF-8 bytes, container levels and value occurrences count.
Overwritten base fields and later fields are still validated. Unchanged Runtime
observation, command, execution and retained-byte budgets also apply.

Subclasses, cycles, unsupported values, nonfinite numbers, invalid Unicode and
resource excesses fail without partial, truncated or default results. Errors
are fixed payload-free `ApiError` records: `invalid_command` for malformed
values, `invalid_utf8` for invalid Unicode, and `size_limit` for member, byte,
depth, value or integer-conversion excesses. Inputs, prior results and returned
declarations remain independent under nested mutation.

`overlay_definition(code)` detaches the ordinary Code record and selects
`execute_overlay`. Construction reads, registers and evaluates nothing. Runtime
owns publication and source/digest/artifact validation. Its required single
value inputs `base` and `overrides`, and single output `value`, use precisely the
existing generic Decode JSON/Select/Encode JSON schema:
`{"kind":"json","value":payload}`. Object shape is checked at consumption.
The single action input `run` has a null schema. There are no defaults;
state is an empty object with no additional properties; behavior is pure with
`effects: []`.

The retained leaf `execute_overlay(context, inputs)` consumes Observations:
`inputs['base'] = {"value":{"kind":"json","value":base},"sources":[...]}`
and the same envelope for `overrides`. It returns the output port map
`{"value":{"kind":"json","value":result}}`. Runtime retains provenance.
No registration, alternative executor or new Runtime command is needed.

## Wire a provider's preconditions

To connect Overlay to an operation with a stricter input, copy the complete
port type from its `external_definition`, not the untagged precondition rule.
For example, given the operation definition `provider` and Overlay's retained
Code record `code`:

```py
from plaina.definitions import ports
from plaina.json_overlay import overlay_definition

pin = ports(provider)["preconditions"]["type"]
overlay = overlay_definition(code, value_schema=pin)
```

The keyword pins only `value`. Both inputs stay generic. The factory checks
and detaches the supported schema without rewriting its root `$defs` or local
references. A reference must name a checked schema, such as `#/$defs/approval`,
not the `$defs` map itself or data inside `const` or `enum`. Those targets fail
with `unsupported_schema` before publication. Literal data stays opaque.
The envelope must be a closed object with exactly `kind` and
`value` required and declared, and `kind` constant `json`. Omitting the keyword
keeps the generic output. Runtime checks the complete emitted Value on preview
and consumption; the pin does not coerce data or relax wire compatibility.

Set `base` to `{"approved":false}` as tagged JSON. Connect captured manifest
text through Decode JSON to `overrides`, then `value` to `preconditions`. If the
operation requires `approved` constant `true`, previewing Overlay with
`{"approved":true}` succeeds; `false` and numeric `1` each give HTTP 400
`invalid_result` on `/api/evaluate`. Correct the file, capture it again and
select that capture on the text node. Preview sends no work.

Run the provider explicitly. A compatible replacement can reuse the wire, but
the provider still checks current native conditions and can decline even with
`approved:true`. Inspect each execution's `inputs.preconditions.sources` for
the consumed capture and definition revisions. Read its saved `evidence` port
for the original request and `native.status`; local success can retain a native
failure. Adopting a new definition does not rewrite earlier evidence.

## Editable installed-package example

Run the following with an installed candidate wheel on `PYTHONPATH` from a
scratch directory. This uses actual installed module bytes through public
FileStore/Runtime commands, two independently editable Text producers, two
Decode JSON nodes, Overlay, Select and Encode JSON. No preview creates an
execution. The explicit Overlay action retains only its own occurrence.

```python
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import uuid

from plaina import json_overlay, node_library, text
from plaina.definitions import text_definition
from plaina.runtime import open_workspace


def command(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None
    return receipt


def tagged(value):
    return {"kind": "json", "value": value}


with TemporaryDirectory(dir=".") as directory:
    workspace = Path(directory) / "request"
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Request"})["refs"]["composition"]
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None

        def capture(module):
            data = Path(module.__file__).read_bytes()
            file = command(runtime, "file.create", {"owner": root,
                "relative_path": Path(module.__file__).name,
                "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
            source = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
            return {"source": source, "sha256": hashlib.sha256(data).hexdigest(),
                    "artifact_sha256": artifact, "entrypoint": "unused"}

        library = capture(node_library)
        bodies = {"text": text_definition(capture(text)),
                  "overlay": json_overlay.overlay_definition(capture(json_overlay))}
        for operation in ("decode_json", "select", "encode_json"):
            bodies[operation] = node_library.node_definition(library, operation)
        definitions = {}
        for name, body in bodies.items():
            ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
            definitions[name] = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

        base = '{"prompt":"draft","options":{"temperature":0.2,"seed":7},"keep":false}'
        overrides = '{"prompt":"Review notes","options":{"temperature":0},"extra":null}'
        edits = []
        for key, kind, settings, state in (
            ("base", "text", {}, {"text": base}),
            ("overrides", "text", {}, {"text": overrides}),
            ("decode_base", "decode_json", {}, None),
            ("decode_overrides", "decode_json", {}, None),
            ("overlay", "overlay", {}, None),
            ("select", "select", {"path": tagged(["prompt"])}, None),
            ("encode", "encode_json", {}, None),
        ):
            child = {"key": key, "definition": definitions[kind], "settings": settings}
            if state is not None:
                child["initial_state"] = state
            edits.append({"kind": "add", "child": child})
        for source, target, port in (
            ("base", "decode_base", "input"), ("overrides", "decode_overrides", "input"),
            ("decode_base", "overlay", "base"), ("decode_overrides", "overlay", "overrides"),
            ("overlay", "select", "input"), ("overlay", "encode", "input"),
        ):
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
        nodes = command(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
        expected = {"prompt": "Review notes", "options": {"temperature": 0}, "keep": False, "extra": None}
        assert runtime.evaluate({"node": nodes["overlay"], "port": "value"})["value"] == tagged(expected)
        assert runtime.evaluate({"node": nodes["select"], "port": "value"})["value"] == tagged("Review notes")
        assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '{"extra":null,"keep":false,"options":{"temperature":0},"prompt":"Review notes"}'}
        args = {"target": {"node": nodes["overlay"], "port": "run"},
                "expected_definition": definitions["overlay"]["revision"], "inputs": {}, "parent": None}
        receipt = command(runtime, "execution.submit", args, "retain-request")
        occurrence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert occurrence["status"] == "succeeded"
        assert occurrence["inputs"]["base"]["value"] == tagged({
            "prompt": "draft", "options": {"temperature": 0.2, "seed": 7}, "keep": False})
        request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        saved = runtime.read(request)
        for key, document in (("base", '{"prompt":"new draft","keep":true}'),
                              ("overrides", '{"prompt":"Second request"}')):
            command(runtime, "state.compare_set", {"instance": nodes[key],
                "expected_revision": runtime.inspect(nodes[key])["body"]["state_revision"],
                "value": {"text": document}})
        assert runtime.evaluate({"node": nodes["overlay"], "port": "value"})["value"] == tagged({
            "prompt": "Second request", "keep": True})
    with open_workspace(workspace) as runtime:
        assert runtime.read(request) == saved
        assert command(runtime, "execution.submit", args, "retain-request") == receipt
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == occurrence
        second = command(runtime, "execution.submit", args, "retain-changed-request")
        assert runtime.read({"kind": "execution_output", "execution": second["refs"]["execution"],
                             "port": "value"})["value"] == tagged({"prompt": "Second request", "keep": True})
```

A sink connected only by value to Encode JSON remains inactive until its own
explicit run. Publishing, placing, wiring, editing and repeated successful or
refused previews send nothing. A retained result does not activate attached
Select, Encode JSON or sink nodes. A separately requested sink run resolves its
current inputs; connect a saved execution output deliberately if the consequence
must consume historical rather than current data.

Read `inputs`, `outputs`, `definition`, `status` and `error` from the execution.
The original consumed Observations include both producers' state revisions and
upstream definition revisions; definitions pin captured code source, digest and
installed artifact identity. Edits via revision-checked `state.compare_set`
change future previews and fresh command IDs. Saved-output reads and original
accepted-command replay preserve original receipts/evidence across workspace
close/reopen with no reevaluation, new occurrence or effect. Conflicting reuse
of an accepted ID yields `command_conflict`.

Missing or wrongly tagged inputs fail before admission and create no occurrence.
An admissible tagged scalar or combined overlay-budget excess instead reaches the
leaf, is locally accepted, and retains a failed occurrence with consumed evidence
and null outputs. Inspect execution status separately from receipt acceptance.
Correct the Text producer with `state.compare_set` and submit a fresh command ID;
the old failure remains evidence after reopen. Stricter Runtime admission may
refuse a request earlier and must not be bypassed to create an occurrence.
Source digest and installed artifact mismatch refusals remain enforced.

A derived request is data. It neither selects an authorized provider nor adopts
provider configuration or completion authority. Overlay never edits Runtime
configuration or invokes an external operation.

## Verification

`tests/test_json_overlay.py` executes this guide example from the installed
candidate. It builds a wheel in task-owned temporary directories and installs
only into an isolated target, requires a non-null Runtime artifact identity,
and independently compares installed Overlay/Text/node-library bytes to source.
Behavioral tests require that installed candidate on `PYTHONPATH` and exercise
real FileStore commands, complete SQLite preimages, scratch sink bytes, code and
state revisions, replay, correction and actual workspace close/reopen.

`tests/test_workflow_preconditions.py` uses the installed loopback host and
two deterministic providers, not a live service. It checks preview, correction,
adoption and saved evidence after reopening. From the checkout, with that
target on `PYTHONPATH`, run:

```powershell
python -B -m pytest tests/test_json_overlay.py tests/test_workflow_preconditions.py tests/test_node_library.py tests/test_serialization.py tests/test_definitions.py -q -p no:cacheprovider
```

Build from a temporary source copy with `python -I -m pip wheel --no-index
--no-deps --no-build-isolation --wheel-dir <task-wheels> <task-source>`, then use
`python -I -m pip install --no-index --no-deps --no-compile --target <task-target>
<actual-wheel>`. Set `TEMP`/`TMP` and pytest scratch paths to task-owned temporary
directories. Do not install into the shared dependency environment or use an
editable install for this evidence. See [development](development.md).
