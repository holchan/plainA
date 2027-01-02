# Inspect supplied USTAR members

`plaina.tar_unpack` inspects a supplied integer-octet value as a deliberately
narrow, uncompressed POSIX USTAR archive. `unpack_tar(octets)` returns every
regular file in archive order as detached generic JSON objects:

```python
from plaina.tar_unpack import unpack_tar

assert unpack_tar(archive_octets) == [
    {"name": "pkg/a.bin", "octets": [0, 255, 128]},
    {"name": "empty.txt", "octets": []},
]
```

The complete input is checked before any result is returned. Headers must carry
`ustar\0` and version `00`, names and metadata must be strict UTF-8, numeric
fields must be ordinary octal, and only regular-file type `0`/NUL is supported.
Octal fields may have leading spaces and NUL/space terminator padding; digits
cannot follow a NUL. An all-NUL field represents zero, but a space-only numeric
field (including a later member's size) is invalid.
Compression, PAX/GNU/V7 records, directories, links, devices and sparse files
are refused. Recognized gzip, bzip2, XZ and conventional standalone LZMA headers
are classified as `unsupported_archive` before TAR block alignment is checked,
without decompression. Standalone LZMA recognition checks the property byte,
canonical dictionary size and range-coder leading byte; it is not a general
compressed format validator. A USTAR header takes precedence over compression
recognition, so a safe member name such as `BZh9-package.bin` remains supported.
Every checksum, member body, body pad, later record and end marker is verified;
input length is a multiple of 512 bytes with at least two contiguous zero end
blocks and zero bytes thereafter. Unsafe names, duplicates and file/descendant
collisions are refused through the public owned-path validator.

The limits are 16,384 input octets, 32 members and 8,192 total member bytes.
There is no extraction, filesystem write, network operation, TAR writer or
implicit gzip chaining. Errors use `invalid_command`, `invalid_archive`,
`invalid_utf8`, `unsupported_archive`, `unsafe_path` or `size_limit` as
appropriate, with payload-free messages.
The retained entrypoint maps `unsupported_archive` to `unsupported_operation`
and both `invalid_archive` and `unsafe_path` to `invalid_command` in the
Runtime error vocabulary. The complete tagged request and result each have
a 65,536-byte JSON budget, a depth limit of 16 and a limit of 32,768 values.

`unpack_definition(code)` declares the ordinary pure retained leaf: an octet
`input`, null `run` action and generic JSON `value` output. Capture the installed
module source with FileStore and publish its source and artifact digests as for
the other Python leaves. To wire Text -> Decode Hex -> Unpack TAR -> Select ->
Encode Hex, refine the ordinary Select's generic output to the existing Hex
octet schema **before** publishing it with `definition.put`:

```python
from copy import deepcopy
from plaina.hex_nodes import hex_definition
from plaina.node_library import node_definition

# codes contains retained Code records for the installed modules.
select_body = node_definition(codes["library"], "select")
encode_body = hex_definition(codes["hex"], "encode")
select_body["ports"][-1]["type"] = deepcopy(encode_body["ports"][0]["type"])
```

Publish these bodies and place Select with settings
`{"path": {"kind": "json", "value": [0, "octets"]}}` through `graph.edit`.
The refinement lets the graph validator prove compatibility with Encode Hex;
Select's default generic JSON output alone cannot connect to that typed input.
The two-member example above previews `00ff80`, while an explicit Unpack TAR
occurrence retains both complete members.

Preview and graph edits remain inert; only
an explicit `execution.submit` retains a complete occurrence and its consumed
observations. Replaying the same command reads the retained receipt, while a
corrected producer state requires a fresh command ID. Failed occurrences retain
null outputs and remain readable after workspace reopen.

To check the composition, run `python tests/test_tar_unpack.py <fresh-directory>`
from the checkout using the development environment. Set `PYTHONPATH` to the
printed wheel target and run `python -m pytest tests/test_tar_unpack.py -q`.
The test requires the installed artifact identity and matching module bytes.
