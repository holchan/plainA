# Explicit Unicode normalization

Use `plaina.text_normalize.normalize_text(value, form)` to deliberately reconcile
Unicode spellings before an exact comparison or search. Both operands must be
exact built-in Python strings containing Unicode scalar values. The only form
names are `NFC`, `NFD`, `NFKC` and `NFKD`, with no trimming or case coercion.

```python
from plaina.text_normalize import normalize_text
from plaina.text_affixes import starts_with

assert normalize_text("e\u0301", "NFC") == "\u00e9"
assert normalize_text("\u00e9", "NFD") == "e\u0301"
assert normalize_text("\ufb03", "NFKC") == "ffi"
assert normalize_text("\ufb03", "NFC") == "\ufb03"
assert starts_with("e\u0301", "\u00e9") is False
assert starts_with(normalize_text("e\u0301", "NFC"), "\u00e9") is True
```

Canonical forms compose or decompose canonical equivalents; compatibility forms
also replace compatibility characters, which can discard distinctions. Choose
the form at the node input. Normalization uses only standard-library
`unicodedata`, whose Unicode tables come from the declared CPython runtime
(Python 3.13 or later); `unicodedata.unidata_version` identifies those tables.
CRLF, NUL and unrelated astral characters are preserved. Existing literal text
operations retain their exact semantics. There is no global normalization policy
or automatic normalization on editing, storage, comparison or search.

The complete combined request is the tagged map
`{"input": {"kind": "text", "value": value}, "form": {"kind": "text", "value": form}}`.
It and the complete tagged output map
`{"value": {"kind": "text", "value": result}}` pass through the public strict
JSON codec with `Limits(max_bytes=65536, max_depth=16, max_values=16384)`.
These inclusive byte budgets include punctuation and JSON escaping. Input, form
and result also have a separate 65536-byte strict UTF-8 text bound. The codec
checks character counts and bounded UTF-8 chunks before allocating full encodings;
the complete request is validated before calling the normalizer. Standard-library
normalization can expand the bounded input; the complete result must fit both
output budgets before it is returned. Nothing is truncated or replaced.

Invalid types or form names raise fixed, payload-free `invalid_command` errors.
Lone surrogates raise `invalid_utf8`; resource overflows, including normalization
expansion, raise `size_limit`. Correct the supplied value or form and call again.

## Ordinary node workflow

`normalization_definition(code)` constructs a detached declaration with required
tagged Text `input` and `form` ports, tagged Text `value`, empty defaults and state,
pure `effects=[]`, and one null-schema `run` action. `execute_normalize` consumes
the ordinary Runtime Observations. The Code record identifies a retained copy of
`text_normalize.py`; Runtime verifies its source and installed artifact digests
at explicit `definition.put` publication.

Publish the Text, normalization and existing `starts` affix definitions. Place a
Text producer containing `e\u0301`, supply `{"kind": "text", "value": "NFC"}` on
the normalization node's `form` port, and connect:

```text
Text.value -> Normalize.input
Normalize.value -> Starts.input
```

Supply `{"kind": "text", "value": "\u00e9"}` on `Starts.prefix`. Preview shows
`true`; wiring Text directly to a separate Starts node shows `false`.
Publication, wiring, preview and editing create no execution occurrences.
Explicitly run Normalize to retain its literal inputs, normalized output,
captured code/topology and consumed source/state revisions. Explicitly run Starts
to retain the true decision. Edit Text or the form and submit a fresh command ID
for a later run. Replaying an accepted command ID returns its original receipt
without reevaluation; reopen preserves original outputs and provenance.

A well-tagged unsupported form such as `nfc` is admitted by Runtime and produces
a failed direct occurrence with no output. A normalization budget overflow behaves
the same way. The old failure remains inspectable after correction: submit the
corrected inputs using a fresh explicit command ID. Changing the arguments of an
accepted ID returns `command_conflict`. Malformed tags and invalid Unicode can be
refused earlier by Runtime admission. This leaf does not change admission,
cumulative runtime budgets or public effect semantics.

## Verification

Build this candidate as a wheel, install it without dependencies into a dedicated
temporary target, and put that target on `PYTHONPATH`. Keep the shared dependency
environment unchanged. With that environment, run from the checkout:

```powershell
python -m pytest tests/test_text_normalize.py tests/test_text_affixes.py -q
```

The tests require matching installed candidate bytes and an installed artifact
identity. They capture real module bytes through FileStore/Runtime commands,
check literal Unicode oracles and exact/one-over budgets, retain editable composed
decisions, reopen the workspace, verify replay without normalization, and preserve
failed occurrences alongside fresh corrected runs.
