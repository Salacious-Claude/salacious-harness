---
description: Turn the Gemini CLI (agy, Pro plan) off or on in every project - "/gemini off", "/gemini on", "/gemini" shows the switch
argument-hint: "off | on | status"
---

Manual provider switch for the Gemini CLI.

1. Run `./hx provider $ARGUMENTS gemini` when "$ARGUMENTS" is `off` or `on`, else `./hx provider status`.
2. Reply in one line with its output.

The switch is one machine-wide file, so it holds in every project until `/gemini on`. While Gemini is off, `./hx route`
skips Neon, Hydrogen and Carbon and gives their work to the next model with no Fallback ask: the owner turning it off is
the fallback approval (docs/STANDING.md, Model routing). The free lane (`gemini_free`: digest, explore, scout) stays on.
Claude is the main model and can never be turned off.
