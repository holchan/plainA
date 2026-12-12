# Native child paths

`plaina.path_join.join_child_path(base, components)` prepares a lexical native
absolute path for a later deliberate File registration. It normalizes the base
with `os.path.normpath` and appends the supplied names with native separators.
An empty list returns the normalized base. It never resolves symlinks, checks
existence, scans directories, reads files, creates files or registers a File.

The required `base` input is tagged Text containing a nonempty, NUL-free,
host-native absolute path. `components` is generic tagged JSON containing a
built-in list of at most 256 built-in strings. Each is one nonempty child
basename of at most 255 code points. Dot, dot-dot, NUL, slash, backslash and
colon are refused in names, preventing a later name from introducing a new
root or drive. Case, spaces, Unicode normalization forms, braces, dollar signs
and trailing characters remain literal. There is no variable expansion.

The base and complete result are limited to 4096 code points and 16384 strict
UTF-8 bytes each. The complete combined tagged request and tagged Text result
are validated with `Limits(max_bytes=65536, max_depth=16, max_values=16384)`.
Wrong types and malformed tags return payload-free `invalid_command` errors;
invalid absolute bases or child selections return `invalid_selection`; unpaired
Unicode surrogates return `invalid_utf8`; count and size excess return
`size_limit`. No error returns an empty or partial path.

This lexical contract does not guarantee that every result is creatable on
every filesystem. For example, trailing dots and spaces are preserved here;
FileStore still owns actual access, owned-path validation and publication.
A refused File registration remains its ordinary FileStore result.

## Composition example

Observe a selected directory with the ordinary Directory node. Select its
`path` field, pass the selected JSON string through the `json_to_text` value
adapter, and wire that Text to Path Join `base`. Put `["reports","summary.txt"]`
in an editable Text, wire it through Decode JSON, and connect that JSON output
to `components`. On Windows, `C:\inputs` produces
`C:\inputs\reports\summary.txt`; on POSIX, `/inputs` produces
`/inputs/reports/summary.txt`. The child need not exist.

Publish the installed `path_join.py` bytes through a File and source capture,
then pass the captured source and SHA-256/artifact pins to
`path_join_definition(code)`. The definition uses retained `execute_join`,
empty object state, no defaults, a null `run` action and one Text `value` output.
It is a pure leaf with no effects. Construction, wiring, editing and preview
create no execution occurrences or downstream effects. Upstream Directory
preview can observe native metadata; Path Join itself performs no I/O.

Submit `execution.submit` deliberately to retain the path, captured code and
topology, and ordered consumed source/state revisions. To read an existing
file, separately issue `file.reference` for the retained exact path and then
`source.capture`. Preview never performs these commands. Edit the names with
`state.compare_set` and submit a fresh command for a new result. An admitted
invalid name retains a failed occurrence; correction preserves that failure
and earlier successful outputs. Saved output reads and command replay after
reopen use retained evidence without reevaluating producers or visiting native
files. See [Files](files.md) and [Runtime](runtime.md) for those boundaries.
