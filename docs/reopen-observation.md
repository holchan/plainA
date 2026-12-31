# Return to a reading from a saved reply

Use [the foreground example](../examples/reopen_observation.py) with an installed
plainA wheel and two UTF-8 text files per reply. It combines the [saved reply
view](saved-reply-view.md) with [retained observations](saved-reply.md). It does
not add a route to the editor or start a background service.

From the source distribution root in PowerShell, with Python 3.13+ and plainA
installed in the active environment, create a new scratch folder:

```powershell
$folder = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ([guid]::NewGuid()))
$example = (Resolve-Path examples/reopen_observation.py).Path
Push-Location $folder
Set-Content -Encoding ascii a.txt "Room A`nEarlier control"
Set-Content -Encoding ascii b.txt "Room B`nEast probe: 20.0 C"
$older = python -I $example work save Earlier a.txt b.txt
Set-Content -Encoding ascii a.txt "Room A`nLater control"
Set-Content -Encoding ascii b.txt "Room B`nWest probe: 20.3 C"
$newer = python -I $example work save Later a.txt b.txt
Set-Content -Encoding ascii b.txt "Room B`nCurrent probe: 99 C"
python -I $example work open $older $newer
```

Open the printed loopback URL. Both B summaries say **Room B**. Choose B in
Earlier, B in Later, A in Later, then B in Earlier. The single detail pane
shows East 20.0, West 20.3, Later control, then East 20.0 again, never 99.
The outlined reply is current (`aria-current`); pressed buttons remember each
reply's last successful choice, not two active results. The pane clears during
a read. A slower earlier response cannot take focus back. The pane stays within
30% of the window height. Long captions shorten there to keep the choice label
visible; the reply card shows the full caption. Scroll the reading for more text.
If the pane expands or another card's status changes, the current successful
choice scrolls into view as needed. A late failure in another card does not
scroll back to that failed choice.

Stop with Ctrl+C. Run the last command again, even after removing the external
files. Choose B again to read the retained bytes. Use `Pop-Location` when done.
Keep the two printed `save` keys and the workspace together: here the caller,
not a second database, remembers which replies to open and in what order.
Each save creates a new reply. Opening does not restore a selection or watch files.

Each card sends only `reply_id` and `label` to its own host-bound slot. The
host calls `resolve_choice` against that slot's retained reference, not a
client-supplied capture or a global B. The first line (up to 80 characters) is
only a preview. Before offering a reply, and before returning a reading, the
host calls `verify_capture_text` to check the text and saved offsets against
the retained bytes. This checks the enclosing reply as well as its chosen leaf.
A missing or
damaged reading clears the pane and reports the failure without replacing the
other reply's history. If a reply is missing, damaged or lacks a visible caption at startup,
its numbered card says unavailable and has no choices. Its selection URL returns
404. The other reply keeps its position and still works. Check the terminal for
the affected reply number and reason. For `missing_caption`, use a reply saved
with a visible caption. For missing or damaged evidence, check the keys and
restore the original workspace from a known good backup if necessary. Restart
`open` after recovery. A new save cannot recover missing historical bytes.

This is a local, single-user comparison, not a conversation store, live sync,
model call or permission to edit. Use trusted local workspaces and non-sensitive
samples: other local processes can reach loopback. A surrounding application
would need to retain the keys with its conversation and present that history.

## Check the installed journey

From the checkout with development dependencies, Node with built-in WebSocket
and Chrome (`PLAINA_BROWSER` can name its executable), run:

```powershell
python -B -m pytest -q -s tests/test_reopen_observation_example.py
```

The test installs a wheel rebuilt from the source distribution in a fresh
environment. It prints scratch locations for Chrome screenshots and hit geometry
at 1200 and 430 px and compares actual POST bytes with the source size, not a
token estimate. It switches replies after a 1,024-character caption, delays a
real response and swaps reply IDs. It opens a reply retained through the API
with an empty caption and checks the other reply still works. At 430 x 720 it
selects the lower B first and checks the button after the reading expands.
It also holds a real missing-reading 404 on the upper card, selects the lower
B, then releases the error and checks the current result and all three button
hit points without a corrective test scroll. An enclosing reply with decodable
negative offsets stays unavailable while the other B still reopens.
Only disposable copies lose a reading or a reply body, or receive malformed
JSON, invalid UTF-8 or a negative selection offset. Never alter a working
database to try this.
