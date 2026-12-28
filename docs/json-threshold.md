# Select records by an ordered threshold

`plaina.json_threshold.threshold_values(values, path, threshold, relation)` keeps
complete records in their original order, including duplicates. It performs no
I/O or mutation. For example:

```python
from plaina.json_threshold import threshold_values

assert threshold_values([{"n": 2}, {"n": 1}, {"n": 2}], ["n"], 2, "ge") == [
    {"n": 2}, {"n": 2},
]
assert threshold_values([2**200 - 1, 2**200, 2**200 + 1], [], 2**200, "gt") == [
    2**200 + 1,
]
```

`values` must be a built-in list with at most 1024 rows. `path` must be a
built-in list with at most 32 literal built-in strings or nonnegative integers
of at most 256 bits. Strings select exact object keys; integers select array
indices. Dots, slashes, empty keys and reference-shaped objects remain literal
data. An empty path compares each scalar row directly.

`threshold` must be a built-in integer, finite float or strict Unicode string.
Booleans are excluded. `relation` is a built-in string: exactly `lt`, `le`, `gt`
or `ge`, meaning less than, less than or equal, greater than, or greater than or
equal. Every selected key must have the same numeric or text family as the
threshold. Integers and floats share one numeric family; comparisons preserve
integer precision without converting integers to floats. Signed zeros compare
equal. Strings compare Unicode code points without normalization or locale.
This leaf is separate from [typed equality filtering](json-filter.md) and does
not implement structural equality.

The entire combined request object
`{"values": values, "path": path, "threshold": threshold, "relation": relation}`
is validated and detached before traversal with public serialization
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Wrapper bytes, keys,
containers and unused/later fields count. The complete tagged result
`{"kind":"json","value":selected_records}` is validated under the same limits,
and existing Runtime observation and execution budgets apply unchanged. Inputs,
results and definitions share no mutable contents. Cycles, unsupported types,
subclasses, nonfinite numbers and malformed Unicode are refused.

Failures are sanitized `ApiError` records: `invalid_command` for malformed
operands, `invalid_selection` for missing paths, wrong containers or key
families, `invalid_utf8` for malformed Unicode, and `size_limit` for exceeded
limits (including integer conversion limits). A malformed later row fails the
whole operation even if earlier rows match; there is no partial/truncated result.
Empty input still validates all supplied operands.

## Select files by report position

Use `threshold_decisions(values, path, threshold, relation)` when a second
array holds the items to keep. It returns one Boolean per original position,
not a shorter array of matching scores. The same path, comparison, validation
and result limits apply. A missing or mixed-type key rejects the whole request;
it never becomes a `false` decision.

```python
from plaina.json_mask import mask_values
from plaina.json_threshold import threshold_decisions

keep = threshold_decisions([2, 12, 2, 12], [], 10, "ge")
assert keep == [False, True, False, True]
assert mask_values(["a.txt", "b.txt", "c.txt", "d.txt"], keep) == ["b.txt", "d.txt"]
```

Publish `threshold_decisions_definition(code)` from the same installed source
as Threshold. It selects `execute_threshold_decisions` with identical pure ports.

1. Choose the report's exact execution and score port with a [saved JSON
   output reader](saved-outputs.md). Wire `reader.value` to `decisions.input`.
   Set JSON `path` to `[]`, JSON `threshold` to `10` and Text `relation` to `ge`.
2. Wire `decisions.value` directly to [Mask](json-mask.md) `mask`. Read the
   separately [captured manifest](capture-nodes.md) as Text, decode its JSON
   array and wire the decoded `value` to Mask `input`. The arrays must describe
   the same positions in the same order. Mask rejects unequal lengths with
   `invalid_selection`; it cannot detect a reordered manifest of equal length.
3. Preview Mask `value` to see `["b.txt", "d.txt"]` without capturing Files,
   publishing results or calling the producer. Run Mask to retain the names
   and its ordered `mask` input. Run Decisions separately to retain its exact
   comparison inputs as well. Change the threshold to `13` and run again:
   four `false` decisions select `[]`. Reopen the earlier executions by ID to
   inspect the original selection and Sources without rerunning the report.

## Compose and correct a retained run

`threshold_definition(code)` detaches an ordinary retained Code record and
selects `execute_threshold`. It declares pure execution, `effects=[]`, empty
state/defaults, four required single value inputs, a null-schema `run` action
and a single `value` output. `input`, `path`, `threshold` and output `value` use
the existing generic JSON port schema. `relation` uses the existing Text port
schema. The entrypoint consumes ordinary Runtime Observations; Runtime owns
provenance and retained occurrences.

Run the following Python example against an installed wheel, in a scratch working
directory. It publishes the actual installed source bytes through FileStore
commands and composes editable Text → Decode JSON → Threshold → Encode JSON.
The final consumer prepares literal text; it submits no external effect.

<!-- threshold-example -->
```python
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

from plaina import json_threshold, node_library, text
from plaina.definitions import text_definition
from plaina.runtime import open_workspace


def j(value):
    return {"kind": "json", "value": value}


with TemporaryDirectory(dir=".") as directory:
    with open_workspace(Path(directory) / "workspace") as runtime:
        sequence = 0

        def command(op, args, identity=None):
            global sequence
            sequence += 1
            receipt = runtime.invoke({"id": identity or f"command-{sequence}",
                                      "op": op, "args": args})
            assert receipt["disposition"] == "accepted", receipt
            return receipt["refs"]

        root = command("composition.create", {"name": "Select scores"})["composition"]

        def publish(module, factory):
            data = Path(module.__file__).read_bytes()
            file = command("file.create", {"owner": root,
                "relative_path": f"{sequence}-{Path(module.__file__).name}",
                "content": data.decode("utf-8"), "encoding": "utf-8",
                "immutable": True})["file"]
            capture = command("source.capture", {"file": file})["capture"]
            code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
                    "artifact_sha256": runtime.describe()["artifact_sha256"],
                    "entrypoint": "unused"}
            definition = command("definition.put", {"body": factory(code)})["definition"]
            return {"ref": definition, "revision": runtime.inspect(definition)["revision"]}

        definitions = {
            "text": publish(text, text_definition),
            "decode": publish(node_library, lambda c: node_library.node_definition(c, "decode_json")),
            "threshold": publish(json_threshold, json_threshold.threshold_definition),
            "encode": publish(node_library, lambda c: node_library.node_definition(c, "encode_json")),
        }
        edits = [{"kind": "add", "child": {"key": key, "definition": definition,
            "settings": {"path": j(["n"]), "threshold": j(2),
                         "relation": {"kind": "text", "value": "ge"}} if key == "threshold" else {},
            **({"initial_state": {"text": '[{"n":2},{}]'}} if key == "text" else {})}}
            for key, definition in definitions.items()]
        edits += [{"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}}
            for source, target in (("text", "decode"), ("decode", "threshold"), ("threshold", "encode"))]
        nodes = command("graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        args = {"target": {"node": nodes["threshold"], "port": "run"},
                "expected_definition": definitions["threshold"]["revision"], "inputs": {}, "parent": None}
        failed = command("execution.submit", args, "bad-later-row")["execution"]
        failure = runtime.inspect(failed)["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_selection"
        command("state.compare_set", {"instance": nodes["text"],
            "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
            "value": {"text": '[{"n":2},{"n":1},{"n":2}]'}})
        assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '[{"n":2},{"n":2}]'}
        success = command("execution.submit", args, "corrected-row")["execution"]
        request = {"kind": "execution_output", "execution": success, "port": "value"}
        saved = runtime.read(request)
        assert saved["value"] == j([{"n": 2}, {"n": 2}])
    with open_workspace(Path(directory) / "workspace") as runtime:
        assert runtime.inspect(failed)["body"] == failure
        assert runtime.read(request) == saved
        assert command("execution.submit", args, "bad-later-row")["execution"] == failed
```
<!-- threshold-example -->

Construction, publication, wiring, editing and preview create no occurrences.
Only deliberate `execution.submit` retains a result with consumed state,
definition and code revisions. Runtime also retains a UTF-8 capture of the
consumed Text `relation` input and includes that capture in result provenance.
Later edits affect fresh previews and runs with
fresh command IDs. Saved-output reads and accepted command replay retrieve
original evidence without reevaluating. Reopening preserves both successes and
failures; correction never overwrites the failed occurrence. Wrong tags/missing
ports are refused before admission; correctly tagged leaf failures retain null
outputs. See [Runtime](runtime.md) for the public command contract.

## Verification

Run `python -m pytest tests/test_json_threshold.py tests/test_mask_supporting_captures.py -q`
with `PYTHONPATH` pointing
to a fresh isolated wheel target, using a scratch pytest base directory. Do not
install into a shared dependency environment. The suite checks installed source
bytes, real FileStore publication, exact consumed Observations, SQLite history,
preview inactivity, command replay, failure correction and close/reopen. It also
builds/probes a separate isolated target and checks its artifact digest. The
executable composition above is exercised by the suite.
