# app-harness

Drive native desktop applications through the `ce-underscore` accessibility
bridge. The client snapshots the OS accessibility tree, locates controls, sends
real input, and reads the result back.

## Usage

Run one Python script against one bridge connection:

```bash
app-harness --window "Book1 - Excel" - <<'PY'
sheet = spreadsheet(window="Book1 - Excel")
sheet.set_cell(1, 1, "Hello")
print(sheet.value(1, 1))
PY
```

From WSL, add `--host windows` (or `--interop`) to forward the call to a Windows
Python that can see Windows windows.

`AppClient` also handles WSL NAT transparently: when a discovered `bridge.json`
belongs to a Windows bridge and direct loopback access fails, requests are sent
through one persistent Windows Python helper started from the existing Windows
Python discovery. JSON and PNG responses share the same helper process. Set
`CECLI_APP_TRANSPORT=direct` to opt out of the relay, or `relay` to force it.

`app-harness help`, `app-harness help --list-apps`, and
`app-harness help --app excel` document the bridge endpoints, selectors, and
application recipes.

## Script helpers

`windows`, `snapshot`, `find`, `locator`, `wait_for`, `cell_at`, `click`,
`double_click`, `right_click`, `hover`, `drag`, `select`, `scroll_into_view`,
`type_text`, `edit_text`, `wait_for_value`, `dialogs`, `accept_dialog`,
`cancel_dialog`, `dismiss_dialogs`, `spreadsheet`, `paste_tsv`,
`set_clipboard`, `get_clipboard`, `keys`, `focus`, `scroll`, `scroll_to`,
`activate`, `screenshot`, `launch`, `close`, `send_keys`, `emit`, `expect`, and
`refresh`.

Every action returns an `ActionResult` with `delivered`, `verified`, `outcome`,
`message`, and `value`. Synthetic keystrokes cannot be verified
server-side; call `wait_for_value` or read the control back after a short pause.

## Raising a window

`app-harness raise --window "<title>"` (also `app-harness activate`) brings a
window to the foreground and gives it focus. Inside a script, call `activate()`.
The delivery modes already handle focus: `"foreground"` raises the target and
leaves it in front, while `"background"` (the default) raises it for the action
and restores the previous foreground window afterwards.

## Screenshot scale

`app-harness screenshot` reports the PNG dimensions, the matched window bounds,
and `scale_x`/`scale_y` (image pixels per screen unit) so pointer coordinates
read from an image can be mapped back to accessibility bounds. Pass `--rescale`
to resize the PNG to the window bounds when the capture and bounds differ.

## Launching and closing applications

`app-harness launch notepad --arg file.txt --cwd /tmp --wait-ms 500` starts an
application and reports its pid plus the first window the bridge observed. In
scripts, `launch(app, args=None, *, cwd=None, wait_ms=None)` returns a
`LaunchResult` with `.app`, `.pid`, and `.window`.

`app-harness close --window "<title>"` (or `close()` in a script) asks the window
to close through its window-level close action.

## Element and full-screen screenshots

`app-harness screenshot --full-screen` captures the whole screen and needs no
`--window`. Passing `--selector` or a target flag (`--name`, `--role`, `--path`,
`--id`, `--runtime-id`, `--automation-id`) crops the capture to that element;
full-screen and element targets cannot be combined.

In scripts, `screenshot()`, `screenshot(full_screen=True)`, and
`screenshot(selector="Button[name='Save']")` return PNG bytes, and
`locator(...).screenshot()` crops to the resolved element.

## Key chords

`keys`, `send_keys`, and the `keys` verb accept human-readable chords such as
`Ctrl+Shift+S`, `Alt+F4`, or `Cmd+C` and translate them to SendKeys syntax
(`^+s`, `!{F4}`, `~c`). `--chord` sends one chord, `--chords` sends several in
order, and `--keys` takes raw SendKeys syntax. Scripts can call
`keys(chord="Ctrl+A")`, `keys(chords=["Ctrl+A", "Delete"])`, or
`send_keys(["Ctrl+A", "Enter"])`.

## Scoping to a subtree

`snapshot --root "<selector>"` resolves one element in the snapshot and keeps
only its subtree. Indentation is rebased so the root prints at column 0, and
`--subtree-depth N` limits how many levels below the root to keep (`0` = root
only; the default keeps everything). The JSON payload adds a `root` object with
the matched element's `id`, `control_type`, `name`, and `path`.

```bash
app-harness snapshot --window "Book1 - Excel" --root "Pane[name='Sheet1']" --subtree-depth 2
```

Scoping is client-side, after the bridge walk:

- Ids and `parent` links are snapshot-scoped; do not reuse them after another
  snapshot or after `--actionable` reparents children.
- `--max-elements` and `--max-depth` cut the walk before filtering. A subtree
  removed by the bridge budget cannot be recovered with `--root`; re-snapshot
  with larger limits.
- `--actionable` prunes containers and reparents their children, so the subtree
  structure can differ from the raw tree.
- Virtualized, offscreen, or collapsed children may be absent until scrolled
  into view.
- `--name` and `--role` filter the selected subtree; `--exclude-role` runs
  bridge-side and may drop nodes before the subtree is chosen.

In scripts, `Snapshot` provides `subtree(root, max_depth=None)`,
`descendants(root)`, `ancestors(element)`, and `children(element)` for the same
client-side walk.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Script completed |
| 1 | Script raised, or `expect` failed |
| 2 | An action was refused |
| 3 | An action was delivered but not verified |
| 4 | No bridge is running |

## App recipes

Recipes capture the selectors, key chords, and traps for one application. They are
YAML files; bundled defaults live in `cecli/helpers/app_harness/recipes/defaults/`
(`excel.yml`, `libreoffice.yml`), and users or projects can drop `.yml` files into:

1. `~/.cecli/app-recipes/`
2. `~/.agents/app-recipes/`
3. `<project>/cecli/app-recipes/`
4. `<project>/.cecli/app-recipes/`
5. `<project>/.agents/app-recipes/`

Later files override earlier ones with the same `key`. `.yaml` and `.json` are also
accepted; `.yml` is the preferred and creator-generated format.

```python
from cecli.helpers.app_harness import recipes

print(recipes.list_apps())
print(recipes.help_text("excel"))
```

See the App Harness documentation section for the full recipe schema and examples.

## Version coupling

`EXPECTED_BRIDGE_VERSION` in `client.py` must match the Cargo workspace
version in the repository root (`Cargo.toml`). The client rejects a bridge whose
version differs, so bump both together; `tests/app_harness/test_client.py`
checks the two values stay in sync.
