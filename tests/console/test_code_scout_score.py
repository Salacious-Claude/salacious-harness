import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("code_scout", ROOT / "templates/console/code_scout.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

GOOD_EVIDENCE = "crashes in code_scout.py:587 when review is None"


class Fixture:
    """Scratch project in a tempfile directory with an injected fake chat."""

    def __init__(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.calls = []
        self.review_reply = {}
        self.scout = m.Scout(self.root, chat=self.chat, gpu_free=lambda: 20000, ps=lambda: {"models": []}, now=lambda: 42, sleep=lambda seconds: None)

    def chat(self, **request):
        # Injected fake: no network, no real model.
        self.calls.append(request)
        if request.get("keep_alive") == 0:
            return {}
        return dict(self.review_reply)

    def proposal(self, **extra):
        code = "def app():\n    return None\n"
        (self.root / "app.py").write_text(code)
        p = {"id": "1", "title": "Issue", "kind": "fix", "paths": ["app.py"], "lines": "1-2", "status": "candidate",
             "owner": None, "planner": None, "created": 1, "problem": "problem", "evidence": "scout code evidence",
             "suggestion": "fix", "acceptance": "test", "chunk_start": 1, "chunk_end": 2, "chunk_sha1": m.sha(code)}
        p.update(extra)
        return p


def test_finding_score_weights_times_confidence():
    expected = {"crash": 100, "data_loss": 95, "security": 90, "bug": 80, "perf": 50, "smell": 25, "hardening": 10}
    for category, score in expected.items():
        assert m.finding_score(category, 1.0, GOOD_EVIDENCE) == score, category
    assert m.finding_score("bug", 0.25, GOOD_EVIDENCE) == 20


def test_finding_score_evidence_cap():
    assert m.finding_score("crash", 1.0, "") == 15
    assert m.finding_score("crash", 1.0, "x.py:3") == 15
    assert m.finding_score("crash", 1.0, "add more error handling everywhere") == 15
    assert m.finding_score("hardening", 1.0, "") == 10
    assert m.finding_score("crash", 1.0, "empty input string passed to parse raises KeyError") == 100
    assert m.finding_score("bug", 1.0, "off by one at line 42 of the loop body") == 80


def test_finding_score_unscored_and_clamp():
    for category in (None, "", "nonsense"):
        assert m.finding_score(category, 1.0, GOOD_EVIDENCE) == 0, category
    assert m.finding_score("crash", 7, GOOD_EVIDENCE) == 100
    assert m.finding_score("crash", -1, GOOD_EVIDENCE) == 0
    assert m.finding_score("crash", None, GOOD_EVIDENCE) == 0


def test_review_stores_score():
    case = Fixture()
    try:
        case.review_reply = {"verdict": "keep", "reason": "evidenced", "missing_evidence": "", "category": "bug",
                             "confidence": 0.5, "evidence": "fails in code_scout.py:587 on empty input"}
        p = case.proposal()
        case.scout._review({}, [p])
        assert "step_failure" not in p, p.get("step_failure")
        assert p["review"]["score"] == 40
        assert p["evidence"] == "scout code evidence"
        assert any(c.get("model") == m.REVIEW_MODEL and c.get("keep_alive") != 0 for c in case.calls)
    finally:
        case.temp.cleanup()


def test_proposal_summary_exposes_review_fields():
    case = Fixture()
    try:
        long_evidence = ("app.py:1 fails on empty input " * 20)[:400]
        assert len(long_evidence) == 400
        review = {"verdict": "keep", "reason": "r", "missing_evidence": "", "category": "crash", "confidence": 0.9,
                  "evidence": long_evidence, "model": m.REVIEW_MODEL, "at": 42, "score": 90}
        p = case.proposal(review=json.loads(json.dumps(review)))
        summary = case.scout._proposal_summary(p)
        assert summary["category"] == review["category"]
        assert summary["confidence"] == review["confidence"]
        assert summary["score"] == review["score"]
        assert summary["review_model"] == review["model"]
        assert len(summary["review_evidence"]) == 300
        assert summary["review_evidence"] == long_evidence[:300]
        assert p["evidence"] == "scout code evidence"
        assert "evidence" not in summary

        legacy = case.proposal(review={"verdict": "keep", "reason": "r", "missing_evidence": "", "model": m.REVIEW_MODEL, "at": 1})
        summary = case.scout._proposal_summary(legacy)
        assert summary["score"] == 0
        assert summary["category"] is None
        assert legacy["evidence"] == "scout code evidence"

        unreviewed = case.proposal()
        summary = case.scout._proposal_summary(unreviewed)
        assert summary["score"] == 0
        assert summary["category"] is None
    finally:
        case.temp.cleanup()


def _keep_review(**extra):
    review = {"verdict": "keep", "reason": "evidenced", "missing_evidence": "", "category": "bug", "confidence": 0.9,
              "evidence": GOOD_EVIDENCE}
    review.update(extra)
    return review


def _gate(case, p, review, *context):
    # Mirrors the review pass: the stored review is set before the gate runs.
    p["review"] = dict(review)
    return case.scout._review_gate(p, review, *context)


def test_gate_keeps_good_finding_and_drops_non_keep_verdict():
    case = Fixture()
    try:
        p = case.proposal()
        assert _gate(case, p, _keep_review()) is True
        assert "gate" not in p["review"], p["review"]
        assert p["review"]["verdict"] == "keep"
        p = case.proposal()
        assert _gate(case, p, _keep_review(verdict="drop")) is False
        assert p["review"]["gate"] == "verdict drop", p["review"]
        assert p["review"]["verdict"] == "drop"
    finally:
        case.temp.cleanup()


def test_gate_drops_missing_or_unknown_category():
    case = Fixture()
    try:
        for category in (None, "nonsense"):
            p = case.proposal()
            assert _gate(case, p, _keep_review(category=category)) is False, category
            assert p["review"]["gate"] == "no category", p["review"]
            assert p["review"]["verdict"] == "keep"
        p = case.proposal()
        review = _keep_review()
        del review["category"]
        assert _gate(case, p, review) is False
        assert p["review"]["gate"] == "no category", p["review"]
        assert p["review"]["verdict"] == "keep"
    finally:
        case.temp.cleanup()


def test_gate_drops_score_below_min_keep():
    case = Fixture()
    try:
        assert m.MIN_KEEP_SCORE == 16
        for review, expected in ((_keep_review(evidence=""), "score 15 < 16"),
                                 (_keep_review(category="hardening", confidence=1.0), "score 10 < 16")):
            p = case.proposal()
            assert _gate(case, p, review) is False, review
            gate = p["review"]["gate"]
            assert gate.startswith("score ") and gate.endswith("< 16"), gate
            assert gate == expected, gate
            assert p["review"]["verdict"] == "keep"
    finally:
        case.temp.cleanup()


def test_gate_drops_empty_or_none_like_title():
    case = Fixture()
    try:
        for title in ("", "None", "None required.", "N/A"):
            p = case.proposal(title=title)
            assert _gate(case, p, _keep_review()) is False, title
            assert p["review"]["gate"] == "empty title", (title, p["review"])
            assert p["review"]["verdict"] == "keep"
    finally:
        case.temp.cleanup()


def test_gate_drops_overlapping_finding():
    case = Fixture()
    try:
        # Against an already-kept proposal in the same state.
        kept = case.proposal(id="9", status="kept", lines="2-3", review=_keep_review())
        p = case.proposal(id="1", lines="1-2")
        assert _gate(case, p, _keep_review(), [kept, p], []) is False
        assert p["review"]["gate"] == "overlaps 9", p["review"]
        assert p["review"]["verdict"] == "keep"

        # Against an owner-visible inbox entry (single line number counts as a-a).
        p = case.proposal(id="1", lines="1-2")
        inbox = [{"id": "abc", "title": "Inbox finding", "file": "app.py", "line": "2"}]
        assert _gate(case, p, _keep_review(), [p], inbox) is False
        assert p["review"]["gate"] == "overlaps abc", p["review"]
        assert p["review"]["verdict"] == "keep"

        # Against one kept earlier in the same review pass: the first wins.
        case.review_reply = _keep_review()
        first, second = case.proposal(id="1", lines="1-2"), case.proposal(id="2", lines="2-2")
        case.scout._review({}, [first, second])
        assert first["status"] == "kept" and "gate" not in first["review"], first.get("review")
        assert second["status"] == "dropped", second
        assert second["review"]["gate"] == "overlaps 1", second["review"]
        assert second["review"]["verdict"] == "keep"

        # Same path with non-overlapping lines, and a different path with the same lines, are kept.
        for other in (case.proposal(id="9", status="kept", lines="3-4"),
                      case.proposal(id="9", status="kept", paths=["lib.py"], lines="1-2")):
            p = case.proposal(id="1", lines="1-2")
            assert _gate(case, p, _keep_review(), [other, p], []) is True, other
            assert "gate" not in p["review"], p["review"]
            assert p["review"]["verdict"] == "keep"
    finally:
        case.temp.cleanup()


class ScoreTests(unittest.TestCase):
    """Runs every module-level test_* function so the run-as-script pattern covers them all."""


def _wrap(fn):
    return lambda self: fn()


for _name, _fn in list(globals().items()):
    if _name.startswith("test_") and callable(_fn):
        setattr(ScoreTests, _name, _wrap(_fn))


if __name__ == "__main__":
    unittest.main()
