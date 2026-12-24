# Salacious Harness

An agent harness for Claude Code: a conductor session with planner, explorer, worker and tester agents,
multi-model slice routing, a context guard with self-checkpoints, a spend guard, and the Mission Control
dev console.

## Words used here

- **Owner:** you, the person who runs the harness and decides.
- **Conductor:** your main Claude Code session. It assigns work, checks it and reports to you.
- **Planner, explorer, worker, tester:** helper agents: they plan, search, edit and run checks.
- **Slice:** one small piece of work with its own files and its own test.
- **Route:** `./hx route` picks a model for a slice, runs it in a separate git worktree, runs the test and
  has a second model review the result.
- **Lane:** one kind of work or provider with its own rules.
- **Model names:** Fable, Opus, Sonnet and Haiku are Claude models; Sol, Luna and Astra run on Codex
  (OpenAI); Neon, Hydrogen and Carbon run on the Gemini CLI.

## Requirements

- Python 3 and git.
- [Claude Code](https://code.claude.com/docs), installed and logged in.
- tmux, for `./hx start`, self-compaction and the agent feed tabs.
- For the Mission Control console only: Windows with WSL2, and on the Windows side Rust (`rustup`, toolchain
  1.99.1), the Visual Studio C++ build tools and the WebView2 runtime.

## Install

You do not need a project ready. The clone is its own first project: the harness installs into it.

```bash
git clone https://github.com/Salacious-Claude/salacious-harness.git
cd salacious-harness
python3 install.py
./hx verify
```

`python3 install.py` with no options sets up the clone: it creates the `./hx` command, the harness and a
`CLAUDE.md` for sessions that work on the harness itself. Run it on `main`; it then creates and switches to a
branch named `local`, which is where your own changes go. `./hx verify` is a self-test.

### Mission Control console (optional)

The console is built once on your machine, then opened:

```bash
./hx console update   # builds the Windows app from source
./hx console
```

Click **+ New session**, then **New folder**, to make a project and start its first Claude Code session there.

### Add the harness to an existing project (optional)

```bash
python3 install.py --project-dir /path/to/your/project --name YourProject \
    --layout "one line on what is where" --check "your test command"
```

`--layout` is a short description for the agents, for example `"src/ is the app, tests/ the tests"`.
`--check` is a command that must pass after a change, for example `"pytest -q"`; repeat it for more than one.

Run it again at any time; it is safe to repeat. Existing files that differ are kept, and the new version
lands in `.claude/harness/incoming/`. Then, in your project: `./hx verify`.

## Providers

A new install uses Claude only. To let the router send slices to other models, opt in per provider:

```bash
./hx provider on codex     # Codex CLI on your ChatGPT subscription
./hx provider on gemini    # Gemini CLI
```

`./hx provider off codex|gemini` turns one off again. Each needs its own CLI installed and logged in:
[Codex CLI](https://github.com/openai/codex) (`codex login`), and the Gemini CLI, `agy`, from
[Google Antigravity](https://antigravity.google) (run `agy` once and sign in).

## Local data

Route runs keep their results in each project's `.claude/harness/state/route/` (`route_log.jsonl`,
`tried.jsonl`). `tried.jsonl` records failed attempts, so a later run of the same slice is told what did not
work. `./hx route learn collect` runs only when you type it: it merges those logs from every project under
your home folder into `~/.claude/harness-learn/outcomes.jsonl`. Nothing of this is uploaded, and no
model-training code ships.

Data leaves your machine only through the model CLIs you use (Claude Code, and Codex or Gemini if you turn
them on) and, if you set the optional Gemini free-tier key, through `./hx explore`, `./hx digest` and the
router's free helper model. Google may use content sent on that free-tier key. To set it, add this line to
`.env` in your project folder:

```
GEMINI_FREE_API_KEY=your-key
```

## Console voice (optional)

Skip this section unless you want the console to talk and listen. Voice uses files that are not shipped.
The paths are fixed; supply the files yourself under your home folder:

- `~/ai-shared/voice/jarvis_ref.wav`: your own reference voice clip
- `~/ai-shared/voice/jarvis_ref.txt`: the transcript of that clip
- `~/ai-shared/models/piper/en_GB-alan-medium.onnx`: the Piper voice model; download it yourself
- `~/ai-shared/models/hf`: the Hugging Face cache; filled on first run

The installer lists any that are missing.

## Bugs

Report bugs as GitHub issues on this repository. `./hx harness-bug` does not send anything to us: it files a
ticket in your own clone (`docs/inbox/`). A session in the clone fixes it, and the project that filed it waits
until the ticket is closed (`--no-wait` files it without waiting).

## Owner terms

`docs/STANDING.md` holds your own standing rules, one section per lane (Always, Codex, Gemini and so on). Fill
in the ones you need.

## License

PolyForm Noncommercial 1.0.0. See `LICENSE`.

## Credits

Development of this project uses AI coding assistants. All changes are reviewed, tested and released by the maintainer.
