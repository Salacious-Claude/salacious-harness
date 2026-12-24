# M1 console

Build the existing locked Cargo project manually on Windows; the installer only
copies the Python service and fixture. Set `console_exe` in harness config to a
WSL `/mnt/c/.../HarnessConsole.exe` path to override the LOCALAPPDATA default.
Run `hx console --check`, then `hx console --session NAME`.
Update from WSL with `hx console update` (`--dry-run`, `--web-only`, `--no-restart`; isolated tests: `--self-test`).

Protocol v1: four-byte big-endian UTF-8 JSON byte length (maximum 1 MiB), followed
by JSON. Every envelope includes `v`, `id`, `generation`, `session`, `pane`, `type`.
`hello` negotiates the generation; `inventory` returns session IDs/names/start
paths and harness markers. `open` resolves a name or stable ID and returns panes
and a base64 `snapshot` with cursor/dimensions. `input` carries base64 bytes to an
explicit stable pane ID; `resize` changes only this console's control client.
`output` carries base64 bytes and a unique ID; `ack` with `output: ID` releases
credit after xterm consumes it. Null targets are used for global requests.
Errors echo request IDs; generations differing from hello are rejected.

One control client stays attached per opened session, including hidden tabs.
Commands are correlated with opaque tmux reply blocks. Queue limits are 256
outgoing messages, 128 pending commands, 1 MiB pre-snapshot output, and 2 MiB
unacknowledged base64 output. Overflow disconnects; fresh snapshots replace lost
output. Paused panes are resnapshotted on resume. Backoff caps at 15 seconds;
input sent while offline is discarded. Closing stdin detaches clients only.
M1 capture is best effort: exact streaming/capture boundaries, alternate-screen
modes and full terminal fidelity remain the M2 gate.

From the source root (or the installed harness directory):

```
python3 tests/console/fixture.py create --name hx-console-m1
python3 tests/console/fixture.py drive --name hx-console-m1
python3 tests/console/fixture.py verify --name hx-console-m1
# After inspection, kill only this disposable session:
tmux kill-session -t =hx-console-m1
```

For desktop acceptance, launch `hx console --session hx-console-m1`, type
`ASCII `, `λ世界`, Up/Down/Right/Left, Enter and Ctrl+C; verify the fixture.
Close/reopen the console and check that the session and raw receiver survive.
Invoke `capture-window.ps1` from Windows PowerShell (or via WSL interop), passing
`-OutputPath` for `m1-live-pane.png`. It uses PrintWindow flag 2; inspect the PNG
for blank content. Windows build, WebView IPC, clipboard, DPI and the capture
need interactive validation; Linux protocol tests do not establish them.

The console prefers `%LOCALAPPDATA%\HarnessConsole\web` (with `index.html`), otherwise bundled assets; Ctrl+Shift+R reloads the page (Ctrl+R stays with the terminal); `hx console update --web-only` makes running consoles reload. A negotiated bridge request `type: "reload"` (normal v/id/generation/session/pane envelope) emits the same reload frame.

The Codex queue feed polls every 3 seconds, shows process health and limit/reset details, and opens a pinned job diff or events log on selection (Escape/newest restores the latest diff).

Background notifications use Windows toasts; console update registers the Salacious Harness Start-menu shortcut with AppUserModelID `HarnessConsole.Console`.

Session tabs show per-session tokens, context zone and busy state; tooltips include model and record age, with unknown or stale status marked.

Agent log tabs follow the newest Explorer, Worker, Tester and Unsticker transcripts when those roles are installed.

Read-only banners show a tripped spend guard and held GPU lock; set `console.gpu_lock` to the lock path (relative to the project or absolute) to enable GPU detection.

Copy: Ctrl+C with a selection or Ctrl+Shift+C (Ctrl+C without a selection stays ^C). Paste: Ctrl+V or Ctrl+Shift+V. Ctrl+V of an image types its WSL path into the pane; screenshots are kept for 7 days under `state/paste/`.

Zoom: Ctrl+= / Ctrl+- / Ctrl+0 or Ctrl+wheel; saved per session name, with proportional log text.
Search: Ctrl+Shift+F searches terminal scrollback literally, ignoring case; Enter older, Shift+Enter newer, Escape closes.
Links: Ctrl+click an underlined HTTP(S) URL to open it through the validated Windows launcher.
Reattach: ended tmux clients retry at 1, 2, 4…30 seconds while the session exists; detached input is discarded.

Palette: Ctrl+Shift+P filters sessions, feeds, panel toggles and safe commands; commands type into the shown pane without Enter.
Settings: Ctrl+, (or palette Settings...) saves per-session font size, side panel sections and notification kinds locally.

The Git side section shows the active project branch, dirty count, upstream counts and five commits; read-only probes run every 10 seconds while visible.

## Composer pane

The Ops and Voice tabs have a composer: a text box that sends one message to
the Claude pane of the shown session. The Terminal tab is unchanged. Enter
sends, Shift+Enter adds a line, Alt+1..4 pick the intent (ask, task, bug,
rule), Ctrl+Up recalls an
earlier message, `@` and `#` complete files, feed items and open harness bugs,
and `./` or `/` opens the palette, which only fills the text box and never runs
anything. While Claude is busy or a permission card is pending, messages wait
in a queue. A queued item can be edited, cancelled or sent in order. A message
written for one session is never sent to another one.

Commands go over the stdio bridge (`aug_state`, `aug_stream`, `aug_take`,
`aug_send`, `aug_interrupt`, `aug_refs`); there is no HTTP server.
`aug_input.py` is installed beside `backend.py`.

Lease: one owner at a time holds the pane's input (`composer`, `terminal`,
`helper` or `outside`), stored in `.claude/harness/state/aug_input/input_lease.json`.
When the pane changes with no console write in the last 2 seconds, the owner
becomes `outside`. While `terminal` or `outside` owns it, the composer shows
"Terminal has the input" and sends nothing until you click Take control.

Lock file: every write to the pane holds `input_lease.lock` in the same folder
(`flock`, 10 second wait), so the composer and the lease never write at the
same time. Text is pasted with `tmux load-buffer`/`paste-buffer`, then Enter is
sent. A repeated request with the same client ID is answered from a cache and
is not sent twice.

## Review tab

The Review tab shows project images (screenshots, renders, test output) and lets
you pin comments on them. Images travel base64 over the existing stdio bridge
(`review_images`, `review_image`, `review_comments`, `review_save`,
`review_status`); there is no HTTP server. Each image is capped at 32 MiB raw;
a larger reply comes back as an error, not a crash. Lists that would overflow a
frame are cut short and flagged `truncated`.

Configure the sources in `.claude/harness/config.json`, with project-relative
paths only (absolute paths and `..` are refused):

```json
"review": {
  "roots": {
    "image": ["screenshots/*.png", "out/renders/**/*.jpg"],
    "audio": ["out/audio/*.wav", "out/audio/*.mp3"],
    "text": ["out/dialog/**/*.json", "out/dialog/**/*.md"]
  },
  "reports_json": [{"glob": "out/report-*.json", "allowed_dirs": ["out/shots"]}]
}
```

`roots` maps asset kinds to globs; the legacy flat list still means image globs.
Only configured roots and report entries authorize discovery; there is no project
scan. A `reports_json` entry can specify `kind` (default `image`) and `key`
(default `renders`). Its paths are listed only when they resolve inside one of
`allowed_dirs`. For example, `{"glob": "out/audio-report.json", "kind": "audio",
"key": "files", "allowed_dirs": ["out/audio"]}` nominates audio assets.
Duplicate paths appear once in the store's `assets()` inventory, which returns
`path`, `kind`, `size` and `sha256`; `images()` retains its legacy return shape.

Images support PNG/JPEG; audio supports WAV/OGG/MP3. Both require matching file
extensions and media signatures and are capped at 32 MiB each. Text supports
JSON, YAML/YML, TXT and MD, requires strict UTF-8, and is capped at 4 MiB.
Exactly the cap is accepted. WebP is unsupported. These additional kinds are
store inventory support; the current bridge and viewers still handle images.
All kinds retain regular-file, containment, symlink and opened-file checks.
Comments are stored per project in
`.tools/review/comments/` with the image's sha256; a comment whose image has
changed shows as stale, and one whose image is gone shows as missing. Status
is `open`, `claimed` or `done`. `review_store.py` is installed beside
`backend.py` by the installer and by `hx console update`.

View driver: `hx console view <terminal|ops|voice|night|route|colab>` writes
JSON `{view, n}` (atomic replace, `n` = time_ns) to
`.claude/harness/state/console_view`. `backend.py` polls that stamp every 2 s,
like `console_reload`, ignores the stamp present at start, and emits a `ui`
frame `{type:'ui', view}` for each new `n`. `web/console.js` handles the `ui`
frame: terminal/ops/voice/night use the existing layout switch, route and colab
call the open functions of `mc_route.js` / `mc_colab.js` (closing the other
first), and an unknown view is ignored. `hx console shot <out.png> [--view NAME]`
runs `view`, waits about 1.5 s, captures with `capture-window.ps1` (PrintWindow)
and fails with a clear error on a blank or tiny capture (width or height <= 16,
or one colour) or a minimized window. The driver never sends input to, focuses,
raises or restores any window.
