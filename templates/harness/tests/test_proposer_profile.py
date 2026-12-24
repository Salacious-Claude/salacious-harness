"""Tests for proposer_profile: append filtering, rotation, read window, stats, format."""
import json
import os
import pathlib
import sys
import tempfile
import time

_HARNESS = pathlib.Path(__file__).resolve().parents[1]
if str(_HARNESS) not in sys.path:
    sys.path.insert(0, str(_HARNESS))

import proposer_inbox  # noqa: E402
import proposer_profile  # noqa: E402

ALLOWED = {"ts", "project", "mode", "scout_model", "review_model", "wall_s",
           "tokens", "cpu_s", "candidates", "kept", "dropped", "scores"}
BIG = 5 * 1024 * 1024


def _big_file(p, ch):
    line = ch * 1023 + "\n"
    with open(p, "w", encoding="utf-8") as fh:
        for _ in range(BIG // 1024 + 1):
            fh.write(line)
    assert os.path.getsize(p) >= BIG
    with open(p, "r", encoding="utf-8") as fh:
        return fh.read()


def test_append_keeps_only_allowed_keys():
    with tempfile.TemporaryDirectory() as tmp:
        home = os.path.join(tmp, "home")  # missing: append must create it
        proposer_profile.append(home, {
            "ts": 123.0, "project": "p", "mode": "scan", "scout_model": "s",
            "review_model": "r", "wall_s": 1.5, "tokens": 10, "cpu_s": 0.5,
            "candidates": 3, "kept": 1, "dropped": 2, "scores": [1, 2],
            "title": "secret title", "evidence": "code text", "problem": "x",
        })
        with open(os.path.join(home, "profile.jsonl"), encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        assert len(lines) == 1, lines
        rec = json.loads(lines[0])
        assert set(rec) <= ALLOWED, set(rec)
        assert "title" not in rec and "evidence" not in rec and "problem" not in rec
        assert rec["ts"] == 123.0 and rec["kept"] == 1
        # ts defaults to now when missing
        before = time.time()
        proposer_profile.append(home, {"project": "q"})
        with open(os.path.join(home, "profile.jsonl"), encoding="utf-8") as fh:
            last = json.loads(fh.read().splitlines()[-1])
        assert before <= last["ts"] <= time.time()


def test_append_rotates_at_5mb_keeping_one():
    with tempfile.TemporaryDirectory() as home:
        cur = os.path.join(home, "profile.jsonl")
        old = os.path.join(home, "profile.jsonl.1")
        first = _big_file(cur, "a")
        proposer_profile.append(home, {"ts": 1.0, "project": "p"})
        with open(old, encoding="utf-8") as fh:
            assert fh.read() == first
        with open(cur, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        assert len(lines) == 1, len(lines)
        assert json.loads(lines[0])["project"] == "p"
        # second forced rotation replaces the old .1
        second = _big_file(cur, "b")
        proposer_profile.append(home, {"ts": 2.0, "project": "q"})
        assert sorted(os.listdir(home)) == ["profile.jsonl", "profile.jsonl.1"]
        with open(old, encoding="utf-8") as fh:
            assert fh.read() == second
        with open(cur, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        assert len(lines) == 1 and json.loads(lines[0])["project"] == "q"


def test_read_filters_by_days():
    with tempfile.TemporaryDirectory() as home:
        assert proposer_profile.read(home, 7, time.time()) == []
        now = 1_000_000_000.0
        day = 86400
        with open(os.path.join(home, "profile.jsonl.1"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now - 10 * day, "project": "old"}) + "\n")
            fh.write(json.dumps({"ts": now - 6 * day, "project": "rot"}) + "\n")
        with open(os.path.join(home, "profile.jsonl"), "w", encoding="utf-8") as fh:
            fh.write("\n")
            fh.write("{not json\n")
            fh.write(json.dumps({"ts": now - 1 * day, "project": "a"}) + "\n")
            fh.write(json.dumps({"ts": now - 7 * day, "project": "edge"}) + "\n")
            fh.write(json.dumps({"ts": now + 100, "project": "future"}) + "\n")
        got = [r["project"] for r in proposer_profile.read(home, 7, now)]
        assert got == ["rot", "a", "edge"], got
        got = [r["project"] for r in proposer_profile.read(home, 2, now)]
        assert got == ["a"], got


def _fill(home, r1, r2):
    now = time.time()
    proposer_profile.append(home, {"ts": now - 100, "project": "p1", "wall_s": 10,
                                   "tokens": 1000, "candidates": 4, "kept": 3,
                                   "dropped": 1, "scores": [1, 5]})
    proposer_profile.append(home, {"ts": now - 200, "project": "p2", "wall_s": 20,
                                   "tokens": 500, "candidates": 6, "kept": 2,
                                   "dropped": 4, "scores": [3, 9, 7]})
    proposer_profile.append(home, {"ts": now - 10 * 86400, "project": "p1",
                                   "wall_s": 999, "tokens": 999, "candidates": 99,
                                   "kept": 99, "dropped": 0, "scores": [100]})

    def add(root, fid, cat, model):
        proposer_inbox.add(root, {"id": fid, "title": "t" + fid, "file": "f.py",
                                  "line": 1}, category=cat, score=0.5, model=model)

    add(r1, "f1", "bug", "m1")
    proposer_inbox.done(r1, "f1", "fixed")
    add(r1, "f2", "bug", "m2")
    proposer_inbox.drop(r1, "f2", "wrong")
    add(r1, "f3", "perf", "m1")
    proposer_inbox.dismiss(r1, "f3")
    add(r1, "f4", "perf", "m2")  # stays open
    add(r2, "f5", "perf", "m1")
    proposer_inbox.done(r2, "f5", "fixed")
    add(r2, "f6", "perf", "m2")
    proposer_inbox.done(r2, "f6", "fixed")
    add(r2, "f7", "style", "m3")  # stays open


def test_stats_precision_per_category_and_model():
    with tempfile.TemporaryDirectory() as home, \
            tempfile.TemporaryDirectory() as r1, \
            tempfile.TemporaryDirectory() as r2:
        _fill(home, r1, r2)
        s = proposer_profile.stats(home, [r1, r2], days=7, now=time.time())
        assert s["passes"] == 2, s
        assert s["wall_s"] == 30
        assert s["tokens"] == 1500
        assert s["candidates"] == 10 and s["kept"] == 5 and s["dropped"] == 5
        assert s["kept_rate"] == 0.5
        assert s["score_spread"] == {"min": 1, "median": 5, "max": 9}, s["score_spread"]
        assert s["by_category"] == {
            "bug": {"useful": 1, "not_useful": 1, "precision": 0.5},
            "perf": {"useful": 2, "not_useful": 1, "precision": 2 / 3},
        }, s["by_category"]
        assert s["by_model"] == {
            "m1": {"useful": 2, "not_useful": 1, "precision": 2 / 3},
            "m2": {"useful": 1, "not_useful": 1, "precision": 0.5},
        }, s["by_model"]
        assert "style" not in s["by_category"] and "m3" not in s["by_model"]
        # empty home: no records, no scores
        with tempfile.TemporaryDirectory() as empty:
            e = proposer_profile.stats(empty, [])
            assert e["passes"] == 0 and e["kept_rate"] is None
            assert e["score_spread"] == {"min": None, "median": None, "max": None}
            assert e["by_category"] == {} and e["by_model"] == {}


def test_format_stats_has_no_daemon_import():
    with tempfile.TemporaryDirectory() as home, \
            tempfile.TemporaryDirectory() as r1, \
            tempfile.TemporaryDirectory() as r2:
        _fill(home, r1, r2)
        s = proposer_profile.stats(home, [r1, r2])
        out = proposer_profile.format_stats(s)
        assert isinstance(out, str) and out.strip()
        assert "\n" in out
        assert str(s["passes"]) in out
        for name in ("bug", "perf", "m1", "m2"):
            assert name in out, name
    with tempfile.TemporaryDirectory() as empty:
        assert "n/a" in proposer_profile.format_stats(proposer_profile.stats(empty, []))
    src = (_HARNESS / "proposer_profile.py").read_text(encoding="utf-8")
    assert "proposer_daemon" not in src


TESTS = [
    test_append_keeps_only_allowed_keys,
    test_append_rotates_at_5mb_keeping_one,
    test_read_filters_by_days,
    test_stats_precision_per_category_and_model,
    test_format_stats_has_no_daemon_import,
]


if __name__ == "__main__":
    failed = 0
    for t in TESTS:
        try:
            t()
            print("PASS", t.__name__)
        except Exception as exc:  # noqa: BLE001 - report every failure
            failed += 1
            print("FAIL", t.__name__, type(exc).__name__, exc)
    sys.exit(1 if failed else 0)
