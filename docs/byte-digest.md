# Digest supplied octets

`plaina.byte_digest.sha256_octets(octets)` returns the SHA-256 digest of precisely
the supplied bytes as 64 lowercase hexadecimal characters:

```python
from plaina.byte_digest import sha256_octets

assert sha256_octets([97, 98, 99]) == (
    "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
)
```

The argument must be a built-in list of at most 16,384 built-in integers from
0 through 255. Empty arrays, NUL and non-UTF-8 bytes are valid. Booleans,
subclasses, strings, bytes objects and other iterables are refused. The operation
copies the list before checking its count and validating every member. It
serializes and hashes that detached snapshot, so later edits to the caller's list
cannot change the validated input. The operation uses standard-library
`hashlib.sha256` over precisely those bytes; it performs no coercion, text decoding,
JSON-string hashing or truncation.

## Limits and errors

The complete octet array and complete tagged Text result are bounded and detached
using public `Limits(max_bytes=65536, max_depth=16, max_values=32768)` strict JSON
serialization. The array's compact JSON representation must fit 65,536 bytes,
including brackets and commas. Count and encoded size apply independently:
16,384 zeroes fit, while 16,384 values of 255 require 65,537 bytes and are refused.
`[25] + [255] * 16383` fits exactly 65,536 bytes. The input budget covers the
array itself; the result budget includes `{"kind":"text","value":...}`.
Runtime observation and cumulative execution limits also apply unchanged.

Invalid types or members raise `ApiError` with `invalid_command`; count or codec
excess raises `size_limit`. Error messages are fixed and contain no payload.
There is no partial digest. A size refusal during preview creates no occurrence.
An explicit run with a well-typed oversized array is accepted and then retains
a `failed` execution with `outputs: null`. A local accepted receipt alone does
not establish transformation success: inspect execution status and read output.

## Compose a report

`digest_definition(code)` declares an ordinary pure node with `effects: []`,
empty state and defaults. It detaches Code and chooses `execute_digest` as its
retained entrypoint. Its octet schema matches the existing node-library
`encode_text` output; its Text schema matches Join and Text encoding.

| Port | Direction | Exact envelope |
| --- | --- | --- |
| `input` | Required single value input | `{"kind":"json","value":[97,98,99]}` |
| `run` | Single action input | Null schema |
| `value` | Single value output | `{"kind":"text","value":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}` |

Tagged envelopes contain exactly `kind` and `value`. `execute_digest(context,
inputs)` consumes Runtime Observations: `inputs["input"]["value"]` contains
the tagged array. It returns derived data only. It does not read files, register
a File, publish a capture, fabricate Source records, or establish authenticity
or external completion. Runtime preserves the actual consumed observations.
In particular, a source capture's digest is not substituted for the digest of
transformed octets.

With an installed wheel, retain actual `plaina.byte_digest` module bytes using
public `file.reference` and `source.capture` commands. Independently compare the
installed bytes with the candidate, read back the exact captured UTF-8 text,
and construct Code with `source` naming that capture, `sha256` pinning those
source bytes, a non-null `artifact_sha256` from `runtime.describe()`, and an
entrypoint (selected by the factory). Publish `digest_definition(code)` using
`definition.put`. Wrong source or installed-artifact digests are refused.
Retain unedited `plaina.text` and `plaina.node_library` code in the same way.

Place and bind these ordinary nodes:

```text
Text("abc") -> encode_text -> Digest -> Join -> encode_text -> explicit sink
Text("sha256=") ---------------------> Join (first part)
```

Use `text_definition(code)` for Text, `text_definition(code, "join")` for Join
with its empty separator, and `node_definition(code, "encode_text")` for both
encoders. Give Join prefix order 0 and digest order 1. The exact report is
`sha256=ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad`.
The final encoder yields that report's ASCII/UTF-8 octets.

Construction, publication, placement, wiring, producer edits and repeated
previews create no occurrences or downstream effects. Previews evaluate current
pure values. A source-connected or value-connected explicit sink requires its
own deliberate run.

## Retain, reopen and correct

Submit Digest `run` with a fresh command ID:

```python
request = {"id": "digest-original", "op": "execution.submit", "args": {
    "target": {"node": digest_node, "port": "run"},
    "expected_definition": runtime.inspect(digest_node)["body"]["definition"]["revision"],
    "inputs": {}, "parent": None}}
receipt = runtime.invoke(request)
execution = receipt["refs"]["execution"]
evidence = runtime.inspect(execution)["body"]
output = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
```

Bound inputs use `inputs: {}`; an explicit array can instead be submitted as
`{"input":{"kind":"json","value":[97,98,99]}}`. Only Digest's occurrence is
retained. Inspect its succeeded status, exact tagged output, ordered consumed
state/definition observations and captured closure's Code identity. Code-source
captures stay separate from the derived digest.

Change upstream Text using revision-checked `state.compare_set`:

```python
runtime.invoke({"id": "edit-source", "op": "state.compare_set", "args": {
    "instance": text_node,
    "expected_revision": runtime.inspect(text_node)["body"]["state_revision"],
    "value": {"text": "hello"}}})
```

A fresh preview and new explicit command reflect the edit. The first output,
consumed revisions and captured code survive actual workspace close/reopen.
Saved-output reads and exact accepted-command replay perform no transformation
evaluation, create no occurrence and send nothing to sinks. Reusing the original
ID with different arguments returns `command_conflict`.

Missing inputs and malformed/wrong tags are refused before admission. Invalid
octet types/ranges are also rejected by the declared schema before the leaf runs.
To observe a real leaf failure, encode Text containing 16,385 ASCII characters
(count excess), or 8,192 `\u00ff` characters (16,384 octets whose compact array
exceeds the codec budget). Correct Text through `state.compare_set`, then submit
a fresh command ID. The old failed/null-output evidence and corrected output
remain readable after reopening; replay of the failed command preserves its
original receipt and failure.

See [Runtime](runtime.md), [Files](files.md), and [serialization](serialization.md).
`tests/test_byte_digest.py` requires an isolated installed candidate on
`PYTHONPATH`, checks candidate/source bytes independently, and builds another
wheel into its own temporary target. Existing consumer suites remain unchanged.
