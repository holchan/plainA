# Numeric IP address nodes

Use `plaina.ip_nodes` to exchange numeric IPv4/IPv6 Text and exact network-order
octets. These pure supplied-data operations never perform DNS, socket access,
URL parsing, environment lookup or File reads.

```python
from plaina.ip_nodes import address_octets, format_address
from plaina.hex_nodes import encode_hex

assert address_octets("192.0.2.1") == [192, 0, 2, 1]
assert format_address([192, 0, 2, 1]) == "192.0.2.1"
assert address_octets("::1") == [0] * 15 + [1]
octets = address_octets("2001:0DB8:0:0:0:0:0:1")
assert octets == [32, 1, 13, 184, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1]
assert encode_hex(octets) == "20010db8000000000000000000000001"
assert format_address(octets) == "2001:db8::1"
```

`address_octets(text)` requires one built-in string. It refuses whitespace,
scope IDs, brackets, CIDR prefixes, ports, names and integer address notation
before conversion with `ipaddress.ip_address`. IPv4 leading zeroes are refused.
An IPv4-mapped IPv6 address remains 16 octets. `format_address(octets)` requires
a built-in list of exactly 4 or 16 built-in integers from 0 through 255; booleans,
subclasses and invalid later members are refused before byte conversion. Its
result is standard-library canonical compressed lowercase Text, including
`::ffff:192.0.2.1` for mapped IPv6 on the supported Python runtime. The parser
rejects `192.0.2.1:80` and `[::1]:80`. In a valid bare IPv6 address such as
`2001:db8::1:80`, the final `80` is part of the address.

Malformed data raises a payload-free `ApiError` with code `invalid_command`;
invalid Unicode raises `invalid_utf8`. Codec byte, nesting and value-count excess
raises `size_limit`. Results are detached; callers must not mutate requests during
validation. These operations inspect no URL authority and do not provide an
integer/octet codec.

## Publish ordinary leaves

`ip_definition(code, operation)` accepts exactly `"parse"` and `"format"`,
validates and detaches Code, and selects `execute_parse` or `execute_format`.
Import and declaration construction perform no I/O. Retain the actual installed
`plaina.ip_nodes` source through Runtime `file.reference` and `source.capture`.
Supply its capture ref, source SHA-256, non-null installed
`runtime.describe()["artifact_sha256"]`, and an entrypoint in Code. Publish the
returned body with `definition.put`, which verifies captured source and artifact
pins. See [runtime](runtime.md) for installed artifact identity and commands.

Each definition has pure behavior, `effects=[]`, empty object state/defaults,
one required cardinality-one `input` value port, one cardinality-one null-schema
`run` action, and one `value` output. Parse maps the existing exact tagged Text
schema to the exact tagged integer-octet schema used by
[CRC32](byte-crc32.md), [SHA-256](byte-digest.md) and [Hex](hex-nodes.md).
Format reverses those port schemas. Octets use
`{"kind":"json","value":[192,0,2,1]}`; Text uses
`{"kind":"text","value":"192.0.2.1"}`. No new Value kind or Runtime wire
compatibility rule is introduced.

The leaf ABI consumes `{"input":{"value":VALUE,"sources":[SOURCE,...]}}`
and returns the complete output map `{"value":VALUE}`. All supplied Source
records are validated, including later records. The public serialization codec
validates and detaches complete requests, helper inputs/tagged results and leaf
output maps with `Limits(max_bytes=65536,max_depth=16,max_values=16384)`.
JSON punctuation and provenance count. Limits are inclusive; Runtime budgets
remain unchanged. A schema-valid octet list of an unsupported address length is
a semantic failure; a request exceeding codec budgets is `size_limit`.

## Compose, retain and recover

Create editable ordinary nodes and connect their value ports:

```text
Text("2001:0DB8:0:0:0:0:0:1") -> IP Parse -> Hex Encode
                                       -> IP Format -> explicit scratch sink
```

Preview Hex Encode with `runtime.evaluate({"node": encoder,"port":"value"})`
to obtain `20010db8000000000000000000000001`. Preview IP Format to obtain
`2001:db8::1`. Editing, wiring and preview create zero occurrences and leave
the explicit sink inactive. To retain canonical Text, deliberately submit IP
Format's `run` action:

```python
args = {
    "target": {"node": formatter, "port": "run"},
    "expected_definition": runtime.inspect(formatter)["body"]["definition"]["revision"],
    "inputs": {}, "parent": None,
}
request = {"id": "retain-address-1", "op": "execution.submit", "args": args}
receipt = runtime.invoke(request)
execution = receipt["refs"]["execution"]
evidence = runtime.inspect(execution)["body"]
result = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
```

Check receipt errors and `evidence["status"]`: durable acceptance alone does not
establish successful conversion. Submit Parse instead to retain exact octets and
its original Text input. Only the selected leaf creates an occurrence; resolving
pure upstream leaves never plays the producer or downstream sink. Retained
evidence includes exact inputs, ordered sources, state/definition revisions and
captured code. Runtime captures admitted Text inputs; that digest identifies the
original Text bytes. Derived address octets create no fabricated Capture/digest.

Change the Text producer with revision-checked `state.compare_set`, supplying
its current `state_revision` and `{"text":"::1"}`. Preview sees the correction;
a fresh command ID retains the new result. The original output and revisions
survive SQLite close/reopen. Reading saved output and replaying the exact command
return retained evidence without leaf reevaluation or source rereads. Changed
arguments under an accepted ID produce `command_conflict`.

A schema-valid invalid address such as `localhost` fails preview without
persistence. Deliberate Run retains a failed occurrence with `outputs=null` and
the original consumed observations. Reading its output returns
`execution_unsuccessful`. Correct the producer, preview and Run with a fresh ID.
The original failure survives correction and reopen; replaying its command never
retries it. Missing or schema-invalid inputs are refused before admission.

## Verify an isolated installed candidate

From the checkout, use a Python environment with the [development dependencies](development.md)
and a fresh scratch directory:

```powershell
$python = '.venv/Scripts/python.exe'
$scratch = "C:/tmp/plaina-ip-$([guid]::NewGuid())"
& $python -B tests/test_ip_nodes.py $scratch
if ($LASTEXITCODE -ne 0) { throw 'Candidate installation failed' }
$env:PYTHONPATH = "$scratch/target"
$env:TEMP = "$scratch/temporary"
$env:TMP = $env:TEMP
& $python -B -m pytest tests/test_ip_nodes.py tests/test_hex_nodes.py -q -p no:cacheprovider
```

The script builds a copied candidate wheel and installs into its owned target,
leaving the shared dependency environment untouched. `provenance.json` records
wheel and module hashes. Tests publish installed source bytes through real
FileStore/Runtime commands, compare full SQLite snapshots, verify original and
corrected results after reopen, and refuse wrong source/artifact pins.
