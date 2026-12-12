# Locate structural JSON matches

`plaina.json_match_indices.match_indices(values, needle)` returns every zero-based
position whose complete value equals the supplied complete JSON needle, in source
order. For example:

```python
from plaina.json_match_indices import match_indices

match_indices(
    [{"a": 1, "b": [2]}, {"b": [2], "a": 1}, {"a": 1, "b": [3]}],
    {"b": [2], "a": 1},
)  # [0, 1]
```

Object key insertion order is irrelevant; arrays compare in order and objects
must have exactly the same keys. Booleans, integers and floats remain distinct,
as do positive and negative floating zero. Searching
`[False, 0, 0.0, -0.0, False]` for `False`, `0`, or `-0.0` returns `[0, 4]`,
`[1]`, or `[3]`, respectively. References and path-shaped objects remain literal
data. The search does not read references, select paths, invoke producers, return
records or compute frequencies. An empty array returns an empty list.

The input must be a built-in list with at most 1024 members. Before searching,
the entire combined `{"input": values, "needle": needle}` is validated and
detached using public serialization limits: 65536 compact UTF-8 bytes, 16
container levels and 16384 value occurrences, inclusively. Keys count as values;
the combined object and input array count toward these limits. The complete
tagged output is validated and detached under the same limits. Runtime retention
and admission budgets also apply unchanged. No caller-owned input is modified.

Subclasses, cycles, unsupported members/keys and non-finite numbers fail with
`invalid_command`; invalid Unicode fails with `invalid_utf8`; count and codec
budget excess fails with `size_limit`. Messages contain no rejected payload.
An invalid later member rejects the whole request even after an early match.

`match_definition(code)` returns a detached ordinary pure leaf with empty state
and defaults, `effects=[]`, required generic tagged JSON `input` and `needle`
ports, a one/null `run` action and a generic tagged JSON `value` output containing
the positions. Publish the actual module bytes using `file.create` and
`source.capture`, then pass the retained Code record to this declaration. It
selects `execute_match`; normal definition publication verifies the capture,
source digest and installed artifact. Construction registers or activates nothing.
`execute_match` consumes Runtime Observations, validates their complete tagged
JSON values before extracting payloads and leaves provenance ownership to Runtime.

Compose ordinary editable nodes:

```text
Text -> Decode JSON -> Match indices -> Encode JSON
                         ^ needle
Text -> Decode JSON ------+
```

For the literal example, Encode JSON previews `[0,1]`. Construction, wiring,
Text edits and preview create no execution. Explicitly submit Match's `run` with
`execution.submit` and a fresh command ID to retain the result. Its saved
execution retains both consumed observations, state and definition revisions,
source/code pins and the captured composition topology. Use `runtime.read` with
`kind="execution_output"`, the execution reference and `port="value"` to read
the retained result.

Change the first Text to `[{"a":1,"b":[3]},{"b":[2],"a":1}]`: a fresh preview
returns `[1]`. The original `[0,1]` and its revisions survive closing and reopening
the workspace. Replaying the original command ID returns its saved receipt
without reevaluation or downstream effects. A downstream effectful node requires
its own explicit action.

For correction, supply a valid JSON object instead of an array in the first Text
and explicitly submit Match. Decode succeeds, but Match retains a failed
execution with `invalid_command` and no output. Correct that same Text to an
array and submit a fresh command ID. The new occurrence succeeds; the original
failed occurrence remains inspectable after reopen. Reusing its original ID
replays that failure's receipt rather than retrying against corrected input.

Focused verification uses an isolated installed candidate wheel, with
`PYTHONPATH` pointing to its temporary installation target:

```powershell
python -m pytest tests/test_json_match_indices.py -q
```

The test file checks candidate module bytes and wheel identity, publishes real
FileStore captures, and exercises public Runtime commands and database reopen.
