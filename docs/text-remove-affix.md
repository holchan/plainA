# Remove one literal Text boundary

Use `plaina.text_remove_affix.remove_prefix(value, prefix)` or
`remove_suffix(value, suffix)` to remove one exact supplied framing marker.
Both operands must be built-in strings. An empty, missing, longer or differently
cased affix leaves the input unchanged; an affix equal to the whole input returns
empty Text. Every other character is preserved, including NUL, actual CR/LF/CRLF,
combining sequences and supplementary Unicode scalars. There is no regex,
character-set stripping, normalization, case folding, coercion or repeated removal.

```python
from plaina.text_remove_affix import remove_prefix, remove_suffix

assert remove_prefix("pre:pre:x", "pre:") == "pre:x"
assert remove_suffix("x.log.log", ".log") == "x.log"
assert remove_prefix("abacus", "abc") == "abacus"
assert remove_suffix("report.txt", "xt") == "report.t"
assert remove_suffix("payload", "") == "payload"
assert remove_suffix("cafe\u0301", "\u00e9") == "cafe\u0301"
```

## Compose and retain

Capture the installed `text_remove_affix.py` bytes through public `file.reference`
and `source.capture` commands using the workspace's real FileStore. Construct a
Code record with that capture, its exact SHA256 and the non-null installed wheel
artifact digest from `runtime.describe()["artifact_sha256"]`. Pass this record to
`removal_definition(code, "prefix")` or `removal_definition(code, "suffix")`, then
publish the result with `definition.put`. See [Runtime](runtime.md) and
[Files](files.md) for those public command records.

Construction only detaches the declaration and selects `execute_prefix` or
`execute_suffix`; it does not register, read source or execute work. Other operation
names fail with `invalid_declaration`. Both definitions have empty object state
and defaults, pure behavior, no effects, required single tagged Text `input` and
`prefix`/`suffix` value inputs, one null `run` action and a tagged Text `value`
output matching existing Text ports.

Place editable Text producers for the payload and the two affixes. Connect them
as follows, using the ordinary Text Join definition as the final consumer:

```text
Text.value -> remove-prefix.input
Prefix Text.value -> remove-prefix.prefix
remove-prefix.value -> remove-suffix.input
Suffix Text.value -> remove-suffix.suffix
remove-suffix.value -> Join.parts
```

Set the input to `<payload>inside<payload></payload>`, the prefix to `<payload>`
and the suffix to `</payload>`. Preview Join's `value`: it is exactly
`inside<payload>`. Wiring, editing and preview create no occurrences or sink
effects. Submit only the suffix node's `run` action to retain one occurrence;
its consumed `input` Observation is `inside<payload></payload>`, its consumed
`suffix` Observation is `</payload>`, and its output is `inside<payload>`.
Runtime retains both consumed values as captures, their transitive Text state
and definition revisions, and the accepted code/topology closure. The prefix
and consumer are not separately submitted.

Changing a Text producer or affix affects fresh preview and a fresh explicit
command. It does not change an earlier saved result or its consumed revisions.
After close/reopen, use `read` with `kind="execution_output"`, the original
execution ref and `port="value"` to retrieve that result. Replaying the identical
accepted command ID returns its original receipt. Neither saved reads nor replay
invokes leaves or producers; changing arguments under the same ID is a
`command_conflict`.

## Limits and recovery

Before matching, both helpers validate and detach the complete compact strict-JSON
tagged request:

```json
{"input":{"kind":"text","value":"payload"},"prefix":{"kind":"text","value":"pre:"}}
```

Suffix removal substitutes the `suffix` field. The shared public codec uses
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`, including all tags,
punctuation, escaping and UTF-8 bytes. The complete tagged Text result is also
checked under those limits. Removal cannot increase escaped bytes, so an admitted
request already bounds its smaller result. Runtime's own budgets are unchanged.
Wrong types raise payload-free `invalid_command`, invalid Unicode raises
`invalid_utf8` even in an unused affix or removed prefix, and budget excess raises
`size_limit`. No partial or fallback result is returned.

Runtime refuses wrong-tag inputs before an occurrence exists. A well-typed
combined request may fit Runtime's admission budget but exceed this helper's
budget: preview returns a visible `size_limit` error without retaining an
occurrence. Explicit submission retains a failed occurrence with the original
consumed Observations, `outputs=null` and `size_limit`. Correct the producer or
affix, preview again, and submit a **fresh command ID** to retain success. The
earlier failure stays available. Reading its output returns
`execution_unsuccessful`; replaying its accepted command returns the same receipt
and failure, including after reopen, without retrying any work.

## Verification

Run the four suites from the checkout with the development dependencies and a
fresh scratch directory outside the checkout and shared Python environment.
The existing wheel builder copies the candidate, builds offline and installs
only into its own `target` directory. Keep the wheel available for validation.

```powershell
$scratch = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
python -B tests/test_base32_nodes.py $scratch
if ($LASTEXITCODE) { throw "Candidate installation failed" }
$env:PYTHONPATH = Join-Path $scratch 'target'
python -m pytest tests/test_text_remove_affix.py tests/test_text_affixes.py tests/test_text_replace.py tests/test_text_range.py -q -p no:cacheprovider
```

The removal tests compare imported modules with both the candidate and wheel
bytes, and compare Runtime's artifact identity with the wheel's SHA-256. When
pytest imports the checkout source, this suite builds a temporary wheel and runs
its Runtime scenarios in fresh Python processes using that installation. This
leaves the parent process and other suites' import paths unchanged. For the
combined run, put the installed target on `PYTHONPATH` before starting pytest.
