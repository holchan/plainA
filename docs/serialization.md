# JSON and UTF-8 serialization

`plaina.serialization` provides four pure callable operations. Use them at a
node's input/output boundary to exchange JSON values or text. They perform no
file I/O, registration, execution, provider access or persistence. Node registration,
package exports and whole-application integration remain with their owners.
There is no workspace schema or message envelope.

## Usage

Python 3.10 or later is required; the module uses only the standard library.
From a checkout, make `src` importable (`$env:PYTHONPATH = 'src'` in PowerShell).

```python
from plaina.serialization import Limits, decode_json, encode_json

limits = Limits(max_bytes=4096, max_depth=8, max_values=100)
wire = encode_json({"title": "Notes", "items": ["", None]}, limits=limits)
assert wire == b'{"title":"Notes","items":["",null]}'
assert decode_json(wire, limits=limits) == {"title": "Notes", "items": ["", None]}
```

| Operation | Input | Output |
| --- | --- | --- |
| `encode_json(value, *, limits=Limits())` | Supported JSON value | Compact JSON UTF-8 `bytes` |
| `decode_json(data, *, limits=Limits())` | UTF-8 `bytes` or Unicode `str` | JSON value |
| `encode_text(text, *, limits=Limits())` | Unicode `str` | UTF-8 `bytes` |
| `decode_text(data, *, limits=Limits())` | UTF-8 `bytes` | Unicode `str` |

Supported values are exactly the built-in types `None`, `bool`, `int`, finite
`float`, `str`, `list`, and `dict` with built-in string keys. Tuples, sets, bytes,
subclasses and custom objects are rejected rather than coerced. Shared containers
are allowed and serialized at each occurrence; cycles are rejected. Callers must
not mutate inputs during an operation. Encoding neither snapshots nor mutates them.

JSON keeps object insertion order, array order, booleans, numbers, null and empty
strings distinct. Missing keys remain missing. Whitespace is accepted around a
document; trailing documents, duplicate keys (including equivalent escaped keys),
comments, malformed numbers and byte order marks are rejected. JSON text is not
canonicalized for hashing. Integer precision is Python's; consumers must specify
their own numeric ranges. Decimal integer conversion retains Python's configured
digit guard, reported as `number_limit`; this module never changes process globals.
Floats use Python's binary floating-point semantics, including underflow to zero.
Overflow to infinity is rejected.

All text contains Unicode scalar values. Strict UTF-8 rejects invalid byte
sequences without replacement. Decoded JSON strings and keys are checked at every
depth, since ASCII JSON escapes can produce lone surrogates even from valid UTF-8.
Valid escaped surrogate pairs decode to a supplementary character. Python strings
containing surrogate code points, including manually assembled pairs, are rejected;
use the actual supplementary character instead. Plain text preserves whitespace,
NULs and a BOM as content. Empty text is `b''`; JSON empty string is `b'""'`;
JSON null is `b'null'`. Empty input is invalid JSON.

## Limits and failures

Limits are inclusive. Defaults are 1,048,576 bytes, 64 nested containers and
100,000 value occurrences. All limits must be nonnegative built-in integers;
booleans are rejected. `max_depth` cannot exceed 128 because the underlying
standard-library codec uses recursion. A scalar has depth zero, a root container
depth one. Count each container, scalar and object key once per occurrence;
`{"a":[null,false]}` has five occurrences. Zero values admits no JSON value.
Text operations use only `max_bytes`.

The byte budget measures actual UTF-8 bytes, including JSON quotes, escapes,
separators and input whitespace. Decode checks bytes before parsing and scans
nesting/value counts before constructing the decoded tree. Encode validates the
supported tree without copying it, then accumulates encoder chunks in a bounded
buffer; final conversion to `bytes` makes one linear copy. Temporary codec/string
chunks and decoded objects also require memory proportional to the admitted input;
`max_bytes` is not a total process memory cap. Individual calls handle only the
supplied value. Append/update the necessary history units at the caller instead
of repeatedly encoding the entire history per token. No throughput claim is made.

`SerializationError` is a `ValueError` with a stable `.code` and the same message.
Messages contain no supplied payload. If several constraints fail, the first
guard encountered determines the code; syntax errors may hit resource guards first.

| Code | Meaning / caller action |
| --- | --- |
| `invalid_limits` | Correct the limit configuration (depth range is 0–128). |
| `unsupported_type` | Supply a supported built-in value or boundary input type. |
| `unsupported_key` | Use string object keys. |
| `invalid_utf8` | Supply valid UTF-8 bytes. |
| `invalid_unicode` | Remove unpaired surrogate escapes/code points at their source. |
| `invalid_json` | Supply exactly one well-formed JSON document. |
| `duplicate_key` | Resolve duplicate object keys explicitly. |
| `non_finite_number` | Supply finite numbers; check numeric overflow. |
| `number_limit` | Reduce integer digit length to the Python conversion budget. |
| `byte_limit`, `depth_limit`, `value_limit` | Reduce the input or deliberately choose an admissible larger budget. |
| `cyclic_value` | Supply an acyclic JSON tree. |

Do not replace a rejected input with an empty successful value. Registration and
presentation owners can translate these exceptions once at their boundary.

## Verification and provenance

From the repository root with pytest available, run:

```powershell
python -m pytest tests/test_serialization.py -q
```

Tests use independent wire fixtures and standard-library interoperability, actual
UTF-8 byte boundaries, nested/escaped Unicode failures, numeric overflow, duplicate
keys, malformed documents, cycles and resource limits. These are local codec tests;
they establish no provider/browser pairing or persistence guarantees.

The implementation uses Python's maintained `json` and strict UTF-8 codecs
([JSON reference](https://docs.python.org/3/library/json.html)); no experimental
runtime or page schema was copied. The source study registered in Engineering's
`design/plainA/workbench-registration.json` identifies code-guidance example 3 at
`93accd3317d45b61f57441b5d1de3fcf026fba67`. Its correction,
`a929154c7b8d686782cf8231ec9753517b22f36f`
(`Reject unpaired surrogates in snapshot guidance`), demonstrates that
valid UTF-8 input is insufficient to validate escaped JSON strings. This module
applies that correction to all values and keys and adds independent nested cases.
These references are development provenance, not runtime dependencies.
