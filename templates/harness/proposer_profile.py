"""Proposer profile: per-pass cost/yield records and precision stats.

Store: <home>/profile.jsonl, one JSON record per line, rotated once to
<home>/profile.jsonl.1 at 5 MB. Only numeric/name keys are kept; titles,
evidence and other text never reach the file.
Imports only the standard library and proposer_inbox.
"""
import json
import os
import pathlib
import statistics
import time

import proposer_inbox

KEYS = ("ts", "project", "mode", "scout_model", "review_model", "wall_s",
        "tokens", "cpu_s", "candidates", "kept", "dropped", "scores")
ROTATE_BYTES = 5 * 1024 * 1024
_NAME = "profile.jsonl"


def append(home, record):
    """Append the allowed keys of record as one JSON line, rotating at 5 MB."""
    home = pathlib.Path(home)
    home.mkdir(parents=True, exist_ok=True)
    out = {k: record[k] for k in KEYS if k in record}
    if "ts" not in out:
        out["ts"] = time.time()
    p = home / _NAME
    if p.is_file() and p.stat().st_size >= ROTATE_BYTES:
        os.replace(str(p), str(home / (_NAME + ".1")))
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(out, sort_keys=True) + "\n")


def _lines(p):
    if not p.is_file():
        return []
    out = []
    with p.open("r", encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    return None


def read(home, days, now):
    """Records from profile.jsonl.1 then profile.jsonl with ts in the window."""
    home = pathlib.Path(home)
    lo = now - days * 86400
    out = []
    for p in (home / (_NAME + ".1"), home / _NAME):
        for rec in _lines(p):
            ts = _num(rec.get("ts"))
            if ts is not None and lo <= ts <= now:
                out.append(rec)
    return out


def _sum(records, key):
    total = 0
    for r in records:
        v = _num(r.get(key))
        if v is not None:
            total += v
    return total


def _precision(bucket):
    n = bucket["useful"] + bucket["not_useful"]
    bucket["precision"] = (bucket["useful"] / n) if n else None


def stats(home, roots, days=7, now=None):
    """Cost/yield totals over the window plus precision per category and model."""
    if now is None:
        now = time.time()
    records = read(home, days, now)
    candidates = _sum(records, "candidates")
    kept = _sum(records, "kept")
    scores = []
    for r in records:
        vals = r.get("scores")
        if isinstance(vals, list):
            scores.extend(v for v in vals if _num(v) is not None)
    if scores:
        spread = {"min": min(scores), "median": statistics.median(scores),
                  "max": max(scores)}
    else:
        spread = {"min": None, "median": None, "max": None}
    lo = now - days * 86400
    by_category = {}
    by_model = {}
    for root in roots:
        for f in proposer_inbox.history(root):
            ts = _num(f.get("ts"))
            if ts is None or not (lo <= ts <= now):
                continue
            outcome = f.get("outcome")
            if outcome == "done":
                field = "useful"
            elif outcome in ("drop", "dismiss"):
                field = "not_useful"
            else:
                continue
            for table, name in ((by_category, f.get("category")),
                                (by_model, f.get("model"))):
                b = table.setdefault(str(name), {"useful": 0, "not_useful": 0,
                                                 "precision": None})
                b[field] += 1
    for table in (by_category, by_model):
        for b in table.values():
            _precision(b)
    return {
        "passes": len(records),
        "wall_s": _sum(records, "wall_s"),
        "tokens": _sum(records, "tokens"),
        "candidates": candidates,
        "kept": kept,
        "dropped": _sum(records, "dropped"),
        "kept_rate": (kept / candidates) if candidates else None,
        "score_spread": spread,
        "by_category": by_category,
        "by_model": by_model,
    }


def _fmt(v):
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return "%.2f" % v
    return str(v)


def format_stats(stats):
    """Multi-line text report of a stats() dict; None shows as n/a."""
    sp = stats.get("score_spread") or {}
    lines = [
        "passes: %s" % _fmt(stats.get("passes")),
        "wall time: %ss" % _fmt(stats.get("wall_s")),
        "tokens: %s" % _fmt(stats.get("tokens")),
        "kept rate: %s" % _fmt(stats.get("kept_rate")),
        "score spread: min %s / median %s / max %s" % (
            _fmt(sp.get("min")), _fmt(sp.get("median")), _fmt(sp.get("max"))),
    ]
    for label, key in (("category", "by_category"), ("model", "by_model")):
        for name in sorted(stats.get(key) or {}):
            b = stats[key][name]
            lines.append("%s %s: useful %s, not useful %s, precision %s" % (
                label, name, _fmt(b.get("useful")), _fmt(b.get("not_useful")),
                _fmt(b.get("precision"))))
    return "\n".join(lines)
