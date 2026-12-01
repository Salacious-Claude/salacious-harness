# Salacious Harness

An agent harness for Claude Code: a conductor session with planner, explorer, worker and tester agents,
multi-model slice routing, a context guard with self-checkpoints, a spend guard, and the Mission Control
dev console.

## Install

```bash
git clone https://github.com/Salacious-Claude/salacious-harness.git
cd salacious-harness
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
