#!/usr/bin/env python3
"""Tests for proposer_inbox (append-only JSONL Proposer inbox). Run directly."""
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


def _ids(root):
    return [f["id"] for f in proposer_inbox.open(root)]


def test_add_is_idempotent_by_id():
    with tempfile.TemporaryDirectory() as root:
        proposer_inbox.add(root, _f(1))
        proposer_inbox.add(root, _f(1, title="Other title"))
        p = pathlib.Path(root) / ".claude" / "harness" / "state" / "proposer_inbox.jsonl"
        lines = [l for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
        adds = [l for l in lines if '"ev": "add"' in l]
        assert len(lines) == 1, lines
        assert len(adds) == 1, adds
        items = proposer_inbox.open(root)
        assert len(items) == 1, items
        assert items[0]["id"] == "f1"
        assert items[0]["title"] == "Title 1"


def test_done_and_drop_require_why():
    with tempfile.TemporaryDirectory() as root:
        proposer_inbox.add(root, _f(1))
        proposer_inbox.add(root, _f(2))
        p = pathlib.Path(root) / ".claude" / "harness" / "state" / "proposer_inbox.jsonl"
        before = p.read_text(encoding="utf-8")
        for fn in (proposer_inbox.done, proposer_inbox.drop):
            for why in ("", "   ", "\t\n"):
                try:
                    fn(root, "f1", why)
                except ValueError:
                    pass
                else:
                    raise AssertionError("%s accepted why=%r" % (fn.__name__, why))
        assert p.read_text(encoding="utf-8") == before
        assert _ids(root) == ["f1", "f2"], _ids(root)
        proposer_inbox.done(root, "f1", "fixed in route run")
        assert _ids(root) == ["f2"], _ids(root)
        proposer_inbox.drop(root, "f2", "not a real bug")
        assert _ids(root) == [], _ids(root)


def test_dismiss_removes_from_open():
    with tempfile.TemporaryDirectory() as root:
        proposer_inbox.add(root, _f(1))
        proposer_inbox.add(root, _f(2))
        proposer_inbox.dismiss(root, "f1")
        assert _ids(root) == ["f2"], _ids(root)


def test_open_folds_events():
    with tempfile.TemporaryDirectory() as root:
        assert proposer_inbox.open(root) == []
        for i in range(1, 7):
            proposer_inbox.add(root, _f(i))
        proposer_inbox.done(root, "f2", "done")
        proposer_inbox.drop(root, "f4", "wrong")
        proposer_inbox.dismiss(root, "f5")
        proposer_inbox.add(root, _f(2))  # already logged: stays closed
        assert _ids(root) == ["f1", "f3", "f6"], _ids(root)
        first = proposer_inbox.open(root)[0]
        assert first == {"id": "f1", "title": "Title 1", "file": "src/a.py", "line": 11}, first


def test_note_text_and_empty():
    with tempfile.TemporaryDirectory() as root:
        assert proposer_inbox.note(root) == ""
        proposer_inbox.add(root, _f(9))
        proposer_inbox.dismiss(root, "f9")
        assert proposer_inbox.note(root) == ""
        specs = [
            (1, "Alpha leak", "src/alpha.py", 12),
            (2, "Beta race", "src/beta.py", 34),
            (3, "Gamma typo", "lib/gamma.py", 56),
            (4, "Delta drift", "lib/delta.py", 78),
        ]
        for i, title, file, line in specs:
            proposer_inbox.add(root, _f(i, title=title, file=file, line=line))
        text = proposer_inbox.note(root)
        assert text == "PROPOSER: 4 open finding(s); ./hx proposer list", text


def test_verify_file_and_path():
    with tempfile.TemporaryDirectory() as scratch:
        root = pathlib.Path(scratch) / "project"
        root.mkdir()
        target = root / "target.py"
        target.write_text("value = 1\n", encoding="utf-8")
        outside = root.parent / "outside.py"
        outside.write_text("value = 1\n", encoding="utf-8")
        finding = _f(1, file="target.py", line=1)
        ok, reason = proposer_inbox.verify(root, finding)
        assert ok is True and not reason, (ok, reason)
        assert proposer_inbox.verify(root, dict(finding, file="missing.py")) == (False, "file missing")
        assert proposer_inbox.verify(root, dict(finding, file="")) == (False, "file missing")
        del finding["file"]
        assert proposer_inbox.verify(root, finding) == (False, "file missing")
        for file in ("../outside.py", str(target)):
            ok, reason = proposer_inbox.verify(root, dict(finding, file=file))
            assert ok is False and reason, (file, ok, reason)
        target.write_text("", encoding="utf-8")
        assert proposer_inbox.verify(root, dict(finding, file=target.name)) == (False, "line missing")
        target.write_bytes(b"\xff")
        ok, reason = proposer_inbox.verify(root, dict(finding, file="target.py"))
        assert ok is False and reason, (ok, reason)


def test_verify_line():
    with tempfile.TemporaryDirectory() as root:
        target = pathlib.Path(root) / "target.py"
        lines = ["first", "second"]
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        finding = _f(1, file=target.name)
        for line in (0, len(lines) + 1, "1", True):
            assert proposer_inbox.verify(root, dict(finding, line=line)) == (False, "line missing"), line


def test_verify_evidence():
    with tempfile.TemporaryDirectory() as root:
        target = pathlib.Path(root) / "target.py"
        target.write_text("far_token\n" + "\n" * 10 + "near_token\n", encoding="utf-8")
        finding = _f(1, file=target.name, line=7)
        for evidence in ("absent_token near_token", None, "", "a + b"):
            ok, reason = proposer_inbox.verify(root, finding, evidence)
            assert ok is True and not reason, (evidence, ok, reason)
        assert proposer_inbox.verify(root, finding, "far_token") == (False, "evidence not near line")


def test_reject_idempotent_and_history():
    with tempfile.TemporaryDirectory() as root:
        rejected = _f(1)
        added = _f(2)
        assert proposer_inbox.logged(root, rejected["id"]) is False
        assert proposer_inbox.reject(root, rejected, "file missing") is True
        assert proposer_inbox.logged(root, rejected["id"]) is True
        inbox = proposer_inbox.path(root)
        before = inbox.read_text(encoding="utf-8")
        assert proposer_inbox.reject(root, rejected, "line missing") is False
        assert inbox.read_text(encoding="utf-8") == before
        assert proposer_inbox.open(root) == []
        entry, = proposer_inbox.history(root)
        assert entry["id"] == rejected["id"]
        assert entry["outcome"] == "reject"
        assert entry["why"] == "file missing"

        assert proposer_inbox.add(root, added) is True
        assert proposer_inbox.logged(root, added["id"]) is True
        before = inbox.read_text(encoding="utf-8")
        assert proposer_inbox.reject(root, added, "file missing") is False
        assert inbox.read_text(encoding="utf-8") == before
        assert [item["id"] for item in proposer_inbox.history(root)] == [rejected["id"], added["id"]]
        proposer_inbox.add(root, rejected)
        assert [item["id"] for item in proposer_inbox.open(root)] == [added["id"]]


def test_note_count_only():
    with tempfile.TemporaryDirectory() as root:
        assert proposer_inbox.note(root) == ""
        proposer_inbox.add(root, _f(1))
        proposer_inbox.add(root, _f(2))
        assert proposer_inbox.note(root) == "PROPOSER: 2 open finding(s); ./hx proposer list"


TESTS = [
    test_add_is_idempotent_by_id,
    test_done_and_drop_require_why,
    test_dismiss_removes_from_open,
    test_open_folds_events,
    test_note_text_and_empty,
    test_verify_file_and_path,
    test_verify_line,
    test_verify_evidence,
    test_reject_idempotent_and_history,
    test_note_count_only,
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
