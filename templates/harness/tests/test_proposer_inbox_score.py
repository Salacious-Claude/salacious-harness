#!/usr/bin/env python3
"""Tests for proposer_inbox score/category fields, sorting, note tag and history. Run directly."""
import pathlib
import sys
import tempfile
import traceback

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import scratch_tmp  # noqa: F401,E402  sets HX_PROPOSER_HOME to a temp dir and HX_TEST_RUN=1 for every test
import proposer_inbox  # noqa: E402


def _f(i, title=None, file="src/a.py", line=None):
    return {"id": "f%d" % i, "title": title or "Title %d" % i, "file": file, "line": line or 10 + i}


def test_add_stores_fields_and_truncates_evidence():
    with tempfile.TemporaryDirectory() as root:
        evidence = "e" * 400
        assert proposer_inbox.add(
            root, _f(1), category="bug", confidence=0.8, evidence=evidence,
            score=7, model="opus", mode="deep") is True
        items = proposer_inbox.open(root)
        assert len(items) == 1, items
        f = items[0]
        assert f["id"] == "f1" and f["title"] == "Title 1", f
        assert f["file"] == "src/a.py" and f["line"] == 11, f
        assert len(f["evidence"]) == 300, len(f["evidence"])
        assert f["evidence"] == evidence[:300], f["evidence"]
        assert f["category"] == "bug", f
        assert f["confidence"] == 0.8, f
        assert f["score"] == 7, f
        assert f["model"] == "opus", f
        assert f["mode"] == "deep", f


def test_open_sorts_by_score_then_add_order():
    with tempfile.TemporaryDirectory() as root:
        proposer_inbox.add(root, _f(1), score=2, category="c")
        proposer_inbox.add(root, _f(2))
        proposer_inbox.add(root, _f(3), score=5, category="c")
        proposer_inbox.add(root, _f(4), score=5, category="c")
        ids = [f["id"] for f in proposer_inbox.open(root)]
        assert ids == ["f3", "f4", "f1", "f2"], ids


def test_note_prefix_and_score_category_tag():
    with tempfile.TemporaryDirectory() as root:
        proposer_inbox.add(root, _f(1, title="Plain title"))
        proposer_inbox.add(root, _f(2, title="Scored title"), score=4, category="security")
        text = proposer_inbox.note(root)
        assert text == "PROPOSER: 2 open finding(s); ./hx proposer list", text


def test_history_returns_all_findings_with_outcome():
    with tempfile.TemporaryDirectory() as root:
        proposer_inbox.add(root, _f(1), category="bug", confidence="high",
                           evidence="x" * 350, score=3, model="m1", mode="fast")
        proposer_inbox.add(root, _f(2))
        proposer_inbox.done(root, "f1", "fixed")
        hist = proposer_inbox.history(root)
        assert [h["id"] for h in hist] == ["f1", "f2"], hist
        closed, still_open = hist
        assert closed["title"] == "Title 1" and closed["file"] == "src/a.py", closed
        assert closed["line"] == 11, closed
        assert closed["category"] == "bug" and closed["confidence"] == "high", closed
        assert closed["evidence"] == "x" * 300, closed
        assert closed["score"] == 3 and closed["model"] == "m1" and closed["mode"] == "fast", closed
        assert isinstance(closed["ts"], (int, float)), closed
        assert closed["outcome"] == "done", closed
        assert isinstance(closed["close_ts"], (int, float)), closed
        assert closed["close_ts"] >= closed["ts"], closed
        assert still_open["title"] == "Title 2" and still_open["line"] == 12, still_open
        for k in ("category", "confidence", "evidence", "score", "model", "mode"):
            assert k in still_open and still_open[k] is None, (k, still_open)
        assert isinstance(still_open["ts"], (int, float)), still_open
        assert still_open["outcome"] == "open", still_open
        assert still_open["close_ts"] is None, still_open


def test_legacy_add_call_still_works():
    with tempfile.TemporaryDirectory() as root:
        assert proposer_inbox.add(root, _f(5, title="Legacy title")) is True
        items = proposer_inbox.open(root)
        assert [f["id"] for f in items] == ["f5"], items
        assert items[0]["title"] == "Legacy title", items
        text = proposer_inbox.note(root)
        assert text == "PROPOSER: 1 open finding(s); ./hx proposer list", text
        assert "[" not in text, text


TESTS = [
    test_add_stores_fields_and_truncates_evidence,
    test_open_sorts_by_score_then_add_order,
    test_note_prefix_and_score_category_tag,
    test_history_returns_all_findings_with_outcome,
    test_legacy_add_call_still_works,
]


def main():
    failed = 0
    for t in TESTS:
        try:
            t()
        except Exception:
            failed += 1
            print("FAIL %s" % t.__name__)
            traceback.print_exc()
        else:
            print("ok   %s" % t.__name__)
    print("%d/%d passed" % (len(TESTS) - failed, len(TESTS)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
