import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "templates/console" / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


code_scout = _load("code_scout")
doc_scout = _load("doc_scout")


def _wrap(payload):
    return {"message": {"content": json.dumps(payload)}}


def _prop(**overrides):
    base = {
        "title": "Consolidate doc note",
        "kind": "trim",
        "paths": ["docs/a.md"],
        "lines": "3",
        "problem": "Redundant line",
        "evidence": "Line 3 repeats line 4",
        "suggestion": "Remove redundant line.",
        "acceptance": "Only one copy remains.",
        "refs": [{"path": "docs/a.md", "lines": "3"}],
        "removes": [{"path": "docs/a.md", "lines": "3"}],
        "preserved_at": [{"path": "docs/a.md", "lines": "4"}],
    }
    base.update(overrides)
    return base


class DocScoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.calls = []
        self.scout_reply = lambda _req, _p: {"proposals": []}
        self.review_reply = lambda _req, _p: {"verdict": "keep", "reason": "verified", "missing_evidence": "", "lost_facts": []}

    def git(self, *args, env=None):
        return subprocess.check_output(["git", "-C", str(self.root), *args], stderr=subprocess.DEVNULL, env=env).decode()

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def commit(self, date="2001-01-01T00:00:00+0000"):
        self.git("add", ".")
        self.git("commit", "-qm", "fixture", env=dict(os.environ, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date))

    def chat(self, **request):
        self.calls.append(request)
        if request.get("keep_alive") == 0:
            return {}
        payload = json.loads(request["messages"][0]["content"].split("\n", 1)[1])
        if request["model"] == code_scout.REVIEW_MODEL:
            return _wrap(self.review_reply(request, payload))
        return _wrap(self.scout_reply(request, payload))

    def make_scout(self, cfg=None):
        return doc_scout.DocScout(
            self.root,
            chat=self.chat,
            gpu_free=lambda: 20000,
            ps=lambda: {"models": []},
            now=lambda: 100,
            sleep=lambda _s: None,
            cfg=cfg,
        )

    def mark_exhausted(self, scout):
        with scout._locked():
            state = scout._load()
            state["cursor"]["exhausted"] = True
            scout._save(state)

    def test_dead_relative_link_is_kept_deterministically_without_reviewer(self):
        self.write("docs/guide.md", "# Guide\n\nSee [broken](no_such.md).\n")
        self.commit()
        scout = self.make_scout()
        self.assertEqual(scout.mode, "consolidate")
        self.assertEqual(scout.directory, (self.root / ".claude/harness/state/code_scout_consolidate").resolve())

        self.assertEqual(scout.step()["state"], "scouting")
        self.assertEqual(scout.step()["state"], "scouting")

        snap = scout.snapshot()
        self.assertEqual(len(snap["proposals"]), 1)
        detail = scout.detail(snap["proposals"][0]["id"])
        self.assertEqual(detail["kind"], "link")
        self.assertEqual(detail["status"], "kept")
        self.assertEqual(detail["review"]["model"], "deterministic")
        self.assertEqual(detail["review"]["verdict"], "keep")
        self.assertEqual(detail["review"]["reason"], "code check missing")
        self.assertEqual(detail["review"]["lost_facts"], [])
        self.assertEqual(detail["check"]["result"], "missing")
        self.assertFalse(detail["owner_terms"])
        self.assertEqual((len(detail["refs"]), len(detail["removes"]), detail["preserved_at"]), (1, 1, []))
        self.assertFalse(any(c["model"] == code_scout.REVIEW_MODEL for c in self.calls))

    def test_model_stale_unresolved_refs_counts_bad_citation(self):
        self.write("docs/a.md", "# Doc A\n\nSome claim here.\n")
        self.commit("2001-01-01T00:00:00+0000")
        self.write("docs/b.md", "# Doc B\n\nShort note.\n")
        self.commit("2002-01-01T00:00:00+0000")
        scout = self.make_scout()

        self.scout_reply = lambda _req, _p: {
            "proposals": [
                _prop(title="Missing path", kind="stale", refs=[{"path": "docs/ghost.md", "lines": "1"}], removes=[], preserved_at=[]),
                _prop(title="Past eof", kind="stale", refs=[{"path": "docs/b.md", "lines": "99-100"}], removes=[], preserved_at=[]),
            ]
        }
        scout.step()
        self.assertEqual(scout.snapshot()["proposals"], [])
        self.assertEqual(scout.snapshot()["stats"]["bad_citation"], 2)

        self.scout_reply = lambda _req, p: {
            "proposals": [
                _prop(title="Self ref only", kind="stale", paths=[p["chunk"]["path"]], refs=[{"path": p["chunk"]["path"], "lines": "3"}], removes=[], preserved_at=[])
            ]
        }
        scout.step()
        self.assertEqual(scout.snapshot()["proposals"], [])
        self.assertEqual(scout.snapshot()["stats"]["bad_citation"], 3)

    def test_model_trim_missing_number_blocked_by_loss_gate(self):
        self.write("docs/a.md", "# Config\n\nTimeout is 45 seconds for worker jobs.\nTimeout is configurable for worker jobs.\n")
        self.commit()
        scout = self.make_scout()
        self.scout_reply = lambda _req, _p: {
            "proposals": [
                _prop(
                    title="Trim timeout line",
                    kind="trim",
                    suggestion="Remove redundant timeout sentence.",
                    refs=[{"path": "docs/a.md", "lines": "3-4"}],
                    removes=[{"path": "docs/a.md", "lines": "3"}],
                    preserved_at=[{"path": "docs/a.md", "lines": "4"}],
                )
            ]
        }
        scout.step()
        snap = scout.snapshot()
        self.assertEqual(snap["proposals"], [])
        self.assertEqual(snap["stats"]["loss_blocked"], 1)

    def test_reviewer_keep_with_non_empty_lost_facts_gives_dropped(self):
        self.write("docs/a.md", "# Limits\n\nRetry limit is 5 attempts with exponential backoff.\nRetry limit is 5 attempts.\n")
        self.commit()
        scout = self.make_scout()
        self.scout_reply = lambda _req, _p: {
            "proposals": [
                _prop(
                    title="Trim retry wording",
                    kind="trim",
                    suggestion="Keep concise retry line.",
                    refs=[{"path": "docs/a.md", "lines": "3-4"}],
                    removes=[{"path": "docs/a.md", "lines": "3"}],
                    preserved_at=[{"path": "docs/a.md", "lines": "4"}],
                )
            ]
        }
        self.review_reply = lambda _req, _p: {
            "verdict": "keep",
            "reason": "looks okay",
            "missing_evidence": "",
            "lost_facts": ["exponential backoff"],
        }

        scout.step()
        snap = scout.snapshot()
        self.assertEqual(len(snap["proposals"]), 1)
        pid = snap["proposals"][0]["id"]
        self.assertEqual(snap["proposals"][0]["status"], "candidate")

        self.mark_exhausted(scout)
        self.assertEqual(scout.step()["state"], "reviewing")
        detail = scout.detail(pid)
        self.assertEqual(detail["status"], "dropped")
        self.assertEqual(detail["review"]["verdict"], "keep")
        self.assertEqual(detail["review"]["lost_facts"], ["exponential backoff"])
        review_calls = [c for c in self.calls if c["model"] == code_scout.REVIEW_MODEL and c.get("keep_alive") != 0]
        self.assertEqual(len(review_calls), 1)
        self.assertIn("lost_facts", review_calls[0]["messages"][0]["content"])
        self.assertIn("removed_text", review_calls[0]["messages"][0]["content"])

    def test_standing_owner_terms_and_excluded_never_chunked(self):
        self.write(".claude/harness/config.json", json.dumps({"proposer": {"consolidate": {"exclude": ["docs/skip.md"]}}}))
        self.write("docs/STANDING.md", "# Standing\n\nSee [broken](missing.md).\n")
        self.write("RESUME.md", "# Resume\n\nSee [broken](missing.md).\n")
        self.write("docs/inbox/x.md", "# Inbox\n\nSee [broken](missing.md).\n")
        self.write("docs/skip.md", "# Skip\n\nSee [broken](missing.md).\n")
        self.commit()
        scout = self.make_scout()

        seen_paths = []

        def reply(_req, payload):
            seen_paths.append(payload["chunk"]["path"])
            return {
                "proposals": [
                    _prop(
                        title="Trim standing note",
                        paths=["docs/STANDING.md"],
                        refs=[{"path": "docs/STANDING.md", "lines": "3"}],
                        removes=[{"path": "docs/STANDING.md", "lines": "3"}],
                        preserved_at=[{"path": "docs/STANDING.md", "lines": "1"}],
                    )
                ]
            }

        self.scout_reply = reply
        self.assertEqual([e[2] for e in scout._files()], ["docs/STANDING.md"])
        scout.step()
        scout.step()
        self.assertEqual(set(seen_paths), {"docs/STANDING.md"})
        self.assertNotIn("RESUME.md", seen_paths)
        self.assertNotIn("docs/inbox/x.md", seen_paths)
        self.assertNotIn("docs/skip.md", seen_paths)

        snap = scout.snapshot()
        self.assertEqual(len(snap["proposals"]), 1)
        detail = scout.detail(snap["proposals"][0]["id"])
        self.assertEqual((detail["kind"], detail["status"], detail["owner_terms"], detail["removes"]), ("link", "kept", True, []))
        self.assertGreaterEqual(snap["stats"]["protected_blocked"], 1)

    def test_editing_ref_lines_after_proposing_makes_review_stale(self):
        self.write("docs/a.md", "# Guide\n\nOld claim about widget mode.\n")
        self.commit("2001-01-01T00:00:00+0000")
        self.write("docs/b.md", "# Spec\n\nCurrent widget mode is disabled.\n")
        self.commit("2002-01-01T00:00:00+0000")
        scout = self.make_scout()
        self.scout_reply = lambda _req, _p: {
            "proposals": [
                _prop(
                    title="Stale widget mode claim",
                    kind="stale",
                    suggestion="Update widget mode claim to match docs/b.md.",
                    refs=[{"path": "docs/a.md", "lines": "3"}, {"path": "docs/b.md", "lines": "3"}],
                    removes=[],
                    preserved_at=[],
                )
            ]
        }

        scout.step()
        pid = scout.snapshot()["proposals"][0]["id"]
        self.write("docs/b.md", "# Spec\n\nCurrent widget mode is enabled.\n")
        self.mark_exhausted(scout)
        self.calls.clear()
        self.assertEqual(scout.step()["state"], "reviewing")
        self.assertEqual(scout.detail(pid)["status"], "stale")
        self.assertFalse(any(c.get("keep_alive") != 0 for c in self.calls))

    def test_exact_and_near_duplicates_and_cache(self):
        exact_para = "Workers validate every manifest before launching background jobs so broken entries fail cleanly with actionable diagnostics."
        owner_para = "Owner terms require human signoff before modifying standing conventions or dropping historical constraints from documentation."
        words = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar papa quebec romeo sierra tango uniform victor whiskey xray".split()
        near_a, near_b = " ".join(words), " ".join(words[:-1] + ["zulu"])

        self.write("docs/a.md", f"# Doc A\n\n{exact_para}\n\n{owner_para}\n\n{near_a}\n")
        self.write("docs/b.md", f"# Doc B\n\n{exact_para}\n\n{near_b}\n")
        self.commit("2001-01-01T00:00:00+0000")
        self.write("docs/STANDING.md", f"# Standing\n\n{owner_para}\n")
        self.commit("2002-01-01T00:00:00+0000")
        scout = self.make_scout()

        seen_candidates = []

        def reply(_req, payload):
            seen_candidates.append(payload["candidates"])
            if payload["chunk"]["path"] != "docs/a.md":
                return {"proposals": []}
            return {
                "proposals": [
                    _prop(
                        title="Merge near duplicate",
                        kind="duplicate",
                        paths=["docs/a.md", "docs/b.md"],
                        lines="7",
                        suggestion="Keep docs/b.md near copy.",
                        refs=[{"path": "docs/a.md", "lines": "7"}, {"path": "docs/b.md", "lines": "5"}],
                        removes=[{"path": "docs/a.md", "lines": "7"}],
                        preserved_at=[{"path": "docs/b.md", "lines": "5"}],
                    ),
                    _prop(
                        title="Invented duplicate",
                        kind="duplicate",
                        paths=["docs/a.md", "docs/b.md"],
                        lines="1",
                        refs=[{"path": "docs/a.md", "lines": "1"}, {"path": "docs/b.md", "lines": "1"}],
                        removes=[{"path": "docs/a.md", "lines": "1"}],
                        preserved_at=[{"path": "docs/b.md", "lines": "1"}],
                    ),
                ]
            }

        self.scout_reply = reply
        scout.step()
        self.assertTrue((scout.directory / "dupes_index.json").is_file())
        self.assertEqual([(c["path"], c["lines"]) for c in seen_candidates[0]], [("docs/b.md", "5")])

        snap = scout.snapshot()
        self.assertEqual(snap["stats"]["bad_citation"], 1)
        details = [scout.detail(p["id"]) for p in snap["proposals"]]
        kept_dupes = [d for d in details if d["status"] == "kept" and d["kind"] == "duplicate"]
        self.assertEqual(len(kept_dupes), 2)
        self.assertTrue(all(d["review"]["model"] == "deterministic" for d in kept_dupes))
        self.assertTrue(all(r["path"] != "docs/STANDING.md" for d in kept_dupes for r in d["removes"]))
        self.assertEqual({d["removes"][0]["path"] for d in kept_dupes}, {"docs/a.md", "docs/b.md"})
        self.assertEqual([d["kind"] for d in details if d["status"] == "candidate"], ["duplicate"])

    def test_exact_duplicates_grouped_into_one_proposal(self):
        p1 = "Workers validate every manifest before launching background jobs so broken entries fail cleanly with actionable diagnostics."
        p2 = "Schedulers persist queue snapshots atomically to disk before acknowledging status updates from background worker processes."
        p3 = "Reviewers compare removed sections against preserved references to verify that required operational constraints remain intact."

        self.write("docs/first.md", f"# First\n\n{p1}\n\n{p2}\n\n{p3}\n")
        self.write("docs/second.md", f"# Second\n\n{p1}\n\n{p2}\n\n{p3}\n")
        self.commit()
        scout = self.make_scout()
        scout.step()
        scout.step()

        snap = scout.snapshot()
        dupes = [scout.detail(p["id"]) for p in snap["proposals"] if p["kind"] == "duplicate"]
        self.assertEqual(len(dupes), 1)
        detail = dupes[0]
        self.assertEqual(detail["title"], "Duplicate 3 blocks of docs/second.md in docs/first.md")
        self.assertEqual(detail["lines"], "3-7")
        self.assertEqual(detail["paths"], ["docs/second.md", "docs/first.md"])
        self.assertEqual([(e["path"], e["lines"]) for e in detail["removes"]], [("docs/second.md", "3"), ("docs/second.md", "5"), ("docs/second.md", "7")])
        self.assertEqual([(e["path"], e["lines"]) for e in detail["preserved_at"]], [("docs/first.md", "3"), ("docs/first.md", "5"), ("docs/first.md", "7")])
        self.assertEqual(
            [(e["path"], e["lines"]) for e in detail["refs"]],
            [
                ("docs/second.md", "3"),
                ("docs/first.md", "3"),
                ("docs/second.md", "5"),
                ("docs/first.md", "5"),
                ("docs/second.md", "7"),
                ("docs/first.md", "7"),
            ],
        )
        self.assertEqual(detail["evidence"], p1)
        self.assertEqual(detail["status"], "kept")
        self.assertEqual(detail["check"]["result"], "exact_duplicate")

        for state_file in scout.directory.iterdir():
            if state_file.is_file():
                state_file.unlink()
        again = self.make_scout()
        again.step()
        again.step()
        again_dupes = [again.detail(p["id"]) for p in again.snapshot()["proposals"] if p["kind"] == "duplicate"]
        self.assertEqual(len(again_dupes), 1)
        self.assertEqual(again_dupes[0]["check"]["id"], detail["check"]["id"])

    def test_same_basename_mirror_skipped(self):
        p1 = "Workers validate every manifest before launching background jobs so broken entries fail cleanly with actionable diagnostics."
        p2 = "Schedulers persist queue snapshots atomically to disk before acknowledging status updates from background worker processes."
        p3 = "Reviewers compare removed sections against preserved references to verify that required operational constraints remain intact."

        self.write("docs/spec.md", f"# Spec\n\n{p1}\n\n{p2}\n\n{p3}\n")
        self.write("templates/mockup/spec.md", f"# Spec\n\n{p1}\n\n{p2}\n\n{p3}\n")
        self.commit()
        scout = self.make_scout()
        self.assertEqual(len(scout._files()), 2)
        scout.step()
        scout.step()

        cached = json.loads((scout.directory / "dupes_index.json").read_text(encoding="utf-8"))
        self.assertEqual(len(cached["index"]["exact"]), 3)
        dupes = [p for p in scout.snapshot()["proposals"] if p["kind"] == "duplicate"]
        self.assertEqual(dupes, [])

    def make_bugfix_scout(self):
        return code_scout.Scout(self.root, chat=self.chat, gpu_free=lambda: 20000, ps=lambda: {"models": []}, now=lambda: 100, sleep=lambda _s: None, mode="bugfix")

    def test_activity_consolidate_candidate_then_review(self):
        self.write("docs/a.md", "# Limits\n\nRetry limit is 5 attempts with exponential backoff.\nRetry limit is 5 attempts.\n")
        self.commit()
        scout = self.make_scout()
        self.scout_reply = lambda _req, _p: {
            "proposals": [
                _prop(
                    title="Trim retry wording",
                    kind="trim",
                    suggestion="Keep concise retry line.",
                    refs=[{"path": "docs/a.md", "lines": "3-4"}],
                    removes=[{"path": "docs/a.md", "lines": "3"}],
                    preserved_at=[{"path": "docs/a.md", "lines": "4"}],
                )
            ]
        }
        scout.step()
        pid = scout.snapshot()["proposals"][0]["id"]
        self.mark_exhausted(scout)
        self.assertEqual(scout.step()["state"], "reviewing")

        rows = list(reversed(scout.read_activity()))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["kind"], "candidate")
        self.assertIn(rows[1]["kind"], ("kept", "dropped"))
        self.assertEqual((rows[0]["id"], rows[1]["id"]), (pid, pid))
        self.assertTrue(rows[1]["reason"])
        self.assertIn("Trim retry wording", rows[0]["detail"])
        self.assertIn("docs/a.md", rows[0]["detail"])
        self.assertTrue(all(r["mode"] == "consolidate" for r in rows))

    def test_activity_bugfix_mode_separate_file(self):
        consolidate = self.make_scout()
        bugfix = self.make_bugfix_scout()
        consolidate.log_event("note", "from consolidate")
        bugfix.log_event("note", "from bugfix")
        self.assertNotEqual(consolidate.directory / "activity.jsonl", bugfix.directory / "activity.jsonl")
        self.assertTrue((consolidate.directory / "activity.jsonl").is_file())
        self.assertTrue((bugfix.directory / "activity.jsonl").is_file())
        bug_rows = bugfix.read_activity()
        self.assertEqual([(r["mode"], r["detail"]) for r in bug_rows], [("bugfix", "from bugfix")])
        self.assertEqual([(r["mode"], r["detail"]) for r in consolidate.read_activity()], [("consolidate", "from consolidate")])

    def test_activity_decide_writes_decision_row(self):
        self.write("docs/guide.md", "# Guide\n\nSee [broken](no_such.md).\n")
        self.commit()
        scout = self.make_scout()
        scout.step()
        scout.step()
        snap = scout.snapshot()
        pid = snap["proposals"][0]["id"]
        self.assertEqual(snap["proposals"][0]["status"], "kept")
        before = scout.read_activity()
        scout.decide(pid, "agreed", snap["revision"])
        after = scout.read_activity()
        self.assertEqual(len(after), len(before) + 1)
        row = after[0]
        self.assertEqual((row["kind"], row["id"], row["decision"], row["mode"]), ("decision", pid, "agreed", "consolidate"))
        self.assertEqual(len([r for r in after if r["kind"] == "decision"]), 1)

    def test_activity_retention(self):
        scout = self.make_scout()
        scout.ACTIVITY_LIMIT = 5
        for i in range(8):
            scout.log_event("tick", str(i))
        rows = scout.read_activity()
        self.assertEqual([r["detail"] for r in rows], ["7", "6", "5", "4", "3"])
        lines = (scout.directory / "activity.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 5)
        self.assertEqual([json.loads(line)["detail"] for line in lines], ["3", "4", "5", "6", "7"])

    def test_activity_restart_persistence(self):
        first = self.make_scout()
        first.log_event("note", "one", id="p1")
        first.log_event("note", "two")
        second = self.make_scout()
        rows = second.read_activity()
        self.assertEqual([r["detail"] for r in rows], ["two", "one"])
        self.assertEqual(rows[1]["id"], "p1")
        self.assertNotIn("id", rows[0])

    def test_activity_malformed_rows_skipped(self):
        scout = self.make_scout()
        path = scout.directory / "activity.jsonl"
        scout.log_event("note", "first")
        with path.open("a") as stream:
            stream.write("this is not json\n[1, 2, 3]\n\n{\"kind\": 5}\n{\"no_kind\": true}\n")
        scout.log_event("note", "second")
        with path.open("a") as stream:
            stream.write("{\"unterminated\": ")
        scout.log_event("note", "third")
        self.assertEqual([r["detail"] for r in scout.read_activity()], ["third", "second", "first"])

    def test_activity_concurrent_writers(self):
        scouts = [self.make_scout(), self.make_scout()]

        def work(scout, n):
            for i in range(25):
                scout.log_event("tick", "%d-%d" % (n, i))

        threads = [threading.Thread(target=work, args=(scouts[n % 2], n)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        lines = (scouts[0].directory / "activity.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 100)
        self.assertEqual(len([json.loads(line) for line in lines]), 100)
        self.assertEqual(len(scouts[1].read_activity(scouts[1].ACTIVITY_LIMIT)), 100)

    def test_activity_limit_clamp_and_type(self):
        scout = self.make_scout()
        self.assertEqual(scout.read_activity(), [])
        self.assertFalse((scout.directory / "activity.jsonl").exists())
        for i in range(5):
            scout.log_event("tick", str(i))
        self.assertEqual(len(scout.read_activity(0)), 1)
        self.assertEqual(len(scout.read_activity(-7)), 1)
        scout.ACTIVITY_LIMIT = 3
        self.assertLessEqual(len(scout.read_activity(10 ** 6)), 3)
        for bad in ("5", None, 2.0, True):
            with self.assertRaises(ValueError):
                scout.read_activity(bad)

    def test_activity_detail_truncated_and_oserror_swallowed(self):
        scout = self.make_scout()
        scout.log_event("note", "x" * 1000, reason="y" * 1000)
        row = scout.read_activity()[0]
        self.assertEqual(len(row["detail"]), scout.ACTIVITY_DETAIL_MAX)
        self.assertTrue(row["detail"].endswith("…"))
        self.assertEqual(len(row["reason"]), scout.ACTIVITY_DETAIL_MAX)
        self.assertTrue(row["reason"].endswith("…"))
        with mock.patch.object(scout, "_activity_locked", side_effect=OSError("lock")):
            self.assertIsNone(scout.log_event("note", "lock fails"))
        with mock.patch.object(Path, "open", side_effect=OSError("open")):
            self.assertIsNone(scout.log_event("note", "open fails"))
        self.assertEqual(len(scout.read_activity()), 1)


if __name__ == "__main__":
    unittest.main()
