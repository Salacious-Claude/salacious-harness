# Salacious Harness

An agent harness for Claude Code: a conductor session with planner, explorer, worker and tester agents,
multi-model slice routing, a context guard with self-checkpoints, a spend guard, and the Mission Control
dev console.

## Install

You do not need a project ready. The clone is its own first project: the harness installs into it.

```bash
git clone https://github.com/Salacious-Claude/salacious-harness.git
cd salacious-harness
python3 install.py
./hx verify
./hx console
```

`python3 install.py` with no options sets up the clone: a `local` branch for your own changes, a
`CLAUDE.md` for the session that works on the harness, and the harness itself. `./hx verify` is a self-test
(about a minute). `./hx console` opens Mission Control; click **New project** to make a project folder and
start its first Claude Code session there.

### Add the harness to an existing project (optional)

```bash
python3 install.py --project-dir /path/to/your/project --name YourProject \
    --layout "one line on what is where" --check "your test command"
```

Run it again at any time; it is safe to repeat. Existing files that differ are kept, and the new version
lands in `.claude/harness/incoming/`. Then, in your project: `./hx verify`.

## Providers

A new install uses Claude only. To let the router send slices to other models, opt in per provider:

```bash
./hx provider on codex     # Codex CLI on your ChatGPT subscription
./hx provider on gemini    # Gemini CLI
```

`./hx provider off codex|gemini` turns one off again. Each needs its own CLI installed and logged in.

## Local data

Route runs keep their results in each project's `.claude/harness/state/route/` (`route_log.jsonl`,
`tried.jsonl`). `tried.jsonl` records failed attempts, so a later run of the same slice is told what did not
work. `./hx route learn collect` runs only when you type it: it merges those logs from every project under
your home folder into `~/.claude/harness-learn/outcomes.jsonl`. Nothing of this is uploaded, and no
model-training code ships.

Data leaves your machine only through the model CLIs you use (Claude Code, and Codex or Gemini if you turn
them on) and, if you set the optional Gemini free-tier key in `.env`, through `./hx explore` and
`./hx digest`. Google may use content sent on that free-tier key.

## Console voice

The console voice uses files that are not shipped. Supply them yourself under your home folder:

- `~/ai-shared/voice/jarvis_ref.wav`: your own reference voice clip
- `~/ai-shared/voice/jarvis_ref.txt`: the transcript of that clip
- `~/ai-shared/models/piper/en_GB-alan-medium.onnx`: the Piper voice model; download it yourself
- `~/ai-shared/models/hf`: the Hugging Face cache; filled on first run

The installer lists any that are missing.

## Bugs

Report bugs as GitHub issues on this repository. `./hx harness-bug` files tickets into your own clone.

## Owner terms

`docs/STANDING.md` holds your own standing rules, one section per lane. Fill in the sections you need.

## License

PolyForm Noncommercial 1.0.0. See `LICENSE`.

## Credits

Development of this project uses AI coding assistants. All changes are reviewed, tested and released by the maintainer.
