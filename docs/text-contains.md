# Literal text decisions

Use `plaina.text_contains.contains_text(value, needle)` to decide whether supplied
text contains an exact, contiguous sequence of Unicode code points. The result is
a built-in boolean. Matching is case-sensitive and preserves whitespace, NUL,
CR/LF, and astral characters. There is no regular expression syntax, trimming,
case folding, tokenization or Unicode/newline normalization. `"."` matches a
literal period; `".*"` does not match `"abc"`. Precomposed `"\u00e9"` and combining
`"e\u0301"` are different sequences.

An empty value with a nonempty needle returns `False`. An empty needle raises
`ApiError` with `invalid_command`, including when the value is empty. False means
a valid nonmatch. Correcting an invalid operand permits a separate call; a refusal
does not supply a decision.

## Inputs and bounds

Both operands must be built-in strict-Unicode strings. Subclasses, coercible
objects, bytes, nonfinite numbers and other nontext values are refused without
conversion. Errors contain fixed messages without operand contents:

| Category | Meaning |
| --- | --- |
| `invalid_command` | Invalid types, unsupported values or an empty needle. |
| `invalid_utf8` | Invalid Unicode, such as an unpaired surrogate. |
| `size_limit` | The combined request exceeds a serialization budget. |

Before matching, the complete `{"value": value, "needle": needle}` request is
validated and detached through public `plaina.serialization` codecs with
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Both operands are checked,
including an invalid later needle when the value is empty. Each string is bounded
to 65536 raw UTF-8 bytes; the combined compact JSON request must also fit in 65536
bytes, including field names, punctuation and JSON escapes. Its empty framing
costs 24 bytes. For example, 65511 ASCII `x` characters plus needle `"x"` fit
exactly; one more byte refuses. Escaping makes NUL cost six JSON bytes. Depth and
value-count bounds also apply to malformed requests before they can become a
decision. Existing Runtime Observation and admission limits still apply.

The predicate transforms supplied text only. It does not search captures, read
Files, resolve reference-looking strings, or supply provider or Boolean reduction
semantics.

## Compose, preview and retain

`contains_definition(code)` returns a detached ordinary Python leaf declaration.
Supply a retained capture of `plaina.text_contains` and its digest and installed
artifact identity. Runtime verifies those pins during publication. Construction
performs no registration, I/O or evaluation. The leaf has empty state, no defaults,
pure behavior and no effects:

| Port | Declaration |
| --- | --- |
| `input`, `needle` | Required single inputs, `{"kind":"text","value": string}`. |
| `run` | Single input action with a null schema. |
| `value` | Single output, `{"kind":"json","value": boolean}`, identical to numeric comparison outputs. |

Connect Text.value to Contains.input, supply another Text.value as needle, and
connect Contains.value to Encode JSON.input. Runtime requires equal binding
schemas, so narrow the authored encoder's `input` payload schema to boolean, as
the example below does; the existing encoder implementation stays the same.
With `draft READY` and `READY`, preview
shows tagged JSON `true`; the encoder shows tagged text `"true"`. Editing, wiring
and preview submit no executions. Deliberately submit Contains.run to retain only
that predicate occurrence, its exact boolean and its consumed Observations. A
value-connected downstream consumer remains inactive.

Run this example against an installed wheel, from a directory in which it can
create `literal-workspace`. It uses public Runtime commands for source capture,
publication, placement, connections, state editing and explicit execution.

<!-- literal-decision-example -->
```python
import hashlib
from pathlib import Path
import uuid

from plaina import node_library, text, text_contains
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.text_contains import contains_definition

workspace = Path("literal-workspace")
with open_workspace(workspace) as runtime:
    def invoke(op, **args):
        receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": op, "args": args})
        assert receipt["error"] is None, receipt
        return receipt

    root = invoke("composition.create", name="Literal decision")["refs"]["composition"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None

    def publish(module, factory):
        path = Path(module.__file__)
        data = path.read_bytes()
        file = invoke("file.create", owner=root, relative_path=path.name,
                      content=data.decode("utf-8"), encoding="utf-8", immutable=True)["refs"]["file"]
        capture = invoke("source.capture", file=file)["refs"]["capture"]
        code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}
        ref = invoke("definition.put", body=factory(code))["refs"]["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    text_leaf = publish(text, text_definition)
    predicate = publish(text_contains, contains_definition)
    def boolean_encoder(code):
        body = node_definition(code, "encode_json")
        # Runtime bindings require equal schemas; specialize this authored input.
        body["ports"][0]["type"]["properties"]["value"] = {"type": "boolean"}
        return body

    encoder = publish(node_library, boolean_encoder)

    def place(key, declaration, state=None):
        child = {"key": key, "definition": declaration, "settings": {}}
        if state is not None:
            child["initial_state"] = state
        return {"kind": "add", "child": child}

    def connect(source, target, port):
        return {"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": port}, "order": 0, "read": "current"}}

    refs = invoke("graph.edit", composition=root,
        expected_revision=runtime.inspect(root)["body"]["graph_revision"], edits=[
            place("draft", text_leaf, {"text": "draft READY"}),
            place("needle", text_leaf, {"text": "READY"}), place("contains", predicate),
            place("encode", encoder), connect("draft", "contains", "input"),
            connect("needle", "contains", "needle"), connect("contains", "encode", "input")])["refs"]
    assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
        "kind": "text", "value": "true"}
    receipt = invoke("execution.submit", target={"node": refs["contains"], "port": "run"},
                     expected_definition=predicate["revision"], inputs={}, parent=None)
    output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                      "port": "value"}
    original = runtime.read(output_request)
    assert original["value"] == {"kind": "json", "value": True}
    evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert evidence["status"] == "succeeded"
    capture = evidence["inputs"]["input"]["sources"][-1]["ref"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": "draft READY"}
    invoke("state.compare_set", instance=refs["draft"],
           expected_revision=runtime.inspect(refs["draft"])["body"]["state_revision"],
           value={"text": "draft pending"})
    assert runtime.evaluate({"node": refs["contains"], "port": "value"})["value"] == {
        "kind": "json", "value": False}
    assert runtime.read(output_request) == original

with open_workspace(workspace) as runtime:
    assert runtime.read(output_request) == original
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
```

Saved-output reads and replay of the original accepted command return historical
evidence without evaluating the predicate again. Reusing that ID with different
arguments refuses with `command_conflict`. A fresh ID deliberately creates another
occurrence. Saved true/false values and their consumed revisions survive close and
reopen. A well-typed empty needle refuses preview; directly submitting that leaf
can be locally accepted and then recorded as failed with null outputs. Inspect
the execution status as well as the receipt. Correct Text/needle through
`state.compare_set` or explicit input settings, and submit a fresh ID; the earlier
failure stays readable.

## Separately authorize a gated effect

A current decision and a retained historical decision have different uses. An
ordinary parent composition can use a current predicate output as its action
gate, then a separate deliberate parent Run may dispatch its sink child. Merely
previewing true, retaining it, or reopening an old true result grants no dispatch.
After changing Text to `draft pending`, a new parent Run must use the current
false decision and create no routed sink child. The earlier saved true remains
evidence of what was consumed then.

Use `{"source":{"child":"contains","port":"value"},"equals":true}` on an
ordinary action route to a sink's declared `run` input. Gate equality accepts
strings or booleans and requires the observed payload to have the same type and
value. JSON numbers `1`, `0`, `1.0` and `0.0` cannot select boolean gates, and text
`"true"` cannot select `equals=true`. This applies to action routes and conditional
exposed outputs. The predicate's tagged JSON boolean can govern the route
directly. Encode JSON.value can also supply the existing string gate with
`equals="true"`. These are separate compositions. The tests independently read
SQLite executions and child slots and a real sink file: one deliberate parent
Run appends exactly `b"allowed\n"`, then a fresh parent Run after the pending
edit appends nothing and creates no routed sink child.

Boolean equality advances the public interface checksum to
`6bbbc95be96147468da69d84be0cb0e14d5e25c8fa0379177d1a1191753c8df2`.
Existing consumer pins remain accepted and persisted declarations need no
migration. New consumers requiring boolean gates should negotiate with the
current `plaina.api.INTERFACE_SHA256` through `require_capabilities` before
publication; an older host rejects that pin with `invalid_version`.

Runtime reads current observations at its existing consumption/admission
boundaries. Mutable Text is not frozen at initial parent admission. Original
consumed revisions remain evidence, and a local acceptance receipt alone does not
establish an external consequence. This leaf adds no Boolean short-circuit
execution, new scheduler, hidden state or effect authority. See [Runtime](runtime.md)
and [Files](files.md) for persistence and capture boundaries.
