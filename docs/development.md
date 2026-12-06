# Developing plainA

## Install and run locally

From a local checkout, use CPython 3.13 or later. The commands below use PowerShell
and a checkout-local virtual environment; they do not change shared Python. The
build backend is pinned to setuptools 80.9.0; the development extra pins pytest
9.1.1 and the same backend so distribution tests can build offline once installed.
Initial installation needs those packages available from your configured package
index or cache. No runtime dependencies are installed by plainA itself.

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -e ".[dev]"
.venv/Scripts/python.exe -I -X utf8 examples/text.py
.venv/Scripts/python.exe -B -m pytest tests/test_text.py tests/test_package.py -q -p no:cacheprovider --basetemp .venv/test-tmp
```

On POSIX, use `.venv/bin/python` for the virtual-environment interpreter.
The example prints:

```text
Review request:
Preserve input order and exact whitespace.
Check empty inputs and Unicode: café / 東京.
```

Tests exit nonzero on failure. The package tests build a source distribution in a
temporary copy, build a wheel from the extracted distribution, install it without
dependencies or index access into a fresh virtual environment, then import and
exercise it from outside the checkout with Python isolated mode. They also run
the example against that installed wheel. Keep `--basetemp` dedicated to tests:
pytest replaces its contents. The example and tests make no model requests.

To build a wheel for a local consumer after the development install:

```powershell
.venv/Scripts/python.exe -m pip wheel --no-index --no-deps --no-build-isolation --wheel-dir .venv/wheels .
```

Install the resulting wheel by its actual path in the consumer's own isolated
environment. This is a local package boundary; nothing here publishes a release.

## Text operations

Import functions from `plaina.text`. These editable Python leaves have no mutable
module state, I/O, implicit resolution or conversion. They accept already resolved
strings and return strings. They neither trim whitespace nor normalize Unicode,
line endings or embedded nulls.

| Function | Behavior |
| --- | --- |
| `text(value="")` | Return the supplied string unchanged. |
| `join(parts, separator="")` | Join an ordered sequence of strings in its given order. Preserve duplicates and empty elements; an empty sequence returns `""`. |
| `template(pattern, values)` | Substitute `$name` or `${name}` once, with `$$` for a literal dollar. Names are case-sensitive ASCII identifiers: letters or underscore first, then letters, digits or underscore. |

`join` accepts sequences such as lists and tuples. It rejects a bare string/bytes,
sets, mappings and one-shot iterators deliberately, so validation cannot consume
and silently lose selected inputs. It validates without making another list of
the input references, then uses Python's string join. The caller owns its sequence
and must not mutate it during the call. Output storage grows with the resulting
text; this is an in-memory operation, not a bounded stream.

`template` accepts a mapping of names to strings, including a read-only mapping.
Unused values are permitted and validated. Substituted text is never expanded
again or evaluated as code. Braces without a dollar are literal text.

Wrong parameter types raise `TypeError`. Malformed template syntax, invalid names
or missing substitutions raise `ValueError`; values are never silently coerced or
left unresolved. For example, `template("${body}", {})` fails; supply `body`, or
write `$${body}` to request literal `${body}`. Errors do not include input text.

## Definition boundary and current limits

The functions are ordinary reusable leaves for a forthcoming definition registry.
A registry exposing them must declare `{"behavior": "pure", "effects": []}`.
Join and template are stateless; the accepted contract's state declaration shape
is `{"schema": {"type": "object", "additionalProperties": false}, "initial": {}}`.
Text's editable draft belongs to a future instance's declared `{text: string}`
state and its independent revision. This function only preserves the resolved
value it receives; it owns no draft, capture or revision.

There is no registry/decorator or `execute(context, inputs)` adapter here. The
registry owner must bind ports, validated state, implementation source/artifact
identity and the accepted leaf ABI. These Python call signatures do not invent
that registration interface. Pure leaf declarations must not make an effectful
upstream producer implicitly executable.

Direct function composition demonstrates text behavior and an installed package.
It does not establish graph Play, editing through a canvas, autosave, persistence,
source-revision capture, delivery or plainO compatibility. Those boundaries require
their own implementation and relevant integration evidence.

## Contribution workflow

Read [AGENTS.md](../AGENTS.md), [architecture](architecture.md) and the relevant
[engineering guidance](engineering/philosophy.md) before editing. Work in the
assigned isolated checkout, preserve unrelated files, stage intended paths only,
and commit scoped source, tests and affected documentation together. Return the
actual candidate commit, commands/results and limitations for independent review;
a local commit does not establish integration. Keep local environments, build
outputs, private research, credentials and operational records out of history.
