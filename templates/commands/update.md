---
description: Update Claude Code and restart this session in its tmux pane, resuming the same conversation
argument-hint: "[--no-update]"
---

Run `./hx restart $ARGUMENTS` once and make no other tool call this turn: its helper types `/exit` into this pane as soon as the turn ends.

Reply with the tool's last line in one sentence (running version, installed version, the resume command). If it says it is not inside tmux, give the owner its resume command instead.
