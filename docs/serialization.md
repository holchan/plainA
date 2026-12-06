# JSON and UTF-8 serialization

Use `plaina.serialization` to convert JSON values or Unicode text to UTF-8 bytes
and back. Its four functions operate on the supplied value without file I/O,
provider access or persistence. The caller reads, writes or sends the resulting
bytes. The module defines no workspace schema, message envelope or revision format.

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

Pass a `Limits` instance with the keyword-only `limits` argument to set a budget
for any operation. Omitting it uses the defaults described below. For plain text,
`encode_text("Notes")` returns `b'Notes'` and `decode_text(b'Notes')` returns
`"Notes"`; neither operation parses JSON or adds JSON quotes.

## JSON values

Supported values are exactly the built-in types `None`, `bool`, `int`, finite
`float`, `str`, `list`, and `dict` with built-in string keys. Tuples, sets, bytes,
subclasses and custom objects are rejected rather than coerced. Shared containers
are allowed and serialized at each occurrence; cycles are rejected. Callers must
not mutate inputs during an operation. Encoding neither snapshots nor mutates them.

JSON keeps object insertion order, array order, booleans, numbers, null and empty
strings distinct. Missing keys remain missing. Whitespace is accepted around a
document; trailing documents, duplicate keys (including equivalent escaped keys),
comments, malformed numbers and a leading byte order mark (BOM) are rejected.
JSON text is not canonicalized for hashing. Integer precision is Python's;
consumers must specify their own numeric ranges. Decimal integer conversion retains
Python's configured digit guard, reported as `number_limit`; this module never
changes process globals.
Floats use Python's binary floating-point semantics, including underflow to zero.
Overflow to infinity is rejected.

## Unicode and plain text

Accepted text contains only Unicode scalar values. Strict UTF-8 rejects invalid
byte sequences without replacement. Decoded JSON strings and keys are checked at
every depth, since ASCII JSON escapes can produce lone surrogates even from valid
UTF-8.
Valid escaped surrogate pairs decode to a supplementary character. Python strings
containing surrogate code points, including manually assembled pairs, are rejected;
use the actual supplementary character instead. Plain text preserves whitespace,
NULs and a BOM as content. Empty text is `b''`; JSON empty string is `b'""'`;
JSON null is `b'null'`. Empty input is invalid JSON.

## Resource limits

Limits are inclusive. All fields must be nonnegative built-in integers; booleans
are rejected.

| Parameter | Default | Meaning |
| --- | --- | --- |
| `max_bytes` | 1,048,576 | Maximum UTF-8 byte length of the input to decode or output from encode. |
| `max_depth` | 64 | Maximum nested JSON containers; allowed range is 0–128. |
| `max_values` | 100,000 | Maximum JSON value occurrences, including containers and object keys. |

A scalar has depth zero and a root container depth one. The depth ceiling of 128
accommodates the standard-library codec's recursion. Count each container, scalar
and object key once per occurrence; `{"a":[null,false]}` has five occurrences.
`max_values=0` admits no JSON value. Text operations use only `max_bytes`, but all
fields of their `Limits` instance must still be valid.

The byte budget includes JSON quotes, escapes, separators and input whitespace.
For example, `encode_text("é")` needs two bytes, while `encode_json("é")` needs
four, including quotes. Decode checks the byte budget before parsing and scans
nesting and value counts before constructing the decoded tree. Encode validates
the supported tree without copying it, then accumulates encoder chunks in a
bounded buffer; conversion to `bytes` makes one linear copy. Temporary strings
and decoded objects also need memory, so `max_bytes` is not a total process memory
cap. Calls return a complete result; there is no streaming API. For an evolving
history, serialize the necessary units at the caller rather than encoding the
entire history again for every token.

## Errors

`SerializationError` is a `ValueError` with a stable `.code` and the same message.
Messages contain no supplied payload. If several constraints fail, the first
guard encountered determines the code; syntax errors may hit resource guards first.

| Code | Meaning / caller action |
| --- | --- |
| `invalid_limits` | Correct the limit configuration (depth range is 0–128). |
| `unsupported_type` | Supply a supported built-in value or boundary input type. |
| `unsupported_key` | Use string object keys. |
| `invalid_utf8` | Supply valid UTF-8 bytes. |
| `invalid_unicode` | Correct unpaired JSON surrogate escapes or replace Python surrogate code points with scalar characters. |
| `invalid_json` | Supply exactly one well-formed JSON document. |
| `duplicate_key` | Resolve duplicate object keys explicitly. |
| `non_finite_number` | Supply finite numbers; check numeric overflow. |
| `number_limit` | Reduce integer digit length to the Python conversion budget. |
| `byte_limit`, `depth_limit`, `value_limit` | Reduce the input or deliberately choose an admissible larger budget. |
| `cyclic_value` | Supply an acyclic JSON tree. |

Catch `SerializationError` at the calling boundary and use `.code` to distinguish
invalid data from an exceeded budget. Correct the input or choose a suitable
budget before retrying. Preserve the rejection rather than substituting an empty
value that could be mistaken for valid content.

## Local codec check

From the repository root with pytest available, run:

```powershell
python -m pytest tests/test_serialization.py -q
```

This checks JSON and text conversion, Unicode, numeric handling and resource
limits. File storage, message delivery and application integration are outside
the codec's scope.

The implementation uses Python's standard-library `json` and strict UTF-8 codecs.
See the [Python JSON reference](https://docs.python.org/3/library/json.html) for
the underlying library; the supported types, validation and limits above describe
this module's interface.
