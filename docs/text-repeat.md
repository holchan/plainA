# Repeat literal Text

Use `plaina.text_repeat.repeat_text(value, count)` to prepare a separator or
repeat a literal report fragment without adding copies to a graph:

```python
from plaina.text_repeat import repeat_text

assert repeat_text("ab", 3) == "ababab"
assert repeat_text("x\r\n", 2) == "x\r\nx\r\n"
assert repeat_text("${name}", 2) == "${name}${name}"
assert repeat_text("validated first", 0) == ""
assert repeat_text("", 65536) == ""
```

Text must be a built-in string containing valid Unicode scalar values. Count
must be a built-in integer from 0 through 65536. Booleans, integral floats,
subclasses and coercion are rejected. Repetition preserves CRLF, NUL, non-BMP
characters and combining sequences exactly. It performs no template expansion,
normalization or separator insertion. Zero count still validates the text.

## Compose and retain a report

`repeat_definition(code)` declares an ordinary pure Python leaf with no effects,
empty object state and defaults, required single `input` and `count` value ports,
a single Text `value` output, and a one/null `run` action. `input` and `value`
use the existing tagged Text schema. `count` uses the same tagged JSON number
schema as Math, allowing direct wiring; strict integer/range validation happens
when Repeat consumes the number. Code and returned declarations are detached.
`execute_repeat(context, inputs)` consumes the ordinary Runtime observations.

The focused installed-wheel tests demonstrate this editable composition:

```text
Text("ab") ------------------------------------> Repeat.input
Text("2") -> Decode JSON -> Math Add(right=1) ---> Repeat.count
Repeat.value ----------------------------------> Join.parts (order 0)
Text("end") -----------------------------------> Join.parts (order 1)
```

Join has separator `"|"`, so its preview is exactly `"ababab|end"`.
Runtime requires identical binding schemas: narrow the ordinary Decode JSON
declaration's output to Math's tagged number schema before `definition.put`:

```python
from plaina.math_nodes import math_definition
from plaina.node_library import node_definition

decoder = node_definition(library_code, "decode_json")
decoder["ports"][-1]["type"] = math_definition(math_code, "add")["ports"][-1]["type"]
```

Publish actual module bytes through FileStore source captures, then use
`definition.put` and `graph.edit`. Code pins include the source capture, its
SHA256 and the installed wheel's artifact SHA256. Construction, placement,
editing, wiring and preview create zero executions. Deliberately submitting
Repeat's `run` retains `"ababab"`, count `3`, the exact input observations,
source captures, state/definition revisions and pinned code closure.

Changing the fragment to `"x\r\n"` and count Text to `"1"` yields count `2`,
Repeat result `"x\r\nx\r\n"` and Join preview `"x\r\nx\r\n|end"`.
A fresh run retains that result. The old occurrence stays unchanged after
closing and reopening the workspace. Replaying an exact accepted command
returns its original receipt without evaluating the graph again.

## Limits and recovery

The complete combined tagged request and complete tagged output Value use the
public strict serializer with
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Both raw UTF-8 output
bytes and escaped tagged-output bytes are preflighted before allocating repeated
text. Runtime's existing budgets are unchanged. JSON punctuation and escaping
consume the byte budget: `"x"` repeated 65510 times gives a tagged Value of
exactly 65536 bytes; 65511 fails although the raw text alone fits. NUL consumes
six escaped JSON bytes per repetition. Request validation also applies to
zero count and includes all supplied operands.

Errors have fixed payload-free messages. Wrong types, booleans and floats use
`invalid_command`; integer counts outside the range use `invalid_selection`;
invalid Unicode uses `invalid_utf8`; serialization or output overflows use
`size_limit`. Malformed or missing tagged inputs are refused at Runtime
admission without an occurrence (`invalid_command` or `missing_port`).

Schema-valid semantic failures retain a failed occurrence with no output. For
example, count Text `"1.0"` produces Math result `2.0`, which Repeat rejects;
changing it to `"0"` and submitting a fresh command ID retains one CRLF fragment.
An overlarge NUL repetition similarly retains `size_limit`. The original failed
evidence survives correction and reopen. Reusing an accepted command ID with
different arguments yields `command_conflict`.

## Focused installed verification

Build the exact candidate wheel from an owned temporary copy using the configured
interpreter and `pip wheel --no-index --no-deps --no-build-isolation`. Install that
wheel with `pip install --no-index --no-deps --target <isolated-target> <wheel>`.
Never install into a shared dependency environment. From the checkout, set
`PYTHONPATH` to that target, then run (the tests locate the wheel through its
installation receipt; `PLAINA_REPEAT_WHEEL` can supply its actual path explicitly):

```powershell
C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe -m pytest tests/test_text_repeat.py -q
```

The tests require this isolated installation: they compare Runtime's artifact
identity to the wheel's actual hash and every captured installed module to the
candidate bytes. They exercise real FileStore captures, SQLite persistence,
admission, literal boundaries, failed evidence, fresh correction and replay.
