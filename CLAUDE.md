# marimo-blender

Blender extension that runs a marimo notebook server inside Blender so cells can use `bpy`.

## marimo-pair

Pairing runs through the marimo CLI:

```
marimo pair list                                    # find the live notebook + its id
marimo pair execute --notebook <id> --code "..."    # run code in that kernel
marimo pair execute --notebook <id> --file -        # heredoc for multi-line code
```

Both work inside Claude Code's sandbox — no `dangerouslyDisableSandbox`
needed.

When the server is started from the Blender panel, Blender itself is the
server process, so `marimo pair list` reports a notebook whose path is
inside the installed extension (`.../extensions/<user>/marimo_blender/
examples/...`).

Never launch a second Blender instance to inspect state: Blender's
extension wheel sync prunes `extensions/.local/.../site-packages` on
startup and has deleted other add-ons' installed packages. Query the
running Blender through the paired notebook instead.

### print() output is lost

Cells and paired scratchpad code run on Blender's main thread (see
`marimo_patches`), but marimo routes console output per thread and only
registers a stream for its own kernel thread. Anything written to stdout
from the main thread falls through to Blender's terminal instead of the
notebook or the pair client. Return a value as the last expression instead
of printing, or print inside an `async with cm.get_context()` block, where
the streams are registered.
