# Array Join

Array Join turns one decoded JSON array of strings into one Text value. It has a
single generic JSON `input` port and a required Text `separator` port, so a
Decode JSON or Select node can supply the collection without creating one wire
for every member. The existing Text Join node remains the many-input operation;
its ordered input contract is unchanged.

The node preserves member order, duplicates, empty members, NUL characters and
all Unicode code points. A separator is wired data, so CR, LF and CRLF remain
exactly the bytes supplied. There are no defaults, conversions, trimming,
flattening, JSON quoting or implicit parsing.

The array must be a built-in list of at most 1024 built-in strings. Each member,
the separator and the returned Text are bounded to 65,536 UTF-8 bytes. The
complete request and tagged result use compact JSON with 65,536 bytes, depth 16
and 16,384 values. Expanded output is checked from validated UTF-8 lengths before
the join is allocated. Invalid types are reported as `invalid_command`, invalid
Unicode as `invalid_utf8`, and count or resource excess as `size_limit`.

## Composition and capture

Wire an editable Text containing a JSON array into Decode JSON, then wire its
JSON output to Array Join `input`. Wire a second editable Text to `separator`.
Connect Array Join to `encode_text` when a byte-oriented sink is needed. For
example, the array text `["Ada","","Lin","Ada"]` and a Text separator holding
actual CRLF characters produce `Ada<CRLF><CRLF>Lin<CRLF>Ada`; the empty member is
preserved. Select can sit between Decode JSON and Array Join to choose a nested
array.

Preview and editing are pure and create no execution occurrence. Use an explicit
Run to capture the current array, separator, code revision and ordered
observations. Read the saved output, close and reopen the workspace, and read it
again to verify the same receipt and bytes. Changing either producer through a
revision-checked state command affects a later deliberate run; it does not alter
the first occurrence. A malformed accepted run retains a failed occurrence with
null outputs. Correct the producer or separator and submit a new command so the
failed evidence remains available.
