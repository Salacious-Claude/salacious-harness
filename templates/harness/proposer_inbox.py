"""Proposer inbox: append-only JSONL event store of Proposer findings.

Store: <root>/.claude/harness/state/proposer_inbox.jsonl, one JSON event per line.
Events: add (finding id, title, file, line, optional category, confidence,
evidence, score, model, mode), reject (id, title, file, line, why),
done/drop (id, why), dismiss (id); each has a ts.
Nothing here rewrites, truncates or deletes existing lines.
"""
import json
import pathlib
import re
import time

_REL = pathlib.Path(".claude") / "harness" / "state" / "proposer_inbox.jsonl"


def path(root):
    return pathlib.Path(root) / _REL


def _events(root):
    p = path(root)
    if not p.is_file():
        return []
    out = []
    with p.open("r", encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if isinstance(ev, dict):
                out.append(ev)
    return out


def _append(root, event):
    p = path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    event = dict(event)
    event.setdefault("ts", time.time())
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\n")


_BASE = ("id", "title", "file", "line")
_EXTRA = ("category", "confidence", "evidence", "score", "model", "mode")
EVIDENCE_MAX = 300


def verify(root, finding, evidence=None):
    """Check that a finding points to a file, line, and nearby evidence."""
    try:
        file = finding.get("file")
        if not file:
            return False, "file missing"
        relative = pathlib.Path(file)
        if relative.is_absolute():
            return False, "file outside root"
        root = pathlib.Path(root).resolve()
        target = (root / relative).resolve()
        if not target.is_relative_to(root):
            return False, "file outside root"
        if not target.is_file():
            return False, "file missing"
        lines = target.read_text(encoding="utf-8").splitlines()
        line = finding.get("line")
        if not isinstance(line, int) or isinstance(line, bool) or not 1 <= line <= len(lines):
            return False, "line missing"
        if evidence:
            tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", evidence)
            nearby = "\n".join(lines[max(0, line - 6):line + 5])
            if tokens and not any(token in nearby for token in tokens):
                return False, "evidence not near line"
        return True, ""
    except Exception as error:
        return False, str(error) or type(error).__name__


def logged(root, id):
    """Return whether the id has an add or reject event."""
    fid = str(id)
    return any(ev.get("ev") in ("add", "reject") and str(ev.get("id")) == fid
               for ev in _events(root))


def reject(root, finding, reason):
    """Append a reject event for a finding without an add or reject event."""
    fid = str(finding["id"])
    if logged(root, fid):
        return False
    event = {k: finding.get(k) for k in _BASE}
    event.update(ev="reject", id=fid, why=reason)
    _append(root, event)
    return True


def add(root, finding, category=None, confidence=None, evidence=None,
        score=None, model=None, mode=None):
    """Append an add event for finding (id, title, file, line) plus optional
    category, confidence, evidence (first 300 chars), score, model, mode;
    no-op if an add event for the id is already logged."""
    fid = str(finding["id"])
    for ev in _events(root):
        if ev.get("ev") == "add" and str(ev.get("id")) == fid:
            return False
    if evidence is not None:
        evidence = evidence[:EVIDENCE_MAX]
    _append(root, {
        "ev": "add",
        "id": fid,
        "title": finding.get("title", ""),
        "file": finding.get("file", ""),
        "line": finding.get("line"),
        "category": category,
        "confidence": confidence,
        "evidence": evidence,
        "score": score,
        "model": model,
        "mode": mode,
    })
    return True


def _close(root, kind, fid, why):
    if why is None or not str(why).strip():
        raise ValueError("%s needs a non-empty why" % kind)
    _append(root, {"ev": kind, "id": str(fid), "why": str(why)})


def done(root, id, why):
    _close(root, "done", id, why)


def drop(root, id, why):
    _close(root, "drop", id, why)


def dismiss(root, id):
    _append(root, {"ev": "dismiss", "id": str(id)})


def _sort_score(score):
    """Numeric sort value of a stored score; missing or non-numeric counts as 0."""
    if score is None:
        return 0
    try:
        return float(score)
    except (TypeError, ValueError):
        return 0


def open(root):  # noqa: A001 - spec-named API; file I/O uses pathlib
    """Fold the log into still-open findings, excluding closed or rejected ids.

    Each finding has id, title, file, line, plus category, confidence, evidence,
    score, model and mode when they were stored (findings stored without them
    keep the original four keys). Sorted by score descending, then add order;
    a finding with no score counts as 0.
    """
    found = {}
    order = []
    closed = set()
    for ev in _events(root):
        kind = ev.get("ev")
        fid = str(ev.get("id"))
        if kind == "add":
            if fid not in found:
                found[fid] = {k: ev.get(k) for k in _BASE}
                found[fid]["id"] = fid
                for k in _EXTRA:
                    if ev.get(k) is not None:
                        found[fid][k] = ev.get(k)
                order.append(fid)
        elif kind in ("done", "drop", "dismiss", "reject"):
            closed.add(fid)
    items = [found[f] for f in order if f not in closed]
    # sorted() is stable, so equal scores keep add order (earlier first).
    return sorted(items, key=lambda f: -_sort_score(f.get("score")))


def note(root):
    """Summarize the open count, or return an empty string when none are open."""
    items = open(root)
    if not items:
        return ""
    return "PROPOSER: %d open finding(s); ./hx proposer list" % len(items)


def history(root):
    """Every added finding and reject-only finding, in log order.

    Each entry has the add fields (id, title, file, line, category, confidence,
    evidence, score, model, mode), the add or reject ts, the outcome
    (open/done/drop/dismiss/reject), the reason and the close ts.
    """
    found = {}
    order = []
    closes = {}
    events = _events(root)
    added = {str(ev.get("id")) for ev in events if ev.get("ev") == "add"}
    for ev in events:
        kind = ev.get("ev")
        fid = str(ev.get("id"))
        if kind == "add" or (kind == "reject" and fid not in added):
            if fid not in found:
                item = {k: ev.get(k) for k in _BASE + _EXTRA}
                item["id"] = fid
                item["ts"] = ev.get("ts")
                item["outcome"] = "reject" if kind == "reject" else "open"
                item["why"] = ev.get("why") if kind == "reject" else None
                item["close_ts"] = None
                found[fid] = item
                order.append(fid)
        elif kind in ("done", "drop", "dismiss"):
            # first close event wins, matching open()'s view of what is closed
            closes.setdefault(fid, ev)
    for fid, ev in closes.items():
        item = found.get(fid)
        if item is not None and item["outcome"] != "reject":
            item["outcome"] = ev.get("ev")
            item["why"] = ev.get("why")
            item["close_ts"] = ev.get("ts")
    return [found[f] for f in order]
