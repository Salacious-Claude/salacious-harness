---
description: Turn the local GPU job queue off or on in every project - "/gpu off", "/gpu on", "/gpu" shows leases and the queue
argument-hint: "off | on | status"
---

Manual switch for local GPU jobs.

1. Run `./hx gpu $ARGUMENTS` when "$ARGUMENTS" is `off` or `on`, else `./hx gpu status`.
2. Reply in one line with its result (for status: the switch, holders and queue length).

The switch is machine-wide, so it holds in every project until `/gpu on`. While off, every new `./hx gpu run` is refused,
queued jobs stay queued, and no local GPU job runs; never start one outside the queue. Run `off` or `on` only when the
owner types it.
